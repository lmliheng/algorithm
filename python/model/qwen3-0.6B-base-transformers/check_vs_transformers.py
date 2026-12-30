"""数值对照：本实现 qwen3.py vs 官方 transformers 的 Qwen3（CPU fp32）。

用法：
    python check_vs_transformers.py --model-dir /path/to/Qwen3-0.6B-Base

检查三项：
  1. 同一输入的 logits 最大误差 < tol
  2. 本实现 KV cache 逐步前向 == 整段前向
  3. 贪心生成 16 个 token 与「每步用 transformers 整段重算」的贪心结果完全一致
"""
import argparse
import os
import sys

import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qwen3 import load_qwen3  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--seq-len", type=int, default=64)
    ap.add_argument("--prompt-len", type=int, default=8)
    ap.add_argument("--gen-len", type=int, default=16)
    ap.add_argument("--tol", type=float, default=1e-4)
    args = ap.parse_args()

    from transformers import Qwen3ForCausalLM
    hf = Qwen3ForCausalLM.from_pretrained(args.model_dir, dtype=torch.float32)
    hf.eval()
    ours = load_qwen3(args.model_dir, device="cpu", dtype=torch.float32)

    torch.manual_seed(0)
    ids = torch.randint(0, 1000, (1, args.seq_len))

    # 1) logits 对照
    with torch.no_grad():
        hf_logits = hf(ids).logits
        our_logits, _, _ = ours(ids)
    max_diff = (hf_logits - our_logits).abs().max().item()
    mean_diff = (hf_logits - our_logits).abs().mean().item()
    print(f"[1] logits max_diff={max_diff:.3e} mean_diff={mean_diff:.3e} (tol={args.tol})")
    assert max_diff < args.tol, "logits 不匹配"

    # 2) 本实现 cache vs 整段
    P = args.prompt_len
    with torch.no_grad():
        logits, _, past = ours(ids[:, :P], past=None, use_cache=True)
        outs = [logits]
        pos = P
        for t in range(P, args.seq_len):
            lt, _, past = ours(ids[:, t:t + 1], start_pos=pos, past=past, use_cache=True)
            outs.append(lt)
            pos += 1
        cached = torch.cat(outs, dim=1)
    cache_diff = (cached - our_logits).abs().max().item()
    print(f"[2] cache-vs-full max_diff={cache_diff:.3e}")
    assert cache_diff < args.tol, "KV cache 与整段前向不一致"

    # 3) 贪心生成对照（transformers 每步整段重算，规避其 cache API 版本差异）
    x = ids[:, :P].clone()
    ours_gen = ours.generate(x.clone(), max_new_tokens=args.gen_len, temperature=0.0)
    hx = x.clone()
    with torch.no_grad():
        for _ in range(args.gen_len):
            nxt = hf(hx).logits[:, -1, :].argmax(dim=-1, keepdim=True)
            hx = torch.cat([hx, nxt], dim=1)
    same = torch.equal(ours_gen, hx)
    print(f"[3] greedy 16 tokens 一致: {same}")
    print("    ours:", ours_gen[0].tolist())
    print("    hf  :", hx[0].tolist())
    assert same, "贪心生成不一致"

    print("ALL NUMERIC CHECKS PASSED")


if __name__ == "__main__":
    main()
