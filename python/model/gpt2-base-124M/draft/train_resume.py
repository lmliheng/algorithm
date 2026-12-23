# 124M , 10B tokens => 7440m
#
# train_resume.py —— 针对「续训」的改进版，和 train.py 的差异全部集中在下面几处：
#   1. 保存路径可配（SAVE_CKPT），读取默认跟随保存路径，不再出现「读 a.pt、写 ckpt.pt」
#   2. ckpt 里多存 tokens_seen（绝对 token 数）、config、world_size、max_steps
#   3. 恢复时用 tokens_seen 推数据游标，不再用 step × 当前 total_batch_size 反推
#   4. 权重键不匹配（unexpected 非空）直接报错，不再被 strict=False 静默吞掉
#   5. 恢复时校验 config，配置变了给明确警告（学习率曲线会跳变的那种）
#   6. 最后一步一定落盘（max_steps-1），start_step >= max_steps 时直接退出并提示
#   7. torch.load 用 weights_only=True
#  SAVE_CKPT=/tmp/resume_test.pt torchrun --standalone --nproc_per_node=1 train_resume.py
# torchrun --standalone --nproc_per_node=1 train_resume.py

import torch
import torch.nn as nn
from torch.nn import functional as F
import math
import tiktoken
import time
import torch.distributed as dist
from torch.distributed import init_process_group, destroy_process_group
from torch.nn.parallel import DistributedDataParallel as DDP
import os
import inspect
import numpy as np
import sys
from model import GPT,GPTconfig

ddp = int(os.environ.get('RANK', -1)) != -1  # torchrun 启动时会自动注入 RANK, LOCAL_RANK, WORLD_SIZE
if ddp:
    assert torch.cuda.is_available(), "DDP requires CUDA"
    init_process_group(backend='nccl')
    ddp_rank = int(os.environ['RANK'])
    ddp_local_rank = int(os.environ['LOCAL_RANK'])
    ddp_world_size = int(os.environ['WORLD_SIZE'])
    device = f'cuda:{ddp_local_rank}'
    torch.cuda.set_device(device)
    master_process = (ddp_rank == 0)  # 只有 rank 0 负责日志和保存
else:
    # 普通单进程模式（回退到单卡/CPU/MPS）
    ddp_rank = 0
    ddp_local_rank = 0
    ddp_world_size = 1
    master_process = True
    device='cpu'
    # 检测硬件
    if torch.cuda.is_available():
        device = "cuda"
    elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available(): # apple backend
        device = "mps"
    print(f"use device:{device}")


# 学习率调度
max_lr = 6e-4          # 峰值学习率（GPT-2 级别常用 3e-4 ~ 6e-4）
min_lr = max_lr/10      # 最小学习率（通常 = max_lr / 10）
max_steps = 19073     # 总训练步数
warmup_steps = 700      # 预热步数
def get_lr(it):
    # 1) warmup 阶段：线性从 0 升到 max_lr
    if it < warmup_steps:
        return max_lr * (it + 1) / warmup_steps
    # 2) 超过 max_steps 后保持 min_lr
    if it >= max_steps:
        return min_lr
    # 3) cosine decay：从 max_lr 平滑降到 min_lr
    decay_ratio = (it - warmup_steps) / (max_steps - warmup_steps)
    assert 0 <= decay_ratio <= 1
    coeff = 0.5 * (1.0 + math.cos(math.pi * decay_ratio))
    return min_lr + coeff * (max_lr - min_lr)


@torch.no_grad()
def estimate_loss(model, val_loader, device, ddp, grad_accum_steps, eval_iters=20):
    # 注意：这里不再 model.eval()/model.train()。模型 dropout 全为 0，切换没有数值意义，
    # 却会让 torch.compile 多编一张图、并把显存峰值顶上去（之前 31G 卡上 OOM 就发生在 eval 时刻）。
    losses = torch.zeros(eval_iters, device=device)
    for k in range(eval_iters):
        x, y = val_loader.next_batch()
        x, y = x.to(device), y.to(device)
        with torch.autocast(device_type=device, dtype=torch.bfloat16):
            _, loss = model(x, y)
        losses[k] = loss.detach()
    # DDP: 多卡平均 val_loss
    val_loss = losses.mean()
    if ddp:
        dist.all_reduce(val_loss, op=dist.ReduceOp.AVG)
    return val_loss.item()


def load_tokens(filename):
    npt=np.load(filename)
    ptt=torch.tensor(npt,dtype=torch.long)
    return ptt

class dataloader_lite:
    def __init__(self,B,T,process_rank,num_processes,split):
        self.B=B
        self.T=T
        self.process_rank=process_rank
        self.num_processes=num_processes
        assert split in {"train","val"}
        data_root="fineweb100B"
        shards=os.listdir(data_root)
        shards=[s for s in shards if split in s]
        shards=sorted(shards)
        shards=[os.path.join(data_root,s) for s in shards]
        self.shards=shards
        assert len(shards)>0,f'{split}不存在分片'
        if master_process:
            print(f"{split}中有{len(shards)}个shards ")
        self.current_shard=0
        self.tokens=load_tokens(self.shards[self.current_shard])
        self.current_position=self.B*self.T*self.process_rank
    def next_batch(self):
        B,T=self.B,self.T
        buf=self.tokens[self.current_position:self.current_position+B*T+1]
        x=buf[:-1].view(B,T)
        y=buf[1:].view(B,T)
        self.current_position+=B*T*self.num_processes
        if self.current_position+B*T*self.num_processes+1>len(self.tokens):
            self.current_shard=(self.current_shard+1)%len(self.shards)
            self.tokens=load_tokens(self.shards[self.current_shard])
            self.current_position=B*T*self.process_rank
        return x,y
    # 续训用：把数据位置直接推进 n_tokens 个 token，跳过已经训练过的数据
    def fast_forward(self, n_tokens):
        remaining = int(n_tokens)
        if remaining <= 0:
            return
        while remaining > 0:
            shard_len = len(self.tokens)
            avail = shard_len - self.current_position
            if remaining <= avail:
                self.current_position += remaining
                break
            remaining -= avail
            self.current_shard = (self.current_shard + 1) % len(self.shards)
            self.tokens = load_tokens(self.shards[self.current_shard])
            self.current_position = self.B * self.T * self.process_rank

# train config
torch.manual_seed(1337)
torch.set_float32_matmul_precision('high')
total_batch_size = 524288
B = 16
T = 1024
assert total_batch_size % (B * T * ddp_world_size) == 0, "make sure total batch size is divisible by B * T * 进程数"
grad_accum_steps = total_batch_size // (B * T * ddp_world_size)
if master_process:
    print(f"总批次是: {total_batch_size}")
    print(f"计算得到的梯度累计步数: {grad_accum_steps}")
train_loader=dataloader_lite(B,T,process_rank=ddp_rank,num_processes=ddp_world_size,split="train")
val_loader=dataloader_lite(B,T,process_rank=ddp_rank,num_processes=ddp_world_size,split="val")
model=GPT(GPTconfig())
model.to(device)
model=torch.compile(model)
if ddp:
    model=DDP(model,device_ids=[ddp_local_rank])
optim = model.configure_optimizers(weight_decay=0.1, learning_rate=max_lr, device=device,log=master_process)

# 看同目录下是否有pt文件，有则继续训练
# 保存和读取用同一条路径：设了 SAVE_CKPT 就存到那里并从那里续；也可以用 RESUME_CKPT 单独指定要续的旧文件
save_path = os.environ.get("SAVE_CKPT", "ckpt.pt")
resume_path = os.environ.get("RESUME_CKPT", save_path)
start_step = 0
if os.path.exists(resume_path):
    # ckpt 里只有张量、int、float，不需要放开 pickle（weights_only=True 是 torch 2.6+ 的默认值）
    ckpt = torch.load(resume_path, map_location="cpu", weights_only=True)
    raw = model.module if ddp else model
    raw = getattr(raw, "_orig_mod", raw)          # 剥掉 torch.compile
    missing, unexpected = raw.load_state_dict(ckpt["model"], strict=False)
    # 结构变了就必须当场失败：否则 strict=False 会静默丢键，等下一步优化器再报一个看不懂的错
    if unexpected:
        raise RuntimeError(f"{resume_path} 里有 {len(unexpected)} 个当前模型没有的权重，"
                           f"模型结构与 ckpt 不一致，比如 {unexpected[:5]}")
    optim.load_state_dict(ckpt["optimizer"])
    start_step = int(ckpt["step"]) + 1
    # 数据接着走：优先用 ckpt 里记的绝对 token 数；旧 ckpt 没有这个字段时按 step 反推
    tokens_seen = ckpt.get("tokens_seen")
    if tokens_seen is None:
        tokens_seen = start_step * total_batch_size
        if master_process:
            print("注意：ckpt 没有 tokens_seen，按 step × 当前 total_batch_size 反推数据位置")
    train_loader.fast_forward(tokens_seen)
    if master_process:
        print(f"续训：{resume_path} step={ckpt['step']} loss={ckpt['loss']:.4f} "
              f"tokens_seen={tokens_seen} -> 从第 {start_step} 步开始")
        print(f"      missing={len(missing)} unexpected={len(unexpected)} "
              f"lr={optim.param_groups[0]['lr']:.3e}")
        # 配置变了不会报错，但学习率曲线会在恢复点跳变、数据分布也可能对不上，明确提示一次
        if ckpt.get("config") is not None and ckpt["config"] != vars(raw.config):
            print(f"注意：ckpt 的模型配置与当前不同\n  ckpt : {ckpt['config']}\n  当前 : {vars(raw.config)}")
        if ckpt.get("max_steps") not in (None, max_steps):
            print(f"注意：ckpt 的 max_steps={ckpt['max_steps']}，当前 {max_steps}，cosine 调度会在恢复点跳变")
        if ckpt.get("world_size") not in (None, ddp_world_size):
            print(f"注意：ckpt 的 world_size={ckpt['world_size']}，当前 {ddp_world_size}；"
                  f"数据位置按 tokens_seen 对齐，但每张卡拿到的切片会重新划分")
    ckpt = None
    if master_process:
        print(f"数据位置：shard {train_loader.current_shard}/{len(train_loader.shards)} "
              f"offset {train_loader.current_position}")
else:
    if master_process:
        print(f"没找到 {resume_path}，从头训练")

# 已经跑完就不用进循环了，否则会静默空转到 destroy_process_group
if start_step >= max_steps:
    if master_process:
        print(f"已完成 {start_step} / {max_steps} 步，没有要训练的步数")
    if ddp:
        destroy_process_group()
    sys.exit(0)

model.train()
for i in range(start_step, max_steps):
    s=time.time()
    optim.zero_grad()
    loss_add=0
    for microstep in range(grad_accum_steps):
        x,y=train_loader.next_batch()
        x,y=x.to(device),y.to(device)
        with torch.autocast(device_type=device, dtype=torch.bfloat16): # forward use bf16
            logits, loss = model(x, y)
        loss/=grad_accum_steps
        loss_add+=loss.detach() # 从计算图中摘除
        # 多个进程批次都结束的时候才同步loss并求取平均值
        if ddp:
            model.require_backward_grad_sync=(microstep==grad_accum_steps-1)
        loss.backward()
    if ddp:
        dist.all_reduce(loss_add,op=dist.ReduceOp.AVG)
    lr = get_lr(i)
    for param_group in optim.param_groups:
        param_group['lr'] = lr
    # if i%10==0:
    norm=torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)  # 梯度范数裁剪，求所有参数的梯度的范数，超过
    optim.step()
    if device.startswith("cuda"):
        torch.cuda.synchronize() # wait for the GPU to finish work
    e=time.time()

    if i % 400 == 0:                                   # 所有 rank 都要进
        val_loss = estimate_loss(model, val_loader, device, ddp, grad_accum_steps)
        if master_process:                             # 只有 rank0 打印
            print(f"step {i:>5d} | val_loss: {val_loss:.4f} | perplexity: {math.exp(val_loss):.2f}")

    if master_process:
        print(f"{i:>5d}轮 | lr: {lr:.2e}| loss: {loss_add.item():>7.3f}| norm: {norm:>7.4f} | time: {(e-s)*1000:>7.2f}ms | token/s : {B*T*grad_accum_steps*ddp_world_size/(e-s):>7.2f}")
    # 每1000步 保存模型权重和优化器参数 -检查点；最后一步也一定存，避免尾巴丢掉
    if master_process and (i % 1000 == 0 or i == max_steps - 1):
        raw = model.module if ddp else model
        raw = getattr(raw, "_orig_mod", raw)          # 同样要剥掉 compile
        tmp = save_path + ".tmp"
        torch.save({'step': i,
                    'tokens_seen': (i + 1) * total_batch_size,  # 绝对 token 数，与 B/卡数解耦
                    'model': raw.state_dict(),
                    'optimizer': optim.state_dict(),
                    'loss': loss_add.item(),
                    'config': vars(raw.config),
                    'world_size': ddp_world_size,
                    'max_steps': max_steps}, tmp)
        os.replace(tmp, save_path)

if ddp:
    destroy_process_group()
