"""把数据集仓库里的 parquet 分片并行下载到本地，供 data.py --zh-parquet 读。

为什么需要它：HF 的流式读取会先列仓库文件树（一个很长的 API 请求），在代理/镜像下容易
断连或卡死；而单文件下载稳定得多，并且可以多线程把带宽跑满。

用法：
  # 中文源：下前 3 个分片（约 2.9 GB，够 1B token）
  python fetch_raw.py --repo opencsg/chinese-fineweb-edu-v2 --out raw/zh --num 3

  # 英文源：fineweb-edu 按 crawl 分目录，指定前缀
  python fetch_raw.py --repo HuggingFaceFW/fineweb-edu --out raw/en \
      --startswith data/CC-MAIN-2013-20 --num 1

  # 直接给文件名
  python fetch_raw.py --repo X --out raw/x --files data/00000.parquet data/00001.parquet
"""

import argparse
import os

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")   # xet 走单独的 CAS 服务，代理下常卡住

from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: E402

from huggingface_hub import HfApi, hf_hub_download  # noqa: E402


def pick_files(api, repo, args):
    if args.files:
        return list(args.files)
    files = api.list_repo_files(repo, repo_type="dataset")
    files = [f for f in files if f.endswith(".parquet")]
    if args.startswith:
        files = [f for f in files if f.startswith(args.startswith)]
    files.sort()
    if args.num:
        files = files[: args.num]
    return files


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--out", required=True, help="下载目录，保留仓库内相对路径")
    ap.add_argument("--files", nargs="*", help="显式文件名（仓库内路径）")
    ap.add_argument("--startswith", default=None, help="只取这个前缀下的分片")
    ap.add_argument("--num", type=int, default=None, help="按排序取前 N 个分片")
    ap.add_argument("--workers", type=int, default=4, help="并发下载数")
    args = ap.parse_args()

    api = HfApi()
    files = pick_files(api, args.repo, args)
    if not files:
        raise SystemExit("没有匹配到 parquet 文件")

    # 预估体积：只下还没下完的
    todo = [f for f in files
            if not os.path.exists(os.path.join(args.out, f))
            or os.path.getsize(os.path.join(args.out, f)) == 0]
    print(f"{args.repo}: 选中 {len(files)} 个分片，其中 {len(todo)} 个待下载 -> {args.out}")

    total = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(hf_hub_download, args.repo, f, repo_type="dataset", local_dir=args.out): f
                for f in todo}
        for fut in as_completed(futs):
            name = futs[fut]
            try:
                path = fut.result()
                size = os.path.getsize(path)
                total += size
                print(f"  done {name}  {size/1e6:.0f} MB", flush=True)
            except Exception as e:
                print(f"  FAIL {name}: {type(e).__name__} {e}"[:300], flush=True)

    print(f"本次下载 {total/1e9:.2f} GB；目录现有：")
    for f in files:
        p = os.path.join(args.out, f)
        print(f"  {f}  {os.path.getsize(p)/1e6:.0f} MB" if os.path.exists(p) else f"  {f}  缺失")


if __name__ == "__main__":
    main()
