"""
Qwen3-0.6B-Base 独立实现

结构（与官方 config.json 一致）：
  hidden_size=1024, num_hidden_layers=28, num_attention_heads=16, num_key_value_heads=8,
  head_dim=128(q/k/v 输出 2048/1024/1024 → o_proj 回 1024), intermediate_size=3072,
  SwiGLU, vocab_size=151936, tie_word_embeddings=True, rms_norm_eps=1e-6,
  rope_theta=1e6, max_position_embeddings=32768。
  Qwen3 特有：q_norm / k_norm 是对 head_dim 的 RMSNorm，作用在 RoPE 之前。
依赖：torch、safetensors、tokenizers。
python qwen3.py --model-dir /path/to/Qwen3-0.6B-Base --device npu:0 \
  --prompt "人工智能正在深刻改变" --max-new-tokens 32
"""
import json
import os
from dataclasses import dataclass, asdict

import torch
import torch.nn as nn
import torch.nn.functional as F

try:  # 注册 torch.npu 后端
    import torch_npu  # noqa: F401
except ImportError:  # pragma: no cover
    torch_npu = None


@dataclass
class Qwen3Config:
    vocab_size: int = 151936
    hidden_size: int = 1024
    intermediate_size: int = 3072  
    num_hidden_layers: int = 28
    num_attention_heads: int = 16
    num_key_value_heads: int = 8
    head_dim: int = 128
    rms_norm_eps: float = 1e-6
    rope_theta: float = 1000000.0
    max_position_embeddings: int = 32768
    tie_word_embeddings: bool = True

    @classmethod
    def from_json(cls, path):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        fields = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**fields)

    def to_dict(self):
        return asdict(self)


def pick_device(requested=None):
    if requested:
        print(f"device:{requested}")
        return torch.device(requested)
    if torch_npu is not None and hasattr(torch, "npu") and torch.npu.is_available():
        print(f"device:npu")
        return torch.device("npu:0")
    if torch.cuda.is_available():
        print(f"device:cuda")
        return torch.device("cuda:0")
    print(f"device:cpu")
    return torch.device("cpu")


class RMSNorm(nn.Module):
    """Qwen3RMSNorm：fp32 内归一化后转回输入 dtype，再乘 weight（与 HF 实现一致）。"""
    def __init__(self, dim, eps=1e-6):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(dim))
        self.eps = eps

    def forward(self, x):
        dtype = x.dtype
        xf = x.float()
        y = xf * torch.rsqrt(xf.pow(2).mean(dim=-1, keepdim=True) + self.eps)
        return self.weight * y.to(dtype)


class RoPECache(nn.Module):
    """预计算 RoPE cos/sin（fp32 存），形状 (max_position_embeddings, head_dim)。"""
    def __init__(self, config):
        super().__init__()
        dim = config.head_dim
        inv_freq = 1.0 / (config.rope_theta ** (torch.arange(0, dim, 2, dtype=torch.float32) / dim))
        t = torch.arange(config.max_position_embeddings, dtype=torch.float32)
        freqs = torch.outer(t, inv_freq)
        emb = torch.cat([freqs, freqs], dim=-1)          # (max_pos, dim)
        self.register_buffer("cos", emb.cos(), persistent=False)
        self.register_buffer("sin", emb.sin(), persistent=False)

    def get(self, start_pos, T, device, dtype):
        cos = self.cos[start_pos:start_pos + T].to(device=device, dtype=dtype)
        sin = self.sin[start_pos:start_pos + T].to(device=device, dtype=dtype)
        return cos.unsqueeze(0).unsqueeze(0), sin.unsqueeze(0).unsqueeze(0)  # (1,1,T,dim)


def apply_rope(x, cos, sin):
    """x: (B, H, T, D)；cos/sin: (1, 1, T, D)。标准 rotate_half。"""
    x1, x2 = x.chunk(2, dim=-1)
    rotated = torch.cat((-x2, x1), dim=-1)
    return x * cos + rotated * sin


class Qwen3Attention(nn.Module):
    """GQA(16/8 头, head_dim 128) + per-head QK RMSNorm（RoPE 之前）+ RoPE + causal SDPA。"""
    def __init__(self, config):
        super().__init__()
        self.n_head = config.num_attention_heads
        self.n_kv_head = config.num_key_value_heads
        self.head_dim = config.head_dim
        self.n_rep = self.n_head // self.n_kv_head
        h = config.hidden_size
        self.q_proj = nn.Linear(h, self.n_head * self.head_dim, bias=False)
        self.k_proj = nn.Linear(h, self.n_kv_head * self.head_dim, bias=False)
        self.v_proj = nn.Linear(h, self.n_kv_head * self.head_dim, bias=False)
        self.o_proj = nn.Linear(self.n_head * self.head_dim, h, bias=False)
        self.q_norm = RMSNorm(self.head_dim, config.rms_norm_eps)
        self.k_norm = RMSNorm(self.head_dim, config.rms_norm_eps)

    def forward(self, x, cos, sin, cache=None, use_cache=False):
        B, T, _ = x.shape
        q = self.q_norm(self.q_proj(x).view(B, T, self.n_head, self.head_dim)).transpose(1, 2)
        k = self.k_norm(self.k_proj(x).view(B, T, self.n_kv_head, self.head_dim)).transpose(1, 2)
        v = self.v_proj(x).view(B, T, self.n_kv_head, self.head_dim).transpose(1, 2)
        q = apply_rope(q, cos, sin)
        k = apply_rope(k, cos, sin)
        if cache is not None:
            # 推理：cache=(k, v) 为历史；注意力在 NPU 上用 repeat_interleave 展开 kv 头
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
            q, k_att, v_att, dropout_p=0.0,
            is_causal=(cache is None and T > 1),
        )
        y = y.transpose(1, 2).contiguous().view(B, T, self.n_head * self.head_dim)
        return self.o_proj(y), ((k_all, v_all) if use_cache else None)


class Qwen3MLP(nn.Module):
    """SwiGLU：down_proj(silu(gate_proj(x)) * up_proj(x))，hidden 1024 → 3072 → 1024。"""
    def __init__(self, config):
        super().__init__()
        h, inter = config.hidden_size, config.intermediate_size
        self.gate_proj = nn.Linear(h, inter, bias=False)
        self.up_proj = nn.Linear(h, inter, bias=False)
        self.down_proj = nn.Linear(inter, h, bias=False)

    def forward(self, x):
        return self.down_proj(F.silu(self.gate_proj(x)) * self.up_proj(x))


class Qwen3Block(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.input_layernorm = RMSNorm(config.hidden_size, config.rms_norm_eps)
        self.self_attn = Qwen3Attention(config)
        self.post_attention_layernorm = RMSNorm(config.hidden_size, config.rms_norm_eps)
        self.mlp = Qwen3MLP(config)

    def forward(self, x, cos, sin, cache=None, use_cache=False):
        a, new_cache = self.self_attn(self.input_layernorm(x), cos, sin, cache, use_cache)
        x = x + a
        x = x + self.mlp(self.post_attention_layernorm(x))
        return x, new_cache


class Qwen3ForCausalLM(nn.Module):
    def __init__(self, config: Qwen3Config):
        super().__init__()
        self.config = config
        self.tok_emb = nn.Embedding(config.vocab_size, config.hidden_size)
        self.rope = RoPECache(config)
        self.blocks = nn.ModuleList([Qwen3Block(config) for _ in range(config.num_hidden_layers)])
        self.norm = RMSNorm(config.hidden_size, config.rms_norm_eps)
        self.lm_head = nn.Linear(config.hidden_size, config.vocab_size, bias=False)
        if config.tie_word_embeddings:
            self.lm_head.weight = self.tok_emb.weight

    def forward_hidden(self, input_ids=None, inputs_embeds=None, start_pos=0, past=None, use_cache=False):
        """返回 (hidden, new_past)。inputs_embeds 可传入外部 embedding（多模态注入视觉特征时用）。"""
        if inputs_embeds is not None:
            h = inputs_embeds
        else:
            h = self.tok_emb(input_ids)
        if h.dim() != 3:
            raise ValueError(f"输入需要 3 维 (B, T, hidden)，收到 {tuple(h.shape)}")
        T = h.size(1)
        cos, sin = self.rope.get(start_pos, T, h.device, h.dtype)
        new_past = [] if use_cache else None
        for i, block in enumerate(self.blocks):
            cache_i = past[i] if past is not None else None
            h, c = block(h, cos, sin, cache_i, use_cache)
            if use_cache:
                new_past.append(c)
        h = self.norm(h)
        return h, new_past

    def forward(self, input_ids=None, inputs_embeds=None, labels=None, start_pos=0,
                past=None, use_cache=False):
        """返回 (logits, loss, new_past)；labels=None 时 loss=None。
        past: 每层 (k, v) 的 list（推理 KV cache）；use_cache=True 时返回 new_past。
        """
        h, new_past = self.forward_hidden(input_ids, inputs_embeds, start_pos, past, use_cache)
        logits = self.lm_head(h)
        loss = None
        if labels is not None:
            # 训练用：fp32 交叉熵；序列长时注意 logits float32 缓冲 (~T*vocab*4B)
            loss = F.cross_entropy(logits.reshape(-1, logits.size(-1)).float(),
                                   labels.reshape(-1), ignore_index=-100)
        return logits, loss, new_past

    @torch.inference_mode()
    def generate(self, input_ids, max_new_tokens=32, temperature=0.0, top_k=None,
                 eos_token_id=None):
        """KV cache 自回归生成；temperature<=0 贪心解码。input_ids: (1, T) 或 (B, T)。"""
        logits, _, past = self.forward(input_ids, past=None, use_cache=True)
        out = input_ids
        pos = input_ids.size(1)
        for _ in range(max_new_tokens):
            step = logits[:, -1, :].float()
            if temperature is not None and temperature > 0:
                step = step / temperature
                if top_k is not None:
                    v, _ = torch.topk(step, min(top_k, step.size(-1)))
                    step[step < v[:, [-1]]] = float("-inf")
                probs = F.softmax(step, dim=-1)
                nxt = torch.multinomial(probs, num_samples=1)
            else:
                nxt = step.argmax(dim=-1, keepdim=True)
            out = torch.cat([out, nxt], dim=1)
            if eos_token_id is not None and int(nxt[0, 0]) == eos_token_id:
                break
            if out.size(1) >= self.config.max_position_embeddings:
                break
            logits, _, past = self.forward(nxt, start_pos=pos, past=past, use_cache=True)
            pos += 1
        return out


# ===== 权重加载 =====

def convert_hf_state_dict(sd):
    """官方 safetensors key → 本实现命名：
    model.embed_tokens.weight -> tok_emb.weight
    model.layers.{i}.xxx      -> blocks.{i}.xxx
    model.norm.weight         -> norm.weight
    lm_head.weight            -> lm_head.weight（Qwen3-0.6B tie_word_embeddings=True 时文件里没有，用 tok_emb 补）
    """
    out = {}
    for k, v in sd.items():
        if k == "model.embed_tokens.weight":
            out["tok_emb.weight"] = v
        elif k == "model.norm.weight":
            out["norm.weight"] = v
        elif k == "lm_head.weight":
            out["lm_head.weight"] = v
        elif k.startswith("model.layers."):
            idx, _, tail = k[len("model.layers."):].partition(".")
            out[f"blocks.{idx}.{tail}"] = v
        else:
            raise KeyError(f"未知权重 key: {k}")
    return out


def load_qwen3(ckpt_dir, device=None, dtype=None):
    """从本地目录加载 Qwen3-0.6B-Base（目录下需有 config.json + model.safetensors）。
    device: None 时自动选 npu:0 / cuda:0 / cpu；dtype: None 时 CPU 用 fp32、加速卡用 bf16。
    """
    device = pick_device(device) if not isinstance(device, torch.device) else device
    if dtype is None:
        dtype = torch.float32 if device.type == "cpu" else torch.bfloat16
    config = Qwen3Config.from_json(os.path.join(ckpt_dir, "config.json"))
    model = Qwen3ForCausalLM(config)
    st_path = os.path.join(ckpt_dir, "model.safetensors")
    if os.path.isfile(st_path):
        from safetensors import safe_open
        sd = {}
        with safe_open(st_path, framework="pt") as f:
            for k in f.keys():
                sd[k] = f.get_tensor(k)
    else:
        single = os.path.join(ckpt_dir, "pytorch_model.bin")
        if not os.path.isfile(single):
            raise FileNotFoundError(f"{ckpt_dir} 下找不到 model.safetensors 或 pytorch_model.bin")
        sd = torch.load(single, map_location="cpu", weights_only=True)
    sd = convert_hf_state_dict(sd)
    if config.tie_word_embeddings and "lm_head.weight" not in sd:
        sd["lm_head.weight"] = sd["tok_emb.weight"]
    missing, unexpected = model.load_state_dict(sd, strict=False)
    if missing or unexpected:
        raise RuntimeError(f"权重加载不匹配：missing={missing} unexpected={unexpected}")
    model.to(device=device, dtype=dtype)
    model.rope.float()   # RoPE cos/sin 缓存保持 fp32（get() 时再按输入 dtype 转换）
    return model.eval()


def load_tokenizer(ckpt_dir):
    """用 tokenizers 直接读目录里的 tokenizer.json（不依赖 transformers）。"""
    from tokenizers import Tokenizer
    return Tokenizer.from_file(os.path.join(ckpt_dir, "tokenizer.json"))


if __name__ == "__main__":
    # python qwen3.py --model-dir ./Qwen3-0.6B-Base --prompt "人工智能正在深刻改变" --max-new-tokens 32
    # python check_vs_transformers.py --model-dir ./Qwen3-0.6B-Base 
    import argparse
    ap = argparse.ArgumentParser(description="Qwen3-0.6B-Base 独立实现：续写测试")
    ap.add_argument("--model-dir", required=True, help="含 config.json / model.safetensors / tokenizer.json 的本地目录")
    ap.add_argument("--prompt", default="人工智能正在深刻改变")
    ap.add_argument("--max-new-tokens", type=int, default=32)
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--top-k", type=int, default=50)
    ap.add_argument("--device", default=None)
    args = ap.parse_args()
    dev = pick_device(args.device)
    model = load_qwen3(args.model_dir, device=dev)
    tok = load_tokenizer(args.model_dir)
    ids = tok.encode(args.prompt, add_special_tokens=False).ids
    x = torch.tensor([ids], dtype=torch.long, device=dev)
    out = model.generate(x, max_new_tokens=args.max_new_tokens,
                         temperature=args.temperature, top_k=args.top_k)
    print(tok.decode(out[0].tolist()))
