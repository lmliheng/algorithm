"""把 train.py 存的 ckpt 打包成 Hugging Face 可加载的模型目录，可选直接上传。

做了什么：
  1. 读 ckpt（weights_only=True），剥掉 DDP / torch.compile 的前缀
  2. 用 ckpt 里记的 config 还原 Adelie，严格加载权重（键不对就报错）
  3. save_pretrained：safetensors 权重（bf16）+ config.json（带 auto_map）
  4. 连同分词器、modeling_adelie.py、README.md 一起写进 out-dir

用法：
  python publish_hf.py --ckpt ckpt.pt                       # 只打包到本地目录
  python publish_hf.py --ckpt ckpt.pt --repo-id lmliheng/adelie-base-135m-zh --upload

上传读环境变量 HF_TOKEN（vault 里的那个），不需要写进命令。
"""

import argparse
import os
import shutil

import torch
from huggingface_hub import HfApi
from transformers import AutoTokenizer

from modeling_adelie import Adelie, AdelieConfig

PREFIXES = ("module.", "_orig_mod.")


def strip_prefixes(sd):
    changed = True
    while changed:
        changed = False
        for p in PREFIXES:
            if sd and all(k.startswith(p) for k in sd):
                sd = {k[len(p):]: v for k, v in sd.items()}
                changed = True
    return sd


def load_state(path):
    ck = torch.load(path, map_location="cpu", weights_only=True)
    if isinstance(ck, dict) and "model" in ck:
        return strip_prefixes(ck["model"]), ck.get("config"), ck
    return strip_prefixes(ck), None, {}


def readme(name, cfg, meta, repo_id):
    tok_name = meta.get("tokenizer") or "01-ai/Yi-6B"
    step = meta.get("step")
    tokens = meta.get("tokens_seen")
    tok_line = f"- 训练 token：{tokens/1e9:.2f}B" if tokens else ""
    step_line = f"- 训练步数：{step}" if step is not None else ""
    return f"""---
license: apache-2.0
language:
- zh
- en
library_name: transformers
pipeline_tag: text-generation
tags:
- gpt2
- from-scratch
- pretrained-from-scratch
- chinese
---

# {name}

从零预训练的 135M 中英双语 GPT（GPT-2 结构），中文为主。base 模型，只会续写，没做指令微调。

## 规格

| 项 | 值 |
|---|---|
| 参数量 | 134.9M（embedding 与 lm_head 权重绑定） |
| 层数 / 头数 / 维度 | {cfg.n_layers} / {cfg.n_head} / {cfg.n_embd} |
| 上下文长度 | {cfg.block_size} |
| 词表 | {cfg.vocab_size}（{tok_name} 分词器，{cfg.vocab_size-8} 词 + 补位） |
| 训练数据 | 中文 75% / 英文 25%，中文来源 chinese-c4 + chinese-fineweb-edu |
{step_line}
{tok_line}
| 训练硬件 | 单卡 / 多卡 torchrun，bf16 |

## 用法

需要 `trust_remote_code=True`：模型结构是本仓库的 `modeling_adelie.py`，不是 HF 内置架构。

```python
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

repo = "{repo_id or name}"
tok = AutoTokenizer.from_pretrained(repo, trust_remote_code=True)
model = AutoModelForCausalLM.from_pretrained(
    repo, trust_remote_code=True).to(torch.bfloat16).eval().cuda()

ids = tok("人工智能的未来", return_tensors="pt").input_ids.cuda()
with torch.no_grad():
    out = model.generate(ids, max_new_tokens=100, do_sample=True,
                         temperature=0.8, top_k=50, top_p=0.95,
                         repetition_penalty=1.1, eos_token_id=tok.eos_token_id)
print(tok.decode(out[0], skip_special_tokens=True))
```

权重名与训练代码一致（`transformer.wte` / `transformer.h.*` / `lm_head`），
也可以用仓库里的 `infer.py --ckpt` 直接读训练 ckpt。

## 局限

- 只有预训练目标（下一 token 预测），不听话、不会回答问题，要指令能力得再做 SFT。
- 训练数据是网页语料，事实性、时效性都不可靠，别当知识库用。
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", default="ckpt.pt")
    ap.add_argument("--tokenizer", default=None, help="默认用 ckpt 里记的，没有就用 01-ai/Yi-6B")
    ap.add_argument("--out-dir", default=None, help="默认 hf_release/<repo 名>")
    ap.add_argument("--repo-id", default=None)
    ap.add_argument("--name", default="adelie-base-135m-zh")
    ap.add_argument("--dtype", choices=["bf16", "fp32"], default="bf16")
    ap.add_argument("--upload", action="store_true", help="打包完上传到 HF（需要 HF_TOKEN）")
    args = ap.parse_args()

    state, raw_cfg, meta = load_state(args.ckpt)
    print(f"读入 {args.ckpt}：{len(state)} 个张量，step={meta.get('step')}，"
          f"tokens_seen={meta.get('tokens_seen')}")
    if raw_cfg is None:
        raise SystemExit("ckpt 里没有 config，无法确定模型结构；请用 train.py 正常存的 ckpt")

    cfg = AdelieConfig(**raw_cfg)
    cfg.auto_map = {
        "AutoConfig": "modeling_adelie.AdelieConfig",
        "AutoModelForCausalLM": "modeling_adelie.Adelie",
    }
    cfg.architectures = ["Adelie"]
    cfg.tie_word_embeddings = True
    dtype = torch.bfloat16 if args.dtype == "bf16" else torch.float32
    cfg.torch_dtype = "bfloat16" if args.dtype == "bf16" else "float32"

    model = Adelie(cfg)
    missing, unexpected = model.load_state_dict(state, strict=False)
    if unexpected:
        raise SystemExit(f"ckpt 里有 {len(unexpected)} 个模型没有的权重：{unexpected[:5]}")
    # 权重绑定：ckpt 里 lm_head.weight 与 wte 是同一份，加载后缺的那一个可以忽略
    missing = [m for m in missing if m != "lm_head.weight"]
    if missing:
        raise SystemExit(f"ckpt 缺 {len(missing)} 个权重：{missing[:5]}")
    model.tie_weights()
    model = model.to(dtype).eval()
    print(f"参数量 {sum(p.numel() for p in model.parameters())/1e6:.1f}M，dtype={dtype}")

    out = args.out_dir or os.path.join("hf_release", args.name)
    os.makedirs(out, exist_ok=True)
    model.save_pretrained(out, safe_serialization=True)
    print(f"已写 {out}/model.safetensors、config.json")

    tok_name = args.tokenizer or meta.get("tokenizer") or "01-ai/Yi-6B"
    tok = AutoTokenizer.from_pretrained(tok_name)
    assert len(tok) <= cfg.vocab_size, f"分词器 {len(tok)} 词 > 模型词表 {cfg.vocab_size}"
    tok.save_pretrained(out)
    print(f"已写分词器文件（{tok_name}，{len(tok)} 词）")

    shutil.copy(os.path.join(os.path.dirname(os.path.abspath(__file__)), "modeling_adelie.py"), out)
    with open(os.path.join(out, "README.md"), "w") as f:
        f.write(readme(args.name, cfg, meta, args.repo_id))
    print("已写 modeling_adelie.py、README.md")

    # 打包结果自检：能被 AutoModel 认出来
    from transformers import AutoModelForCausalLM
    m2 = AutoModelForCausalLM.from_pretrained(out, trust_remote_code=True).to(dtype)
    assert sum(p.numel() for p in m2.parameters()) == sum(p.numel() for p in model.parameters())
    print("自检通过：AutoModelForCausalLM 能加载这个目录")

    size = sum(os.path.getsize(os.path.join(out, f)) for f in os.listdir(out)
               if os.path.isfile(os.path.join(out, f)))
    print(f"目录总大小 {size/1e6:.0f} MB")

    if not args.upload:
        print(f"\n只打包没上传。要上传加：--repo-id <user/{args.name}> --upload")
        return
    if not args.repo_id:
        raise SystemExit("--upload 需要 --repo-id")

    api = HfApi()
    url = api.create_repo(args.repo_id, repo_type="model", exist_ok=True)
    print(f"仓库 {url}")
    api.upload_folder(folder_path=out, repo_id=args.repo_id, repo_type="model",
                      commit_message=f"upload {args.name} step={meta.get('step')}")
    print(f"已上传：https://huggingface.co/{args.repo_id}")


if __name__ == "__main__":
    main()
