"""加载 Adelie-base 的 ckpt 做推理（中英文都可以直接续写）。

用法：
    python infer.py --ckpt ckpt.pt --prompt "深度学习是"            # 单条
    python infer.py --ckpt ckpt.pt                                  # 交互模式
    python infer.py --ckpt ckpt.pt --prompt "Once upon a time" --max-new-tokens 200

ckpt 就是 train.py 存的那个 dict（step/model/optimizer/config/...），也兼容裸 state_dict。
分词器必须和数据、训练时一致，默认 01-ai/Yi-6B。
"""

import argparse

import torch
import torch.nn.functional as F
from transformers import AutoTokenizer

from model import Adelie, AdelieConfig


def strip_prefixes(sd):
    """剥掉 DDP / torch.compile 留下的前缀。"""
    for p in ("module.", "_orig_mod."):
        if sd and all(k.startswith(p) for k in sd):
            sd = {k[len(p):]: v for k, v in sd.items()}
    return sd


def load_checkpoint(path):
    ck = torch.load(path, map_location="cpu", weights_only=True)
    if isinstance(ck, dict) and "model" in ck:
        return strip_prefixes(ck["model"]), ck.get("config"), ck.get("step")
    return strip_prefixes(ck), None, None


def build_config(ckpt_cfg, vocab_size):
    cfg = AdelieConfig()
    if ckpt_cfg:
        for k, v in ckpt_cfg.items():
            setattr(cfg, k, v)
    else:
        cfg.vocab_size = vocab_size
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", default="ckpt.pt")
    ap.add_argument("--tokenizer", default="01-ai/Yi-6B")
    ap.add_argument("--prompt", nargs="*", help="不传则进交互模式")
    ap.add_argument("--max-new-tokens", type=int, default=100)
    ap.add_argument("--temperature", type=float, default=0.8)
    ap.add_argument("--top-k", type=int, default=50)
    ap.add_argument("--top-p", type=float, default=0.95)
    ap.add_argument("--repetition-penalty", type=float, default=1.1)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if device == "cuda" else torch.float32

    tokenizer = AutoTokenizer.from_pretrained(args.tokenizer)
    eot = tokenizer.eos_token_id

    state, ckpt_cfg, step = load_checkpoint(args.ckpt)
    cfg = build_config(ckpt_cfg, vocab_size=(len(tokenizer) + 63) // 64 * 64)
    model = Adelie(cfg)
    missing, unexpected = model.load_state_dict(state, strict=False)
    if unexpected:
        raise RuntimeError(f"ckpt 里多出 {len(unexpected)} 个权重，和模型结构不一致：{unexpected[:5]}")
    if missing:
        print(f"注意：{len(missing)} 个权重没在 ckpt 里，前 5 个 {missing[:5]}")

    model.to(device, dtype=dtype).eval()
    if step is not None:
        print(f"已加载 {args.ckpt}（step={step}，vocab={cfg.vocab_size}，block_size={cfg.block_size}）")

    @torch.no_grad()
    def generate(prompt, max_new_tokens=None):
        max_new_tokens = max_new_tokens or args.max_new_tokens
        ids = tokenizer(prompt, add_special_tokens=False)["input_ids"]
        if not ids:
            ids = [eot]
        idx = torch.tensor([ids], dtype=torch.long, device=device)
        # 位置编码只有 block_size 个，留够新生成的长度，其余从左边截掉
        keep = max(1, cfg.block_size - max_new_tokens)
        idx = idx[:, -keep:]

        for _ in range(max_new_tokens):
            logits = model(idx[:, -cfg.block_size:])[0][:, -1, :].float()

            # 重复惩罚：已经出现过的 token 统一压低
            if args.repetition_penalty != 1.0:
                score = torch.gather(logits, 1, idx)
                score = torch.where(score < 0, score * args.repetition_penalty,
                                    score / args.repetition_penalty)
                logits.scatter_(1, idx, score)

            logits = logits / max(args.temperature, 1e-5)

            if args.top_k and args.top_k > 0:
                k = min(args.top_k, logits.size(-1))
                kth = torch.topk(logits, k, dim=-1).values[:, -1:]
                logits = logits.masked_fill(logits < kth, float("-inf"))

            if args.top_p and args.top_p < 1.0:
                sorted_logits, sorted_idx = torch.sort(logits, descending=True, dim=-1)
                probs = F.softmax(sorted_logits, dim=-1)
                remove = probs.cumsum(dim=-1) - probs > args.top_p
                sorted_logits = sorted_logits.masked_fill(remove, float("-inf"))
                logits = torch.full_like(logits, float("-inf")).scatter(1, sorted_idx, sorted_logits)

            probs = F.softmax(logits, dim=-1)
            nxt = torch.multinomial(probs, num_samples=1)
            if eot is not None and nxt.item() == eot:
                break
            idx = torch.cat([idx, nxt], dim=1)

        return tokenizer.decode(idx[0].tolist()[len(ids):], skip_special_tokens=True)

    torch.manual_seed(args.seed)
    if args.prompt:
        print(generate(" ".join(args.prompt)))
        return

    print("输入文本回车生成，Ctrl-D 退出")
    while True:
        try:
            prompt = input("用户：")
        except (EOFError, KeyboardInterrupt):
            break
        if not prompt.strip():
            continue
        print("模型：", generate(prompt))


if __name__ == "__main__":
    main()
