# Adelie-base：中文为主的中英双语 GPT（135M）

从零预训练一个 124M 量级、中文为主的 GPT-2 结构模型。本文是完整方案：数据、训练、续训、推理、发布 HF。
所有命令都在本目录执行。下面写成 `python`，本机对应 `/opt/jupyter/venv/bin/python`。

## 0. 一页命令

```bash
# 1) 造数据（中文 75%，4B token）——网络差就先预下载再本地分词
python fetch_raw.py --repo opencsg/chinese-fineweb-edu-v2 --out raw/zh --num 8
python fetch_raw.py --repo HuggingFaceFW/fineweb-edu --out raw/en --startswith data/CC-MAIN-2013-20 --num 2
python data.py --total-tokens 4e9 --zh-ratio 0.75 \
    --zh-parquet "raw/zh/**/*.parquet" --en-parquet "raw/en/**/*.parquet"

# 2) 训练（8 卡；单卡去掉 torchrun 前缀）
DATA_DIR=zh_en_mix torchrun --standalone --nproc_per_node=8 train.py

# 3) 断了就再跑同一条命令，自动从 ckpt.pt 续训

# 4) 推理
python infer.py --ckpt ckpt.pt --prompt "深度学习是"

# 5) 发布
HF_TOKEN=... python publish_hf.py --ckpt ckpt.pt \
    --repo-id lmliheng/adelie-base-135m-zh --upload
```

## 1. 模型规格

| 项 | 值 |
|---|---|
| 结构 | GPT-2（预 LN、GELU、权重绑定、无 bias） |
| 层数 / 头数 / 维度 | 12 / 12 / 768 |
| 上下文 | 1024 |
| 词表 | 64,000（`01-ai/Yi-6B` 分词器 63,992 词，向上对齐到 64 的倍数） |
| 参数量 | **134.9M**（默认）／**368.5M**（`N_LAYER=24 N_HEAD=16 N_EMBED=1024`） |
| 权重 | `lm_head` 与 `wte` 共享，省 49.2M（135M 配置） |

词表选 Yi-6B 的原因：中英都覆盖、词表 < 65,536，分片能用 uint16（磁盘和带宽都省一半）。
换成别的分词器（如 Qwen 的 151,936）会突破 uint16 上限，必须换 dtype，不建议动。

## 2. 数据：中文为主

### 2.1 来源与规模

`data.py` 里两个源，按语言分配配额：中文 75%、英文 25%（同一语言有多个源时平分）。

| 语言 | 源 | 规模（实测） | 约合 token |
|---|---|---|---|
| 中文 | `opencsg/chinese-fineweb-edu-v2` | 625 个 parquet，1.877 亿篇，均 2145 字符 | ~229B |
| 英文 | `HuggingFaceFW/fineweb-edu`（sample-10BT） | 890 个 parquet，均 2.3 GB | 远超 10B |

单个中文 parquet 约 0.97 GB / 0.37B token，所以 3B 中文只需 8 片（约 7.8 GB）。

两个换掉的源，原因留档：

| 源 | 为什么不用 |
|---|---|
| `opencsg/chinese-fineweb-edu`（v1） | 仓库是子语料拼起来的，`IndustryCorpus/` 里是**图片**，`load_dataset` 会把它当图片数据集，读出来 text 为空 |
| `shjwudp/chinese-c4` | jsonl.zst 全量 22.9 GB，只换来 0.97B token，下载成本是 v2 的 3 倍以上 |

需要通用网页风格时可以临时挂回来（见 2.2 的 `--zh-parquet`）。

比例按需改：

```bash
python data.py --total-tokens 4e9 --zh-ratio 0.6    # 中英 6:4
python data.py --total-tokens 4e9 --zh-ratio 0.85   # 更偏中文
```

`--zh-ratio` 是**目标**，脚本最后会打印实际占比；源不够时以实际为准。

### 2.2 先生成数据（网络差时先预下载）

HF 的流式读取要先列仓库文件树，一个很长的 API 请求，在代理/镜像下容易断连卡死；
单文件下载稳得多，还能多线程跑满带宽。所以推荐的顺序是「先下 parquet，再本地分词」：

```bash
# 中文 8 片 ≈ 7.8 GB；英文 2 片 ≈ 4.6 GB（4B token 预算）
python fetch_raw.py --repo opencsg/chinese-fineweb-edu-v2 --out raw/zh --num 8
python fetch_raw.py --repo HuggingFaceFW/fineweb-edu --out raw/en \
    --startswith data/CC-MAIN-2013-20 --num 2

# 从本地 parquet 出分片（中文 75%）
python data.py --total-tokens 4e9 --zh-ratio 0.75 \
    --zh-parquet "raw/zh/**/*.parquet" --en-parquet "raw/en/**/*.parquet"
```

网络好的机器可以省略 fetch_raw，直接用 HF 流式：

```bash
python data.py --total-tokens 4e9 --zh-ratio 0.75
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--tokenizer` | 01-ai/Yi-6B | 分词器，HF 仓库名或本地目录，词表必须 ≤ 65,535 |
| `--out-dir` | zh_en_mix | 分片输出目录，`train.py` 的 `DATA_DIR` 指这里 |
| `--total-tokens` | 4e9 | 训练集总预算（不含 val） |
| `--shard-size` | 1e8 | 每个分片 token 数（整数，不认 `1e6`） |
| `--val-docs` | 2000 | 每个源开头多少篇留给 val |
| `--zh-parquet` | 无 | 本地中文 parquet 的 glob，给了就不走 HF 流式 |
| `--en-parquet` | 无 | 本地英文 parquet 的 glob |
| `--num-proc` | cpu/2 | 分词进程数 |
| `--batch-size` | 32 | 每个 worker 一次分词多少篇 |

4B token → 40 个分片，每片 200 MB（uint16），磁盘约 8 GB。

先小样验证（几 MB，确认链路通再跑全量）：

```bash
python data.py --total-tokens 4000000 --shard-size 2000000 --val-docs 50 \
    --out-dir smoke --num-proc 8
```

### 2.3 产物与校验

```
zh_en_mix/
  adelie_train_000000.npy … 000039.npy   # uint16，文档之间用 eos(2) 分隔
  adelie_val_000000.npy                  # 每源 2000 篇，中文/英文各半
```

脚本结束时打印类似：

```
train 分片 40 个，共 4.00B token（中文 3.00B / 英文 1.00B）
实际中文占比 75.0%（目标 75%）
```

**看到这两个数对得上，才算成功。** 差距大说明某个源提前耗尽或配额写错。

### 2.4 时间

- 预下载：按 1.5 MB/s 算，12 GB 约 2.2 小时；网络好的机器几分钟
- 分词：单机 8 进程 1~2M token/s，4B token 约 40~70 分钟（本地读，不受网络影响）

## 3. 训练

### 3.1 启动

```bash
# 8 卡
DATA_DIR=zh_en_mix torchrun --standalone --nproc_per_node=8 train.py

# 单卡（24G 显存把 B 改成 8，grad_accum 自动翻倍，总 batch 不变）
DATA_DIR=zh_en_mix python train.py
```

`DATA_DIR` 和 `TOKENIZER` 用环境变量覆盖；分词器必须和 `data.py` 用的是同一个。

模型规模用环境变量切，默认 12 层 768 宽，369M 配置：

```bash
N_LAYER=24 N_HEAD=16 N_EMBED=1024 B=8 TOTAL_BATCH_SIZE=491520 \
  torchrun --standalone --nproc_per_node=3 train.py
```

24G 卡跑 369M 时 `B` 必须降到 8（16 会 OOM），梯度累计自动变成 20。

卡数不是 2 的幂时（比如 3 卡），`524288` 除不尽 `B*T*卡数`，会把总 batch 调成能整除的值：
`TOTAL_BATCH_SIZE = B*T*卡数*grad_accum`。3 卡、`B=16` 时取 491520（10 次梯度累计），
步数 8138，和 4 卡的 7629 步等价量级。

### 3.2 关键超参（train.py 顶部）

| 名字 | 值 | 说明 |
|---|---|---|
| `total_batch_size` | 524288 | 每步 token 数（约 0.5M）；`TOTAL_BATCH_SIZE` 环境变量可覆盖 |
| `B` / `T` | 16 / 1024 | 单卡 micro-batch；24G 卡改 `B=8` |
| `grad_accum_steps` | 自动 | `524288 // (B*T*world_size)` |
| `max_lr` / `min_lr` | 6e-4 / 6e-5 | 峰值 / 最小学习率 |
| `warmup_steps` | 700 | 会被 `max_steps/20` 截断；4B 预算下实际约 381 步 |
| `max_steps` | 自动 | `分片 token 数 // total_batch_size`，单 epoch |

0.5M token/step 下，4B token 约 **7,629 步**。

### 3.3 日志怎么读

```
1234轮 | lr: 4.21e-04| loss: 3.412| norm: 0.8731 | time: 3201.55ms | token/s : 163840.00
step  1200 | val_loss: 3.3962 | perplexity: 29.86
```

- `loss` 是这一步的平均交叉熵，中文为主的语料上，起点约 11（ln(64000)），收敛到 3.1~3.3 算正常
- `norm` 长期 > 1 说明梯度在撞裁剪阈值，lr 偏大
- `token/s` 是吞吐，用来算剩余时间
- val 每 400 步一次，val_loss 是 20 个 batch 的平均

### 3.4 时间与显存（估算）

按 6N × token 算，每步（0.5M token）约 0.42 PFLOP，4B token 共约 3.2 EFLOP：

| 硬件 | 有效吞吐假设 | 4B token 用时 |
|---|---|---|
| A100 40G ×1 | 120 TFLOPS | ~7.5 小时 |
| 4090 24G ×1 | 60 TFLOPS | ~15 小时 |
| 4090 ×8 | 480 TFLOPS | ~2 小时 |

显存：135M 模型 bf16 权重 0.27 GB + Adam 状态 1.6 GB + 激活，`B=16, T=1024` 在 24G 上偏紧，
用 `B=8` 更稳（总 batch 由梯度累计补回来）。

## 4. 续训

### 4.1 ckpt 里有什么

`train.py` 每 1000 步、以及最后一步存一次，原子写入（先写 `.tmp` 再 `os.replace`）：

| 键 | 用途 |
|---|---|
| `model` | 权重（已剥掉 `module.` / `_orig_mod.`） |
| `optimizer` | Adam 动量，不存就等于从头热启动 |
| `step` | 下次从 `step + 1` 开始 |
| `tokens_seen` | 已消费的绝对 token 数，数据位置靠它对齐 |
| `config` | 模型结构，加载时校验、推理时还原 |
| `world_size` / `max_steps` / `data_dir` / `tokenizer` | 变了会打提示 |

所以训练中断后**直接再跑同一条命令**就是续训，不需要额外参数。

### 4.2 三种续法

```bash
# 1) 原路径续训（最常用）
DATA_DIR=zh_en_mix torchrun --standalone --nproc_per_node=8 train.py

# 2) 存到新位置，同时从旧 ckpt 读
SAVE_CKPT=ckpt_v2.pt RESUME_CKPT=ckpt.pt torchrun ... train.py

# 3) 从别的 ckpt 热启动（结构一致才行）
RESUME_CKPT=runs/ckpt_8000.pt SAVE_CKPT=ckpt_ft.pt python train.py
```

注意：只改 `SAVE_CKPT`、不设 `RESUME_CKPT` 时，脚本会去读 `SAVE_CKPT` 那个（不存在的）文件，
于是**从头训练**。换新存档位时两个变量一起给。

续训时你会看到：

```
续训：ckpt.pt step=7999 loss=3.1821 tokens_seen=4193779712 -> 从第 8000 步开始
      missing=0 unexpected=0 lr=6.00e-05
数据位置：shard 39/40 offset 1234567
```

### 4.3 会踩的坑

| 情况 | 会发生什么 | 怎么办 |
|---|---|---|
| 改 `B` 或卡数 | `total_batch_size` 仍要能被 `B*T*卡数` 整除；数据位置按 `tokens_seen` 对齐，不会重读 | 正常，改完直接续 |
| 数据加量、改 `--total-tokens` | `max_steps` 变大，cosine 在恢复点跳变，脚本会打印 `注意：ckpt 的 max_steps=...` | 能忍就忍；要平滑就重算 lr 起点 |
| 换了 `DATA_DIR` | `tokens_seen` 指的是旧数据里走了多远，新数据里跳着读 | 换数据建议开头训练，或手动改 `tokens_seen` |
| 改结构（层数、词表） | `unexpected` 非空直接 `RuntimeError`，这是故意的 | 结构变了就重新训练，不要 `strict=False` 硬塞 |
| 训练被杀 | 最多丢 1000 步（0.5~2 小时，看卡） | 要更细的粒度就改 `i % 1000` |
| ckpt 是旧脚本存的 | 没有 `tokens_seen`，按 `step × total_batch_size` 反推，会打提示 | 一般够用；换过 batch 会有偏差 |

## 5. 推理

### 5.1 直接读训练 ckpt

```bash
python infer.py --ckpt ckpt.pt --prompt "深度学习是"
python infer.py --ckpt ckpt.pt                    # 交互模式
python infer.py --ckpt ckpt.pt --prompt "Once upon a time" --max-new-tokens 200
```

`infer.py` 从 ckpt 的 `config` 还原结构，所以只有权重和分词器对就行。参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--temperature` | 0.8 | 越高越随机 |
| `--top-k` | 50 | 每步只从概率最高的 k 个里采 |
| `--top-p` | 0.95 | 核采样 |
| `--repetition-penalty` | 1.1 | 压低已出现 token 的 logit，>1 抑制复读 |
| `--max-new-tokens` | 100 | prompt 过长会从左边截断到 `block_size - max_new_tokens` |

注意这里是 **base 模型**，只会续写、不会答题；要指令能力得另做 SFT。

### 5.2 加载发布后的 HF 模型

```python
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

repo = "lmliheng/adelie-base-135m-zh"
tok = AutoTokenizer.from_pretrained(repo, trust_remote_code=True)
model = AutoModelForCausalLM.from_pretrained(repo, trust_remote_code=True)
model = model.to(torch.bfloat16).eval()

ids = tok("人工智能的未来", return_tensors="pt").input_ids
out = model.generate(ids, max_new_tokens=100, do_sample=True,
                     temperature=0.8, top_k=50, top_p=0.95,
                     repetition_penalty=1.1, eos_token_id=tok.eos_token_id)
print(tok.decode(out[0], skip_special_tokens=True))
```

必须 `trust_remote_code=True`：结构在发布的 `modeling_adelie.py` 里，不是 HF 内置架构。

## 6. 发布到 Hugging Face

### 6.1 一条命令

```bash
# 只打包，先看产物
python publish_hf.py --ckpt ckpt.pt

# 打包并上传（HF_TOKEN 从环境读，token 要 write 权限）
python publish_hf.py --ckpt ckpt.pt --repo-id lmliheng/adelie-base-135m-zh --upload
```

脚本做的事：

1. 读 ckpt，剥 `module.` / `_orig_mod.` 前缀
2. 用 ckpt 里的 `config` 还原模型，**严格**加载（缺键/多键都报错）
3. `save_pretrained`：`model.safetensors`（默认 bf16）+ `config.json`（带 `auto_map`）
4. 写分词器文件、`modeling_adelie.py`、模型卡 `README.md`
5. 自检：用 `AutoModelForCausalLM.from_pretrained` 重新加载，参数量对得上才算过

### 6.2 产物

```
hf_release/adelie-base-135m-zh/
  model.safetensors        # bf16，约 270 MB
  config.json              # model_type=adelie，auto_map 指向 modeling_adelie
  modeling_adelie.py       # 自包含结构，权重名与训练代码一致
  generation_config.json   # generate 的默认采样参数
  tokenizer.json / tokenizer_config.json
  README.md                # 模型卡：规格、用法、局限
```

`config.json` 里同时有训练侧字段（`n_layers` 等）和 HF 通用字段（`num_hidden_layers` 等），
后者是 `generate` 与显存估算要用的，别删。

### 6.3 发布前检查清单

- [ ] `python publish_hf.py --ckpt ckpt.pt` 的自检行出现“自检通过”
- [ ] `config.json` 的 `vocab_size` 大于等于分词器词数
- [ ] 本地 `AutoModelForCausalLM` + `generate` 能跑出一段文本（乱码正常，是模型没训好，不是加载错）
- [ ] 用训练代码和发布代码对同一段 prompt 的 logits 比对，误差应为 0（`model.py` vs `modeling_adelie.py`）
- [ ] 模型卡里写清这是 base 模型、训练数据来源与许可证

许可证：训练数据 C4 / FineWeb-Edu 是 ODC-By（要求署名），模型权重的许可是自选的。
模型卡默认写 `apache-2.0`，因为权重是自训的；README 里已写明数据来源，署名义务就满足了。

### 6.4 更新已有仓库

同一条命令重跑即可，`create_repo(exist_ok=True)` 不会报错，`upload_folder` 生成新 commit。
建议 commit message 带上 step：脚本已经写成 `upload {name} step={step}`。

## 7. 常见问题

**训练跑到最后一步崩，报数组形状不对？** 数据尾巴不足一个 batch 时，旧版 `data.py` 会把它
单独存成一个几十 KB 的分片，`next_batch` 切不出 `B*T`。现在两头都堵了：`data.py` 丢弃不足
1000 token 的尾巴，`train.py` 的 dataloader 会跳过小于 `B*T*卡数+1` 的分片。

**数据准备要多少磁盘？** 分片是 token 体积的 2 倍字节：4B token = 8 GB；8B token = 16 GB。

**为什么 training loss 一开始是 11 左右？** 词表 64,000，均匀分布下 `ln(64000) ≈ 11.07`。

**为什么 val_loss 比 train loss 高很多？** val 每源固定取最开头 2000 篇（中文/英文各半），
训练是 3:1，且开头那批偏新闻/教育。差距 0.02~0.05 属正常。

**下载卡住 / 报 `process() takes no keyword arguments`？** 两个独立的坑：
前者是 HF 流式列文件树在代理下断连，用 `fetch_raw.py` 预下载可绕开；
后者是 `brotli 1.0.9` 太旧而 `httpx2 2.18` 传了新参数，`pip install -U "brotli>=1.1.0"` 即可。
另外 HF 走 xet 传输在代理下也常卡，设 `HF_HUB_DISABLE_XET=1`（fetch_raw 里已默认）。

**能不能在没 GPU 的机器上跑？** 不能训练，`data.py` 也要下载几十 GB。数据与训练都放到 GPU 机器上。

**发布后 hub 上的 “Use this model” 代码能直接用吗？** 可以，但要手动加 `trust_remote_code=True`。

## 8. 状态与未验证项

已验证（本机）：

- `data.py` 小样回归：分片、val、中文占比、uint16 范围、源耗尽后的配额转交
- `train.py` 启动段：词表 63,992 → 64,000、参数量 134.9M、优化器分组
- `infer.py` 用 2 层小 ckpt 端到端跑通
- `publish_hf.py` 用 2 层小 ckpt 打包，`AutoModelForCausalLM` 加载、`generate`、与训练版 logits 误差 0

在 AutoDL（4×4090 24G）上实测过的环境问题，已写进本节和 7：

- `brotli 1.0.9` → `1.2.1`，修掉 `process() takes no keyword arguments`
- `HF_HUB_DISABLE_XET=1`，避免 xet 传输在代理下卡死
- 直连 hf-mirror 只有 ~20 KB/s、pip 源 ~80 KB/s，走 `/etc/network_turbo` 代理 + 官方端点约 1.5 MB/s
- 数据源换成 `chinese-fineweb-edu-v2`（v1 是图片混合仓库，读出来 text 为空）

未做（需要 GPU 机器）：

- 全量 4B token 的 `data.py`（预下载与分词链路已通，未跑完）
- 真实训练与续训
- 上传到 hub
