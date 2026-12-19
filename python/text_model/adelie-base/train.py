# Adelie-base：中英双语 GPT（124M 量级），从零预训练。
#
# 和 gpt2/train.py 的差异只有三处，其余（DDP、梯度累计、续训、ckpt 格式）完全一致：
#   1. 模型类换成 Adelie / AdelieConfig；vocab_size 来自中英双语分词器（默认 01-ai/Yi-6B，
#      63,992 词），并向上取整到 64 的倍数（GPU 上 embedding 对齐更友好）
#   2. 词表路径、数据目录都可配：TOKENIZER / DATA_DIR
#   3. max_steps 由分片实际 token 数算出来，不用再手改 max_steps 和 data.py 两处
#
# 流程：
#   python data.py --total-tokens 4e9 --zh-ratio 0.75  # 中文为主，出 zh_en_mix/*.npy
#   DATA_DIR=zh_en_mix torchrun --standalone --nproc_per_node=8 train.py
# 分词器与 data.py 必须一致，都用 TOKENIZER 指定（HF 仓库名或本地目录）
#
# 24G 卡把 B 改成 8（grad_accum 自动翻倍，总 batch 不变）。

import math
import os
import sys
import time

import numpy as np
import torch
import torch.distributed as dist
from transformers import AutoTokenizer
from torch.distributed import destroy_process_group, init_process_group
from torch.nn.parallel import DistributedDataParallel as DDP

from model import Adelie, AdelieConfig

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
    device = 'cpu'
    if torch.cuda.is_available():
        device = "cuda"
    elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():  # apple backend
        device = "mps"
    print(f"use device:{device}")


# 学习率调度
max_lr = 6e-4           # 峰值学习率（GPT-2 级别常用 3e-4 ~ 6e-4）
min_lr = max_lr / 10    # 最小学习率（通常 = max_lr / 10）
warmup_steps = 700      # 预热步数；步数太少时会按 max_steps 自动收缩，见下面
max_steps = 0           # 由分片实际 token 数算出来，见下面 _data_tokens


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
def estimate_loss(model, val_loader, device, ddp, eval_iters=20):
    # 不做 model.eval()/train()：模型 dropout 全为 0，切换没有数值意义，
    # 却会让 torch.compile 多编一张图、把显存峰值顶上去。
    losses = torch.zeros(eval_iters, device=device)
    for k in range(eval_iters):
        x, y = val_loader.next_batch()
        x, y = x.to(device), y.to(device)
        with torch.autocast(device_type=device, dtype=torch.bfloat16):
            _, loss = model(x, y)
        losses[k] = loss.detach()
    val_loss = losses.mean()
    if ddp:
        dist.all_reduce(val_loss, op=dist.ReduceOp.AVG)
    return val_loss.item()


def load_tokens(filename):
    npt = np.load(filename)
    ptt = torch.tensor(npt, dtype=torch.long)
    return ptt


def shard_tokens(path):
    """npy 是 uint16，一个 token 两个字节；文件头一百多字节，忽略不计。"""
    return os.path.getsize(path) // 2


class dataloader_lite:
    def __init__(self, B, T, process_rank, num_processes, split, data_root):
        self.B = B
        self.T = T
        self.process_rank = process_rank
        self.num_processes = num_processes
        assert split in {"train", "val"}
        shards = os.listdir(data_root)
        shards = [s for s in shards if split in s and s.endswith(".npy")]
        shards = sorted(shards)
        shards = [os.path.join(data_root, s) for s in shards]
        # 小于一个 batch 的分片直接跳过，否则 next_batch 切出来的数组长度对不上 B*T
        min_tokens = B * T * num_processes + 1
        shards = [s for s in shards if os.path.getsize(s) >= min_tokens * 2]
        self.shards = shards
        assert len(shards) > 0, f'{data_root} 里没有 {split} 分片'
        if master_process:
            print(f"{split} 中有 {len(shards)} 个 shards")
        self.current_shard = 0
        self.tokens = load_tokens(self.shards[self.current_shard])
        self.current_position = self.B * self.T * self.process_rank

    def next_batch(self):
        B, T = self.B, self.T
        buf = self.tokens[self.current_position:self.current_position + B * T + 1]
        x = buf[:-1].view(B, T)
        y = buf[1:].view(B, T)
        self.current_position += B * T * self.num_processes
        if self.current_position + B * T * self.num_processes + 1 > len(self.tokens):
            self.current_shard = (self.current_shard + 1) % len(self.shards)
            self.tokens = load_tokens(self.shards[self.current_shard])
            self.current_position = B * T * self.process_rank
        return x, y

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


# ---------------------------- train config ----------------------------
torch.manual_seed(1337)
torch.set_float32_matmul_precision('high')

DATA_DIR = os.environ.get("DATA_DIR", "zh_en_mix")
TOKENIZER_PATH = os.environ.get("TOKENIZER", "01-ai/Yi-6B")
# 每步 token 数；卡数不是 2 的幂时（如 3 卡）必须能整除 B*T*world_size，用环境变量调
total_batch_size = int(os.environ.get("TOTAL_BATCH_SIZE", 524288))
B = int(os.environ.get("B", 16))   # 24G 卡跑 400M 模型时设 B=8
T = 1024
assert total_batch_size % (B * T * ddp_world_size) == 0, "make sure total batch size is divisible by B * T * 进程数"
grad_accum_steps = total_batch_size // (B * T * ddp_world_size)

try:
    train_loader = dataloader_lite(B, T, process_rank=ddp_rank, num_processes=ddp_world_size,
                                   split="train", data_root=DATA_DIR)
    val_loader = dataloader_lite(B, T, process_rank=ddp_rank, num_processes=ddp_world_size,
                                 split="val", data_root=DATA_DIR)
except AssertionError as e:
    if master_process:
        print(f"{e}\n先跑 data.py 生成分片，或者用 DATA_DIR 指到正确目录")
    sys.exit(1)

# 训练步数 = 分片里实际有多少 token / 每个 step 吃多少 token（单 epoch）
_data_tokens = sum(shard_tokens(p) for p in train_loader.shards)
max_steps = max(1, _data_tokens // total_batch_size)
warmup_steps = min(warmup_steps, max(1, max_steps // 20))

# 词表：必须和 data.py 用同一个分词器；模型 vocab 向上取整到 64 的倍数
tokenizer = AutoTokenizer.from_pretrained(TOKENIZER_PATH)
assert len(tokenizer) <= 65535, f"词表 {len(tokenizer)} 超过 uint16 上限，分片装不下"
vocab_size = (len(tokenizer) + 63) // 64 * 64

# 模型规模用环境变量切：默认 135M（12 层 768 宽），400M 量级用 N_LAYER=24 N_HEAD=16 N_EMBED=1024
cfg = AdelieConfig()
cfg.n_layers = int(os.environ.get("N_LAYER", cfg.n_layers))
cfg.n_head = int(os.environ.get("N_HEAD", cfg.n_head))
cfg.n_embd = int(os.environ.get("N_EMBED", cfg.n_embd))
cfg.block_size = int(os.environ.get("BLOCK_SIZE", cfg.block_size))
cfg.vocab_size = vocab_size

if master_process:
    print(f"总批次是: {total_batch_size}")
    print(f"计算得到的梯度累计步数: {grad_accum_steps}")
    print(f"数据: {DATA_DIR}  {_data_tokens/1e9:.2f}B token  ->  {max_steps} 步 × {total_batch_size}")
    print(f"词表: {TOKENIZER_PATH}  {len(tokenizer)} -> 模型 vocab {vocab_size}")
    print(f"warmup: {warmup_steps} 步")

model = Adelie(cfg)
model.to(device)
if master_process:
    n_params = sum(p.numel() for p in model.parameters())
    print(f"参数量: {n_params/1e6:.1f}M  |  token/参数: {_data_tokens/n_params:.1f}")
model = torch.compile(model)
# 优化器要在 DDP 包装之前建：DDP 不转发 configure_optimizers（torch 2.8 会直接报 AttributeError）
_compile_target = getattr(model, "_orig_mod", model)
optim = _compile_target.configure_optimizers(weight_decay=0.1, learning_rate=max_lr, device=device, log=master_process)
if ddp:
    model = DDP(model, device_ids=[ddp_local_rank])

# 看同目录下是否有 pt 文件，有则继续训练
# 保存和读取用同一条路径：设了 SAVE_CKPT 就存到那里并从那里续；也可以用 RESUME_CKPT 单独指定要续的旧文件
save_path = os.environ.get("SAVE_CKPT", "ckpt.pt")
resume_path = os.environ.get("RESUME_CKPT", save_path)
start_step = 0
if os.path.exists(resume_path):
    # ckpt 里只有张量、int、float，不需要放开 pickle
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
        # 配置变了不会报错，但学习率曲线会在恢复点跳变，明确提示一次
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
    s = time.time()
    optim.zero_grad()
    loss_add = 0
    for microstep in range(grad_accum_steps):
        x, y = train_loader.next_batch()
        x, y = x.to(device), y.to(device)
        with torch.autocast(device_type=device, dtype=torch.bfloat16):  # forward use bf16
            logits, loss = model(x, y)
        loss /= grad_accum_steps
        loss_add += loss.detach()  # 从计算图中摘除
        # 多个进程批次都结束的时候才同步 loss
        if ddp:
            model.require_backward_grad_sync = (microstep == grad_accum_steps - 1)
        loss.backward()
    if ddp:
        dist.all_reduce(loss_add, op=dist.ReduceOp.AVG)
    lr = get_lr(i)
    for param_group in optim.param_groups:
        param_group['lr'] = lr
    norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)  # 梯度范数裁剪
    optim.step()
    if device.startswith("cuda"):
        torch.cuda.synchronize()  # wait for the GPU to finish work
    e = time.time()

    if i % 400 == 0:                                   # 所有 rank 都要进
        val_loss = estimate_loss(model, val_loader, device, ddp)
        if master_process:                             # 只有 rank0 打印
            print(f"step {i:>5d} | val_loss: {val_loss:.4f} | perplexity: {math.exp(val_loss):.2f}")

    if master_process:
        print(f"{i:>5d}轮 | lr: {lr:.2e}| loss: {loss_add.item():>7.3f}| norm: {norm:>7.4f} | "
              f"time: {(e-s)*1000:>7.2f}ms | token/s : {B*T*grad_accum_steps*ddp_world_size/(e-s):>7.2f}")
    # 每1000步 保存模型权重和优化器参数；最后一步也一定存，避免尾巴丢掉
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
                    'max_steps': max_steps,
                    'data_dir': DATA_DIR,
                    'tokenizer': TOKENIZER_PATH}, tmp)
        os.replace(tmp, save_path)

if ddp:
    destroy_process_group()
