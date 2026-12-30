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

## 投影层参数训练

CLIP 冻结、Qwen3 冻结，只训练 VisionProjector（2 层 MLP，约 420 万参数，1024→2048→1024）。这等价于 LLaVA 的第一阶段 projector 对齐。所以：

量级参考（不是精确答案，是参照系）
设定	数据量	备注
LLaVA-1.5 / LLaVA-1.0 对齐阶段	558K / 595K 图文对，1 epoch	通用对齐的工业标准做法，2 层 MLP projector
MiniGPT-4 第一阶段	~5M	因为还训 Q-Former/ViT，吃更多
LLaVA-1.5-0.5B	558K 对齐 + 665K 指令	最接近你 0.6B 的参考
你的窄任务（6 类固定问法）	千级～万级（每类几百～几千张）	单看这题，几百张开始有信号，几千张才稳
现在的 120 张	冒烟测试	只能看 loss 降，别指望泛化
规律：projector 只有 4M 参数、两个塔冻结，数据量瓶颈在"覆盖多少视觉概念"，不在参数量。数据越多越接近饱和；窄任务（答案是固定模板、问法是 3 种）几千张就可能到平台，通用问答则要按 LLaVA 那套 10^5–10^6 级准备。

测什么指标（按你的代码都能直接算）：

验证 answer-token loss / perplexity：你 Qwen3VL.forward 本来只对 answer 算 CE（prompt 全 -100），直接取 val loss。参考：token 级随机 baseline ≈ ln(151936) ≈ 11.9 nats，起步就该明显低于这个并继续往下走。
生成准确率：用 generate(temperature=0, max_new_tokens≈10) 生成答案，和 answer 做exact match（或字符级 F1）；6 类的话随机 baseline 是 1/6 ≈ 16.7%。
混淆矩阵：猫/狗最容易混，看每类召回。
图像消融检验（最重要）：把 pixel_values 换成随机图/别的类别的图，或者把视觉 embeds 置零 → 准确率应掉到约 16.7% 或 val loss 明显变差。如果换图后准确率不变，说明模型没在"看图"，只是在学模板/先验，对齐是假的。
可选表征指标：projector 输出和 tok_emb 权重的范数/余弦对比、batch 内图文检索 R@1。