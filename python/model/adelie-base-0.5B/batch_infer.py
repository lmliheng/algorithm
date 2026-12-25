#!/usr/bin/env python3
"""批量推理：读取问题集 JSON，逐条用 SFT ChatML 模板生成并保存结果。

用法：
    python batch_infer.py --ckpt sft_ckpt.pt --questions questions.json --out results.jsonl --device npu:0

默认 temperature=0 贪心解码（结果可复现、适合对比不同 checkpoint）；要采样可以传 --temperature 0.8。
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import torch  # noqa: E402
import adelie  # noqa: E402


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="Adelie SFT 批量推理")
    parser.add_argument("--ckpt", default="sft_ckpt.pt", help="SFT checkpoint")
    parser.add_argument("--questions", default=os.path.join(here, "questions.json"),
                        help='问题集 JSON，格式 [{"cat": "...", "q": "..."}]')
    parser.add_argument("--out", default="results.jsonl", help="输出 JSONL")
    parser.add_argument("--device", default=None,
                        help="npu / npu:0 / cuda:0 / mps / cpu；不写自动检查")
    parser.add_argument("--max-new-tokens", type=int, default=128)
    parser.add_argument("--temperature", type=float, default=0.0,
                        help="0 或负数=贪心解码（默认，可复现）；>0 采样")
    parser.add_argument("--top-k", type=int, default=50)
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 题（0=全部）")
    args = parser.parse_args()

    with open(args.questions, encoding="utf-8") as f:
        questions = json.load(f)
    if args.limit > 0:
        questions = questions[:args.limit]

    model, config, device = adelie._load_sft_model(args.ckpt, args.device)
    tk = adelie._load_tokenizer()
    im_start = adelie._tok_id(tk, adelie.IM_START)
    im_end = adelie._tok_id(tk, adelie.IM_END)
    nl = tk.encode("\n", add_special_tokens=False).ids[0]
    max_prompt = max(1, config.T - args.max_new_tokens)   # 给生成留出位置

    out_dir = os.path.dirname(os.path.abspath(args.out))
    os.makedirs(out_dir, exist_ok=True)
    n = len(questions)
    print(f"批量推理 {n} 题 | ckpt={args.ckpt} | device={device} | "
          f"temperature={args.temperature} | max_new_tokens={args.max_new_tokens}", flush=True)
    with open(args.out, "w", encoding="utf-8") as out_f:
        try:
            for i, item in enumerate(questions, 1):
                q = item["q"]
                cat = item.get("cat", "")
                prompt_ids = ([im_start] + tk.encode("user\n" + q, add_special_tokens=False).ids
                              + [im_end, nl, im_start]
                              + tk.encode("assistant\n", add_special_tokens=False).ids)
                if len(prompt_ids) > max_prompt:
                    prompt_ids = prompt_ids[-max_prompt:]
                idx = torch.tensor([prompt_ids], dtype=torch.long, device=device)
                t0 = time.time()
                out = model.generate(idx, args.max_new_tokens, temperature=args.temperature,
                                     top_k=args.top_k, stop_id=im_end)[0]
                out = out[len(prompt_ids):].tolist()
                if im_end in out:
                    out = out[:out.index(im_end)]
                reply = tk.decode(out, skip_special_tokens=True).strip()
                elapsed = round(time.time() - t0, 2)
                rec = {"i": i, "cat": cat, "q": q, "reply": reply,
                       "prompt_tokens": len(prompt_ids), "gen_tokens": len(out),
                       "elapsed_s": elapsed}
                out_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                out_f.flush()
                shown = reply.replace("\n", "\n      ")
                print(f"[{i:02d}/{n}] ({cat}) {q!r}\n      -> {shown}  ({elapsed}s)", flush=True)
        except KeyboardInterrupt:
            print("\n已中断，跑完的结果已写入", args.out)
    print(f"完成，结果已保存到 {args.out}")


if __name__ == "__main__":
    main()
