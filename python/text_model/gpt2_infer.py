# GPT-2 (124M) 推理 / 采样脚本
#
# 用法：
#   python gpt2_infer.py --ckpt train/gpt2_124m_step6000.safetensors --prompt "Once upon a time" --max_new_tokens 200
#   python gpt2_infer.py --ckpt train/gpt2_124m_step6000.safetensors   # 不给 prompt 就进交互模式
#

import argparse
import contextlib
import math

import torch
import torch.nn as nn
from torch.nn import functional as F


# ================= 与 gpt2_train_product.py 完全一致的模型定义 =================

class CausalSelfAttention(nn.Module):
    def __init__(self, config):
        super().__init__()
        assert config.n_embd % config.n_head == 0
        self.c_attn = nn.Linear(config.n_embd, 3 * config.n_embd)
        self.c_proj = nn.Linear(config.n_embd, config.n_embd)
        self.c_proj.scale_flag = True
        self.n_head = config.n_head
        self.n_embd = config.n_embd
        self.register_buffer("bias", torch.tril(torch.ones(config.block_size, config.block_size))
                                     .view(1, 1, config.block_size, config.block_size))

    def forward(self, x):
        B, T, C = x.size()
        qkv = self.c_attn(x)
        q, k, v = qkv.split(self.n_embd, dim=2)
        k = k.view(B, T, self.n_head, C // self.n_head).transpose(1, 2)
        q = q.view(B, T, self.n_head, C // self.n_head).transpose(1, 2)
        v = v.view(B, T, self.n_head, C // self.n_head).transpose(1, 2)
        att = (q @ k.transpose(-2, -1)) * (1.0 / math.sqrt(k.size(-1)))
        att = att.masked_fill(self.bias[:, :, :T, :T] == 0, float('-inf'))
        att = F.softmax(att, dim=-1)
        y = att @ v
        y = y.transpose(1, 2).contiguous().view(B, T, C)
        return self.c_proj(y)


class FeedFoward(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.c_fc = nn.Linear(config.n_embd, config.n_embd * 4)
        self.gelu = nn.GELU(approximate="tanh")
        self.c_proj = nn.Linear(config.n_embd * 4, config.n_embd)
        self.c_proj.scale_flag = True

    def forward(self, x):
        return self.c_proj(self.gelu(self.c_fc(x)))


class Block(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.ln_1 = nn.LayerNorm(config.n_embd)
        self.ln_2 = nn.LayerNorm(config.n_embd)
        self.attention = CausalSelfAttention(config)
        self.mlp = FeedFoward(config)

    def forward(self, x):
        x = x + self.attention(self.ln_1(x))
        x = x + self.mlp(self.ln_2(x))
        return x


class GPTconfig:
    def __init__(self):
        self.block_size = 1024
        self.vocab_size = 50257
        self.n_layers = 12
        self.n_head = 12
        self.n_embd = 768

    def __repr__(self):
        args = ", ".join(f"{k}={v}" for k, v in self.__dict__.items())
        return f"{self.__class__.__name__}({args})"


class GPT(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.config = config
        self.lm_head = nn.Linear(config.n_embd, config.vocab_size, bias=False)
        self.transformer = nn.ModuleDict(dict(
            wte=nn.Embedding(config.vocab_size, config.n_embd),
            wpe=nn.Embedding(config.block_size, config.n_embd),
            h=nn.ModuleList([Block(config) for _ in range(config.n_layers)]),
            ln_f=nn.LayerNorm(config.n_embd)
        ))
        self.lm_head.weight = self.transformer.wte.weight   # 权重绑定

    def forward(self, idx, target=None):
        B, T = idx.shape
        assert T <= self.config.block_size, f'connot forward sequence of length {T}'
        pos = torch.arange(0, T, dtype=torch.long, device=idx.device)
        x = self.transformer.wte(idx) + self.transformer.wpe(pos)
        for block in self.transformer.h:
            x = block(x)
        x = self.transformer.ln_f(x)
        logits = self.lm_head(x)
        loss = None
        if target is not None:
            loss = F.cross_entropy(logits.view(-1, logits.size(-1)), target.view(-1))
        return logits, loss


# ================= 读取检查点 =================

PREFIXES = ("module.", "_orig_mod.")
def _strip_prefixes(key):
    """去掉 DDP 的 module. 和 torch.compile 的 _orig_mod. —— 存的时候如果没剥，这里补上"""
    changed = True
    while changed:
        changed = False
        for p in PREFIXES:
            if key.startswith(p):
                key = key[len(p):]
                changed = True
    return key
def load_checkpoint(path):
    """兼容三种产物：
       {'step':.., 'model':state_dict, ...}   —— 滚动检查点
       {'step':.., 'model_state_dict':..}     —— 早期脚本
       裸 state_dict / safetensors
       返回 (state_dict, meta)
    """
    if path.endswith(".safetensors"):
        from safetensors.torch import load_file
        sd, meta = load_file(path), {}
    else:
        try:
            ckpt = torch.load(path, map_location="cpu", weights_only=False)
        except RuntimeError as e:
            raise SystemExit(
                f"检查点读不出来：{e}\n"
                f"如果报的是 'failed finding central directory'，说明文件没传完整（被截断），"
                f"重新上传一次；正常 124M 的权重约 500 MB（带优化器约 1.5 GB）。"
            )
        if isinstance(ckpt, dict) and ("model" in ckpt or "model_state_dict" in ckpt):
            sd = ckpt.get("model") or ckpt["model_state_dict"]
            meta = {k: v for k, v in ckpt.items()
                    if k not in ("model", "model_state_dict", "optimizer", "optimizer_state_dict")}
        else:
            sd, meta = ckpt, {}

    sd = {_strip_prefixes(k): v for k, v in sd.items()}
    return sd, meta


def config_from_state_dict(sd):
    """从张量形状反推结构，这样不用把 config 一起存进检查点"""
    wte = sd["transformer.wte.weight"]      # (vocab, n_embd)
    wpe = sd["transformer.wpe.weight"]      # (block_size, n_embd)
    cfg = GPTconfig()
    cfg.vocab_size, cfg.n_embd = wte.shape[0], wte.shape[1]
    cfg.block_size = wpe.shape[0]
    cfg.n_layers = 1 + max(int(k.split(".")[2]) for k in sd if k.startswith("transformer.h."))
    cfg.n_head = cfg.n_embd // 64           # GPT-2 惯例：head 维 64，768/64=12，与训练脚本一致
    assert cfg.n_embd % cfg.n_head == 0, f"n_embd={cfg.n_embd} 不能被 n_head={cfg.n_head} 整除"
    return cfg


def build_model(sd, device, n_head=None):
    cfg = config_from_state_dict(sd)
    if n_head:
        cfg.n_head = n_head
    model = GPT(cfg)
    missing, unexpected = model.load_state_dict(sd, strict=False)
    # 权重绑定后 lm_head.weight 和 transformer.wte.weight 是同一块内存：
    # safetensors 版本里少了 lm_head.weight 是正常的，strict=False 让它从 wte 共享过来
    missing = [k for k in missing if k != "lm_head.weight"]
    if missing or unexpected:
        raise SystemExit(f"权重对不上：缺 {missing[:5]}，多 {unexpected[:5]}（共 {len(missing)}/{len(unexpected)}）")
    assert model.lm_head.weight is model.transformer.wte.weight, "权重绑定失效"
    model.to(device)
    return model, cfg


# ================= 采样 =================

@torch.no_grad()
def generate(model, idx, max_new_tokens, block_size,
             temperature=0.8, top_k=200, top_p=0.95, device="cpu", use_bf16=False):
    model.eval()
    for _ in range(max_new_tokens):
        idx_cond = idx[:, -block_size:]            # 超长就截掉最左边，位置编码只到 block_size
        ctx = torch.autocast(device_type=device, dtype=torch.bfloat16) if use_bf16 else contextlib.nullcontext()
        with ctx:
            logits, _ = model(idx_cond)
        logits = logits[:, -1, :].float() / max(temperature, 1e-5)

        if top_k is not None and top_k > 0:
            v, _ = torch.topk(logits, min(top_k, logits.size(-1)))
            logits[logits < v[:, [-1]]] = -float("inf")

        probs = F.softmax(logits, dim=-1)
        if top_p is not None and 0 < top_p < 1.0:  # nucleus：只留累计概率到 top_p 的候选
            sp, si = torch.sort(probs, dim=-1, descending=True)
            cum = torch.cumsum(sp, dim=-1)
            sp[cum - sp > top_p] = 0.0
            sp = sp / sp.sum(dim=-1, keepdim=True)
            next_id = si.gather(-1, torch.multinomial(sp, num_samples=1))
        else:
            next_id = torch.multinomial(probs, num_samples=1)

        idx = torch.cat([idx, next_id], dim=1)
    return idx


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", default="train/gpt2_124m_step6000.safetensors")
    ap.add_argument("--prompt", default=None, help="不给就进交互模式")
    ap.add_argument("--max_new_tokens", type=int, default=200)
    ap.add_argument("--temperature", type=float, default=0.8)
    ap.add_argument("--top_k", type=int, default=200)
    ap.add_argument("--top_p", type=float, default=0.95)
    ap.add_argument("--seed", type=int, default=1337)
    ap.add_argument("--n_head", type=int, default=None, help="默认 n_embd//64，一般不用改")
    ap.add_argument("--device", default=None)
    args = ap.parse_args()

    device = args.device or ("cuda" if torch.cuda.is_available() else "cpu")
    torch.manual_seed(args.seed)

    sd, meta = load_checkpoint(args.ckpt)
    model, cfg = build_model(sd, device, args.n_head)
    n_params = sum(p.numel() for p in model.parameters())
    print(f"检查点: {args.ckpt}")
    print(f"  step={meta.get('step')} loss={meta.get('loss')} 参数={n_params:,} | {cfg}")
    print(f"  device={device}")

    import tiktoken
    enc = tiktoken.get_encoding("gpt2")
    use_bf16 = device.startswith("cuda")

    def run(prompt):
        ids = enc.encode_ordinary(prompt)          # encode_ordinary：普通文本，不识别 <|endoftext|>
        idx = torch.tensor([ids], dtype=torch.long, device=device)
        out = generate(model, idx, args.max_new_tokens, cfg.block_size,
                       temperature=args.temperature, top_k=args.top_k, top_p=args.top_p,
                       device=device, use_bf16=use_bf16)
        text = enc.decode(out[0].tolist())
        print(f"\n>>> prompt: {prompt!r}\n{text}\n")

    if args.prompt is not None:
        run(args.prompt)
    else:
        print("交互模式，输入提示词回车生成（空行退出）")
        while True:
            try:
                p = input(">>> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not p:
                break
            run(p)


if __name__ == "__main__":
    main()
