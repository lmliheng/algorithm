# Qwen3-0.6B-Base 独立实现（剥离 transformers）

从 `transformers` 的 `Qwen3ForCausalLM` 剥离出来的单文件实现，只依赖 `torch`（NPU/CPU）、`safetensors`、`tokenizers`。
权重直接读官方 `model.safetensors`，用于后续视觉编码器融合（外挂 ViT + projector）的实验底座。

## 文件

- `qwen3.py`：模型定义（RMSNorm / RoPE / GQA + QK-Norm 注意力 / SwiGLU / Block / `Qwen3ForCausalLM`）、官方权重加载 `load_qwen3()`、tokenizer 加载 `load_tokenizer()`、`generate()`（KV cache 贪心/采样）。
- `check_vs_transformers.py`：与官方 transformers 的数值对照（logits、cache-vs-full、贪心生成）。
- `README.md`：本文件。

## 结构（来自官方 config.json）

| 项 | 值 |
|---|---|
| hidden_size / layers | 1024 / 28 |
| attention | 16 q 头 / 8 kv 头（GQA），head_dim 128，`q_norm`/`k_norm` 为 head_dim 上的 RMSNorm（在 RoPE 之前） |
| MLP | SwiGLU，intermediate_size 3072 |
| vocab / 词表 | 151936，`tie_word_embeddings=True`（lm_head 复用 embed_tokens） |
| RoPE | theta 1e6，max_position_embeddings 32768 |
| RMSNorm eps | 1e-6 |

权重 key 映射：`model.embed_tokens.weight` → `tok_emb.weight`；`model.layers.{i}.*` → `blocks.{i}.*`；
`model.norm.weight` → `norm.weight`；`lm_head.weight` 在 tie 时用 `tok_emb.weight` 补上。

## 用法

```python
import torch
from qwen3 import load_qwen3, load_tokenizer, pick_device

dev = pick_device("npu:0")          # 不写则自动 npu/cuda/cpu；CPU 用 fp32，加速卡用 bf16
model = load_qwen3("/path/to/Qwen3-0.6B-Base", device=dev)   # 含 config.json + model.safetensors
tok = load_tokenizer("/path/to/Qwen3-0.6B-Base")             # tokenizer.json

ids = tok.encode("人工智能正在深刻改变", add_special_tokens=False).ids
x = torch.tensor([ids], dtype=torch.long, device=dev)
out = model.generate(x, max_new_tokens=32, temperature=0.0)
print(tok.decode(out[0].tolist()))
```

命令行也带了一个续写测试：

```bash
python qwen3.py --model-dir /path/to/Qwen3-0.6B-Base --device npu:0 \
  --prompt "人工智能正在深刻改变" --max-new-tokens 32
```

## 训练用接口

```python
# 前向：labels 给 -100 忽略的 token；logits 形状 (B,T,151936)
logits, loss, _ = model(input_ids, labels=labels)
loss.backward()
```

- 训练时建议在加速卡上用 `torch.autocast("npu", dtype=torch.bfloat16)`（与 `adelie2.py` 一致），或把模型加载成 bf16；AdamW 等照常。
- `forward(..., inputs_embeds=...)` 支持直接传外部 embedding（多模态注入视觉特征用：把 `<image>` 占位 token 的 embedding 换成 projector 输出再拼进序列）。
- 全序列 CE 的 fp32 缓冲约 `T × 151936 × 4` 字节（T=2048 时约 1.2GB）；长序列训练可自己改成 `adelie2.py` 里那种分块 CE。

## 验证

```bash
# CPU 上（需要先 pip install transformers safetensors，且本地有 Qwen3-0.6B-Base 权重）
python check_vs_transformers.py --model-dir /path/to/Qwen3-0.6B-Base
```

三项全过（logits max_diff < 1e-4、cache-vs-full 一致、贪心 16 token 完全一致）说明实现与官方等价。
