"""
从 ModelScope 下载 SFT 数据并转成 adelie.py sft 直接能用的 data/sft.jsonl 格式：
    {"messages": [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]}

只用 Python 标准库直接走 ModelScope 的 HTTP 接口，不需要额外装 modelscope / datasets
（避免 modelscope 与 datasets 5.x 的版本冲突），边下载边转换。
用法（在 python/model/adelie-base-0.5B 目录下）：
    python sft_data.py                          # 默认 AI-ModelScope/train_0.5M_CN，前 50000 条
    python sft_data.py --limit 0                # 全量
    python sft_data.py --dataset AI-ModelScope/firefly-train-1.1M --limit 50000
    python sft_data.py --dataset_json data/raw.jsonl --limit 50000   # 用本地 json/jsonl

注：目前默认/推荐数据集的 jsonl 文件在仓库根目录；若有子目录，可用 --file 指定文件路径。
"""
import os
import json
import argparse
import urllib.request
from urllib.parse import quote

MS_API = "https://www.modelscope.cn/api/v1/datasets/{dataset}"


def list_jsonl_files(dataset, revision="master"):
    url = f"{MS_API.format(dataset=dataset)}/repo/tree?Revision={quote(revision)}"
    with urllib.request.urlopen(url, timeout=30) as r:
        data = json.load(r)
    files = [f["Path"] for f in data["Data"]["Files"]
             if f["Path"].endswith((".jsonl", ".json"))]
    return files


def iter_modelscope(dataset, file_path=None, revision="master"):
    """流式读取 ModelScope 数据集里的 jsonl，逐行 yield dict。"""
    files = [file_path] if file_path else list_jsonl_files(dataset, revision)
    assert files, f"{dataset} 下没有找到 jsonl/json 文件"
    for path in files:
        url = (f"{MS_API.format(dataset=dataset)}/repo?Revision={quote(revision)}"
               f"&FilePath={quote(path)}")
        print(f"下载 {dataset}/{path} ...")
        with urllib.request.urlopen(url, timeout=60) as r:
            for line in r:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                yield row


def to_messages(row):
    """兼容常见几种 SFT 数据字段，统一转成 messages 列表。"""
    # 1) 已经是 messages 格式（如 smoltalk-chinese）
    if isinstance(row.get("messages"), list):
        return row["messages"]

    # 2) instruction / input / output（如 AI-ModelScope/train_0.5M_CN、Belle）
    if "instruction" in row and "output" in row:
        user = str(row.get("instruction") or "").strip()
        extra = str(row.get("input") or "").strip()
        if extra:
            user = (user + "\n" + extra).strip()
        return [
            {"role": "user", "content": user},
            {"role": "assistant", "content": str(row.get("output") or "").strip()},
        ]

    # 3) input / target
    if "input" in row and "target" in row:
        return [
            {"role": "user", "content": str(row.get("input") or "").strip()},
            {"role": "assistant", "content": str(row.get("target") or "").strip()},
        ]

    # 4) conversations（sharegpt 风格：from/value 或 role/content）
    if isinstance(row.get("conversations"), list):
        role_map = {"human": "user", "gpt": "assistant", "user": "user", "assistant": "assistant"}
        msgs = []
        for m in row["conversations"]:
            role = m.get("role") or role_map.get(str(m.get("from", "")).lower())
            if role in ("user", "assistant"):
                msgs.append({"role": role, "content": str(m.get("value", m.get("content", ""))).strip()})
        return msgs

    raise ValueError(f"不认识的数据字段: {list(row.keys())}")


def iter_local(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                row = json.loads(line)
                if isinstance(row, list):           # 直接是 messages 列表
                    yield {"messages": row}
                else:                               # messages 字段或 instruction/output 等原始格式都行
                    yield row


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default="AI-ModelScope/train_0.5M_CN",
                        help="ModelScope 数据集 ID；也可用 --dataset_json 传本地 json/jsonl 文件")
    parser.add_argument("--file", default=None, help="指定数据集内的文件路径（默认自动找根目录 jsonl）")
    parser.add_argument("--dataset_json", default=None, help="本地 json/jsonl 文件路径（跳过下载）")
    parser.add_argument("--revision", default="master")
    parser.add_argument("--limit", type=int, default=50000, help="最多写多少条，0 表示全部")
    parser.add_argument("--out", default=os.path.join(here, "data", "sft.jsonl"))
    args = parser.parse_args()

    if args.dataset_json:
        ds = iter_local(args.dataset_json)
    else:
        ds = iter_modelscope(args.dataset, args.file, args.revision)

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    n = 0
    skipped = 0
    with open(args.out, "w", encoding="utf-8") as f:
        for row in ds:
            if not isinstance(row, dict):
                continue
            try:
                msgs = to_messages(row)
            except Exception:
                skipped += 1
                continue
            msgs = [{"role": m["role"], "content": str(m.get("content", "")).strip()}
                    for m in msgs if m.get("role") in ("system", "user", "assistant")]
            # 至少要有 user 和 assistant，且内容非空
            has_user = any(m["role"] == "user" and m["content"] for m in msgs)
            has_asst = any(m["role"] == "assistant" and m["content"] for m in msgs)
            if not (has_user and has_asst):
                skipped += 1
                continue
            # 过长样本丢弃，避免 train 时被截断丢掉后半段回答
            if sum(len(m["content"]) for m in msgs) > 8000:
                skipped += 1
                continue
            f.write(json.dumps({"messages": msgs}, ensure_ascii=False) + "\n")
            n += 1
            if n % 10000 == 0:
                print(f"已写入 {n} 条...")
            if args.limit and n >= args.limit:
                break
    print(f"完成：写入 {n} 条，跳过 {skipped} 条 -> {args.out}")


if __name__ == "__main__":
    main()
