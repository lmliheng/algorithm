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
from torch.utils.checkpoint import checkpoint as _grad_checkpoint_block
from tokenizers import Tokenizer
import torch.distributed as dist
from torch.nn.parallel import DistributedDataParallel as DDP
import numpy as np
try:
    # 注册 torch.npu 设备后端
    import torch_npu
except ImportError:
    torch_npu = None

# 结构：RMSNorm + GQA(全注意力) / chunkwise 线性注意力 3:1 混搭 + RoPE + QK norm
#       + SwiGLU 共享/路由专家 MoE（32 专家 top-2，共享 1 个，aux loss + z-loss，路由器 FP32）
#       + untied embedding / lm_head；上下文 8k；训练用 FSDP2（2 卡一组分片，8 卡=4 份数据副本）
# 单卡训练: python adelie2.py train --device npu:0 > train.log 2>&1
# 多卡训练: torchrun --standalone --nproc_per_node=N adelie2.py train --swanlab
# 合并多卡 DCP: python adelie2.py merge --ckpt ckpt.pt --out ckpt_merged.pt
# 推理:     python adelie2.py gen --ckpt ckpt.pt --prompt "你要好好" --device npu:0
# 续写测试: python adelie2.py cont --ckpt ckpt.pt --device npu:0   # 多条待续写语句；也可在后面直接写 "句子1" "句子2"
# SFT:      python adelie2.py sft --ckpt ckpt.pt --data data/sft.jsonl --out sft_ckpt.pt --epochs 1 --lr 1e-5 --batch-size 4 --device npu:0
# 多卡SFT:  torchrun --standalone --nproc_per_node=N adelie2.py sft --ckpt ckpt.pt --data data/sft.jsonl --out sft_ckpt.pt
# 对话推理: python adelie2.py chat --ckpt sft_ckpt.pt --prompt "你好" --device npu:0
# 数据：python download_data.py --list   # 看内置数据集；python tokenize_data.py --help

# --device (可写) 支持 npu / npu:0 / cuda:0 / mps / cpu，不写则自动检查（NPU → CUDA → MPS → CPU）
# --swanlab，(训练可加) 指标上报 SwanLab 云端，不用再把输出存 txt（需先 pip install swanlab && swanlab login）


class dataloader_lite:
    def __init__(self, B, T, process_rank=0, num_processes=1, split="train",
                 data_root="data", verbose=False):
        assert split in {"train", "val"}
        self.B, self.T = B, T
        self.process_rank = process_rank
        self.num_processes = num_processes
        shards = sorted(s for s in os.listdir(data_root) if split in s and s.endswith(".npy"))
        self.shards = [os.path.join(data_root, s) for s in shards]
        assert len(self.shards) > 0, f'{data_root} 下 {split} 分片不存在（先用 tokenize_data.py 生成 data_*_{split}_*.npy）'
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


# ===== 基础层 =====

class RMSNorm(nn.Module):
    """无 bias 的 RMSNorm；内部用 FP32 归一化再转回输入 dtype。"""
    def __init__(self, dim, eps=1e-6):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(dim))
        self.eps = eps

    def forward(self, x):
        dtype = x.dtype
        xf = x.float()
        y = xf * torch.rsqrt(xf.pow(2).mean(dim=-1, keepdim=True) + self.eps)
        return (y * self.weight.float()).to(dtype)


class RoPECache(nn.Module):
    """预先算好的 RoPE cos/sin 表，形状 (block_size, head_dim)。"""
    def __init__(self, block_size, head_dim, base=10000.0):
        super().__init__()
        inv_freq = 1.0 / (base ** (torch.arange(0, head_dim, 2).float() / head_dim))
        t = torch.arange(block_size).float()
        freqs = torch.outer(t, inv_freq)
        emb = torch.cat([freqs, freqs], dim=-1)
        self.register_buffer("cos", emb.cos(), persistent=False)
        self.register_buffer("sin", emb.sin(), persistent=False)


def apply_rope(x, cos, sin):
    """x: (B, H, T, D)；cos/sin: (T, D)。"""
    cos = cos.unsqueeze(0).unsqueeze(0).to(x.dtype)
    sin = sin.unsqueeze(0).unsqueeze(0).to(x.dtype)
    x1, x2 = x.chunk(2, dim=-1)
    rotated = torch.cat([-x2, x1], dim=-1)
    return x * cos + rotated * sin


class FullAttention(nn.Module):
    """GQA + QK norm（RoPE 前，按 head_dim 做 RMSNorm）+ RoPE + SDPA。"""
    def __init__(self, config):
        super().__init__()
        self.n_head = config.n_head
        self.n_kv_head = config.n_kv_head
        self.head_dim = config.head_dim
        self.n_rep = self.n_head // self.n_kv_head
        self.dropout = config.dropout
        self.q_proj = nn.Linear(config.n_embd, self.n_head * self.head_dim, bias=False)
        self.k_proj = nn.Linear(config.n_embd, self.n_kv_head * self.head_dim, bias=False)
        self.v_proj = nn.Linear(config.n_embd, self.n_kv_head * self.head_dim, bias=False)
        self.o_proj = nn.Linear(self.n_head * self.head_dim, config.n_embd, bias=False)
        self.q_norm = RMSNorm(self.head_dim)
        self.k_norm = RMSNorm(self.head_dim)

    def forward(self, x, cos, sin, pos_offset=0, cache=None, use_cache=False):
        B, T, _ = x.shape
        q = self.q_proj(x).view(B, T, self.n_head, self.head_dim).transpose(1, 2)
        k = self.k_proj(x).view(B, T, self.n_kv_head, self.head_dim).transpose(1, 2)
        v = self.v_proj(x).view(B, T, self.n_kv_head, self.head_dim).transpose(1, 2)
        q = self.q_norm(q)
        k = self.k_norm(k)
        q = apply_rope(q, cos[pos_offset:pos_offset + T], sin[pos_offset:pos_offset + T])
        k = apply_rope(k, cos[pos_offset:pos_offset + T], sin[pos_offset:pos_offset + T])
        if cache is not None:
            assert T == 1, "带 cache 时一次只喂 1 个 token"
            k_all = torch.cat([cache[0], k], dim=2)
            v_all = torch.cat([cache[1], v], dim=2)
        else:
            k_all, v_all = k, v
        if self.n_rep > 1:
            k_att = k_all.repeat_interleave(self.n_rep, dim=1)
            v_att = v_all.repeat_interleave(self.n_rep, dim=1)
        else:
            k_att, v_att = k_all, v_all
        y = F.scaled_dot_product_attention(
            q, k_att, v_att,
            dropout_p=self.dropout if self.training else 0.0,
            is_causal=(cache is None),
        )
        y = y.transpose(1, 2).contiguous().view(B, T, self.n_head * self.head_dim)
        y = self.o_proj(y)
        return y, ((k_all, v_all) if use_cache else None)


def _linear_chunk(q, k, v, decay, chunk_size):
    """chunkwise 因果线性注意力（q,k 已是 ELU+1 特征，FP32 累加，带分母归一化）。

    递推定义：S_t = decay_t * S_{t-1} + k_t v_t^T, z_t = decay_t * z_{t-1} + k_t
              o_t = (q_t S_t) / (q_t · z_t + eps)
    q/k/v: (B,H,T,D) float32；decay: (B,H,T) in (0,1]。返回 out, (S, z)。

    实现：chunk 内（intra）部分把 nC 个 chunk 并成一个 batch 一次算（大 bmm），
    只有跨 chunk 的状态递推是串行循环（每个 chunk 一次，而非每个 token 一次）。
    T 不是 chunk_size 整数倍时尾部零填充（k=0、decay=1 → 不改变状态），结果截回 T。
    """
    B, H, T, D = q.shape
    C = int(chunk_size)
    nC = (T + C - 1) // C
    Tp = nC * C
    if Tp != T:
        pad = (0, 0, 0, Tp - T)
        q = F.pad(q, pad); k = F.pad(k, pad); v = F.pad(v, pad)
        decay = F.pad(decay, (0, Tp - T), value=1.0)
    BH = B * H
    log_d = torch.log(decay.clamp(min=1e-4))
    Dcum = log_d.reshape(BH, nC, C).cumsum(-1)                     # (BH, nC, C) <= 0
    # 转成 chunk-major 顺序：第 i 个 chunk 的 BH 行连续，方便逐 chunk 取用与拼接
    def to_chunks(x):
        return x.contiguous().view(BH, nC, C, D).permute(1, 0, 2, 3).reshape(nC * BH, C, D)
    qh, kh, vh = to_chunks(q), to_chunks(k), to_chunks(v)
    Dflat = Dcum.permute(1, 0, 2).reshape(nC * BH, C)              # (nC*BH, C)
    # 与 chunk 递推无关的量先在循环外整批算好（NPU 上逐 op 启动开销 ~30us，循环里少一个 op 都值）
    E = torch.exp(Dflat)                                           # (nC*BH, C) 跨 chunk 的 scale
    decay_end = torch.exp(Dflat[:, -1])                            # (nC*BH,)
    kW = kh * torch.exp(Dflat[:, -1:] - Dflat).unsqueeze(-1)       # (nC*BH, C, D)
    z_all = kW.sum(dim=-2)                                         # (nC*BH, D)
    idx = torch.arange(C, device=q.device)
    causal = idx.unsqueeze(1) >= idx.unsqueeze(0)                  # (C,C) 行 i 列 j，i >= j 时可见
    attn = torch.bmm(qh, kh.transpose(1, 2))                       # (nC*BH, C, C)
    diff = Dflat.unsqueeze(-1) - Dflat.unsqueeze(-2)               # (nC*BH, C, C)
    weights = torch.exp(diff.masked_fill(~causal, float("-inf"))) * attn
    intra = torch.bmm(weights, vh)                                 # (nC*BH, C, D)
    den_intra = weights.sum(-1)                                    # (nC*BH, C)
    S = torch.zeros(BH, D, D, dtype=torch.float32, device=q.device)
    z = torch.zeros(BH, D, dtype=torch.float32, device=q.device)
    outs = []
    for i in range(nC):
        sl = slice(i * BH, (i + 1) * BH)
        qi = qh[sl]
        scale = E[sl]                                              # (BH, C)
        cross_num = torch.bmm(qi, S) * scale.unsqueeze(-1)         # (BH, C, D)
        cross_den = torch.bmm(qi, z.unsqueeze(-1)).squeeze(-1) * scale
        den = den_intra[sl] + cross_den
        outs.append((intra[sl] + cross_num) / den.clamp(min=1e-6).unsqueeze(-1))
        d_end = decay_end[sl].unsqueeze(-1)                        # (BH, 1)
        S = S * d_end.unsqueeze(-1) + torch.bmm(kW[sl].transpose(1, 2), vh[sl])
        z = z * d_end + z_all[sl]
    out = torch.cat(outs, dim=0).view(nC, BH, C, D).permute(1, 0, 2, 3).reshape(B, H, Tp, D)
    if Tp != T:
        out = out[:, :, :T]
    return out.contiguous(), (S.view(B, H, D, D), z.view(B, H, D))


def _linear_step(q, k, v, decay, state):
    """单 token 递推（生成时用），q/k/v: (B,H,1,D) fp32，decay: (B,H,1)。"""
    S, z = state
    ks = k.squeeze(2)          # (B,H,D)
    vs = v.squeeze(2)
    qs = q.squeeze(2)
    S = S * decay.unsqueeze(-1) + ks.unsqueeze(-1) * vs.unsqueeze(-2)   # (B,H,D,D)
    z = z * decay + ks
    num = torch.matmul(qs.unsqueeze(2), S).squeeze(2)
    den = (qs * z).sum(dim=-1, keepdim=True).clamp(min=1e-6)
    return (num / den).unsqueeze(2), (S, z)


class ChunkLinearAttention(nn.Module):
    """带逐位置衰减门（per-head sigmoid）的线性注意力；chunkwise 训练，单 token 递推生成。"""
    def __init__(self, config):
        super().__init__()
        self.n_head = config.n_head
        self.n_kv_head = config.n_kv_head
        self.head_dim = config.head_dim
        self.n_rep = self.n_head // self.n_kv_head
        self.chunk_size = config.linear_chunk_size
        self.q_proj = nn.Linear(config.n_embd, self.n_head * self.head_dim, bias=False)
        self.k_proj = nn.Linear(config.n_embd, self.n_kv_head * self.head_dim, bias=False)
        self.v_proj = nn.Linear(config.n_embd, self.n_kv_head * self.head_dim, bias=False)
        self.o_proj = nn.Linear(self.n_head * self.head_dim, config.n_embd, bias=False)
        self.gate_proj = nn.Linear(config.n_embd, self.n_head, bias=False)
        self.q_norm = RMSNorm(self.head_dim)
        self.k_norm = RMSNorm(self.head_dim)

    def forward(self, x, cache=None, use_cache=False):
        B, T, _ = x.shape
        q = self.q_proj(x).view(B, T, self.n_head, self.head_dim).transpose(1, 2)
        k = self.k_proj(x).view(B, T, self.n_kv_head, self.head_dim).transpose(1, 2)
        v = self.v_proj(x).view(B, T, self.n_kv_head, self.head_dim).transpose(1, 2)
        if self.n_rep > 1:
            k = k.repeat_interleave(self.n_rep, dim=1)
            v = v.repeat_interleave(self.n_rep, dim=1)
        # 线性注意力的特征计算和状态累加统一 FP32
        with torch.autocast(device_type=x.device.type, dtype=torch.bfloat16, enabled=False):
            q = F.elu(self.q_norm(q).float()) + 1.0
            k = F.elu(self.k_norm(k).float()) + 1.0
            v = v.float()
            decay = torch.sigmoid(self.gate_proj(x.float()).float()).transpose(1, 2)   # (B,H,T)
            if cache is not None and T == 1:
                o, new_cache = _linear_step(q, k, v, decay[:, :, -1:], cache)
            else:
                o, state = _linear_chunk(q, k, v, decay, self.chunk_size)
                new_cache = state if use_cache else None
        o = o.transpose(1, 2).contiguous().view(B, T, self.n_head * self.head_dim)
        return self.o_proj(o.to(x.dtype)), new_cache


class SwiGLU(nn.Module):
    """单路 SwiGLU（共享专家用）。"""
    def __init__(self, d, hidden):
        super().__init__()
        self.w_gate = nn.Linear(d, hidden, bias=False)
        self.w_up = nn.Linear(d, hidden, bias=False)
        self.w_down = nn.Linear(hidden, d, bias=False)

    def forward(self, x):
        return self.w_down(F.silu(self.w_gate(x)) * self.w_up(x))


class MoE(nn.Module):
    """32 路由专家 top-2 + 1 共享专家；容量因子 1.25；路由器 FP32；返回 aux/z-loss 与监控指标。"""
    def __init__(self, config):
        super().__init__()
        self.E = config.n_experts
        self.top_k = config.top_k
        self.d = config.n_embd
        self.h = config.expert_dim
        self.capacity_factor = config.capacity_factor
        self.min_capacity = config.min_capacity
        # 路由器参数单独存成 Parameter，前向关 autocast 用 FP32 算
        self.router = nn.Parameter(torch.empty(self.d, self.E))
        # 专家权重堆叠成 (E, d, h)/(E, h, d)，前向用 bmm 批量计算（pad 到固定容量）
        self.w_gate = nn.Parameter(torch.empty(self.E, self.d, self.h))
        self.w_up = nn.Parameter(torch.empty(self.E, self.d, self.h))
        self.w_down = nn.Parameter(torch.empty(self.E, self.h, self.d))
        nn.init.normal_(self.router, mean=0.0, std=0.02)
        nn.init.normal_(self.w_gate, mean=0.0, std=0.02)
        nn.init.normal_(self.w_up, mean=0.0, std=0.02)
        nn.init.normal_(self.w_down, mean=0.0, std=0.02)
        self.shared = SwiGLU(self.d, config.expert_dim) if config.n_shared_experts > 0 else None

    def forward(self, x):
        B, T, d = x.shape
        N = B * T
        xf = x.reshape(N, d)
        # 路由器：FP32 计算 logits / softmax / 两个辅助 loss
        with torch.autocast(device_type=x.device.type, dtype=torch.bfloat16, enabled=False):
            logits = torch.matmul(xf.float(), self.router.float())    # (N, E) fp32
            probs = torch.softmax(logits, dim=-1)
            topk_p, topk_idx = torch.topk(probs, self.top_k, dim=-1)  # (N, k)
            topk_p = topk_p / topk_p.sum(dim=-1, keepdim=True).clamp(min=1e-9)
            M = N * self.top_k
            flat_expert = topk_idx.reshape(-1)
            counts = torch.zeros(self.E, device=x.device, dtype=torch.float32)
            counts.scatter_add_(0, flat_expert, torch.ones(M, device=x.device, dtype=torch.float32))
            # Switch 式负载均衡 loss：alpha * E * sum(f_i * P_i)；z-loss 压路由 logits 量级
            f = counts / float(M)
            P = probs.mean(dim=0)
            aux_loss = float(self.E) * (f * P).sum()
            z_loss = (torch.logsumexp(logits, dim=-1) ** 2).mean()
            load_ratio = counts.max() / (counts.mean() + 1e-6)
        # 按专家排序、截断到容量
        flat_token = torch.arange(N, device=x.device).unsqueeze(1).expand(N, self.top_k).reshape(-1)
        flat_weight = topk_p.reshape(-1)
        order = torch.argsort(flat_expert)
        sorted_expert = flat_expert[order]
        sorted_token = flat_token[order]
        sorted_weight = flat_weight[order]
        counts_long = torch.zeros(self.E, dtype=torch.long, device=x.device)
        counts_long.scatter_add_(0, sorted_expert, torch.ones(M, dtype=torch.long, device=x.device))
        offsets = torch.cumsum(counts_long, dim=0) - counts_long
        rank_in_expert = torch.arange(M, device=x.device) - offsets[sorted_expert]
        capacity = max(int(math.ceil(N * self.top_k / self.E * self.capacity_factor)), self.min_capacity)
        keep = rank_in_expert < capacity
        keep_pos = torch.nonzero(keep, as_tuple=False).squeeze(-1)
        e_idx = sorted_expert[keep_pos]
        r_idx = rank_in_expert[keep_pos]
        t_idx = sorted_token[keep_pos]
        w_sel = sorted_weight[keep_pos]
        drop_rate = 1.0 - float(keep_pos.numel()) / float(M)
        pad_tokens = torch.zeros(self.E, capacity, dtype=torch.long, device=x.device)
        pad_weights = torch.zeros(self.E, capacity, dtype=torch.float32, device=x.device)
        pad_tokens[e_idx, r_idx] = t_idx
        pad_weights[e_idx, r_idx] = w_sel
        # 批量专家计算：(E, cap, d) @ (E, d, h)
        x_pad = xf[pad_tokens]                                     # (E, cap, d)
        h_gate = torch.bmm(x_pad, self.w_gate)                     # (E, cap, h)
        h_up = torch.bmm(x_pad, self.w_up)
        h = F.silu(h_gate) * h_up
        y = torch.bmm(h, self.w_down)                              # (E, cap, d)
        y_keep = y[e_idx, r_idx].float() * pad_weights[e_idx, r_idx].unsqueeze(-1)
        out = torch.zeros(N, d, dtype=torch.float32, device=x.device)
        out.index_add_(0, t_idx, y_keep)
        if self.shared is not None:
            out = out + self.shared(xf).float()
        return out.to(x.dtype).view(B, T, d), aux_loss, z_loss, load_ratio, drop_rate


class Block(nn.Module):
    def __init__(self, config, layer_idx):
        super().__init__()
        # 每 attn_full_every 层放 1 层全注意力，其余为线性注意力（默认 6 全 + 18 线性）
        self.attn_type = "full" if (layer_idx + 1) % config.attn_full_every == 0 else "linear"
        self.norm_1 = RMSNorm(config.n_embd)
        self.attn = FullAttention(config) if self.attn_type == "full" else ChunkLinearAttention(config)
        self.norm_2 = RMSNorm(config.n_embd)
        self.moe = MoE(config)
        self.drop = nn.Dropout(config.dropout) if config.dropout > 0 else nn.Identity()

    def forward(self, x, cos=None, sin=None, pos_offset=0, cache=None, use_cache=False):
        if self.attn_type == "full":
            a, new_cache = self.attn(self.norm_1(x), cos, sin, pos_offset, cache, use_cache)
        else:
            a, new_cache = self.attn(self.norm_1(x), cache, use_cache)
        x = x + self.drop(a)
        m, aux, zl, load, drop = self.moe(self.norm_2(x))
        x = x + self.drop(m)
        return x, (aux, zl, load, drop), new_cache


class AdelieConfig:
    def __init__(self, **overrides):
        self.block_size = 8192            # 8k 上下文（后续扩展 32k/128k）
        self.vocab_size = 151936
        self.n_layers = 24
        self.n_head = 16
        self.n_kv_head = 4                # GQA：16 个 query 头共享 4 组 kv 头
        self.n_embd = 1024
        self.head_dim = self.n_embd // self.n_head

        # MoE（定稿见 note.ipynb）
        self.n_experts = 32
        self.top_k = 2
        self.n_shared_experts = 1
        self.expert_dim = 1024            # 每专家中间维度（SwiGLU）；想更贴近 3.0B 可用 1088
        self.capacity_factor = 1.25
        self.min_capacity = 8
        self.aux_loss_alpha = 0.01
        self.z_loss_beta = 0.001

        # 注意力混搭
        self.attn_full_every = 4          # 每 4 层 1 层全注意力
        self.linear_chunk_size = 256      # 线性注意力分块大小：chunk 内 intra 部分整批 bmm，chunk 大→kernel 少；256 兼顾 32GB 卡显存
        self.rope_base = 10000.0

        # 训练配置
        self.untied_embedding = True      # 输入 embedding 与 lm_head 不共享
        self.total_batch_size = 1 << 20   # 每步全局 token 数 ~1M（60B 数据 ≈ 57220 步）
        self.B = 1                        # micro batch
        self.T = 8192                     # 训练序列长度（必须 <= block_size）
        self.dropout = 0.0
        self.bias = False
        self.grad_checkpoint = True       # 逐 block 激活重算：省显存（32GB 卡跑 8k 必须），多花约 30% 算力
        self.chunked_loss = True          # 分块 lm_head + cross_entropy：不物化 (B*T, V) 全量 logits 与 fp32 softmax
        self.loss_chunk_size = 512        # 每块 token 数（151936 词表下一块 fp32 缓冲约 0.6GB）
        self.max_steps = 57220            # 57220 * 1M ≈ 60B tokens
        self.max_lr = 3e-4
        self.min_lr = 3e-5
        self.warmup_steps = 500
        for k, v in overrides.items():
            if not hasattr(self, k):
                raise AttributeError(f"未知配置项: {k}")
            setattr(self, k, v)
        self.head_dim = self.n_embd // self.n_head

    def __repr__(self):
        args = ", ".join(f"{k}={v}" for k, v in self.__dict__.items())
        return f"{self.__class__.__name__}({args})"


class Adelie(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.config = config
        self.tok_emb = nn.Embedding(config.vocab_size, config.n_embd)
        self.blocks = nn.ModuleList([Block(config, i) for i in range(config.n_layers)])
        self.norm_f = RMSNorm(config.n_embd)
        self.rope = RoPECache(config.block_size, config.head_dim, base=config.rope_base)
        self.lm_head = nn.Linear(config.n_embd, config.vocab_size, bias=False)
        self.apply(self._init_weights)
        # 残差输出投影按 1/sqrt(2*n_layers) 缩放；专家/共享专家/路由器已在各自模块初始化
        scale = (2 * config.n_layers) ** -0.5
        for block in self.blocks:
            if block.attn_type == "full":
                nn.init.normal_(block.attn.o_proj.weight, mean=0.0, std=0.02 * scale)
            else:
                nn.init.normal_(block.attn.o_proj.weight, mean=0.0, std=0.02 * scale)
            nn.init.normal_(block.moe.w_down, mean=0.0, std=0.02 * scale)
            if block.moe.shared is not None:
                nn.init.normal_(block.moe.shared.w_down.weight, mean=0.0, std=0.02 * scale)
        # 3D 专家参数不受 apply（只处理 Linear/Embedding）影响，这里重新按 std 0.02 初始化
        for block in self.blocks:
            nn.init.normal_(block.moe.router, 0.0, 0.02)
            nn.init.normal_(block.moe.w_gate, 0.0, 0.02)
            nn.init.normal_(block.moe.w_up, 0.0, 0.02)

    @staticmethod
    def _init_weights(module):
        if isinstance(module, nn.Linear):
            nn.init.normal_(module.weight, mean=0.0, std=0.02)
            if module.bias is not None:
                nn.init.zeros_(module.bias)
        elif isinstance(module, nn.Embedding):
            nn.init.normal_(module.weight, mean=0.0, std=0.02)

    def _forward_hidden(self, idx, past=None, use_cache=False, pos_offset=0):
        B, T = idx.shape
        assert pos_offset + T <= self.config.block_size, \
            f"序列长度超出 block_size: {pos_offset}+{T} > {self.config.block_size}"
        x = self.tok_emb(idx)
        cos = self.rope.cos
        sin = self.rope.sin
        auxs, zls, loads, drops = [], [], [], []
        new_past = [] if use_cache else None
        # 训练时逐 block 激活重算（省掉每层保存的中间激活；32GB 卡跑 8k 必须）。
        # 推理/带 cache 生成不重算。
        use_ckpt = (self.config.grad_checkpoint and self.training and torch.is_grad_enabled()
                    and not use_cache and past is None)
        for i, block in enumerate(self.blocks):
            layer_cache = past[i] if past is not None else None
            if use_ckpt:
                x, (aux, zl, load, drop), c = _grad_checkpoint_block(
                    block, x, cos, sin, pos_offset, layer_cache, use_cache,
                    use_reentrant=False)
            else:
                x, (aux, zl, load, drop), c = block(
                    x, cos, sin, pos_offset=pos_offset, cache=layer_cache, use_cache=use_cache)
            auxs.append(aux); zls.append(zl); loads.append(load); drops.append(drop)
            if use_cache:
                new_past.append(c)
        aux_mean = torch.stack([a.float() for a in auxs]).mean()
        z_mean = torch.stack([z.detach().float() if not z.requires_grad else z.float() for z in zls]).mean()
        stats = {
            "aux_loss": aux_mean.detach(),
            "z_loss": z_mean.detach(),
            "load_ratio": torch.stack([l.float() if torch.is_tensor(l) else torch.tensor(float(l), device=x.device) for l in loads]).mean().detach(),
            "drop_rate": float(sum(drops) / len(drops)),
        }
        return x, new_past, aux_mean, z_mean, stats

    def _ce_chunk(self, hs, ys):
        """单块 lm_head + cross_entropy（sum 归约）；被 checkpoint 包住，反向时重算 logits。"""
        logits = self.lm_head(hs).float()
        return F.cross_entropy(logits, ys, reduction="sum")

    def _chunked_loss(self, hn, target, chunk_size):
        """分块算 lm_head + cross_entropy：峰值显存只和 chunk_size 有关，
        不再物化 (B*T, vocab) 的 bf16 logits 和 fp32 softmax 缓冲（8k×151936 约为 7.5GB）。
        每块在 backward 时用激活重算重新算 logits（lm_head 多算一遍，约 10% 额外算力）。"""
        flat_h = hn.reshape(-1, hn.size(-1))
        flat_y = target.reshape(-1)
        n = flat_h.size(0)
        n_valid = (flat_y != -100).sum().clamp(min=1)
        ce_sum = flat_h.new_zeros((), dtype=torch.float32)
        for start in range(0, n, chunk_size):
            hs = flat_h[start:start + chunk_size]
            ys = flat_y[start:start + chunk_size]
            if torch.is_grad_enabled():
                part = _grad_checkpoint_block(self._ce_chunk, hs, ys, use_reentrant=False)
            else:
                part = self._ce_chunk(hs, ys)
            ce_sum = ce_sum + part
        return ce_sum / n_valid

    def forward(self, idx, target=None, return_aux=False, return_logits=False):
        """训练/评测前向：返回 (logits, loss[, ce_loss, aux_loss, z_loss, stats])。
        loss = ce + aux_loss_alpha * aux_mean + z_loss_beta * z_mean（已含两个 MoE 辅助 loss）。
        给了 target 且 config.chunked_loss=True（默认）时按块算 lm_head + CE，此时 logits 返回 None
        （除非 return_logits=True 或 out 需要全量 logits 的调用方传 return_logits=True）。"""
        h, _, aux_mean, z_mean, stats = self._forward_hidden(idx)
        hn = self.norm_f(h)
        logits = None
        loss = None
        ce = None
        chunked = self.config.chunked_loss and target is not None and not return_logits
        if not chunked:
            logits = self.lm_head(hn)
        if target is not None:
            if chunked:
                ce = self._chunked_loss(hn, target, self.config.loss_chunk_size)
            else:
                ce = F.cross_entropy(logits.reshape(-1, logits.size(-1)), target.reshape(-1))
            loss = ce + self.config.aux_loss_alpha * aux_mean + self.config.z_loss_beta * z_mean
        if return_aux:
            return logits, loss, ce, aux_mean, z_mean, stats
        return logits, loss

    def forward_infer(self, idx, past=None, pos_offset=0, use_cache=True):
        """推理前向：返回 (logits, new_past)。past 为每层的 cache（全注意力为 k/v，线性注意力为 S/z）。"""
        h, new_past, _, _, _ = self._forward_hidden(idx, past=past, use_cache=use_cache, pos_offset=pos_offset)
        logits = self.lm_head(self.norm_f(h))
        return logits, new_past

    @torch.inference_mode()
    def generate(self, idx, max_new_tokens, temperature=1.0, top_k=None, stop_id=None):
        """带 KV cache / 线性注意力递推 state 的生成；temperature <= 0 时贪心解码。"""
        self.eval()
        if not isinstance(idx, torch.Tensor):
            idx = torch.tensor(idx, dtype=torch.long)
        idx = idx.to(next(self.parameters()).device)
        max_total = self.config.block_size
        max_prompt = max(1, max_total - max_new_tokens)
        if idx.size(1) > max_prompt:
            idx = idx[:, -max_prompt:]
        logits, past = self.forward_infer(idx, past=None, pos_offset=0, use_cache=True)
        out = idx
        pos = idx.size(1)
        for step in range(max_new_tokens):
            step_logits = logits[:, -1, :]
            if temperature is not None and temperature > 0:
                step_logits = step_logits / temperature
                if top_k is not None:
                    v, _ = torch.topk(step_logits, min(top_k, step_logits.size(-1)))
                    step_logits[step_logits < v[:, [-1]]] = -float("inf")
                probs = F.softmax(step_logits, dim=-1)
                nxt = torch.multinomial(probs, num_samples=1)
            else:
                nxt = step_logits.argmax(dim=-1, keepdim=True)
            out = torch.cat([out, nxt], dim=1)
            if stop_id is not None and int(nxt.item()) == stop_id:
                break
            if out.size(1) >= max_total or step == max_new_tokens - 1:
                break
            logits, past = self.forward_infer(nxt, past=past, pos_offset=pos, use_cache=True)
            pos += 1
        return out

    @torch.no_grad()
    def continue_prompts(self, prompts, tokenizer, max_new_tokens=64,
                         temperature=0.0, top_k=50):
        """对多条待续写语句分别续写，返回每条结果的 dict 列表。

        默认 temperature=0 贪心解码（便于对比不同 checkpoint）；temperature>0 采样。
        生成遇到文档分隔符 <eot>（tokenizer.get_vocab_size()）会自然停止；prompt 超长时
        只保留末尾 block_size - max_new_tokens 个 token。
        返回字段：prompt / continuation / text / prompt_tokens / gen_tokens / elapsed_s。
        """
        device = next(self.parameters()).device
        max_prompt = max(1, self.config.block_size - max_new_tokens)
        tok_vocab = tokenizer.get_vocab_size() if hasattr(tokenizer, "get_vocab_size") else None
        eot = int(tok_vocab) if tok_vocab is not None else None
        stop_id = eot if (eot is not None and eot < self.config.vocab_size) else None
        was_training = self.training
        self.eval()
        results = []
        try:
            for prompt in prompts:
                ids = tokenizer.encode(prompt, add_special_tokens=False).ids
                if not ids:
                    raise ValueError(f"待续写语句为空：{prompt!r}")
                if len(ids) > max_prompt:
                    ids = ids[-max_prompt:]
                idx = torch.tensor([ids], dtype=torch.long, device=device)
                t0 = time.time()
                out = self.generate(idx, max_new_tokens=max_new_tokens,
                                    temperature=temperature, top_k=top_k, stop_id=stop_id)
                gen_ids = out[0, len(ids):].tolist()
                if stop_id is not None and gen_ids and gen_ids[-1] == stop_id:
                    gen_ids = gen_ids[:-1]
                continuation = tokenizer.decode(gen_ids, skip_special_tokens=True)
                results.append({
                    "prompt": prompt,
                    "continuation": continuation,
                    "text": prompt + continuation,
                    "prompt_tokens": len(ids),
                    "gen_tokens": len(gen_ids),
                    "elapsed_s": round(time.time() - t0, 2),
                })
        finally:
            if was_training:
                self.train()
        return results

    def setup_optimizers(self, weight_decay, learning_rate, device, log=True):
        """按权重维度分 decay / no-decay 两组；兼容 FSDP2（对 DTensor 参数也能用 named_parameters）。"""
        param_dict = {pn: p for pn, p in self.named_parameters() if p.requires_grad}
        decay_params = [p for _, p in param_dict.items() if p.dim() >= 2]
        nodecay_params = [p for _, p in param_dict.items() if p.dim() < 2]
        if log:
            print(f"num decayed parameter tensors: {len(decay_params)}, with {sum(p.numel() for p in decay_params):,} parameters")
            print(f"num non-decayed parameter tensors: {len(nodecay_params)}, with {sum(p.numel() for p in nodecay_params):,} parameters")
        optim_groups = [
            {"params": decay_params, "weight_decay": weight_decay},
            {"params": nodecay_params, "weight_decay": 0.0},
        ]
        fused_available = "fused" in inspect.signature(torch.optim.AdamW).parameters
        use_fused = fused_available and "cuda" in device
        if log:
            print(f"using fused AdamW: {use_fused}")
        return torch.optim.AdamW(optim_groups, lr=learning_rate, betas=(0.9, 0.95), eps=1e-8, fused=use_fused)

    def get_lr(self, step):
        warmup_steps = self.config.warmup_steps
        max_steps = self.config.max_steps
        min_lr = self.config.min_lr
        max_lr = self.config.max_lr
        if step < warmup_steps:
            return max_lr * (step + 1) / warmup_steps
        if step >= max_steps:
            return min_lr
        decay_ratio = (step - warmup_steps) / (max_steps - warmup_steps)
        assert 0 <= decay_ratio <= 1
        coeff = 0.5 * (1.0 + math.cos(math.pi * decay_ratio))
        return min_lr + coeff * (max_lr - min_lr)


def count_parameters(model):
    """返回 (total, active)：active 不含输入 embedding 查表，路由专家只算 top_k/E。"""
    cfg = model.config
    total = sum(p.numel() for p in model.parameters())
    experts_total = sum(b.moe.w_gate.numel() + b.moe.w_up.numel() + b.moe.w_down.numel()
                        for b in model.blocks)
    active_experts = experts_total * cfg.top_k / cfg.n_experts
    embed = model.tok_emb.weight.numel()
    active = total - embed - experts_total + active_experts
    return int(total), int(active)


# ===== 训练区 =====

def pick_device(requested=None):
    """选设备：命令给了 --device 就用它（先检查该设备是否可用），
    没给就自动检查：NPU → CUDA → MPS → CPU。"""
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
    if torch_npu is not None and torch.npu.is_available():
        torch.npu.set_device(0)
        return "npu:0"
    if torch.cuda.is_available():
        return "cuda"
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def setup_distributed(requested=None):
    """读 torchrun 注入的环境变量、选设备、初始化通信组。
    返回 (device, dist_enabled, rank, local_rank, world_size, master_process)。"""
    ddp = int(os.environ.get("RANK", -1)) != -1
    if ddp:
        base = requested.strip().lower().split(":")[0] if requested else "npu"
        rank = int(os.environ["RANK"])
        local_rank = int(os.environ["LOCAL_RANK"])
        world_size = int(os.environ["WORLD_SIZE"])
        if base == "npu":
            assert torch_npu is not None and torch.npu.is_available(), "多卡需要 NPU (torch_npu)"
            device = f"npu:{local_rank}"
            torch.npu.set_device(device)
            dist.init_process_group(backend="hccl")
        elif base == "cuda":
            assert torch.cuda.is_available(), "多卡需要 CUDA"
            device = f"cuda:{local_rank}"
            torch.cuda.set_device(device)
            dist.init_process_group(backend="nccl")
        elif base == "cpu":
            device = "cpu"   # 本地调试 FSDP 用：torchrun --nproc_per_node=2 ... --device cpu
            dist.init_process_group(backend="gloo")
        else:
            raise SystemExit(f"torchrun 多卡支持 npu / cuda / cpu(调试)，收到 --device {requested}")
        return device, True, rank, local_rank, world_size, rank == 0
    device = pick_device(requested)
    print(f"use device:{device}")
    return device, False, 0, 0, 1, True


def wrap_fsdp(model, device, world_size, shard_size=2, master_process=True):
    """FSDP2：每 Block 单独 fully_shard（all-gather 与计算重叠），再包整模型。
    shard_size 是分片组大小（2 卡）；world_size > shard_size 时用 2D mesh = (replicate, shard)。
    分片权重（主权重 + 优化器状态）保持 FP32；all-gather 出来的计算权重在前向/反向用 BF16
    （MixedPrecisionPolicy，省一半 all-gather 显存与通信；路由器/QK norm 内部仍 FP32 累加）。
    显存不够时配合 config.grad_checkpoint（逐 block 激活重算）。"""
    if world_size <= 1:
        return model
    from torch.distributed.fsdp import fully_shard, MixedPrecisionPolicy
    from torch.distributed.device_mesh import init_device_mesh
    shard = min(shard_size, world_size)
    device_type = device.split(":")[0]
    if shard == world_size:
        mesh = init_device_mesh(device_type, (world_size,), mesh_dim_names=("shard",))
    else:
        mesh = init_device_mesh(device_type, (world_size // shard, shard),
                                mesh_dim_names=("replicate", "shard"))
    # 分片权重（优化器状态）保持 FP32，前向/反向 all-gather 出来的完整权重用 BF16：
    # 省一半 all-gather 显存与通信。CPU 调试（gloo）不支持 bf16 reduce，跳过。
    mp_kwargs = {}
    if device_type != "cpu":
        mp_kwargs["mp_policy"] = MixedPrecisionPolicy(param_dtype=torch.bfloat16,
                                                       reduce_dtype=torch.bfloat16)
    for block in model.blocks:
        fully_shard(block, mesh=mesh, **mp_kwargs)
    fully_shard(model, mesh=mesh, **mp_kwargs)
    if master_process:
        print(f"FSDP2 已启用：world_size={world_size}, shard={shard}, "
              f"mesh={tuple(mesh.shape)} names={mesh.mesh_dim_names}, "
              f"mp={'bf16' if mp_kwargs else 'off(CPU)'}")
    return model


def save_checkpoint(path, model, optim, step, tokens_seen, loss, use_fsdp, master_process):
    if use_fsdp:
        if os.path.exists(path) and not os.path.isdir(path):
            raise SystemExit(f"{path} 是单进程 ckpt 文件；FSDP 多卡保存需要目录路径，请换 --resume 路径")
        # FSDP2 + DTensor：用 DCP 分布式保存（每卡只写自己的分片，不把 3B 优化器状态聚到 rank0）
        from torch.distributed.checkpoint import save as dcp_save
        from torch.distributed.checkpoint.state_dict import (
            get_model_state_dict, get_optimizer_state_dict, StateDictOptions)
        opts = StateDictOptions(cpu_offload=True)
        state = {
            "model": get_model_state_dict(model, options=opts),
            "optimizer": get_optimizer_state_dict(model, optim, options=opts),
        }
        os.makedirs(path, exist_ok=True)
        dcp_save(state, checkpoint_id=path)
        if master_process:
            meta_tmp = os.path.join(path, "meta.json.tmp")
            with open(meta_tmp, "w", encoding="utf-8") as f:
                json.dump({"step": step, "total_tokens": tokens_seen, "loss": float(loss)}, f)
            os.replace(meta_tmp, os.path.join(path, "meta.json"))
        # 等 rank0 写完 meta.json 再继续（训练结束时会 destroy_process_group）
        dist.barrier()
    elif master_process:
        tmp = path + ".tmp"
        torch.save({"step": step, "total_tokens": tokens_seen,
                    "model": model.state_dict(), "optimizer": optim.state_dict(),
                    "loss": float(loss)}, tmp)
        os.replace(tmp, path)


def load_checkpoint(path, model, optim, use_fsdp, master_process):
    """找到 checkpoint 就加载，返回 (start_step, tokens_seen)，否则 (0, 0)。"""
    if use_fsdp:
        if os.path.exists(path) and not os.path.isdir(path):
            raise SystemExit(f"{path} 是单进程 ckpt 文件；FSDP 多卡续训需要 DCP 目录，请换 --resume 路径")
        if not os.path.isdir(path):
            return 0, 0
        from torch.distributed.checkpoint import load as dcp_load
        from torch.distributed.checkpoint.state_dict import (
            get_model_state_dict, get_optimizer_state_dict,
            set_model_state_dict, set_optimizer_state_dict, StateDictOptions)
        opts = StateDictOptions(cpu_offload=True)
        state = {
            "model": get_model_state_dict(model, options=opts),
            "optimizer": get_optimizer_state_dict(model, optim, options=opts),
        }
        dcp_load(state, checkpoint_id=path)
        set_model_state_dict(model, state["model"])
        set_optimizer_state_dict(model, optim, optim_state_dict=state["optimizer"])
        meta_path = os.path.join(path, "meta.json")
        if os.path.exists(meta_path):
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            step = int(meta.get("step", 0)) + 1
            tokens = int(meta.get("total_tokens", step * model.config.total_batch_size))
            if master_process:
                print(f"FSDP 续训：{path} step={meta.get('step')} loss={meta.get('loss'):.4f} "
                      f"tokens={tokens/1e9:.3f}B -> 从第 {step} 步开始")
            return step, tokens
        return 0, 0
    # 单进程普通 checkpoint
    if not os.path.exists(path):
        return 0, 0
    ckpt = torch.load(path, map_location="cpu", weights_only=False)
    model.load_state_dict(ckpt["model"])
    if "optimizer" in ckpt and "step" in ckpt:
        optim.load_state_dict(ckpt["optimizer"])
        step = int(ckpt["step"]) + 1
        tokens = int(ckpt.get("total_tokens", step * model.config.total_batch_size))
        if master_process:
            print(f"续训：{path} step={ckpt['step']} loss={ckpt.get('loss', float('nan')):.4f} "
                  f"tokens={tokens/1e9:.3f}B -> 从第 {step} 步开始")
        return step, tokens
    if master_process:
        print(f"加载权重 {path}（无 optimizer/step，从头计数）")
    return 0, 0


@torch.no_grad()
def estimate_loss(model, val_loader, device, dist_enabled, world_size, eval_iters=10):
    model.eval()
    device_type = device.split(":")[0]
    total = torch.zeros((), device=device)
    for _ in range(eval_iters):
        x, y = val_loader.next_batch()
        x, y = x.to(device), y.to(device)
        with torch.autocast(device_type=device_type, dtype=torch.bfloat16):
            _, _, ce, _, _, _ = model(x, y, return_aux=True)
        total += ce.detach()
    val_loss = total / eval_iters
    if dist_enabled:
        dist.all_reduce(val_loss, op=dist.ReduceOp.SUM)
        val_loss /= world_size
    model.train()
    return val_loss.item()


def fit(model, config, device, dist_enabled, rank, world_size, master_process,
        resume_path="ckpt.pt", swanlab_mod=None, use_fsdp=False,
        save_every=1000, eval_every=100, eval_iters=10, log_every=10, data_root="data",
        data_start_step=0, stop_step=None):
    save_path = os.environ.get("SAVE_CKPT", resume_path)
    if stop_step is None:
        stop_step = config.max_steps
    stop_step = int(stop_step)
    data_start_step = int(data_start_step)
    if stop_step > config.max_steps:
        raise SystemExit(f"stop_step={stop_step} 不能大于 max_steps={config.max_steps}（max_steps 决定 LR 余弦终点）")
    if stop_step <= data_start_step and stop_step > 0:
        raise SystemExit("stop_step 必须大于 data_start_step")

    assert config.total_batch_size % (config.B * config.T * world_size) == 0, \
        "total_batch_size 必须能被 B * T * 进程数 整除"
    grad_accum_steps = config.total_batch_size // (config.B * config.T * world_size)
    if master_process:
        print("开始训练：", config)
        print(f"总批次 tokens/step={config.total_batch_size}，梯度累计步数={grad_accum_steps}")
        if data_start_step or stop_step != config.max_steps:
            print(f"分段数据：当前数据从 step {data_start_step} 开始，本次训练到 step {stop_step} 结束")

    train_loader = dataloader_lite(config.B, config.T, process_rank=rank,
                                   num_processes=world_size, split="train",
                                   data_root=data_root, verbose=master_process)
    val_loader = dataloader_lite(config.B, config.T, process_rank=rank,
                                 num_processes=world_size, split="val",
                                 data_root=data_root, verbose=master_process)
    device_type = device.split(":")[0]

    optim = model.setup_optimizers(weight_decay=0.1, learning_rate=config.max_lr,
                                   device=device, log=master_process)
    start_step, tokens_seen = load_checkpoint(resume_path, model, optim, use_fsdp, master_process)
    if start_step == 0 and master_process:
        print(f"没找到可续训的 checkpoint（{resume_path}），从头训练")
    if start_step > 0:
        if start_step < data_start_step:
            raise SystemExit(f"checkpoint 的 start_step={start_step} 小于 data_start_step={data_start_step}，"
                             "这个 checkpoint 还没走到当前这批数据的起始 step，请检查 --resume/--data-start-step")
        # 只跳过当前这批数据已经消费的微批；换数据分段训练时每段从 data_start_step 重新对齐
        skip_batches = (start_step - data_start_step) * grad_accum_steps
        train_loader.skip_batches(skip_batches)
        if master_process and skip_batches:
            print(f"当前数据分段：跳过 {skip_batches:,} 个微批（step {data_start_step} → {start_step}）")

    model.train()
    last_step = start_step - 1
    last_loss = 0.0
    for i in range(start_step, stop_step):
        s = time.time()
        optim.zero_grad(set_to_none=True)
        if device.startswith("npu") and hasattr(torch.npu, "empty_cache"):
            torch.npu.empty_cache()   # 回收上一步残留的缓存块，降低长跑时的显存碎片
        loss_total = 0.0
        ce_sum, aux_sum, z_sum, load_sum, drop_sum = 0.0, 0.0, 0.0, 0.0, 0.0
        for microstep in range(grad_accum_steps):
            x, y = train_loader.next_batch()
            x, y = x.to(device), y.to(device)
            if use_fsdp and hasattr(model, "set_requires_gradient_sync"):
                model.set_requires_gradient_sync(microstep == grad_accum_steps - 1)
            with torch.autocast(device_type=device_type, dtype=torch.bfloat16):
                _, loss, ce, aux, zl, stats = model(x, y, return_aux=True)
            (loss / grad_accum_steps).backward()
            loss_total += float(loss.detach()) / grad_accum_steps
            ce_sum += float(ce.detach()) / grad_accum_steps
            aux_sum += float(aux.detach()) / grad_accum_steps
            z_sum += float(zl.detach()) / grad_accum_steps
            load_sum += float(stats["load_ratio"]) / grad_accum_steps
            drop_sum += float(stats["drop_rate"]) / grad_accum_steps
        if use_fsdp and hasattr(model, "set_requires_gradient_sync"):
            model.set_requires_gradient_sync(True)

        lr = model.get_lr(i)
        for group in optim.param_groups:
            group["lr"] = lr
        norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optim.step()
        last_step = i
        last_loss = loss_total
        tokens_seen += config.total_batch_size
        if device.startswith("npu"):
            torch.npu.synchronize()
        elif device.startswith("cuda"):
            torch.cuda.synchronize()
        e = time.time()

        if i % eval_every == 0 and i > 0:
            val_loss = estimate_loss(model, val_loader, device, dist_enabled, world_size, eval_iters=eval_iters)
            if master_process:
                print(f"step {i:>6d} | val_loss: {val_loss:.4f} | ppl: {math.exp(min(val_loss, 50)):.2f}")
                if swanlab_mod is not None:
                    swanlab_mod.log({"train/val_loss": val_loss, "train/val_ppl": math.exp(min(val_loss, 50))}, step=i)

        if master_process and (i % log_every == 0 or i == stop_step - 1):
            tokens_per_s = config.total_batch_size / max(e - s, 1e-9)
            print(f"{i:>6d} | lr {lr:.2e} | ce {ce_sum:.4f} | loss {loss_total:.4f} | "
                  f"aux {aux_sum:.4f} | z {z_sum:.4f} | load {load_sum:.2f} | drop {drop_sum*100:.3f}% | "
                  f"norm {float(norm):.3f} | {tokens_per_s:,.0f} tok/s | {(e-s)*1000:.0f}ms/step | "
                  f"{tokens_seen/1e9:.3f}B tok")
            if swanlab_mod is not None:
                swanlab_mod.log({
                    "train/ce_loss": ce_sum, "train/loss": loss_total, "train/aux_loss": aux_sum, "train/z_loss": z_sum,
                    "train/load_ratio": load_sum, "train/drop_rate": drop_sum, "train/lr": lr,
                    "train/grad_norm": float(norm), "train/tokens_per_s": tokens_per_s,
                    "train/step_time_ms": (e - s) * 1000, "train/tokens": tokens_seen,
                }, step=i)

        if save_every > 0 and i > 0 and i % save_every == 0:
            save_checkpoint(save_path, model, optim, i, tokens_seen, loss_total, use_fsdp, master_process)
            if master_process:
                print(f"已保存 checkpoint: {save_path} (step {i})")

    # 训练结束保存（resume 后已到 stop_step 时不再重复覆盖）
    if last_step >= start_step:
        save_checkpoint(save_path, model, optim, last_step, tokens_seen, last_loss,
                        use_fsdp, master_process)
        if master_process:
            print(f"训练完成，已保存 {save_path}")
    return model


def merge_dcp(ckpt_path="ckpt.pt", out_path="ckpt_merged.pt"):
    """把 FSDP 的 DCP 目录合并成单文件 checkpoint（含 meta 的 step/tokens/loss），供 gen / sft 读取。"""
    if not os.path.isdir(ckpt_path):
        raise SystemExit(f"{ckpt_path} 不是 FSDP DCP 目录；单进程 ckpt 无需合并")
    from torch.distributed.checkpoint.format_utils import dcp_to_torch_save
    dcp_to_torch_save(ckpt_path, out_path)
    merged = torch.load(out_path, map_location="cpu", weights_only=False)
    meta_path = os.path.join(ckpt_path, "meta.json")
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        merged.update(meta)
        tmp = out_path + ".tmp"
        torch.save(merged, tmp)
        os.replace(tmp, out_path)
    print(f"已合并 DCP 目录 {ckpt_path} -> {out_path}")


def train_main(resume_path="ckpt.pt", device_arg=None, use_swanlab=False,
               swanlab_project="unnamed", swanlab_name=None, fsdp_shard=2,
               save_every=1000, data_root="data", max_steps=None, total_batch_size=None,
               data_start_step=0, stop_step=None, log_every=10):
    device, dist_enabled, rank, local_rank, world_size, master_process = setup_distributed(device_arg)
    torch.manual_seed(1337)
    config = AdelieConfig()
    if max_steps is not None:
        config.max_steps = int(max_steps)
        if master_process:
            print(f"覆盖 max_steps={config.max_steps}（冒烟/短跑测试；正式 60B 训练不传 --max-steps）")
    if total_batch_size is not None:
        config.total_batch_size = int(total_batch_size)
        if master_process:
            print(f"覆盖 total_batch_size={config.total_batch_size}（冒烟/短跑测试；正式 60B 训练不传）")
    model = Adelie(config)
    total, active = count_parameters(model)
    if master_process:
        print(f"总参数：{total:,} ({total/1e9:.3f}B)，激活参数（不含输入 embedding 查表）："
              f"{active:,} ({active/1e9:.3f}B)")
    model.to(device)
    use_fsdp = dist_enabled and world_size > 1
    if use_fsdp:
        model = wrap_fsdp(model, device, world_size, shard_size=fsdp_shard,
                          master_process=master_process)

    swanlab_mod = None
    if use_swanlab and master_process:
        try:
            import swanlab
        except ImportError:
            raise SystemExit("--swanlab 需要先安装：pip install swanlab，然后 swanlab login")
        swanlab.init(project=swanlab_project, experiment_name=swanlab_name,
                     config=dict(vars(config), device=device, world_size=world_size,
                                 resume=resume_path, fsdp_shard=fsdp_shard))
        swanlab_mod = swanlab
        print(f"已开启 SwanLab：project={swanlab_project}")
    try:
        fit(model, config, device, dist_enabled, rank, world_size, master_process,
            resume_path, swanlab_mod=swanlab_mod, use_fsdp=use_fsdp,
            save_every=save_every, data_root=data_root, log_every=log_every,
            data_start_step=data_start_step, stop_step=stop_step)
    finally:
        if swanlab_mod is not None:
            swanlab_mod.finish()
        if dist_enabled:
            dist.destroy_process_group()


# ===== 推理区 =====

# 直接用现成的 Qwen3 tokenizer，不训练/不改词表；可用环境变量 ADELIE_TOKENIZER 指向本地目录或 tokenizer.json
TOKENIZER_NAME = os.environ.get("ADELIE_TOKENIZER", "Qwen/Qwen3-0.6B-Base")

# `cont` 子命令默认的待续写语句（不传 --prompt / --prompts-file 时用）
CONTINUATION_PROMPTS = [
    "今天北京的天气",
    "人工智能正在深刻改变",
    "从前，在一个小村庄里",
    "在数学中，勾股定理指出",
    "学习编程的第一步是",
    "中国的首都是北京，那里",
    "春天来了，",
    "科学家们发现，",
    "小明走进教室，",
    "山重水复疑无路，",
    "Python 中读取文件最常用的方法是",
    "如果把一杯热水放在桌子上，",
    "《红楼梦》是中国古典",
    "地球绕着太阳",
    "这个故事告诉我们",
    "记者今天从有关部门获悉，",
]


@torch.no_grad()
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
    if os.path.isdir(ckpt_path):
        raise SystemExit("gen 目前读单文件 ckpt.pt；FSDP 的 DCP 目录需要先合并权重再推理")
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    state = ckpt["model"] if isinstance(ckpt, dict) and "model" in ckpt else ckpt
    model.load_state_dict(state)
    model.to(device).eval()
    tokenizer = _load_tokenizer()
    return generate_text(model, tokenizer, prompt, device,
                         max_new_tokens=max_new_tokens, temperature=temperature, top_k=top_k)


def _load_prompts_file(path):
    """读待续写语句文件：.json 数组（字符串或 {"prompt": ...}），或每行一条的文本文件。"""
    with open(path, encoding="utf-8") as f:
        if path.lower().endswith(".json"):
            data = json.load(f)
            prompts = []
            for item in data:
                if isinstance(item, str):
                    prompts.append(item)
                elif isinstance(item, dict):
                    val = item.get("prompt", item.get("text", ""))
                    if val:
                        prompts.append(str(val))
            return prompts
        return [line.strip() for line in f if line.strip() and not line.lstrip().startswith("#")]


def test_continuation(ckpt_path="ckpt.pt", prompts=None, max_new_tokens=64,
                      temperature=0.0, top_k=50, out_path=None, device_arg=None, seed=1337):
    """加载 checkpoint，对多条待续写语句逐条续写并打印效果，返回结果列表。"""
    torch.manual_seed(seed)
    if torch_npu is not None and torch.npu.is_available():
        torch.npu.manual_seed_all(seed)
    device = pick_device(device_arg)
    if os.path.isdir(ckpt_path):
        raise SystemExit("cont 读单文件 ckpt；FSDP 的 DCP 目录请先运行 "
                         "`python adelie2.py merge --ckpt <目录> --out ckpt_merged.pt`")
    if not os.path.exists(ckpt_path):
        raise SystemExit(f"找不到 checkpoint: {ckpt_path}")
    config = AdelieConfig()
    model = Adelie(config)
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    state = ckpt["model"] if isinstance(ckpt, dict) and "model" in ckpt else ckpt
    model.load_state_dict(state)
    model.to(device).eval()
    tokenizer = _load_tokenizer()

    prompts = list(prompts) if prompts else list(CONTINUATION_PROMPTS)
    results = model.continue_prompts(prompts, tokenizer, max_new_tokens=max_new_tokens,
                                     temperature=temperature, top_k=top_k)
    print(f"续写测试 {len(results)} 条 | ckpt={ckpt_path} | device={device} | "
          f"temperature={temperature} | max_new_tokens={max_new_tokens}", flush=True)
    out_f = None
    try:
        if out_path:
            out_dir = os.path.dirname(os.path.abspath(out_path))
            os.makedirs(out_dir, exist_ok=True)
            out_f = open(out_path, "w", encoding="utf-8")
        for i, r in enumerate(results, 1):
            shown = r["continuation"].replace("\n", "\n      ")
            if not shown:
                shown = "(空)"
            print(f"[{i:02d}/{len(results)}] {r['prompt']}\n"
                  f"      -> {shown}  ({r['gen_tokens']} tok, {r['elapsed_s']}s)", flush=True)
            if out_f is not None:
                out_f.write(json.dumps(r, ensure_ascii=False) + "\n")
                out_f.flush()
    finally:
        if out_f is not None:
            out_f.close()
    if out_path:
        print(f"结果已保存到 {out_path}")
    return results


# ===== SFT（指令微调）区（保持 1 代的用法）=====
# 数据格式：JSONL，每行一条对话：
# {"messages": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}
# 模板用 Qwen3 自带的 ChatML 特殊 token：<|im_start|>(151644) / <|im_end|>(151645)

IM_START = "<|im_start|>"
IM_END = "<|im_end|>"


def _load_tokenizer(name=None):
    name = name or TOKENIZER_NAME
    if os.path.isfile(name):
        tk = Tokenizer.from_file(name)
    elif os.path.isdir(name) and os.path.isfile(os.path.join(name, "tokenizer.json")):
        tk = Tokenizer.from_file(os.path.join(name, "tokenizer.json"))
    else:
        tk = Tokenizer.from_pretrained(name)
    # tokenizers 1.0.0：compile() 返回一个新的 CompiledTokenizer；旧版（0.2x）没有 compile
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
    x = torch.tensor(ids[:-1], dtype=torch.long)
    y = torch.tensor(labels[1:], dtype=torch.long)
    return x, y


def sft_fit(model, config, tokenizer, data_path, device, ddp=False, rank=0, world_size=1,
            master_process=True, epochs=1, lr=1e-5, batch_size=4, save_path="sft_ckpt.pt",
            swanlab_mod=None):
    with open(data_path, encoding="utf-8") as f:
        samples = [json.loads(line)["messages"] for line in f if line.strip()]
    raw_model = model.module if ddp else model
    optim = raw_model.setup_optimizers(weight_decay=0.1, learning_rate=lr, device=device, log=master_process)
    pad_id = _tok_id(tokenizer, "<|endoftext|>")
    device_type = device.split(":")[0]
    T = config.T
    model.train()
    step = 0
    for epoch in range(epochs):
        random.shuffle(samples)
        per_rank = (len(samples) // (batch_size * world_size)) * batch_size
        my = samples[rank * per_rank:(rank + 1) * per_rank]
        for i in range(0, len(my), batch_size):
            pairs = [sft_encode(tokenizer, msgs, T) for msgs in my[i:i + batch_size]]
            L = max(len(x) for x, _ in pairs)
            x = torch.full((len(pairs), L), pad_id, dtype=torch.long)
            y = torch.full((len(pairs), L), -100, dtype=torch.long)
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
            if master_process and step % 10 == 0:
                print(f"sft step {step} epoch {epoch} | loss: {loss.item():.4f} | norm: {norm:.4f} | "
                      f"time: {(time.time()-t0)*1000:.0f}ms")
            if master_process and swanlab_mod is not None:
                swanlab_mod.log({"sft/loss": loss.item(), "sft/lr": lr, "sft/grad_norm": float(norm),
                                 "sft/step_time_ms": (time.time() - t0) * 1000, "sft/epoch": epoch}, step=step)
        if master_process:
            torch.save({"model": raw_model.state_dict()}, save_path)
            print(f"SFT 第 {epoch + 1} 轮完成，已保存 {save_path}")
    return raw_model


def sft_main(ckpt_path="ckpt.pt", data_path="data/sft.jsonl", save_path="sft_ckpt.pt",
             epochs=1, lr=1e-5, batch_size=4, device_arg=None,
             use_swanlab=False, swanlab_project="unknown", swanlab_name=None):
    device, ddp, rank, local_rank, world_size, master_process = setup_distributed(device_arg)
    torch.manual_seed(1337)
    config = AdelieConfig()
    model = Adelie(config)
    if not os.path.exists(ckpt_path):
        raise SystemExit(f"找不到预训练 checkpoint: {ckpt_path}")
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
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
                save_path=save_path, swanlab_mod=swanlab_mod)
    finally:
        if swanlab_mod is not None:
            swanlab_mod.finish()
        if ddp:
            dist.destroy_process_group()


@torch.no_grad()
def chat(ckpt_path="sft_ckpt.pt", prompt="你好", max_new_tokens=128,
         temperature=0.8, top_k=50, device_arg=None):
    """按 SFT 的 ChatML 模板拼 prompt，生成到 <|im_end|> 为止。"""
    device = pick_device(device_arg)
    config = AdelieConfig()
    model = Adelie(config)
    ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    state = ckpt["model"] if isinstance(ckpt, dict) and "model" in ckpt else ckpt
    model.load_state_dict(state)
    model.to(device).eval()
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


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)

    p_train = sub.add_parser("train", help="训练 / 续训")
    p_train.add_argument("--resume", default=os.environ.get("RESUME_CKPT", "ckpt.pt"),
                         help="单进程是 ckpt 文件；多卡 FSDP 是 DCP 目录")
    p_train.add_argument("--device", default=None,
                         help="指定设备，如 npu / npu:0 / cuda:0 / mps / cpu；不写则自动检查")
    p_train.add_argument("--fsdp-shard", type=int, default=2,
                         help="FSDP 分片组卡数（默认 2；8 卡即 4 份数据副本，每份 2 卡分片）")
    p_train.add_argument("--save-every", type=int, default=1000, help="每多少步保存一次 checkpoint")
    p_train.add_argument("--max-steps", type=int, default=None,
                         help="覆盖配置里的 max_steps（冒烟用；默认 57220 ≈ 60B tokens，同时决定 LR 余弦终点）")
    p_train.add_argument("--total-batch-size", type=int, default=None,
                         help="覆盖配置里的 total_batch_size（冒烟/调试用；默认 1M tokens/step，必须能被 B*T*卡数整除）")
    p_train.add_argument("--data-dir", default="data", help="数据分片目录（train/val .npy）")
    p_train.add_argument("--data-start-step", type=int, default=0,
                         help="当前这批数据对应的起始全局 step（分批换数据时用：第一段 0，第二段填上一段的结束 step）")
    p_train.add_argument("--stop-step", type=int, default=None,
                         help="本次训练跑到第几步停下（默认跑满 config.max_steps；分批训练时用，不改变 LR 余弦终点）")
    p_train.add_argument("--log-every", type=int, default=10,
                         help="每多少步打印一行训练日志（默认 10；想每步都看进度填 1）")
    p_train.add_argument("--swanlab", action="store_true",
                         help="用 SwanLab 云端记录训练指标（需先 pip install swanlab && swanlab login）")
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

    p_cont = sub.add_parser("cont", help="测试续写效果（多条待续写语句，默认贪心解码）")
    p_cont.add_argument("prompts", nargs="*", help="待续写语句（可写多个，不写则用内置 16 条测试语句）")
    p_cont.add_argument("--ckpt", default="ckpt.pt")
    p_cont.add_argument("--prompt", action="append", default=[], help="待续写语句（可重复，便于放在选项后）")
    p_cont.add_argument("--prompts-file", default=None,
                        help="待续写语句文件：每行一条的 txt，或 JSON 字符串数组")
    p_cont.add_argument("--max-new-tokens", type=int, default=64)
    p_cont.add_argument("--temperature", type=float, default=0.0,
                        help="0 或负数=贪心解码（默认，可复现）；>0 采样")
    p_cont.add_argument("--top-k", type=int, default=50)
    p_cont.add_argument("--seed", type=int, default=1337)
    p_cont.add_argument("--out", default=None, help="可选：把每条续写结果保存为 JSONL")
    p_cont.add_argument("--device", default=None,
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
    p_sft.add_argument("--swanlab", action="store_true",
                       help="用 SwanLab 云端记录 SFT 指标（需先 pip install swanlab && swanlab login）")
    p_sft.add_argument("--swanlab-project", default=os.environ.get("SWANLAB_PROJECT", "unknown"))
    p_sft.add_argument("--swanlab-name", default=os.environ.get("SWANLAB_NAME"))

    p_merge = sub.add_parser("merge", help="把 FSDP 的 DCP 目录合并为单文件 checkpoint（gen / sft 用）")
    p_merge.add_argument("--ckpt", default="ckpt.pt", help="FSDP DCP 目录")
    p_merge.add_argument("--out", default="ckpt_merged.pt", help="输出单文件 checkpoint")

    p_chat = sub.add_parser("chat", help="SFT 后的指令对话推理")
    p_chat.add_argument("--ckpt", default="sft_ckpt.pt")
    p_chat.add_argument("--prompt", default="你好")
    p_chat.add_argument("--max-new-tokens", type=int, default=128)
    p_chat.add_argument("--temperature", type=float, default=0.8)
    p_chat.add_argument("--top-k", type=int, default=50)
    p_chat.add_argument("--device", default=None,
                       help="指定设备，如 npu / npu:0 / cuda:0 / mps / cpu；不写则自动检查")

    args = parser.parse_args()
    if args.mode == "train":
        train_main(args.resume, args.device, args.swanlab, args.swanlab_project, args.swanlab_name,
                   fsdp_shard=args.fsdp_shard, save_every=args.save_every, data_root=args.data_dir,
                   max_steps=args.max_steps, total_batch_size=args.total_batch_size,
                   data_start_step=args.data_start_step, stop_step=args.stop_step,
                   log_every=args.log_every)
    elif args.mode == "sft":
        sft_main(args.ckpt, args.data, args.out,
                 args.epochs, args.lr, args.batch_size, args.device,
                 args.swanlab, args.swanlab_project, args.swanlab_name)
    elif args.mode == "merge":
        merge_dcp(args.ckpt, args.out)
    elif args.mode == "cont":
        prompts = list(args.prompts) + list(args.prompt)
        if args.prompts_file:
            prompts += _load_prompts_file(args.prompts_file)
        test_continuation(ckpt_path=args.ckpt, prompts=prompts or None,
                          max_new_tokens=args.max_new_tokens, temperature=args.temperature,
                          top_k=args.top_k, out_path=args.out, device_arg=args.device,
                          seed=args.seed)
    elif args.mode == "chat":
        print(chat(args.ckpt, args.prompt, args.max_new_tokens, args.temperature, args.top_k, args.device))
    else:
        print(infer(args.ckpt, args.prompt, args.max_new_tokens, args.temperature, args.top_k, args.device))


if __name__ == "__main__":
    main()
