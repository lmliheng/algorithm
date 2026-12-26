# Adelie 2 代（3B MoE）预训练数据：60B 配方与命令

目标：**总 60B tokens = 通用 40B + 数学/代码/推理/指令 20B**，留约 1000 条（~1M tokens）做验证集。

两个脚本都在本目录下，纯 Python 标准库下载 + 分词（分词需要 `tokenizers`，读 parquet 需要 `pyarrow`）：

- `download_data.py`：从 ModelScope 下载（断点续传、按大小跳过已完成文件、支持预设）
- `tokenize_data.py`：流式分词并按权重混合，输出 `adelie2.py` 的 `dataloader_lite` 直接读取的 `.npy` 分片

> **不训练分词器**：全程直接用现成的 `Qwen/Qwen3-0.6B-Base` tokenizer（词表 151665，模型 `vocab_size=151936` 留有空位；
> `<eot>` 分隔符只是借用空位 id 151665，和 1 代 `SkyPile.py` 一样，不新增/修改词表，也没有任何分词器训练步骤）。
> 如果机器上已有本地分词器，可设 `ADELIE_TOKENIZER=/path/to/Qwen3-0.6B-Base`（或 `--tokenizer /path/to/tokenizer.json`）离线使用。

下文命令默认在 `python/model/adelie2-base-3B/` 目录、数据放在 `/workspace/adelie/data`（按你的机器路径改 `--out-dir` / `--source` 即可）。

## 1. 下载

先看预设和计划（`--dry-run` 不下载）：

```bash
python download_data.py --list-presets
python download_data.py --preset skypile_zh --out-dir data/raw --max-files 125 --dry-run
```

60B 配方对应的一组下载命令（约 227GB 原始数据；文件数按每片约 0.3-0.9B tokens 估算，够用即可）：

```bash
# 通用 40B：SkyPile-150B 中文网页（每文件约 0.27-0.34B tokens / 1.5GB）取 125 个 ≈ 40B
python download_data.py --preset skypile_zh --out-dir data/raw --max-files 125

# 数学 8B：Nemotron-CC-Math-v1 4plus（每片约 0.9B tokens / 1.25GB）取 10 个 ≈ 9B
python download_data.py --preset nemotron_math --out-dir data/raw --max-files 10

# 数学/推理补充 2B：OpenMathReasoning cot（每片约 0.14B tokens / 220MB）取 20 个 ≈ 2.8B
python download_data.py --preset openmath_reasoning --out-dir data/raw --max-files 20

# 代码 7B：Nemotron-Pretraining-Code-v1 Synthetic-Code（每片约 0.68B tokens / 700MB）取 15 个 ≈ 10B
python download_data.py --preset nemotron_code --out-dir data/raw --max-files 15

# 代码推理 3B：OpenCodeReasoning split_0（30 个共约 4.8B tokens / 7.2GB）全下
python download_data.py --preset opencode_reasoning --out-dir data/raw

# 指令数据（约 0.6B tokens，总共 ~2GB）：OpenOrca + Alpaca 中文 + CodeAlpaca + MetaMathQA + GSM8K
for p in openorca alpaca_gpt4_zh codealpaca metamathqa gsm8k; do
  python download_data.py --preset $p --out-dir data/raw
done
```

可选：通用语料也可以混一部分 `chinese_fineweb_edu_v2`（每片约 0.44B tokens / 1GB）：

```bash
python download_data.py --preset chinese_fineweb_edu_v2 --out-dir data/raw --max-files 40
```

下载特点：
- 保存为 `data/raw/<数据集名>/<原路径>`，例如 `data/raw/modelscope__SkyPile-150B/data/2020-40_zh_head_0000.jsonl`
- 中断重跑同一条命令会自动跳过已完整文件，未完成的 `.part` 用 HTTP Range 续传
- `--max-bytes 200e9` 可代替 `--max-files` 控制体积；`--offset N` 可分批/多机下载

## 2. 分词 + 按 60B 配比混合

一条命令把所有源按权重混进同一串分片（权重不必加起来等于 60，脚本按比例分配；某源用完会自动把剩余比例分给其它源并打印提示）：

```bash
python tokenize_data.py \
  --source general=40:data/raw/modelscope__SkyPile-150B \
  --source math=6:data/raw/nv-community__Nemotron-CC-Math-v1 \
  --source openmath=2:data/raw/AI-ModelScope__OpenMathReasoning \
  --source code=7:data/raw/jordangong__Nemotron-Pretraining-Code-v1 \
  --source reasoning=3:data/raw/AI-ModelScope__OpenCodeReasoning \
  --source openorca=0.45:data/raw/AI-ModelScope__OpenOrca \
  --source metamath=0.1:data/raw/AI-ModelScope__MetaMathQA \
  --source alpaca_zh=0.05:data/raw/AI-ModelScope__alpaca-gpt4-data-zh \
  --source codealpaca=0.03:data/raw/AI-ModelScope__CodeAlpaca-20k \
  --source gsm8k=0.02:data/raw/AI-ModelScope__gsm8k \
  --out-dir data --tokens-per-shard 100000000 --val-shards 1 --val-tokens 1000000 \
  --resume
```

说明：
- 权重 58.65 → 60B 总量时：通用 ≈ 40.9B（68.2%），数学/推理/代码/指令 ≈ 19.1B（31.8%），符合 40B + 20B 的目标；想更偏数学/代码直接改权重即可
- `--out-dir data` 生成：
  - `data_val_000000.npy`：约 1M tokens（~1000 条，8 卡 eval 10 步也够读）
  - `data_train_000001.npy`、`data_train_000002.npy` …：每个 100M tokens，共约 600 个（60B tokens × int32 = 240GB）
- 每篇文档前自动插入 `<eot>` 分隔符（id = `tokenizer.get_vocab_size()` = 151665 < 151936）
- 支持 `--resume`：从 `data_tokenize_state.json` 续跑；崩溃后最多重新分词各数据源当前那一个文件到断点位置
- 自动识别字段：
  - `text` / `content`（SkyPile、Nemotron-Math、Nemotron-Code、Chinese-FineWeb-Edu）
  - `problem` + `generated_solution` / `solution` (+ `answer`/`expected_answer`)（OpenMathReasoning、NuminaMath）
  - `input` + `output` (+ `solution`)（OpenCodeReasoning）
  - `question` + `answer`（GSM8K、MetaMathQA）
  - `instruction` + `input` + `output`（Alpaca、CodeAlpaca）
  - `system_prompt` + `question` + `response`（OpenOrca）
  - `messages` 列表（ChatML 风格拼成纯文本）
- 小样本自测（不会碰正式目录）：

```bash
python tokenize_data.py --input data/raw/AI-ModelScope__gsm8k \
  --out-dir /tmp/tok_test --tokens-per-shard 2000 --val-tokens 1000 --max-tokens 5000
```

磁盘估算：60B int32 分片约 **240GB**，加上原始下载约 227GB，合计需要约 **470GB+** 可用空间；空间紧就先少下通用文件、分批跑。

### 分批下载 + 训练（约 300GB 磁盘，60B 拆成 2×30B）

训练支持分段换数据：`--stop-step` 跑到某步停下（不改 LR 余弦终点，`config.max_steps` 仍是 60B 的 57220），`--data-start-step` 表示当前这批数据从哪个全局 step 开始（第二段填上一段的结束 step，续训只跳过本段已经读过的微批）。两段之间删掉上一段原始数据和分片，用同一个 checkpoint 目录继续。

每段 30B 的原始文件（按 60B 配方的一半，文件数取整，够用即可；每段约 96GB 原始 + 120GB 分片）：

```bash
# ===== 第 1 段：step 0 → 28610，约 30B tokens =====
mkdir -p raw_stage1 data_stage1
python download_data.py --preset skypile_zh        --out-dir raw_stage1 --max-files 63
python download_data.py --preset nemotron_math     --out-dir raw_stage1 --max-files 5
python download_data.py --preset openmath_reasoning --out-dir raw_stage1 --max-files 10
python download_data.py --preset nemotron_code     --out-dir raw_stage1 --max-files 6
python download_data.py --preset opencode_reasoning --out-dir raw_stage1 --max-files 10
for p in openorca alpaca_gpt4_zh codealpaca metamathqa gsm8k; do
  python download_data.py --preset $p --out-dir raw_stage1
done

python tokenize_data.py \
  --source general=40:raw_stage1/modelscope__SkyPile-150B \
  --source math=6:raw_stage1/nv-community__Nemotron-CC-Math-v1 \
  --source openmath=2:raw_stage1/AI-ModelScope__OpenMathReasoning \
  --source code=7:raw_stage1/jordangong__Nemotron-Pretraining-Code-v1 \
  --source reasoning=3:raw_stage1/AI-ModelScope__OpenCodeReasoning \
  --source openorca=0.45:raw_stage1/AI-ModelScope__OpenOrca \
  --source metamath=0.1:raw_stage1/AI-ModelScope__MetaMathQA \
  --source alpaca_zh=0.05:raw_stage1/AI-ModelScope__alpaca-gpt4-data-zh \
  --source codealpaca=0.03:raw_stage1/AI-ModelScope__CodeAlpaca-20k \
  --source gsm8k=0.02:raw_stage1/AI-ModelScope__gsm8k \
  --out-dir data_stage1 --tokens-per-shard 100000000 --val-shards 1 --val-tokens 1000000 \
  --max-tokens 30000000000
# 分词完成后删掉本段原始数据，只留分片训练
rm -rf raw_stage1

torchrun --standalone --nproc_per_node=2 adelie2.py train \
  --device npu --data-dir data_stage1 --resume ckpt_60b --fsdp-shard 2 \
  --save-every 5000 --stop-step 28610 --data-start-step 0 \
  --swanlab --swanlab-project Adelie2 --swanlab-name 60B-stage1
```

```bash
# ===== 第 2 段：step 28610 → 57220，约 30B tokens =====
# 训练完第 1 段后删掉第 1 段分片（保留 ckpt_60b）
rm -rf data_stage1
mkdir -p raw_stage2 data_stage2
python download_data.py --preset skypile_zh        --out-dir raw_stage2 --offset 63 --max-files 62
python download_data.py --preset nemotron_math     --out-dir raw_stage2 --offset 5  --max-files 5
python download_data.py --preset openmath_reasoning --out-dir raw_stage2 --offset 10 --max-files 10
python download_data.py --preset nemotron_code     --out-dir raw_stage2 --offset 6  --max-files 6
python download_data.py --preset opencode_reasoning --out-dir raw_stage2 --offset 10 --max-files 10
for p in openorca alpaca_gpt4_zh codealpaca metamathqa gsm8k; do
  python download_data.py --preset $p --out-dir raw_stage2
done

python tokenize_data.py \
  --source general=40:raw_stage2/modelscope__SkyPile-150B \
  --source math=6:raw_stage2/nv-community__Nemotron-CC-Math-v1 \
  --source openmath=2:raw_stage2/AI-ModelScope__OpenMathReasoning \
  --source code=7:raw_stage2/jordangong__Nemotron-Pretraining-Code-v1 \
  --source reasoning=3:raw_stage2/AI-ModelScope__OpenCodeReasoning \
  --source openorca=0.45:raw_stage2/AI-ModelScope__OpenOrca \
  --source metamath=0.1:raw_stage2/AI-ModelScope__MetaMathQA \
  --source alpaca_zh=0.05:raw_stage2/AI-ModelScope__alpaca-gpt4-data-zh \
  --source codealpaca=0.03:raw_stage2/AI-ModelScope__CodeAlpaca-20k \
  --source gsm8k=0.02:raw_stage2/AI-ModelScope__gsm8k \
  --out-dir data_stage2 --tokens-per-shard 100000000 --val-shards 1 --val-tokens 1000000 \
  --max-tokens 30000000000
rm -rf raw_stage2

torchrun --standalone --nproc_per_node=2 adelie2.py train \
  --device npu --data-dir data_stage2 --resume ckpt_60b --fsdp-shard 2 \
  --save-every 5000 --data-start-step 28610 --stop-step 57220 \
  --swanlab --swanlab-project Adelie2 --swanlab-name 60B-stage2
```

说明：
- 第 1 段结束保存在 step 28609，续训从 28610 开始；第 2 段把数据换到 `data_stage2`，`--data-start-step 28610` 让数据加载器从新分片的第 0 批开始读，而不是按全局已读 30B tokens 去跳过。
- 两段都中途挂了在同一段内 `--resume ckpt_60b` 重跑即可（`--data-start-step` 不变，会只跳过本段已读微批）；不要在第 1 段没跑完时用第 2 段数据。
- 磁盘峰值：第 2 段分词时 = ckpt 约 34GB + 原始约 96GB + 新分片 120GB ≈ 250GB，300GB 盘可放下；分词完成删 `raw_stage2` 后训练阶段只占约 154GB。
- 若想更稳（留更多余量），可按同样方法拆成 3×20B 或 4×15B，把 `--stop-step`/`--data-start-step` 换成 19073/38146 或 14305/28610/42915，并相应把每个数据源的 `--max-files/--offset` 按比例缩小。

## 3. 开始训练

先跑通一个很短的冒烟（只下 1 个 SkyPile 文件约 1.2GB，分词后 2 卡 NPU 跑 20 步，确认 FSDP/显存/吞吐正常）：

```bash
python download_data.py --preset skypile_zh --out-dir data_smoke/raw --max-files 1
python tokenize_data.py --input data_smoke/raw/modelscope__SkyPile-150B \
  --out-dir data_smoke/data --tokens-per-shard 100000000 --val-tokens 1000000
torchrun --standalone --nproc_per_node=2 adelie2.py train \
  --device npu --data-dir data_smoke/data --resume ckpt_smoke.pt --fsdp-shard 2 \
  --save-every 20 --max-steps 20
```

冒烟没问题后，正式 60B 训练去掉 `--max-steps`（或用 8 卡）：

```bash
# 8 卡 NPU（4 份数据副本，每 2 卡 FSDP 分片）
torchrun --standalone --nproc_per_node=8 adelie2.py train \
  --device npu --data-dir data --resume ckpt.pt --fsdp-shard 2 \
  --save-every 1000 --swanlab --swanlab-project Adelie2 --swanlab-name 60B

# 2 卡 NPU（1 份数据副本，2 卡分片）
torchrun --standalone --nproc_per_node=2 adelie2.py train \
  --device npu --data-dir data --resume ckpt.pt --fsdp-shard 2

# 单卡
python adelie2.py train --device npu:0 --data-dir data --resume ckpt.pt
```

### 2×32GB NPU（Ascend 910B4）上的显存与实测

目标是 **2 张 32GB 卡跑 T=8192**，默认配置已经为此做了三件事（都在 `AdelieConfig` / `wrap_fsdp` 里）：

- **FSDP 前向/反向计算权重用 BF16**（`MixedPrecisionPolicy(param_dtype=bf16, reduce_dtype=bf16)`，主权重与优化器状态仍 FP32）
- **逐 block 激活重算**：`config.grad_checkpoint = True`（省掉每层中间激活，多花约 30% 算力）
- **分块 lm_head + cross_entropy**：`config.chunked_loss = True, loss_chunk_size = 512`，不物化 `(B*T, vocab)` 的
  7.5GB logits/softmax 缓冲
- `config.linear_chunk_size = 256`：线性注意力 intra 部分整批 bmm、只有跨 chunk 状态递推是串行循环
- 每步开头会 `torch.npu.empty_cache()`，避免长跑显存碎片

实测（2×910B4 32GB，T=8192、total_batch_size=32768 冒烟）：
- 显存：单卡峰值约 30-31GB / 32GB（参数 5.7GB + 优化器 11.5GB + 梯度 5.7GB 分片 FP32，加上 BF16 all-gather 与重算瞬时）
- 吞吐：约 **2.5-3k tok/s**（18 层线性注意力块 ~164ms + 6 层全注意力块 ~43ms 每 microstep，2 卡分片）

冒烟命令（直接用真实 8k 配置，只把 batch 调小、步数调少）：

```bash
torchrun --standalone --nproc_per_node=2 adelie2.py train \
  --device npu --data-dir /cache/liheng/adelie2_smoke/shards \
  --resume /cache/liheng/adelie2_smoke/ckpt_smoke --fsdp-shard 2 \
  --save-every 1 --max-steps 2 --total-batch-size 32768
```

`--total-batch-size` 与 `--max-steps` 只用于冒烟/短跑，正式训练不要传。

> 吞吐换算：60B tokens 在 2 卡 × 3k tok/s 下约需 230 天，单机 2 卡跑不完 60B；
> 要么降低 token 预算（如 1B tokens ≈ 4 天），要么换更多/更大显存的卡。

- 多卡时 `--resume` 指 FSDP DCP 目录（默认 `ckpt.pt` 会建同名目录；首次不存在会自动从头训练）
- 从 checkpoint 续训会按已训练 tokens 跳过对应数据批次；单进程/多卡逻辑一致
- 训练日志每 10 步打印 ce/loss/aux/z/load/drop/norm/吞吐/累计 tokens，每 100 步跑验证集（默认 10 个 micro-batch），每 `--save-every` 步保存
- 训练配置在 `adelie2.py` 的 `AdelieConfig`：`total_batch_size=1<<20`（1M tokens/步），`max_steps=57220`（≈60B）；`T=8192`、`B=1`；8 卡时梯度累计 16 个 micro-batch
- 多卡 FSDP 保存的是 DCP 目录（`ckpt.pt/`），`gen` / `sft` 读单文件：先合并：

```bash
python adelie2.py merge --ckpt ckpt.pt --out ckpt_merged.pt
python adelie2.py gen --ckpt ckpt_merged.pt --prompt "你好" --device npu:0
# 批量测试续写效果（默认 16 条内置语句；也可直接在命令后写多条待续写语句）
python adelie2.py cont --ckpt ckpt_merged.pt --device npu:0
python adelie2.py cont --ckpt ckpt_merged.pt --temperature 0.8 --max-new-tokens 100 \
  "今天北京的天气" "人工智能正在深刻改变" --out cont.jsonl
```
