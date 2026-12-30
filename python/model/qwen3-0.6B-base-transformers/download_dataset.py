# -*- coding: utf-8 -*-
"""
下载动物图片数据集并生成 train.jsonl / val.jsonl + images/，格式与 qwen3-VL.py 的 ImageTextDataset 一致：
    {"image": "cat_000.jpg", "question": "图片中是什么动物？", "answer": "这是一只猫。"}

数据来源：Wikimedia Commons（自由授权），按分类取照片缩略图（宽 512px，足够 CLIP 224 预处理）。
用法：
    python download_dataset.py                      # 默认每类 20 张，20% 进 val.jsonl
    python download_dataset.py --per-category 100   # 每类 100 张（80 训练 / 20 验证）
    python download_dataset.py --per-category 100 --val-ratio 0.2
    python download_dataset.py --val-ratio 0        # 不切验证集，全部写 train.jsonl
"""
import argparse
import json
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "AdelieDatasetScript/1.0 (local educational demo)"

# (文件名前缀, Commons 分类, 中文动物名, 量词)
CATEGORIES = [
    ("cat", "Cats", "猫", "只"),
    ("dog", "Dogs", "狗", "只"),
    ("horse", "Horses", "马", "匹"),
    ("rabbit", "Rabbits", "兔子", "只"),
    ("cattle", "Cattle", "牛", "头"),
    ("duck", "Ducks", "鸭子", "只"),
]

QUESTIONS = [
    "图片中是什么动物？",
    "图片里是什么动物？",
    "图中是什么动物？",
]

THUMB_WIDTH = 512


def windows_system_proxy():
    """读取 Windows 系统代理（注册表），没有设置则返回 None。"""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
            server = winreg.QueryValueEx(key, "ProxyServer")[0]
        if enabled and server:
            if "://" not in server:
                server = "http://" + server
            return server
    except Exception:
        pass
    return None


def make_session(quiet=False):
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    # 先看环境变量，再看 Windows 系统代理
    proxy = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
        or windows_system_proxy()
    )
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
        if not quiet:
            print(f"使用代理: {proxy}")
    return session


_tls = threading.local()


def thread_session():
    """每个下载线程一个自己的 Session。"""
    if not hasattr(_tls, "session"):
        _tls.session = make_session(quiet=True)
    return _tls.session


def request_json(session, params, delay=1.5, retries=5):
    """带限流重试的 API 请求。"""
    for attempt in range(retries):
        try:
            resp = session.get(API, params=params, timeout=60)
            if resp.status_code == 429 or "too many requests" in resp.text[:200].lower():
                wait = delay * (2 ** attempt)
                print(f"  触发限流，等待 {wait:.0f}s 重试…")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            wait = delay * (attempt + 1)
            print(f"  请求失败（{exc}），{wait:.0f}s 后重试…")
            time.sleep(wait)
    return None


def list_category_files(session, category, want, delay=1.5):
    """列出分类下的图片文件，用 gcmcontinue 翻页，最多收集 want 个候选。
    返回 [(title, mime, thumburl), ...]。
    """
    results = []
    cont = None
    while len(results) < want:
        params = {
            "action": "query",
            "format": "json",
            "generator": "categorymembers",
            "gcmtitle": f"Category:{category}",
            "gcmtype": "file",
            "gcmlimit": 50,
            "prop": "imageinfo",
            "iiprop": "url|mime|size",
            "iiurlwidth": THUMB_WIDTH,
        }
        if cont:
            params["gcmcontinue"] = cont
        data = request_json(session, params)
        if not data:
            break
        pages = (data.get("query") or {}).get("pages") or {}
        for page in pages.values():
            info = (page.get("imageinfo") or [{}])[0]
            mime = info.get("mime")
            if mime not in ("image/jpeg", "image/png"):
                continue
            width, height = info.get("width", 0), info.get("height", 0)
            if width < 300 or height < 300:
                continue  # 太小/图标类
            url = info.get("thumburl") or info.get("url")
            if url:
                results.append((page.get("title"), mime, url))
        cont = (data.get("continue") or {}).get("gcmcontinue")
        if not cont:
            break
        time.sleep(delay)
    return results[:want]


def download_image(url, dest, retries=3):
    """下载单张图片（每个线程用自己的 Session），成功返回 True。"""
    session = thread_session()
    for attempt in range(retries):
        try:
            resp = session.get(url, timeout=60)
            if resp.status_code == 429:
                time.sleep(2 * (attempt + 1))
                continue
            resp.raise_for_status()
            if len(resp.content) < 1000:  # 基本不是正常图片
                return False
            dest.write_bytes(resp.content)
            return True
        except requests.RequestException:
            time.sleep(1 + attempt)
    return False


def write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description="下载动物图片并生成 train.jsonl / val.jsonl / images/")
    parser.add_argument("--out-dir", default=str(Path(__file__).resolve().parent), help="输出目录（默认脚本所在目录）")
    parser.add_argument("--per-category", type=int, default=20, help="每个分类下载多少张（默认 20）")
    parser.add_argument("--val-ratio", type=float, default=0.2, help="验证集比例（默认 0.2；0 表示不分验证集）")
    parser.add_argument("--seed", type=int, default=42, help="划分验证集的随机种子")
    parser.add_argument("--delay", type=float, default=1.5, help="API 请求间隔秒数（默认 1.5）")
    parser.add_argument("--workers", type=int, default=8, help="并发图片下载线程数（默认 8）")
    args = parser.parse_args()

    if not 0 <= args.val_ratio < 1:
        parser.error("--val-ratio 必须在 [0, 1) 之间")

    out_dir = Path(args.out_dir)
    image_dir = out_dir / "images"
    image_dir.mkdir(parents=True, exist_ok=True)

    session = make_session()
    rng = random.Random(args.seed)
    train_rows, val_rows = [], []

    for slug, category, zh_name, measure in CATEGORIES:
        print(f"[{category}] 查询分类…")
        want = max(int(args.per_category * 1.5), 10)
        candidates = list_category_files(session, category, want=want)
        time.sleep(args.delay)

        # 并发下载：每次取 workers 个候选并发下，已存在且非空的文件直接复用
        cat_rows = []
        failed = 0
        need = args.per_category
        for start in range(0, len(candidates), args.workers):
            if len(cat_rows) >= need:
                break
            chunk = list(enumerate(candidates[start:start + args.workers], start=start))
            jobs = []
            for idx, (_title, mime, url) in chunk:
                ext = ".jpg" if mime == "image/jpeg" else ".png"
                fname = f"{slug}_{idx:03d}{ext}"
                dest = image_dir / fname
                if dest.exists() and dest.stat().st_size > 1000:
                    jobs.append((idx, fname, None))  # 已下载过
                else:
                    jobs.append((idx, fname, url))

            ok_idx = {idx for idx, _fname, url in jobs if url is None}
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = {
                    pool.submit(download_image, url, image_dir / fname): idx
                    for idx, fname, url in jobs if url is not None
                }
                for fut, idx in futures.items():
                    if fut.result():
                        ok_idx.add(idx)

            for idx, fname, _url in jobs:
                if len(cat_rows) >= need:
                    break
                if idx not in ok_idx:
                    failed += 1
                    continue
                question = QUESTIONS[len(cat_rows) % len(QUESTIONS)]
                answer = f"这是一{measure}{zh_name}。"
                cat_rows.append({"image": fname, "question": question, "answer": answer})

        got = len(cat_rows)
        print(f"  下载 {got} 张，失败跳过 {failed} 张")

        if args.val_ratio > 0 and len(cat_rows) >= 2:
            rng.shuffle(cat_rows)
            n_val = max(1, int(round(len(cat_rows) * args.val_ratio)))
            n_val = min(n_val, len(cat_rows) - 1)  # 训练集至少留 1 张
            val_rows.extend(cat_rows[:n_val])
            train_rows.extend(cat_rows[n_val:])
            print(f"  -> train {len(cat_rows) - n_val} 张 / val {n_val} 张")
        else:
            train_rows.extend(cat_rows)

    train_path = out_dir / "train.jsonl"
    val_path = out_dir / "val.jsonl"
    write_jsonl(train_path, train_rows)
    print(f"完成：train {len(train_rows)} 条 -> {train_path}")
    if args.val_ratio > 0:
        write_jsonl(val_path, val_rows)
        print(f"      val   {len(val_rows)} 条 -> {val_path}")
    print(f"      图片  -> {image_dir}")


if __name__ == "__main__":
    main()
