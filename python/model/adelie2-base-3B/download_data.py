"""从 ModelScope 下载预训练语料（纯标准库，无需 modelscope / datasets 客户端）。

支持内置预设（60B 配方用到的通用/数学/代码/推理/指令数据），也支持任意 --dataset + --include。
文件按 dataset 分子目录保存，可断点续传（.part + HTTP Range），已完成文件按大小跳过。

用法示例：
    python download_data.py --list-presets
    python download_data.py --preset skypile_zh --out-dir data/raw --max-files 150 --dry-run
    python download_data.py --preset skypile_zh --out-dir data/raw --max-files 150
    python download_data.py --preset nemotron_math --out-dir data/raw
    python download_data.py --preset openmath_reasoning --out-dir data/raw --max-files 48
    python download_data.py --preset nemotron_code --out-dir data/raw --max-files 20
    python download_data.py --preset opencode_reasoning --out-dir data/raw
    python download_data.py --preset instruction --out-dir data/raw
    python download_data.py --dataset nv-community/Nemotron-CC-Math-v1 \
        --include "4plus/*.parquet" --out-dir data/raw --max-files 4

下完后的目录结构（例）：
    data/raw/modelscope__SkyPile-150B/data/2020-40_zh_head_0000.jsonl
    data/raw/nv-community__Nemotron-CC-Math-v1/4plus/part_000000.parquet
    ...
再交给 tokenize_data.py 做分词和按比例混合，见 DATA.md。
"""
import argparse
import errno
import fnmatch
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import quote

MS_API = "https://www.modelscope.cn/api/v1/datasets/{dataset}"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) Adelie-data-downloader"
DATA_EXTS = (".jsonl", ".json", ".csv", ".parquet")

# 60B 配比：通用 40B + 数学/代码/推理/指令 20B（权重见 DATA.md）
PRESETS = {
    "skypile_zh": {
        "dataset": "modelscope/SkyPile-150B",
        "roots": ["data"],
        "include": ["data/*.jsonl"],
        "note": "SkyPile-150B 中文通用网页语料：437 个 jsonl、约 665GB / 150B tokens（每文件约 1.2GB / 2.7 亿 tokens）；"
                "40B tokens 大约取 150 个文件（约 180GB）",
    },
    "chinese_fineweb_edu_v2": {
        "dataset": "opencsg/chinese-fineweb-edu-v2",
        "roots": ["data"],
        "include": ["data/*.parquet"],
        "note": "中文 FineWeb-Edu v2（替代/补充通用中文语料，625 个 parquet，每片约 1GB）",
    },
    "nemotron_math": {
        "dataset": "nv-community/Nemotron-CC-Math-v1",
        "roots": ["4plus"],
        "include": ["4plus/*.parquet"],
        "note": "Nemotron-CC-Math-v1 4plus 难度数学语料（46 个 parquet，每片约 1.1-1.4GB，字段 text）",
    },
    "openmath_reasoning": {
        "dataset": "AI-ModelScope/OpenMathReasoning",
        "roots": ["data"],
        "include": ["data/cot-*.parquet", "data/additional_problems-*.parquet"],
        "note": "OpenMathReasoning 数学推理（cot 144 个约 220MB + additional_problems 26MB；字段 problem/generated_solution）",
    },
    "numina_math": {
        "dataset": "ai-mo/NuminaMath-1.5",
        "roots": ["data"],
        "include": ["data/*.parquet"],
        "note": "NuminaMath-1.5 数学题解（3 个 parquet，约 0.5GB；字段 problem/solution）",
    },
    "nemotron_code": {
        "dataset": "jordangong/Nemotron-Pretraining-Code-v1",
        "roots": ["Synthetic-Code"],
        "include": ["Synthetic-Code/*.parquet"],
        "note": "Nemotron 预训练代码语料（100 个 parquet，每片约 700MB，字段 text）",
    },
    "opencode_reasoning": {
        "dataset": "AI-ModelScope/OpenCodeReasoning",
        "roots": ["split_0"],
        "include": ["split_0/*.parquet"],
        "note": "OpenCodeReasoning 代码推理（split_0 30 个 parquet，每片约 242MB；字段 input/output/solution）",
    },
    "openorca": {
        "dataset": "AI-ModelScope/OpenOrca",
        "roots": [],
        "include": ["1M-GPT4-Augmented.csv"],
        "note": "OpenOrca 指令数据 1M GPT4 增强版（1.8GB CSV；question/response，可选 system_prompt）",
    },
    "alpaca_gpt4_zh": {
        "dataset": "AI-ModelScope/alpaca-gpt4-data-zh",
        "roots": [],
        "include": ["train.csv"],
        "note": "Alpaca-GPT4 中文指令数据（31MB CSV；instruction/input/output）",
    },
    "codealpaca": {
        "dataset": "AI-ModelScope/CodeAlpaca-20k",
        "roots": [],
        "include": ["CodeAlpaca-20k.jsonl"],
        "note": "CodeAlpaca 20k 指令数据（7MB jsonl；instruction/input/output）",
    },
    "metamathqa": {
        "dataset": "AI-ModelScope/MetaMathQA",
        "roots": [],
        "include": ["default_train.jsonl"],
        "note": "MetaMathQA 数学指令数据（235MB jsonl；question/answer）",
    },
    "gsm8k": {
        "dataset": "AI-ModelScope/gsm8k",
        "roots": ["main"],
        "include": ["main/*.parquet"],
        "note": "GSM8K 小学数学（train 2.3MB + test 0.4MB；question/answer）",
    },
}

# 指令数据可以一条命令全下（数学/代码/推理/指令 20B 里的小体量指令部分）
INSTRUCTION_PRESETS = [
    "openorca", "alpaca_gpt4_zh", "codealpaca", "metamathqa", "gsm8k",
]


def _request(url, headers=None, method="GET", timeout=60):
    h = {"User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    return urllib.request.Request(url, headers=h, method=method)


def list_tree(dataset, root="", revision="master", page_size=200):
    """列出 ModelScope 数据集某个目录（自动翻页），返回 Data.Files 列表。"""
    all_files = []
    page = 1
    while True:
        params = f"Revision={quote(revision)}&PageSize={page_size}&PageNumber={page}"
        if root:
            params += f"&Root={quote(root)}"
        url = f"{MS_API.format(dataset=dataset)}/repo/tree?{params}"
        with urllib.request.urlopen(_request(url), timeout=30) as r:
            data = json.load(r)["Data"]
        files = data.get("Files") or []
        total = int(data.get("TotalCount") or 0)
        if not files:
            break
        all_files.extend(files)
        if len(all_files) >= total or len(files) < page_size:
            break
        page += 1
    # 按 Path 去重（翻页边界偶尔可能重复）
    seen, out = set(), []
    for f in all_files:
        p = f.get("Path")
        if p and p not in seen:
            seen.add(p)
            out.append(f)
    return out


def _derive_roots(includes):
    roots = set()
    for pat in includes:
        p = pat
        cut = len(p)
        for ch in "*?[":
            i = p.find(ch)
            if i != -1:
                cut = min(cut, i)
        prefix = p[:cut]
        # 取到最后一个目录分隔符
        root = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
        # 如果路径本身是精确文件（如 1M-GPT4-Augmented.csv），从根目录找
        if root and "." in root.rsplit("/", 1)[-1]:
            root = root.rsplit("/", 1)[0] if "/" in root else ""
        roots.add(root)
    return sorted(roots)


def discover_files(dataset, roots=None, includes=None, revision="master"):
    """递归遍历 roots，返回按 Path 排序且匹配 includes（fnmatch）的 blob 文件列表。"""
    includes = list(includes or [])
    roots = list(roots or [])
    if not roots:
        roots = _derive_roots(includes) if includes else [""]
    found = {}
    visited = set()

    def walk(root):
        if root in visited:
            return
        visited.add(root)
        try:
            files = list_tree(dataset, root, revision)
        except Exception as e:
            print(f"列目录失败 {dataset} Root={root!r}: {e}", file=sys.stderr)
            return
        for f in files:
            path = f.get("Path") or ""
            if f.get("Type") == "tree":
                walk(path)
            else:
                if includes:
                    if not any(fnmatch.fnmatch(path, pat) for pat in includes):
                        continue
                elif not path.endswith(DATA_EXTS):
                    continue
                found[path] = f

    for r in roots:
        walk(r)
    return [found[p] for p in sorted(found)]


def download_url(dataset, path, revision="master"):
    return (f"{MS_API.format(dataset=dataset)}/repo?Revision={quote(revision)}"
            f"&FilePath={quote(path)}")


def _download_one(dataset, entry, local_path, revision="master", retries=3):
    """下载单个文件：.part + Range 续传，完成后原子重命名。"""
    expected = int(entry.get("Size") or 0)
    path = entry["Path"]
    if os.path.exists(local_path) and (expected <= 0 or os.path.getsize(local_path) == expected):
        return "skip", os.path.getsize(local_path)
    os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
    part_path = local_path + ".part"
    url = download_url(dataset, path, revision)

    for attempt in range(1, retries + 1):
        try:
            have = os.path.getsize(part_path) if os.path.exists(part_path) else 0
            if expected > 0 and have > expected:
                os.remove(part_path)
                have = 0
            headers = {"User-Agent": USER_AGENT}
            if have > 0 and expected > 0 and have < expected:
                headers["Range"] = f"bytes={have}-"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=120) as r:
                status = getattr(r, "status", 200)
                mode = "ab" if (have > 0 and status == 206) else "wb"
                if mode == "wb":
                    have = 0
                total = expected or (int(r.headers.get("Content-Length") or 0) + have)
                last_print = time.time()
                done = have
                with open(part_path, mode) as f:
                    while True:
                        chunk = r.read(1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        if time.time() - last_print >= 15:
                            pct = (done / total * 100) if total else 0
                            print(f"    {path}: {done/1e6:.0f}/{total/1e6:.0f} MB ({pct:.1f}%)", flush=True)
                            last_print = time.time()
            size = os.path.getsize(part_path)
            if expected > 0 and size != expected:
                raise IOError(f"大小不符：期望 {expected}，实际 {size}")
            os.replace(part_path, local_path)
            return "ok", size
        except Exception as e:
            print(f"  第 {attempt}/{retries} 次下载失败 {dataset}/{path}: {e}", file=sys.stderr, flush=True)
            if isinstance(e, OSError) and getattr(e, "errno", None) == errno.ENOSPC:
                raise SystemExit(
                    f"磁盘空间不足：{local_path} 写到一半失败（未完成的文件留在 {part_path}）。\n"
                    f"请用 --out-dir 换到更大的磁盘，或清理空间后重跑同一命令（会从 .part 续传）。")
            if attempt == retries:
                raise
            time.sleep(2 * attempt)
    raise RuntimeError("unreachable")


def _free_bytes(path):
    """返回保存 path 的文件系统剩余字节数（向上找已存在的目录）。"""
    p = os.path.abspath(path)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def main():
    parser = argparse.ArgumentParser(description="从 ModelScope 下载 adelie2 预训练语料（支持断点续传）")
    parser.add_argument("--preset", choices=sorted(PRESETS.keys()),
                        help="内置数据集预设，见 --list-presets")
    parser.add_argument("--dataset", help="自定义 ModelScope 数据集，如 nv-community/Nemotron-CC-Math-v1")
    parser.add_argument("--include", action="append", default=[], metavar="GLOB",
                        help="文件路径通配符（可多次），如 '4plus/*.parquet'；不写则下载所有数据格式文件")
    parser.add_argument("--root", action="append", default=[], metavar="DIR",
                        help="只递归该目录（可多次）；不写则由 --include 自动推断")
    parser.add_argument("--revision", default="master")
    parser.add_argument("--out-dir", default="data/raw", help="本地保存根目录（默认 data/raw）")
    parser.add_argument("--offset", type=int, default=0, help="跳过前 N 个匹配文件（分批下载用）")
    parser.add_argument("--max-files", type=int, default=0, help="最多下载多少文件（0 不限），用于控制 60B 配比")
    parser.add_argument("--max-bytes", type=float, default=0, help="最多下载多少字节（0 不限；支持 1e9 / 180e9 写法）")
    parser.add_argument("--dry-run", action="store_true", help="只列出匹配文件和总大小，不下载")
    parser.add_argument("--ignore-disk-check", action="store_true",
                        help="跳过下载前的磁盘剩余空间检查")
    parser.add_argument("--list-presets", action="store_true", help="列出所有内置预设并退出")
    args = parser.parse_args()

    if args.list_presets:
        print("内置预设：")
        for k in sorted(PRESETS):
            p = PRESETS[k]
            print(f"  {k:24s} {p['dataset']:42s} include={p['include']}")
            print(f"  {'':24s} {p['note']}")
        print(f"\ninstruction 组合预设命令可一次下完：{' '.join(INSTRUCTION_PRESETS)}")
        return

    # 解析要下载的数据集列表（--preset / --dataset / 默认指令组合）
    jobs = []  # (dataset, roots, includes)
    if args.preset:
        p = PRESETS[args.preset]
        jobs.append((p["dataset"], args.root or p["roots"], args.include or p["include"]))
    elif args.dataset:
        jobs.append((args.dataset, args.root, args.include))
    elif args.include:
        parser.error("使用 --include 时需要同时给 --dataset 或 --preset")
    else:
        parser.error("请指定 --preset 或 --dataset（先运行 --list-presets 看看）")

    out_root = os.path.abspath(args.out_dir)
    selected = []
    for dataset, roots, includes in jobs:
        files = discover_files(dataset, roots, includes, args.revision)
        if not files:
            print(f"警告：{dataset} 没有匹配的文件（roots={roots}, include={includes}）", file=sys.stderr)
        for f in files:
            selected.append((dataset, f))
    if args.offset:
        selected = selected[args.offset:]
    if args.max_files > 0:
        selected = selected[:args.max_files]

    max_bytes = int(args.max_bytes)
    # 先按 max_bytes 过滤并打印计划
    plan, total_bytes = [], 0
    for dataset, f in selected:
        size = int(f.get("Size") or 0)
        if max_bytes and total_bytes + size > max_bytes and plan:
            print(f"达到 --max-bytes 上限，停在 {len(plan)} 个文件（约 {total_bytes/1e9:.2f} GB）")
            break
        plan.append((dataset, f))
        total_bytes += size
    selected = plan
    print(f"匹配 {len(selected)} 个文件，总大小约 {total_bytes/1e9:.2f} GB（{total_bytes/1024**3:.2f} GiB）")
    for dataset, f in selected:
        local_path = os.path.join(out_root, dataset.replace("/", "__"), f["Path"])
        exists = os.path.exists(local_path) and (
            int(f.get("Size") or 0) <= 0 or os.path.getsize(local_path) == int(f["Size"]))
        mark = "✓" if exists else " "
        print(f"  [{mark}] {dataset}/{f['Path']}  ({int(f.get('Size') or 0)/1e6:.1f} MB)")
    if args.dry_run:
        return
    # 下载前检查剩余空间，避免下到一半才发现磁盘满
    if not args.ignore_disk_check:
        need = 0
        for dataset, f in selected:
            local_path = os.path.join(out_root, dataset.replace("/", "__"), f["Path"])
            expected = int(f.get("Size") or 0)
            if os.path.exists(local_path) and (expected <= 0 or os.path.getsize(local_path) == expected):
                continue
            need += expected
        free = _free_bytes(out_root)
        if free is not None:
            print(f"目标磁盘剩余约 {free/1e9:.2f} GB，本次还需下载约 {need/1e9:.2f} GB")
            if free < need:
                raise SystemExit(
                    f"磁盘空间不足：{out_root} 所在文件系统只剩 {free/1e9:.2f} GB，"
                    f"本次要下 {need/1e9:.2f} GB。\n"
                    f"请换 --out-dir 到更大的磁盘，或用 --max-files / --max-bytes 减小本次下载量"
                    f"（确认没问题可加 --ignore-disk-check 跳过检查）。")

    done_bytes, done_files, skipped = 0, 0, 0
    t0 = time.time()
    for idx, (dataset, f) in enumerate(selected, 1):
        local_path = os.path.join(out_root, dataset.replace("/", "__"), f["Path"])
        print(f"[{idx}/{len(selected)}] {dataset}/{f['Path']} -> {local_path}")
        status, size = _download_one(dataset, f, local_path, args.revision)
        if status == "skip":
            skipped += 1
            print(f"  已存在，跳过（{size/1e6:.1f} MB）")
        else:
            done_files += 1
            done_bytes += size
            print(f"  完成（{size/1e6:.1f} MB，用时 {time.time()-t0:.1f}s 累计）")
    print(f"下载结束：新下载 {done_files} 个文件 {done_bytes/1e9:.2f} GB，跳过已存在 {skipped} 个，保存到 {out_root}")


if __name__ == "__main__":
    main()
