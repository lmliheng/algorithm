"""把下载好的 jsonl / json / csv / parquet 语料分词成训练用 .npy 分片（adelie2.py dataloader_lite 直接读）。

- 支持多数据源按权重混合（比如通用 40 : 数学 8 : 代码 7 : 推理 3 : 指令 2）
- 自动识别常见字段：text / messages / instruction+input+output / question+answer /
  problem+solution(+generated_solution) / OpenOrca(question+response) / OpenCodeReasoning(input+output) 等
- 每篇文档前插入 <eot> 分隔符（eot = tokenizer.get_vocab_size()，必须小于模型 vocab_size=151936）
- 输出 data_val_000000.npy（默认 ~1M tokens，约 1000 条，满足 8 卡 eval）和 data_train_000001.npy ...
- 支持断点续跑：--resume 读取 {prefix}_tokenize_state.json，从上次写完的分片继续；
  恢复时最多对每个数据源的当前文件重新分词到断点位置（不会重扫已完成的文件）

用法示例（60B 配比，目录按 download_data.py 的 --out-dir 调整）：
    python tokenize_data.py \
        --source general=40:data/raw/modelscope__SkyPile-150B \
        --source math=8:data/raw/nv-community__Nemotron-CC-Math-v1 \
        --source math=2:data/raw/AI-ModelScope__OpenMathReasoning \
        --source code=7:data/raw/jordangong__Nemotron-Pretraining-Code-v1 \
        --source reasoning=2:data/raw/AI-ModelScope__OpenCodeReasoning \
        --source instruction=1:data/raw/AI-ModelScope__OpenOrca \
        --out-dir data --tokens-per-shard 100000000 --resume

小样本测试：
    python tokenize_data.py --input data/raw/AI-ModelScope__gsm8k \
        --out-dir /tmp/tok_test --tokens-per-shard 2000 --val-tokens 1000 --max-tokens 5000
"""
import argparse
import csv
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
from tokenizers import Tokenizer

SUPPORTED_EXTS = (".jsonl", ".json", ".csv", ".parquet")

# 每次 encode_batch 的文档数：批量越大 tokenizer 吞吐越高（实测 256 篇一批 → 1.5-2M tok/s/进程）
DOC_BATCH = 256

# parquet 只读需要的列，避免把 id/metadata 等大列读进内存
KNOWN_FIELDS = {
    "messages", "text", "content", "instruction", "input", "output", "question",
    "response", "answer", "problem", "solution", "generated_solution",
    "expected_answer", "system_prompt", "prompt",
}


def parse_count(s):
    return int(float(s))


def load_tokenizer(name):
    """直接用现成的 Qwen3 tokenizer（不训练/不改词表）；支持 HF 名称、本地目录或 tokenizer.json。"""
    if os.path.isfile(name):
        tk = Tokenizer.from_file(name)
    elif os.path.isdir(name) and os.path.isfile(os.path.join(name, "tokenizer.json")):
        tk = Tokenizer.from_file(os.path.join(name, "tokenizer.json"))
    else:
        tk = Tokenizer.from_pretrained(name)
    # tokenizers 1.0.0：compile() 返回 CompiledTokenizer；旧版（0.2x）没有 compile
    if hasattr(tk, "compile"):
        tk = tk.compile()
    return tk


def _s(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float, bool)):
        return str(v)
    return ""


def extract_text(row):
    """从一行数据里提取要训练的纯文本；识别不了返回 None。"""
    if not isinstance(row, dict):
        return None

    msgs = row.get("messages")
    if isinstance(msgs, list) and msgs:
        parts = []
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    _s(x.get("text")) if isinstance(x, dict) else _s(x) for x in content)
            content = _s(content)
            if not content:
                continue
            role = _s(msg.get("role"))
            parts.append(f"{role}: {content}" if role else content)
        if parts:
            return "\n".join(parts)

    text = _s(row.get("text")) or _s(row.get("content"))
    if text:
        return text

    instr = _s(row.get("instruction"))
    prompt = instr or _s(row.get("question")) or _s(row.get("problem")) or _s(row.get("prompt"))
    inp = _s(row.get("input"))
    if prompt and inp and inp != prompt and inp != instr:
        prompt = prompt + "\n" + inp
    elif not prompt and inp:
        prompt = inp

    sysp = _s(row.get("system_prompt"))
    resp = _s(row.get("response")) or _s(row.get("output"))
    sol = _s(row.get("generated_solution")) or _s(row.get("solution"))
    ans = _s(row.get("answer")) or _s(row.get("expected_answer"))

    bodies = []
    if resp:
        bodies.append(resp)
    if sol and (not resp or (sol not in resp and resp not in sol)):
        bodies.append(sol)
    if not bodies and ans:
        bodies.append(ans)
    if ans and bodies and all(ans not in b for b in bodies):
        bodies.append("Answer: " + ans)

    parts = []
    if sysp:
        parts.append(sysp)
    if prompt:
        parts.append(prompt)
    parts.extend(bodies)
    out = "\n\n".join(p for p in parts if p)
    return out or None


def iter_rows(path):
    """流式读取 jsonl / json / csv / parquet，逐条 yield dict。"""
    ext = path.suffix.lower()
    if ext == ".jsonl":
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                yield row
    elif ext == ".json":
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                obj = json.load(f)
        except Exception:
            # 部分 .json 其实是逐行 jsonl
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    yield obj
            return
        if isinstance(obj, list):
            for row in obj:
                yield row
        elif isinstance(obj, dict):
            yield obj
    elif ext == ".csv":
        with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                yield row
    elif ext == ".parquet":
        try:
            import pyarrow.parquet as pq
        except ImportError as e:
            raise SystemExit("读 parquet 需要 pyarrow（pip install pyarrow 或 datasets）：" + str(e))
        pf = pq.ParquetFile(path)
        names = list(pf.schema_arrow.names)
        cols = [c for c in names if c in KNOWN_FIELDS]
        if not cols:
            print(f"  警告：{path.name} 没有已知字段 {names}，尝试读取全部列", flush=True)
            cols = None
        for batch in pf.iter_batches(batch_size=1024, columns=cols):
            for row in batch.to_pylist():
                yield row
    else:
        return


class Source:
    """一个数据源：按文件顺序流式产 token，记录 (file_idx, file_pos) 以便续跑。"""

    def __init__(self, name, weight, files, tk, eot, vocab_size,
                 start_file_idx=0, start_file_pos=0):
        self.name = name
        self.weight = float(weight)
        self.files = list(files)
        self.tk = tk
        self.eot = int(eot)
        self.vocab_size = int(vocab_size)
        self.cur_file_idx = int(start_file_idx)
        self.file_pos = int(start_file_pos)
        self.skip_remaining = int(start_file_pos)
        self.exhausted = self.cur_file_idx >= len(self.files)
        self._row_iter = None
        self._doc_buffer = []
        self._pending = None
        self._pending_off = 0
        self._warned_files = set()

    def _open_file(self, idx):
        path = self.files[idx]
        try:
            self._row_iter = iter(iter_rows(path))
        except Exception as e:
            print(f"  警告：打开 {path} 失败：{e}，跳过该文件", flush=True)
            self._row_iter = None

    def _advance_file(self):
        self._row_iter = None
        # 注意：不在这里清空 _doc_buffer —— 文件尾已读入的文档要留给下一批 encode
        self.cur_file_idx += 1
        self.file_pos = 0
        self.skip_remaining = 0
        if self.cur_file_idx >= len(self.files):
            self.exhausted = True

    def _load_next_batch(self):
        """从当前文件读文档 -> 一批文档分词 -> np.int32 数组（含 eot 分隔）；没有更多返回 None。"""
        while not self.exhausted:
            # 先攒满一批（DOC_BATCH 篇或读到文件尾），再一次性 encode_batch（批量比逐篇快几倍）
            while len(self._doc_buffer) < DOC_BATCH and not self.exhausted:
                if self._row_iter is None:
                    self._open_file(self.cur_file_idx)
                    if self._row_iter is None:
                        self._advance_file()
                        continue
                try:
                    row = next(self._row_iter)
                except StopIteration:
                    self._advance_file()
                    continue
                except Exception as e:
                    path = self.files[self.cur_file_idx]
                    if path not in self._warned_files:
                        self._warned_files.add(path)
                        print(f"  警告：读 {path} 中断：{e}，跳过该文件剩余内容", flush=True)
                    self._advance_file()
                    continue
                try:
                    text = extract_text(row)
                except Exception:
                    text = None
                if text:
                    self._doc_buffer.append(text)
            if not self._doc_buffer:
                break
            docs = self._doc_buffer[:DOC_BATCH]
            del self._doc_buffer[:DOC_BATCH]
            encs = self.tk.encode_batch(docs, add_special_tokens=False)
            flat = []
            for enc in encs:
                flat.append(self.eot)
                flat.extend(enc.ids)
            if not flat:
                continue
            arr = np.asarray(flat, dtype=np.int32)
            if arr.max() >= self.vocab_size:
                raise ValueError(f"{self.files[self.cur_file_idx]} 出现超词表 token id {int(arr.max())} >= {self.vocab_size}")
            if self.skip_remaining > 0:
                if self.skip_remaining >= arr.size:
                    self.skip_remaining -= arr.size
                    continue
                arr = arr[self.skip_remaining:]
                self.skip_remaining = 0
            return arr
        return None

    def pull(self, n):
        """取最多 n 个 token（np.int32），返回少于 n 个表示该数据源已耗尽。"""
        chunks = []
        need = int(n)
        while need > 0:
            if self._pending is not None and self._pending_off >= self._pending.size:
                self._pending = None
                self._pending_off = 0
            if self._pending is None:
                arr = self._load_next_batch()
                if arr is None:
                    self.exhausted = True
                    break
                self._pending = arr
                self._pending_off = 0
            take = min(need, self._pending.size - self._pending_off)
            chunks.append(self._pending[self._pending_off:self._pending_off + take])
            self._pending_off += take
            self.file_pos += take
            need -= take
        if not chunks:
            return np.empty(0, dtype=np.int32)
        return chunks[0] if len(chunks) == 1 else np.concatenate(chunks)

    def state(self):
        return {"name": self.name, "file_idx": self.cur_file_idx, "file_pos": self.file_pos}


def collect_files(path):
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"输入路径不存在：{path}")
    if p.is_file():
        if p.suffix.lower() not in SUPPORTED_EXTS:
            raise SystemExit(f"不支持的文件格式：{p}（支持 {SUPPORTED_EXTS}）")
        return [p]
    files = [q for q in p.rglob("*")
             if q.is_file() and q.suffix.lower() in SUPPORTED_EXTS
             and not q.name.startswith(".")]
    return sorted(files)


def parse_source_spec(spec, idx):
    """支持 name=weight:path、name=path、path 三种写法。"""
    if "=" in spec:
        name, rest = spec.split("=", 1)
        name = name.strip() or f"src{idx}"
        if ":" in rest:
            w, path = rest.split(":", 1)
            try:
                weight = float(w)
            except ValueError:
                raise SystemExit(f"--source 格式应为 name=weight:path，收到 {spec!r}")
        else:
            weight, path = 1.0, rest
    else:
        path = spec
        weight = 1.0
        name = Path(path.rstrip("/")).name or f"src{idx}"
    if weight <= 0:
        raise SystemExit(f"权重必须 > 0：{spec!r}")
    return name, weight, path.strip()


def atomic_save_npy(path, arr):
    tmp = str(path) + ".tmp"
    with open(tmp, "wb") as f:
        np.save(f, arr)
    os.replace(tmp, str(path))


def atomic_write_json(path, obj):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, str(path))


def fill_shard(sources, target, quantum):
    """按权重轮转从各数据源取 token 填满 target；返回 (np.int32 数组, 实际长度)。"""
    buf = np.empty(target, dtype=np.int32)
    pos = 0
    active = [s for s in sources if not s.exhausted]
    last_log = time.time()
    while pos < target and active:
        progressed = False
        for s in active:
            if pos >= target:
                break
            want = max(1, int(round(s.weight * quantum)))
            want = min(want, target - pos)
            got = s.pull(want)
            if got.size:
                buf[pos:pos + got.size] = got
                pos += got.size
                progressed = True
            if s.exhausted:
                print(f"  数据源 {s.name} 已耗尽（已读 {s.cur_file_idx}/{len(s.files)} 个文件）", flush=True)
        active = [s for s in active if not s.exhausted]
        if time.time() - last_log > 30 and pos > 0:
            print(f"  当前分片进度 {pos:,}/{target:,} ({pos/target*100:.1f}%)", flush=True)
            last_log = time.time()
        if not progressed:
            break
    return buf[:pos], pos


def main():
    parser = argparse.ArgumentParser(description="adelie2 预训练语料分词 + 多数据源按权重混合，输出 .npy 分片")
    parser.add_argument("--source", action="append", default=[], metavar="NAME=WEIGHT:PATH",
                        help="数据源（可多次），如 general=40:data/raw/modelscope__SkyPile-150B；也可只写路径（权重 1）")
    parser.add_argument("--input", action="append", default=[], metavar="PATH",
                        help="输入文件/目录（可多次，权重 1）；不写 --source 时使用")
    parser.add_argument("--out-dir", default="data", help="输出目录（默认 data）")
    parser.add_argument("--prefix", default="data", help="输出文件前缀（默认 data -> data_train_*.npy / data_val_*.npy）")
    parser.add_argument("--tokenizer", default=os.environ.get("ADELIE_TOKENIZER", "Qwen/Qwen3-0.6B-Base"),
                        help="现成的 Qwen3 tokenizer：HF 名称、本地目录或 tokenizer.json 路径；不训练分词器")
    parser.add_argument("--vocab-size", type=int, default=151936, help="模型词表大小，token id 必须小于它")
    parser.add_argument("--tokens-per-shard", type=parse_count, default=100_000_000,
                        help="每个训练分片 token 数（默认 1e8）")
    parser.add_argument("--val-shards", type=int, default=1, help="前多少个分片作为验证集（默认 1）")
    parser.add_argument("--val-tokens", type=parse_count, default=1_000_000,
                        help="每个验证分片的 token 数（默认 1e6，约 1000 条；0 表示和训练分片一样大）")
    parser.add_argument("--max-tokens", type=parse_count, default=0,
                        help="输出总 token 上限（0 不限；用于小样本测试或只做一部分）")
    parser.add_argument("--resume", action="store_true", help="从 {prefix}_tokenize_state.json 断点续跑")
    parser.add_argument("--dry-run", action="store_true", help="只打印数据源和文件列表，不分词")
    args = parser.parse_args()

    specs = list(args.source)
    for i, p in enumerate(args.input):
        specs.append(f"input{i + 1}=1:{p}")
    if not specs:
        parser.error("请提供 --source NAME=WEIGHT:PATH 或 --input PATH")

    parsed = [parse_source_spec(spec, i) for i, spec in enumerate(specs)]
    # 保证数据源名字唯一
    names = [n for n, _, _ in parsed]
    if len(set(names)) != len(names):
        raise SystemExit(f"数据源名字重复：{names}")

    src_files = []
    for name, weight, path in parsed:
        files = collect_files(path)
        if not files:
            raise SystemExit(f"数据源 {name} 在 {path} 下没有找到支持的文件（{SUPPORTED_EXTS}）")
        total_bytes = sum(f.stat().st_size for f in files)
        print(f"数据源 {name}: 权重 {weight:g}，{len(files)} 个文件，{total_bytes/1e9:.2f} GB，{path}")
        src_files.append((name, weight, files))
    if args.dry_run:
        for name, weight, files in src_files:
            print(f"\n[{name}]")
            for f in files:
                print(f"  {f}  ({f.stat().st_size/1e6:.1f} MB)")
        return

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = out_dir / f"{args.prefix}_tokenize_state.json"
    existing_shards = sorted(out_dir.glob(f"{args.prefix}_*.npy"))

    if state_path.exists():
        if not args.resume:
            raise SystemExit(f"{state_path} 已存在；续跑请加 --resume，或者换一个 --out-dir")
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        old_names = [s["name"] for s in state.get("sources", [])]
        if old_names != names:
            raise SystemExit(f"续跑的数据源列表不一致：state={old_names}，当前={names}")
        shard_index = int(state["shard_index"])
        total_tokens = int(state["total_tokens"])
        print(f"续跑 {state_path}: 已完成 {shard_index} 个分片，{total_tokens:,} tokens")
        src_state = {s["name"]: s for s in state["sources"]}
    else:
        if existing_shards and not args.resume:
            raise SystemExit(f"{out_dir} 下已有 {len(existing_shards)} 个 {args.prefix}_*.npy 分片，但缺少 state.json；"
                             f"请换 --out-dir 或手动清理")
        if args.resume:
            raise SystemExit(f"找不到 {state_path}，无法续跑")
        shard_index = 0
        total_tokens = 0
        src_state = {}

    tk = load_tokenizer(args.tokenizer)
    eot = int(tk.get_vocab_size())
    if not (0 <= eot < args.vocab_size):
        raise SystemExit(f"eot={eot} 不在词表范围内（vocab_size={args.vocab_size}），无法安全插入分隔符")

    sources = []
    for name, weight, files in src_files:
        st = src_state.get(name, {})
        s = Source(name, weight, files, tk, eot, args.vocab_size,
                   start_file_idx=st.get("file_idx", 0),
                   start_file_pos=st.get("file_pos", 0))
        sources.append(s)

    last_t = time.time()
    run_tokens = 0
    while True:
        if all(s.exhausted for s in sources):
            print("所有数据源都已耗尽")
            break
        if args.max_tokens and total_tokens >= args.max_tokens:
            print(f"达到 --max-tokens={args.max_tokens:,}，停止")
            break
        is_val = shard_index < args.val_shards
        target = args.val_tokens if (is_val and args.val_tokens > 0) else args.tokens_per_shard
        if args.max_tokens:
            target = min(target, args.max_tokens - total_tokens)
        if target <= 0:
            break
        sum_w = sum(s.weight for s in sources if not s.exhausted)
        quantum = max(1, min(4096, target // (max(1, int(sum_w)) * 8)))
        arr, n = fill_shard(sources, target, quantum)
        if n == 0:
            print("没有产出任何 token")
            break
        split = "val" if is_val else "train"
        filename = out_dir / f"{args.prefix}_{split}_{shard_index:06d}.npy"
        atomic_save_npy(filename, arr)
        total_tokens += n
        run_tokens += n
        shard_index += 1
        dt = time.time() - last_t
        print(f"已写 {filename}  {n:,} tokens  （累计 {total_tokens:,} tokens，本段 {n/max(dt,1e-9):,.0f} tok/s）", flush=True)
        last_t = time.time()
        state = {
            "shard_index": shard_index,
            "total_tokens": total_tokens,
            "tokens_per_shard": args.tokens_per_shard,
            "val_shards": args.val_shards,
            "val_tokens": args.val_tokens,
            "tokenizer": args.tokenizer,
            "vocab_size": args.vocab_size,
            "sources": [s.state() for s in sources],
        }
        atomic_write_json(state_path, state)
        if n < target:
            print("数据源提前耗尽，已写出不足一个分片的尾片并结束")
            break
    print(f"完成：共写出 {shard_index} 个分片，{total_tokens:,} tokens（本次新增 {run_tokens:,}），目录 {out_dir}")


if __name__ == "__main__":
    main()
