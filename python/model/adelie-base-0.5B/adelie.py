import math
import inspect
import time
import os
import json
import random
import argparse
import torch
import torch.nn as nn
from torch.nn import functional as F
from tokenizers import Tokenizer
import torch.distributed as dist
from torch.nn.parallel import DistributedDataParallel as DDP
import numpy as np
try:
    # 注册 torch.npu 设备后端
    import torch_npu  
except ImportError:
    torch_npu = None

# 模型 + 数据 + 训练 + 推理
# 单卡训练: python adelie.py train --device npu:0 > train.log 2>&1
# 多卡训练: torchrun --standalone --nproc_per_node=N adelie.py train --swanlab
# > train.log 2>&1 或者 --swanlab
# 推理:     python adelie.py gen --ckpt ckpt.pt --prompt "你要好好" --device npu:0
# SFT:      python adelie.py sft --ckpt ckpt.pt --data data/sft.jsonl --out sft_ckpt.pt --epochs 1 --lr 1e-5 --batch-size 4 --device npu:0
# 多卡SFT:  torchrun --standalone --nproc_per_node=N adelie.py sft --ckpt ckpt.pt --data data/sft.jsonl --out sft_ckpt.pt
# 继续SFT:  python adelie.py sft --resume sft_ckpt.pt --data data/sft.jsonl --out sft_ckpt.pt --epochs 1
#           （SFT 每 --save-every 步保存一次，默认 1000 步，0 表示只在每轮结束存；checkpoint 含
#             模型 / 优化器 / step / epoch，续训会跳过已经训练过的样本，--epochs 是总轮数；
#             --val-ratio 默认留 1% 做验证集（最多 --val-max-samples 条），--eval-every 默认每
#             1000 步打印 val_loss/ppl 并用 --eval-prompt（内置 3 个）固定 prompt 生成看质量）
# 对话推理: python adelie.py chat --ckpt sft_ckpt.pt --prompt "你好" --device npu:0
# 命令行对话: python adelie.py chat --ckpt sft_ckpt.pt --device npu:0   # 不带 --prompt 进入多轮对话（/clear /exit）
# 对话页面: python chat_server.py --ckpt sft_ckpt.pt --device npu:0 --port 8000   # 浏览器打开 http://<IP>:8000/
# 批量推理: python batch_infer.py --ckpt sft_ckpt.pt --questions questions.json --out results.jsonl --device npu:0

# --device (可写) 支持 npu / npu:0 / cuda:0 / mps / cpu，不写则自动检查（NPU → CUDA → MPS → CPU）
# --swanlab，(训练可加，命名train/loss 和 sft/loss) 指标上报 SwanLab 云端，不用再把输出存 txt（需先 pip install swanlab && swanlab login） --swanlab-project Adelie --swanlab-name 12-23
#               swanlab sync ./swanlog/run-20261224_175117-ufg70bd2 --id 0co8patj



class dataloader_lite:
    def __init__(self, B, T, process_rank=0, num_processes=1, split="train",
                 data_root="data", verbose=False):
        assert split in {"train", "val"}
        self.B, self.T = B, T
        self.process_rank = process_rank
        self.num_processes = num_processes
        shards = sorted(s for s in os.listdir(data_root) if split in s)
        self.shards = [os.path.join(data_root, s) for s in shards]
        assert len(self.shards) > 0, f'{split}不存在分片'
        if verbose:
            print(f"{split}中有{len(self.shards)}个shards")
        self.current_shard = 0
        self.tokens = self.load_tokens(self.shards[0])
        self.current_position = B * T * process_rank

    def _advance(self):
        """推进一步并处理切 shard；next_batch 和 skip_batches 共用，保证续训位置与不中断时一致。"""
        self.current_position += self.B * self.T * self.num_processes
        if self.current_position + self.B * self.T + 1 > len(self.tokens):
            self.current_shard = (self.current_shard + 1) % len(self.shards)
            self.tokens = self.load_tokens(self.shards[self.current_shard])
            self.current_position = self.B * self.T * self.process_rank

    def next_batch(self):
        buf = self.tokens[self.current_position:self.current_position + self.B * self.T + 1]
        x = buf[:-1].view(self.B, self.T)
        y = buf[1:].view(self.B, self.T)
        self._advance()
        return x, y

    def skip_batches(self, n_batches):
        for _ in range(n_batches):
            self._advance()

    @staticmethod
    def load_tokens(filename):
        return torch.tensor(np.load(filename), dtype=torch.long)

class LayerNorm(nn.Module): # 加了bias=False的归一化层
    def __init__(self, ndim, bias):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(ndim))
        self.bias = nn.Parameter(torch.zeros(ndim)) if bias else None
    def forward(self, input):
        return F.layer_norm(input, self.weight.shape, self.weight, self.bias, 1e-5)

class CausalSelfAttention(nn.Module):
    def __init__(self, config):
        super().__init__()
        assert config.n_embd % config.n_head == 0
        # key, query, value projections for all heads, but in a batch
        self.c_attn = nn.Linear(config.n_embd, 3 * config.n_embd, bias=config.bias)
        # output projection
        self.c_proj = nn.Linear(config.n_embd, config.n_embd, bias=config.bias)
        # regularization (reg)
        self.attn_dropout = nn.Dropout(config.dropout)
        self.resid_dropout = nn.Dropout(config.dropout)
        self.n_head = config.n_head
        self.n_embd = config.n_embd
        self.dropout = config.dropout
       
        self.flash = hasattr(torch.nn.functional, 'scaled_dot_product_attention')
        if not self.flash:
            print("warning：没有采用 Flash Attention ")
            self.register_buffer("bias", torch.tril(torch.ones(config.block_size, config.block_size))
                                        .view(1, 1, config.block_size, config.block_size))
    def forward(self, x):
        B, T, C = x.size() # 批次大小、序列长度、嵌入维度 (n_embd)
        q, k, v  = self.c_attn(x).split(self.n_embd, dim=2)
        k = k.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        q = q.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        v = v.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        # causal self-attention; Self-attend: (B, nh, T, hs) x (B, nh, hs, T) -> (B, nh, T, T)
        if self.flash:
            y = torch.nn.functional.scaled_dot_product_attention(q, k, v, attn_mask=None, dropout_p=self.dropout if self.training else 0, is_causal=True)
        else:
            # 手动实现
            att = (q @ k.transpose(-2, -1)) * (1.0 / math.sqrt(k.size(-1)))
            att = att.masked_fill(self.bias[:,:,:T,:T] == 0, float('-inf'))
            att = F.softmax(att, dim=-1)
            att = self.attn_dropout(att)
            y = att @ v # (B, nh, T, T) x (B, nh, T, hs) -> (B, nh, T, hs)
        y = y.transpose(1, 2).contiguous().view(B, T, C) # 将所有头部输出并排重新组合在一起
        # output projection
        y = self.resid_dropout(self.c_proj(y))
        return y

class MLP(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.c_fc    = nn.Linear(config.n_embd, 4 * config.n_embd, bias=config.bias)
        self.gelu    = nn.GELU()  # relu().sqrt()
        self.c_proj  = nn.Linear(4 * config.n_embd, config.n_embd, bias=config.bias)
        self.dropout = nn.Dropout(config.dropout)
    def forward(self, x):
        x = self.c_fc(x)
        x = self.gelu(x)
        x = self.c_proj(x)
        x = self.dropout(x)
        return x

class Block(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.ln_1 = LayerNorm(config.n_embd, bias=config.bias)
        self.attn = CausalSelfAttention(config)
        self.ln_2 = LayerNorm(config.n_embd, bias=config.bias)
        self.mlp = MLP(config)
    def forward(self, x):
        x = x + self.attn(self.ln_1(x))
        x = x + self.mlp(self.ln_2(x))
        return x

class AdelieConfig:
    def __init__(self):

        self.block_size=16384  # 1024,4096,
        self.vocab_size=151936 # 50257
        self.n_layers=48
        self.n_head=24
        self.n_embd=768
        
        self.total_batch_size = 524288 # 2**19, ~0.5M, 梯度累计，(每步全局token数)
        self.B = 8 # micro batch size 5090设置B=16以上会显存不足
        self.T = 1024 # sequence length
        self.dropout=0.0
        self.bias=False # GPT-2论文 层归一化层没有偏置

        # Train
        self.max_steps = 19073     # 总训练步数
        self.max_lr = 6e-4          # 峰值学习率（GPT-2 级别常用 3e-4 ~ 6e-4）
        self.min_lr = self.max_lr/10      # 最小学习率（通常 = max_lr / 10）
        self.warmup_steps = 700      # 预热步数
        
    def __repr__(self):
        args = ", ".join(f"{k}={v}" for k, v in self.__dict__.items())
        return f"{self.__class__.__name__}({args})"


class Adelie(nn.Module):
    def __init__(self,config):
        super().__init__()
        self.config=config
        self.lm_head=nn.Linear(config.n_embd,config.vocab_size,bias=False)
        self.transformer=nn.ModuleDict(dict(
            # wte=nn.Embedding(config.vocab_size,config.n_embd), 采用权重绑定，减少参数量
            wte=nn.Embedding(config.vocab_size,config.n_embd), # 
            wpe=nn.Embedding(config.block_size,config.n_embd), # 位置编码
            h=nn.ModuleList([Block(config) for _ in range(config.n_layers)]),
            ln_f=LayerNorm(config.n_embd,config.bias)
        ))
        self.lm_head.weight=self.transformer.wte.weight
        self.apply(self.__init__weights)
    # 使用nn.init 权重初始化，大致符合高斯分布, std=1/sqrt(n_embd) 大概是0.02
    def __init__weights(self,module): 
        std=0.02
        # 残差缩放
        if getattr(module, "scale_flag", False):
            std*=(2*self.config.n_layers)**(-0.5)
        if isinstance(module,nn.Linear):
            nn.init.normal_(module.weight,mean=0,std=std)
            if module.bias is not None:
                nn.init.zeros_(module.bias)
        if isinstance(module,nn.Embedding):
            nn.init.normal_(module.weight,mean=0,std=std)
    def forward(self,idx,target=None):
        B,T=idx.shape
        assert T<= self.config.block_size,f'connot forward sequence of length {T}'
        pos=torch.arange(0,T,dtype=torch.long,device=idx.device)
        token_emb=self.transformer.wte(idx) # (B,T,C)
        pos_emb=self.transformer.wpe(pos) # (T,C)
        x=token_emb+pos_emb
        for block in self.transformer.h:
            x=block(x)
        x=self.transformer.ln_f(x)
        logits=self.lm_head(x)
        loss=None
        if target is not None:
            loss=F.cross_entropy(logits.view(-1,logits.size(-1)),target.view(-1))
        return logits,loss # (B,T,vocab_size) 
    
    def setup_optimizers(self, weight_decay, learning_rate, device, log=True):
        # start with all of the candidate parameters (that require grad)
        param_dict = {pn: p for pn, p in self.named_parameters()}
        param_dict = {pn: p for pn, p in param_dict.items() if p.requires_grad}
        # create optim groups. Any parameters that is 2D will be weight decayed, otherwise no.
        # i.e. all weight tensors in matmuls + embeddings decay, all biases and layernorms don't.
        decay_params = [p for n, p in param_dict.items() if p.dim() >= 2]
        nodecay_params = [p for n, p in param_dict.items() if p.dim() < 2]
        optim_groups = [
            {'params': decay_params, 'weight_decay': weight_decay},
            {'params': nodecay_params, 'weight_decay': 0.0}
        ]
        num_decay_params = sum(p.numel() for p in decay_params)
        num_nodecay_params = sum(p.numel() for p in nodecay_params)
        if log: # 是否是ddp模式
            print(f"num decayed parameter tensors: {len(decay_params)}, with {num_decay_params:,} parameters")
            print(f"num non-decayed parameter tensors: {len(nodecay_params)}, with {num_nodecay_params:,} parameters")
        # Create AdamW optimizer and use the fused version if step is available
        fused_available = 'fused' in inspect.signature(torch.optim.AdamW).parameters
        use_fused = fused_available and 'cuda' in device
        if log:
            print(f"using fused AdamW: {use_fused}")
        optimizer = torch.optim.AdamW(optim_groups, lr=learning_rate, betas=(0.9, 0.95), eps=1e-8, fused=use_fused)
        return optimizer

    def get_lr(self,step):
        warmup_steps=self.config.warmup_steps
        max_steps=self.config.max_steps
        min_lr=self.config.min_lr
        max_lr=self.config.max_lr
        # 1) warmup 阶段：线性从 0 升到 max_lr
        if step < warmup_steps:
            return max_lr * (step + 1) / warmup_steps
        # 2) 超过 max_steps 后保持 min_lr
        if step >= max_steps:
            return min_lr
        # 3) cosine decay：从 max_lr 平滑降到 min_lr
        decay_ratio = (step - warmup_steps) / (max_steps - warmup_steps)
        assert 0 <= decay_ratio <= 1
        coeff = 0.5 * (1.0 + math.cos(math.pi * decay_ratio))
        return min_lr + coeff * (max_lr - min_lr)

    @torch.inference_mode()
    def generate(self, idx, max_new_tokens, temperature=1.0, top_k=None, stop_id=None):
        """
        idx (batch,sentence)
        temperature <= 0 时用贪心解码（评测可复现）；stop_id 非空时生成到该 token 提前结束。
        """
        self.eval()
        if not isinstance(idx, torch.Tensor):
            idx = torch.tensor(idx, dtype=torch.long)
        idx = idx.to(next(self.parameters()).device)
        max_len = self.config.T            # 训练长度 T=1024，不要用 block_size=16384
        for _ in range(max_new_tokens):
            idx_cond = idx if idx.size(1) <= max_len else idx[:, -max_len:]
            logits, _ = self(idx_cond)     # (batch_size, T, vocab_size)
            if temperature is not None and temperature > 0:
                logits = logits[:, -1, :] / temperature
                if top_k is not None:
                    v, _ = torch.topk(logits, min(top_k, logits.size(-1)))
                    logits[logits < v[:, [-1]]] = -float('Inf')
                probs = F.softmax(logits, dim=-1)
                idx_next = torch.multinomial(probs, num_samples=1)
            else:                          # 贪心解码
                idx_next = logits[:, -1, :].argmax(dim=-1, keepdim=True)
            idx = torch.cat((idx, idx_next), dim=1)
            if stop_id is not None and bool((idx_next == stop_id).all()):
                break
        return idx


# 训练区 

def pick_device(requested=None):
    """选设备：命令给了 --device 就用它（先检查该设备是否可用），
    没给就自动检查：NPU → CUDA → MPS → CPU。
    支持 npu / npu:0 / cuda / cuda:0 / mps / cpu。"""
    if requested:
        dev = requested.strip().lower()
        name, _, idx = dev.partition(":")
        if name == "npu":
            if torch_npu is None or not torch.npu.is_available():
                raise SystemExit(f"设备不可用: --device {requested}（torch_npu 未安装或 NPU 不可见）")
            idx = int(idx) if idx else 0
            torch.npu.set_device(idx)
            return f"npu:{idx}"
        if name == "cuda":
            if not torch.cuda.is_available():
                raise SystemExit(f"设备不可用: --device {requested}（CUDA 不可见）")
            idx = int(idx) if idx else 0
            torch.cuda.set_device(idx)
            return f"cuda:{idx}"
        if name == "mps":
            if not (hasattr(torch.backends, "mps") and torch.backends.mps.is_available()):
                raise SystemExit(f"设备不可用: --device {requested}（MPS 不可见）")
            return "mps"
        if name == "cpu":
            return "cpu"
        raise SystemExit(f"不认识的设备: --device {requested}（支持 npu[:n] / cuda[:n] / mps / cpu）")
    # 命令里没给 --device：自动检查
    if torch_npu is not None and torch.npu.is_available():
        torch.npu.set_device(0)
        return "npu:0"
    if torch.cuda.is_available():
        return "cuda"
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def setup_distributed(requested=None):
    """只在这里读 torchrun 注入的环境变量、选设备、初始化通信组。
    返回 (device, ddp, rank, local_rank, world_size, master_process)。"""
    ddp = int(os.environ.get('RANK', -1)) != -1  # torchrun 启动时会自动注入 RANK, LOCAL_RANK, WORLD_SIZE
    if ddp:
        # 多卡时 --device 只写类型（npu / cuda），卡号由 LOCAL_RANK 决定
        base = requested.strip().lower().split(":")[0] if requested else "npu"
        rank = int(os.environ['RANK'])
        local_rank = int(os.environ['LOCAL_RANK'])
        world_size = int(os.environ['WORLD_SIZE'])
        if base == "npu":
            assert torch_npu is not None and torch.npu.is_available(), "DDP requires NPU (torch_npu)"
            device = f'npu:{local_rank}'
            torch.npu.set_device(device)
            dist.init_process_group(backend='hccl')   # 昇腾多卡通信后端
        elif base == "cuda":
            assert torch.cuda.is_available(), "DDP requires CUDA"
            device = f'cuda:{local_rank}'
            torch.cuda.set_device(device)
            dist.init_process_group(backend='nccl')
        else:
            raise SystemExit(f"torchrun 多卡只能用 npu 或 cuda，收到 --device {requested}")
        return device, True, rank, local_rank, world_size, rank == 0
    device = pick_device(requested)
    print(f"use device:{device}")
    return device, False, 0, 0, 1, True


@torch.no_grad()
def estimate_loss(model, val_loader, device, ddp, world_size, eval_iters=20):
    model.eval()
    device_type = device.split(":")[0]
    losses = torch.zeros(eval_iters, device=device)
    for k in range(eval_iters):
        x, y = val_loader.next_batch()
        x, y = x.to(device), y.to(device)
        with torch.autocast(device_type=device_type, dtype=torch.bfloat16):
            _, loss = model(x, y)
        losses[k] = loss.detach()
    val_loss = losses.mean()
    if ddp:
        dist.all_reduce(val_loss, op=dist.ReduceOp.SUM)   # HCCL 对 AVG 支持看版本，SUM 再除最稳
        val_loss /= world_size
    model.train()
    return val_loss.item()


def fit(model, config, device, ddp, rank, world_size, master_process, resume_path="ckpt.pt", swanlab_mod=None):
    raw_model = model.module if ddp else model
    save_path = os.environ.get("SAVE_CKPT", resume_path)

    assert config.total_batch_size % (config.B * config.T * world_size) == 0, \
        "make sure total batch size is divisible by B * T * 进程数"
    grad_accum_steps = config.total_batch_size // (config.B * config.T * world_size)
    if master_process:
        print("开始训练：", config)
        print(f"总批次是: {config.total_batch_size}")
        print(f"计算得到的梯度累计步数: {grad_accum_steps}")

    train_loader = dataloader_lite(config.B, config.T, process_rank=rank,
                                   num_processes=world_size, split="train", verbose=master_process)
    # val 所有 rank 读同一批，否则 all_reduce 出来的 val_loss 会随卡数变化
    val_loader = dataloader_lite(config.B, config.T, process_rank=0,
                                 num_processes=1, split="val", verbose=master_process)

    optim = raw_model.setup_optimizers(weight_decay=0.1, learning_rate=config.max_lr,
                                           device=device, log=master_process)
    device_type = device.split(":")[0]

    start_step = 0
    tokens_seen = 0
    if os.path.exists(resume_path):
        ckpt = torch.load(resume_path, map_location="cpu", weights_only=False)
        missing, unexpected = raw_model.load_state_dict(ckpt["model"], strict=False)
        if "optimizer" not in ckpt or "step" not in ckpt:
            # SFT 的 sft_ckpt.pt 只有 {"model": ...}：只加载权重，预训练从 step 0 重新开始
            if master_process:
                print(f"加载权重 {resume_path}（无优化器/步数，预训练从头计数）")
                print(f"      missing={list(missing)[:4]} unexpected={list(unexpected)[:4]}")
        else:
            optim.load_state_dict(ckpt["optimizer"])
            start_step = int(ckpt["step"]) + 1
            # 新 ckpt 显式记了累计 token；旧 ckpt 按 step 反推
            tokens_seen = int(ckpt.get("total_tokens", start_step * config.total_batch_size))
            if master_process:
                print(f"续训：{resume_path} step={ckpt['step']} loss={ckpt['loss']:.4f} "
                      f"tokens={tokens_seen/1e9:.4f}B -> 从第 {start_step} 步开始")
                print(f"      missing={list(missing)[:4]} unexpected={list(unexpected)[:4]}")
            if tokens_seen > 0:   # 按 token 位置跳过已经看过的数据，配置里的 B/T 改了也对得上
                skip_batches = tokens_seen // (config.B * config.T * world_size)
                train_loader.skip_batches(skip_batches)
            if master_process:
                print(f"数据位置：shard {train_loader.current_shard}/{len(train_loader.shards)} "
                      f"offset {train_loader.current_position}")
        ckpt = None
    elif master_process:
        print(f"没找到 {resume_path}，从头训练")

    model.train()
    for i in range(start_step, config.max_steps):
        s = time.time()
        optim.zero_grad()
        loss_add = torch.zeros((), device=device)
        for microstep in range(grad_accum_steps):
            x, y = train_loader.next_batch()
            x, y = x.to(device), y.to(device)
            with torch.autocast(device_type=device_type, dtype=torch.bfloat16):   # forward use bf16
                logits, loss = model(x, y)
            loss = loss / grad_accum_steps
            loss_add += loss.detach()
            # 最后一个 microstep 才同步梯度并求平均
            if ddp:
                model.require_backward_grad_sync = (microstep == grad_accum_steps - 1)
            loss.backward()
        if ddp:
            dist.all_reduce(loss_add, op=dist.ReduceOp.SUM)
            loss_add /= world_size

        lr = raw_model.get_lr(i)
        for param_group in optim.param_groups:
            param_group['lr'] = lr
        norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optim.step()
        tokens_seen += config.total_batch_size   # 每步所有 rank 合计消耗的 token 数
        if device.startswith("npu"):
            torch.npu.synchronize()
        elif device.startswith("cuda"):
            torch.cuda.synchronize()
        e = time.time()

        if i % 100 == 0:  # 所有 rank 都要进
            val_loss = estimate_loss(model, val_loader, device, ddp, world_size)
            if master_process:
                print(f"step {i:>5d} | val_loss: {val_loss:.4f} | perplexity: {math.exp(val_loss):.2f}")
                if swanlab_mod is not None:
                    swanlab_mod.log({"val_loss": val_loss, "perplexity": math.exp(val_loss)}, step=i)

        if master_process:
            tokens_per_s = config.B * config.T * grad_accum_steps * world_size / (e - s)
            print(f"{i:>5d}轮 | lr: {lr:.2e}| loss: {loss_add.item():>7.3f}| norm: {norm:>7.4f} | "
                  f"time: {(e-s)*1000:>7.2f}ms | "
                  f"token/s : {tokens_per_s:>7.2f} | tokens: {tokens_seen/1e9:.4f}B")
            if swanlab_mod is not None:
                swanlab_mod.log({"loss": loss_add.item(), "lr": lr, "grad_norm": float(norm),
                                 "step_time_ms": (e - s) * 1000, "tokens_per_s": tokens_per_s,
                                 "tokens": tokens_seen}, step=i)
        save_checkpoint_size=500
        if master_process and i % save_checkpoint_size == 0:
            tmp = save_path + ".tmp"
            torch.save({'step': i, 'total_tokens': tokens_seen, 'model': raw_model.state_dict(),
                        'optimizer': optim.state_dict(), 'loss': loss_add.item()}, tmp)
            os.replace(tmp, save_path)


def train_main(resume_path="ckpt.pt", device_arg=None, use_swanlab=False,
               swanlab_project="unnamed", swanlab_name=None):
    device, ddp, rank, local_rank, world_size, master_process = setup_distributed(device_arg)
    torch.manual_seed(1337)                 # 放在建模型之前，权重初始化才可复现
    config = AdelieConfig()
    model = Adelie(config)
    if master_process:
        print(f"总参数：{sum(p.nelement() for p in model.parameters())}")
    model.to(device)
    if ddp:
        model = DDP(model, device_ids=[local_rank])

    swanlab_mod = None
    if use_swanlab and master_process:   # 只有 rank0 上报，其它卡不 init
        try:
            import swanlab
        except ImportError:
            raise SystemExit("--swanlab 需要先安装：pip install swanlab，然后 swanlab login")
        swanlab.init(project=swanlab_project, experiment_name=swanlab_name,
                     config=dict(vars(config), device=device, world_size=world_size,
                                 resume=resume_path))
        swanlab_mod = swanlab
        print(f"已开启 SwanLab：project={swanlab_project}")
    try:
        fit(model, config, device, ddp, rank, world_size, master_process, resume_path,
            swanlab_mod=swanlab_mod)
    finally:
        if swanlab_mod is not None:
            swanlab_mod.finish()
        if ddp:
            dist.destroy_process_group()


# 推理区 

TOKENIZER_NAME = "Qwen/Qwen3-0.6B-Base"
def generate_text(model, tokenizer, prompt, device, max_new_tokens=64,
                  temperature=0.8, top_k=50):
    model.eval()
    ids = tokenizer.encode(prompt).ids
    idx = torch.tensor([ids], dtype=torch.long, device=device)
    out = model.generate(idx, max_new_tokens, temperature=temperature, top_k=top_k)
    return tokenizer.decode(out[0].tolist())

def infer(ckpt_path="ckpt.pt", prompt="你好", max_new_tokens=64,
          temperature=0.8, top_k=50, device_arg=None):
    device = pick_device(device_arg)
    config = AdelieConfig()
    model = Adelie(config)
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    state = ckpt["model"] if isinstance(ckpt, dict) and "model" in ckpt else ckpt
    model.load_state_dict(state)
    model.to(device).eval()
    tokenizer = _load_tokenizer()
    return generate_text(model, tokenizer, prompt, device,
                         max_new_tokens=max_new_tokens, temperature=temperature, top_k=top_k)


# ===== SFT（指令微调）区 =====
# 数据格式：JSONL，每行一条对话：
# {"messages": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}
# 模板用 Qwen3 自带的 ChatML 特殊 token：<|im_start|>(151644) / <|im_end|>(151645)
# 训练中每 save_every 步（默认 1000）保存一次 sft checkpoint（先写 .tmp 再 os.replace）；
# --resume 时恢复模型/优化器/step/epoch 和本 epoch 已训练的样本数，接着往下跑。
# 留出验证集算 val_loss，并用固定 prompt 生成文本检查质量。

IM_START = "<|im_start|>"
IM_END = "<|im_end|>"
DEFAULT_EVAL_PROMPTS = ["你好，请介绍一下你自己。", "中国的首都是哪里？", "请用一句话解释什么是人工智能。"]


def _load_tokenizer():
    tk = Tokenizer.from_pretrained(TOKENIZER_NAME)
    # tokenizers 1.0.0：compile() 返回一个新的 CompiledTokenizer（encode/decode/token_to_id 都在它上面），
    # 旧版（0.2x）没有 compile，直接用 tk 即可
    if hasattr(tk, "compile"):
        tk = tk.compile()
    return tk


def _tok_id(tokenizer, token):
    """取特殊 token 的 id；老版本 tokenizers 没有 token_to_id 方法，用词表/编码兜底。"""
    if hasattr(tokenizer, "token_to_id"):
        return tokenizer.token_to_id(token)
    try:
        vocab = tokenizer.get_vocab(with_added_tokens=True)
    except TypeError:
        vocab = tokenizer.get_vocab()
    if token in vocab:
        return vocab[token]
    return tokenizer.encode(token, add_special_tokens=False).ids[0]


def sft_encode(tokenizer, messages, max_len):
    """一条 messages -> (x, y)。y 中非 assistant 位置为 -100（算 loss 时忽略）。"""
    im_start = _tok_id(tokenizer, IM_START)
    im_end = _tok_id(tokenizer, IM_END)
    nl = tokenizer.encode("\n", add_special_tokens=False).ids[0]
    ids, labels = [], []
    for m in messages:
        head = [im_start] + tokenizer.encode(m["role"] + "\n", add_special_tokens=False).ids
        body = tokenizer.encode(m["content"], add_special_tokens=False).ids + [im_end, nl]
        ids += head + body
        if m["role"] == "assistant":
            labels += [-100] * len(head) + body
        else:
            labels += [-100] * (len(head) + len(body))
    ids, labels = ids[:max_len], labels[:max_len]
    # 模型在位置 t 预测的是 ids[t+1]：x 去掉最后一个、y 去掉第一个，实现错位对齐
    x = torch.tensor(ids[:-1], dtype=torch.long)
    y = torch.tensor(labels[1:], dtype=torch.long)
    return x, y


def sft_prompt_ids(tokenizer, prompt):
    """按 ChatML 模板拼 prompt ids（含 assistant 开头的 <|im_start|>assistant\\n）。"""
    im_start = _tok_id(tokenizer, IM_START)
    im_end = _tok_id(tokenizer, IM_END)
    nl = tokenizer.encode("\n", add_special_tokens=False).ids[0]
    return ([im_start] + tokenizer.encode("user\n" + prompt, add_special_tokens=False).ids
            + [im_end, nl, im_start] + tokenizer.encode("assistant\n", add_special_tokens=False).ids)


@torch.no_grad()
def sft_val_loss(model, tokenizer, samples, device, batch_size=4, max_len=1024):
    """验证集平均 loss（按有效 token 数加权），只算 assistant 位置的 loss。"""
    model.eval()
    device_type = device.split(":")[0]
    pad_id = _tok_id(tokenizer, "<|endoftext|>")
    total_loss, total_tokens = 0.0, 0
    for i in range(0, len(samples), batch_size):
        pairs = [sft_encode(tokenizer, msgs, max_len) for msgs in samples[i:i + batch_size]]
        L = max(len(x) for x, _ in pairs)
        x = torch.full((len(pairs), L), pad_id, dtype=torch.long)
        y = torch.full((len(pairs), L), -100, dtype=torch.long)
        for j, (xi, yi) in enumerate(pairs):
            x[j, :len(xi)] = xi
            y[j, :len(yi)] = yi
        x, y = x.to(device), y.to(device)
        with torch.autocast(device_type=device_type, dtype=torch.bfloat16):
            _, loss = model(x, y)
        n = int((y != -100).sum().item())   # 本批参与 loss 的 token 数
        if n:
            total_loss += float(loss.item()) * n
            total_tokens += n
    model.train()
    return total_loss / total_tokens if total_tokens else float("nan")


@torch.no_grad()
def sft_generate(model, tokenizer, prompt, device, max_new_tokens=64,
                 temperature=0.8, top_k=50):
    """用 SFT 的 ChatML 模板生成一条回复，到 <|im_end|> 截断。"""
    model.eval()
    im_end = _tok_id(tokenizer, IM_END)
    prompt_ids = sft_prompt_ids(tokenizer, prompt)
    idx = torch.tensor([prompt_ids], dtype=torch.long, device=device)
    out = model.generate(idx, max_new_tokens, temperature=temperature, top_k=top_k)[0]
    out = out[len(prompt_ids):].tolist()
    if im_end in out:
        out = out[:out.index(im_end)]
    model.train()
    return tokenizer.decode(out, skip_special_tokens=True)


def sft_fit(model, config, tokenizer, data_path, device, ddp=False, rank=0, world_size=1,
            master_process=True, epochs=1, lr=1e-5, batch_size=4, save_path="sft_ckpt.pt",
            swanlab_mod=None, save_every=1000, resume_ckpt=None,
            val_ratio=0.01, val_max_samples=1000, eval_every=1000,
            gen_prompts=None, gen_tokens=64, gen_temperature=0.8, gen_top_k=50):
    with open(data_path, encoding="utf-8") as f:
        samples = [json.loads(line)["messages"] for line in f if line.strip()]
    raw_model = model.module if ddp else model
    optim = raw_model.setup_optimizers(weight_decay=0.1, learning_rate=lr, device=device, log=master_process)
    pad_id = _tok_id(tokenizer, "<|endoftext|>")
    device_type = device.split(":")[0]
    T = config.T
    if gen_prompts is None:
        gen_prompts = list(DEFAULT_EVAL_PROMPTS)

    # 从数据开头留出验证集（不参与训练；按原始顺序切固定条数，续训时切分一致）
    val_samples = []
    if val_ratio > 0 and len(samples) > 1:
        val_size = min(int(len(samples) * val_ratio), val_max_samples, len(samples) - 1)
        val_size = max(1, val_size)
        val_samples, samples = samples[:val_size], samples[val_size:]
        if master_process:
            print(f"SFT 验证集 {len(val_samples)} 条（val_ratio={val_ratio}，最多 {val_max_samples}），"
                  f"训练集 {len(samples)} 条")

    step = 0              # 已经完成的优化器步数（所有 rank 一致）
    start_epoch = 0
    start_samples = 0     # 恢复时，本 epoch 内本 rank 已经训练过的样本数
    if resume_ckpt is not None and os.path.exists(resume_ckpt):
        ck = torch.load(resume_ckpt, map_location="cpu", weights_only=False)
        raw_model.load_state_dict(ck["model"])
        if "optimizer" in ck and "step" in ck:
            optim.load_state_dict(ck["optimizer"])
            step = int(ck["step"])
            start_epoch = int(ck.get("epoch", 0))
            start_samples = int(ck.get("samples_seen_in_epoch", 0))
            if master_process:
                print(f"SFT 续训：{resume_ckpt} step={step} epoch={start_epoch} "
                      f"本 epoch 已训练 {start_samples} 条样本")
        elif master_process:
            print(f"{resume_ckpt} 没有 optimizer/step（旧格式），只加载权重、从第 0 步开始")
        ck = None
    elif resume_ckpt is not None and master_process:
        print(f"没找到 {resume_ckpt}，SFT 从第 0 步开始")

    per_rank = (len(samples) // (batch_size * world_size)) * batch_size   # 每个 rank 每个 epoch 的样本数

    def save(epoch, in_epoch_samples, loss_val):
        if not master_process:
            return
        tmp = save_path + ".tmp"
        torch.save({"model": raw_model.state_dict(),
                    "optimizer": optim.state_dict(),
                    "step": step, "epoch": epoch,
                    "samples_seen_in_epoch": in_epoch_samples,
                    "loss": float(loss_val)}, tmp)
        os.replace(tmp, save_path)

    model.train()
    last_loss = None
    for epoch in range(start_epoch, epochs):
        # 每个 epoch 用固定种子洗牌：所有 rank 顺序一致，续训时也能复现同一顺序
        rng = random.Random(1337 + epoch)
        rng.shuffle(samples)
        my = samples[rank * per_rank:(rank + 1) * per_rank]   # 多卡各 rank 取不同数据，保证步数一致
        skip = start_samples if epoch == start_epoch else 0
        skip = min(skip, len(my)) // batch_size * batch_size  # 按 batch 对齐
        if skip and master_process:
            print(f"epoch {epoch} 跳过本 rank 已训练的 {skip} 条样本")
        for i in range(skip, len(my), batch_size):
            pairs = [sft_encode(tokenizer, msgs, T) for msgs in my[i:i + batch_size]]
            L = max(len(x) for x, _ in pairs)                 # 批内按最长样本 pad 到 L
            x = torch.full((len(pairs), L), pad_id, dtype=torch.long)
            y = torch.full((len(pairs), L), -100, dtype=torch.long)   # 补出来的位置不算 loss
            for j, (xi, yi) in enumerate(pairs):
                x[j, :len(xi)] = xi
                y[j, :len(yi)] = yi
            x, y = x.to(device), y.to(device)
            optim.zero_grad(set_to_none=True)
            t0 = time.time()
            with torch.autocast(device_type=device_type, dtype=torch.bfloat16):
                _, loss = model(x, y)
            loss.backward()
            norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optim.step()
            step += 1
            last_loss = loss.item()
            if master_process and step % 10 == 0:
                print(f"sft step {step} epoch {epoch} | loss: {last_loss:.4f} | norm: {norm:.4f} | "
                      f"time: {(time.time()-t0)*1000:.0f}ms")
            if master_process and swanlab_mod is not None:
                swanlab_mod.log({"sft/loss": last_loss, "sft/lr": lr, "sft/grad_norm": float(norm),
                                 "sft/step_time_ms": (time.time() - t0) * 1000, "sft/epoch": epoch}, step=step)
            if save_every > 0 and step % save_every == 0:
                save(epoch, min(i + batch_size, len(my)), last_loss)
            # 验证集 val_loss + 固定 prompt 生成检查（每 eval_every 步，或每轮最后一步）
            epoch_done = i + batch_size >= len(my)
            if (eval_every > 0 and step % eval_every == 0) or epoch_done:
                if ddp:
                    dist.barrier()          # rank0 做验证/生成，其它卡在这里等
                if master_process:
                    if val_samples:
                        vloss = sft_val_loss(raw_model, tokenizer, val_samples, device,
                                             batch_size=batch_size, max_len=T)
                        if math.isnan(vloss):
                            print(f"sft step {step} epoch {epoch} | val_loss: nan")
                        else:
                            print(f"sft step {step} epoch {epoch} | val_loss: {vloss:.4f} | "
                                  f"ppl: {math.exp(min(vloss, 50)):.2f}")
                            if swanlab_mod is not None:
                                swanlab_mod.log({"sft/val_loss": vloss,
                                                 "sft/val_ppl": math.exp(min(vloss, 50))}, step=step)
                    for p in gen_prompts:
                        txt = sft_generate(raw_model, tokenizer, p, device,
                                           max_new_tokens=gen_tokens,
                                           temperature=gen_temperature, top_k=gen_top_k)
                        print(f"sft step {step} | 生成 [{p}] -> {txt!r}")
                if ddp:
                    dist.barrier()
        if master_process:
            save(epoch + 1, 0, last_loss)   # 一轮结束后存：记录下一轮起点
            print(f"SFT 第 {epoch + 1} 轮完成，已保存 {save_path}")
    return raw_model


def sft_main(ckpt_path="ckpt.pt", data_path="data/sft.jsonl", save_path="sft_ckpt.pt",
             epochs=1, lr=1e-5, batch_size=4, device_arg=None,
             use_swanlab=False, swanlab_project="unknown", swanlab_name=None,
             resume_path=None, save_every=1000,
             val_ratio=0.01, val_max_samples=1000, eval_every=1000,
             gen_prompts=None, gen_tokens=64, gen_temperature=0.8, gen_top_k=50):
    device, ddp, rank, local_rank, world_size, master_process = setup_distributed(device_arg)
    torch.manual_seed(1337)
    config = AdelieConfig()
    model = Adelie(config)
    init_path = resume_path or ckpt_path
    if not os.path.exists(init_path):
        raise SystemExit(f"找不到 checkpoint: {init_path}")
    ckpt = torch.load(init_path, map_location="cpu", weights_only=False)
    state = ckpt["model"] if isinstance(ckpt, dict) and "model" in ckpt else ckpt
    model.load_state_dict(state)
    model.to(device)
    if ddp:
        model = DDP(model, device_ids=[local_rank])
    tokenizer = _load_tokenizer()
    if master_process:
        n_rows = sum(1 for line in open(data_path, encoding="utf-8") if line.strip())
        print(f"SFT 数据 {data_path}，共 {n_rows} 行，lr={lr}")
    swanlab_mod = None
    if use_swanlab and master_process:
        try:
            import swanlab
        except ImportError:
            raise SystemExit("--swanlab 需要先安装：pip install swanlab，然后 swanlab login")
        swanlab.init(project=swanlab_project, experiment_name=swanlab_name,
                     config=dict(vars(config), lr=lr, batch_size=batch_size, epochs=epochs,
                                 device=device, world_size=world_size,
                                 ckpt=ckpt_path, data=data_path))
        swanlab_mod = swanlab
        print(f"已开启 SwanLab：project={swanlab_project}")
    try:
        sft_fit(model, config, tokenizer, data_path, device, ddp=ddp, rank=rank, world_size=world_size,
                master_process=master_process, epochs=epochs, lr=lr, batch_size=batch_size,
                save_path=save_path, swanlab_mod=swanlab_mod,
                save_every=save_every, resume_ckpt=resume_path,
                val_ratio=val_ratio, val_max_samples=val_max_samples, eval_every=eval_every,
                gen_prompts=gen_prompts, gen_tokens=gen_tokens,
                gen_temperature=gen_temperature, gen_top_k=gen_top_k)
    finally:
        if swanlab_mod is not None:
            swanlab_mod.finish()
        if ddp:
            dist.destroy_process_group()


def _load_sft_model(ckpt_path, device_arg=None):
    """加载 SFT checkpoint，返回 (model, config, device)。"""
    device = pick_device(device_arg)
    config = AdelieConfig()
    model = Adelie(config)
    if not os.path.exists(ckpt_path):
        raise SystemExit(f"找不到 checkpoint: {ckpt_path}")
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    state = ckpt["model"] if isinstance(ckpt, dict) and "model" in ckpt else ckpt
    model.load_state_dict(state)
    return model.to(device).eval(), config, device


@torch.no_grad()
def chat(ckpt_path="sft_ckpt.pt", prompt="你好", max_new_tokens=128,
         temperature=0.8, top_k=50, device_arg=None):
    """按 SFT 的 ChatML 模板拼 prompt，生成到 <|im_end|> 为止。"""
    model, config, device = _load_sft_model(ckpt_path, device_arg)
    tk = _load_tokenizer()
    im_start = _tok_id(tk, IM_START)
    im_end = _tok_id(tk, IM_END)
    nl = tk.encode("\n", add_special_tokens=False).ids[0]
    prompt_ids = ([im_start] + tk.encode("user\n" + prompt, add_special_tokens=False).ids
                  + [im_end, nl, im_start] + tk.encode("assistant\n", add_special_tokens=False).ids)
    idx = torch.tensor([prompt_ids], dtype=torch.long, device=device)
    out = model.generate(idx, max_new_tokens, temperature=temperature, top_k=top_k,
                         stop_id=im_end)[0]
    out = out[len(prompt_ids):].tolist()
    if im_end in out:
        out = out[:out.index(im_end)]
    return tk.decode(out, skip_special_tokens=True)


@torch.no_grad()
def chat_interactive(ckpt_path="sft_ckpt.pt", max_new_tokens=128,
                     temperature=0.8, top_k=50, device_arg=None):
    """命令行多轮对话：模型只加载一次，输入回车发送，/clear 清空历史，/exit 或 Ctrl+D 退出。"""
    model, config, device = _load_sft_model(ckpt_path, device_arg)
    tk = _load_tokenizer()
    im_start = _tok_id(tk, IM_START)
    im_end = _tok_id(tk, IM_END)
    nl = tk.encode("\n", add_special_tokens=False).ids[0]
    history = []   # [(role, content)]
    max_prompt = max(1, config.T - max_new_tokens)   # 给生成留出位置
    print(f"已加载 {ckpt_path}（{device}）。直接输入内容回车发送；/clear 清空历史，/exit 或 Ctrl+D 退出。")
    while True:
        try:
            user = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not user:
            continue
        if user in ("/exit", "/quit", "exit", "quit"):
            break
        if user == "/clear":
            history.clear()
            print("已清空对话历史。")
            continue
        history.append(("user", user))
        ids = []
        for role, content in history:
            ids += [im_start] + tk.encode(role + "\n", add_special_tokens=False).ids
            ids += tk.encode(content, add_special_tokens=False).ids + [im_end, nl]
        ids += [im_start] + tk.encode("assistant\n", add_special_tokens=False).ids
        if len(ids) > max_prompt:                    # 超长从左侧截断
            ids = ids[-max_prompt:]
        idx = torch.tensor([ids], dtype=torch.long, device=device)
        out = model.generate(idx, max_new_tokens, temperature=temperature, top_k=top_k,
                             stop_id=im_end)[0]
        out = out[len(ids):].tolist()
        if im_end in out:
            out = out[:out.index(im_end)]
        reply = tk.decode(out, skip_special_tokens=True).strip()
        print(f"Adelie> {reply}")
        history.append(("assistant", reply))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)

    p_train = sub.add_parser("train", help="训练 / 续训")
    p_train.add_argument("--resume", default=os.environ.get("RESUME_CKPT", "ckpt.pt"))
    p_train.add_argument("--device", default=None,
                         help="指定设备，如 npu / npu:0 / cuda:0 / mps / cpu；不写则自动检查")
    p_train.add_argument("--swanlab", action="store_true",
                         help="用 SwanLab 云端记录训练指标（需先 pip install swanlab && swanlab login），不用再把输出存 txt")
    p_train.add_argument("--swanlab-project", default=os.environ.get("SWANLAB_PROJECT", "unknown"))
    p_train.add_argument("--swanlab-name", default=os.environ.get("SWANLAB_NAME"))

    p_gen = sub.add_parser("gen", help="推理")
    p_gen.add_argument("--ckpt", default="ckpt.pt")
    p_gen.add_argument("--prompt", default="你好")
    p_gen.add_argument("--max-new-tokens", type=int, default=64)
    p_gen.add_argument("--temperature", type=float, default=0.8)
    p_gen.add_argument("--top-k", type=int, default=50)
    p_gen.add_argument("--device", default=None,
                       help="指定设备，如 npu / npu:0 / cuda:0 / mps / cpu；不写则自动检查")

    p_sft = sub.add_parser("sft", help="指令微调（从预训练 ckpt 继续训练）")
    p_sft.add_argument("--ckpt", default="ckpt.pt", help="预训练 checkpoint")
    p_sft.add_argument("--data", default="data/sft.jsonl", help="JSONL，每行 {\"messages\": [...]}")
    p_sft.add_argument("--out", default="sft_ckpt.pt", help="SFT 输出 checkpoint")
    p_sft.add_argument("--epochs", type=int, default=1)
    p_sft.add_argument("--lr", type=float, default=1e-5)
    p_sft.add_argument("--batch-size", type=int, default=4)
    p_sft.add_argument("--device", default=None,
                       help="指定设备，如 npu / npu:0 / cuda:0 / mps / cpu；不写则自动检查")
    p_sft.add_argument("--resume", dest="resume_sft", default=None,
                       help="从上次 SFT 的 sft_ckpt.pt 继续训练（加载模型/优化器/step/epoch 并跳过已训练样本；"
                            "不填就从 --ckpt 预训练权重开始）")
    p_sft.add_argument("--save-every", type=int, default=1000,
                       help="SFT 每多少步保存一次 checkpoint（默认 1000；0 表示只在每轮结束保存）")
    p_sft.add_argument("--val-ratio", type=float, default=0.01,
                       help="留多少数据做验证集（默认 0.01 即 1%%；0 表示不划分验证集）")
    p_sft.add_argument("--val-max-samples", type=int, default=1000,
                       help="验证集最多多少条样本（默认 1000）")
    p_sft.add_argument("--eval-every", type=int, default=1000,
                       help="每多少步做一次 val_loss 和固定 prompt 生成检查（默认 1000；0 表示只在每轮结束）")
    p_sft.add_argument("--eval-prompt", dest="eval_prompts", action="append", default=None,
                       help="固定生成检查用的 prompt，可重复传多个；不填用内置的 3 个默认 prompt")
    p_sft.add_argument("--gen-tokens", type=int, default=64,
                       help="生成检查的最大新 token 数（默认 64）")
    p_sft.add_argument("--gen-temperature", type=float, default=0.8)
    p_sft.add_argument("--gen-top-k", type=int, default=50)
    p_sft.add_argument("--swanlab", action="store_true",
                       help="用 SwanLab 云端记录 SFT 指标（需先 pip install swanlab && swanlab login）")
    p_sft.add_argument("--swanlab-project", default=os.environ.get("SWANLAB_PROJECT", "unknown"))
    p_sft.add_argument("--swanlab-name", default=os.environ.get("SWANLAB_NAME"))

    p_chat = sub.add_parser("chat", help="SFT 后的指令对话推理（不传 --prompt 进入命令行多轮对话）")
    p_chat.add_argument("--ckpt", default="sft_ckpt.pt")
    p_chat.add_argument("--prompt", default=None,
                        help="单轮推理的 prompt；不填则进入命令行多轮对话（/clear 清空，/exit 退出）")
    p_chat.add_argument("--max-new-tokens", type=int, default=128)
    p_chat.add_argument("--temperature", type=float, default=0.8)
    p_chat.add_argument("--top-k", type=int, default=50)
    p_chat.add_argument("--device", default=None,
                       help="指定设备，如 npu / npu:0 / cuda:0 / mps / cpu；不写则自动检查")

    args = parser.parse_args()
    if args.mode == "train":
        train_main(args.resume, args.device, args.swanlab, args.swanlab_project, args.swanlab_name)
    elif args.mode == "sft":
        sft_main(args.ckpt, args.data, args.out,
                 args.epochs, args.lr, args.batch_size, args.device,
                 args.swanlab, args.swanlab_project, args.swanlab_name,
                 resume_path=args.resume_sft, save_every=args.save_every,
                 val_ratio=args.val_ratio, val_max_samples=args.val_max_samples,
                 eval_every=args.eval_every, gen_prompts=args.eval_prompts,
                 gen_tokens=args.gen_tokens, gen_temperature=args.gen_temperature,
                 gen_top_k=args.gen_top_k)
    elif args.mode == "chat":
        if args.prompt is None:
            chat_interactive(args.ckpt, args.max_new_tokens, args.temperature,
                             args.top_k, args.device)
        else:
            print(chat(args.ckpt, args.prompt, args.max_new_tokens, args.temperature, args.top_k, args.device))
    else:
        print(infer(args.ckpt, args.prompt, args.max_new_tokens, args.temperature, args.top_k, args.device))


if __name__ == "__main__":
    main()
