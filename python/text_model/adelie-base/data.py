"""把中英文语料 tokenize 成 uint16 的 npy 分片，给 train.py 用。

分词器换成现成的中英双语词表（默认 01-ai/Yi-6B，63,992 词），不再自己训 BPE：
  - Yi 的 tokenizer.json 是 SentencePiece 导出的 BPE，中英都覆盖，中文约 0.57 token/字符
  - 词表 < 65,536，所以分片仍然可以用 uint16，磁盘和内存都省一半
  - 换别的分词器只需 --tokenizer 指过去：HF 仓库名或本地目录都行，前提是词表 ≤ 65,535

数据源（--zh-ratio 决定中英按 token 怎么配比；同一语言的多来源平分该语言的份额）：
  zh: shjwudp/chinese-c4          —— 清洗过的中文 C4，201 万篇 / 均 849 字符 / 约 0.97B token
      opencsg/chinese-fineweb-edu —— 中文教育网页，约 8463 万篇 / 均 1313 字符 / 约 60B token
  en: HuggingFaceFW/fineweb-edu   —— 英文教育网页 sample-10BT，约 10B token

规模说明（2026-12-09 用 HF datasets-server 抽样 + 仓库字节数核对）：
  中文池合计约 60B token，4B 预算里给中文一半（2B）只用掉 3%，不会重复；c4 那 0.97B
  会先用完，之后中文配额自动由 fineweb-edu 补足（mixed_stream 里某源读完就跳过）。
  之前这里写的「中文上限 1.7B」是把 fineweb-edu 已索引的 120 万行当成了全量，是错的。

用法：
    python data.py --total-tokens 4e9 --zh-ratio 0.75   # 中文为主
    python data.py --total-tokens 2e6 --shard-size 1e6 --val-docs 50   # 冒烟测试

产物：<out-dir>/adelie_{val,train}_00000N.npy，uint16，文档之间用 <|endoftext|> 分隔。
"""

import argparse
import glob
import os

import numpy as np
from datasets import load_dataset
from multiprocessing import Pool
from transformers import AutoTokenizer

# 训练用的语料；tag 决定语言，--zh-ratio 决定语言之间的 token 配比。
# 每个源可以带 files=[本地 parquet 列表]，有就跳过 HF 流式读取（网络差时先 fetch_raw.py 预下载）。
LANG_SOURCES = [
    # 中文主源：v2 结构干净（625 个大小均匀的 parquet，字段 text/score/source），1 片约 0.37B token
    dict(tag="zh", name="opencsg/chinese-fineweb-edu-v2", config="default", split="train", text_field="text"),
    # 英文源：sample-10BT 共 890 个 parquet，1 片约 2.3 GB
    dict(tag="en", name="HuggingFaceFW/fineweb-edu",      config="sample-10BT", split="train", text_field="text"),
]

# 不再默认使用这两个源，原因记录在此，免得以后再踩：
#   shjwudp/chinese-c4（0.97B token）—— jsonl.zst 全量 22.9 GB，只换来不到 1B token，
#       下载成本是 v2 的 3 倍以上；需要通用网页风格时再用 --local-parquet 单独挂一个源。
#   opencsg/chinese-fineweb-edu（v1）—— 仓库是子语料拼起来的（IndustryCorpus/ 里是图片），
#       load_dataset 会把它当图片数据集，读出来 text 为空，不能直接用。
C4_SOURCE = dict(tag="zh", name="shjwudp/chinese-c4", config="default", split="train", text_field="text")

_TOKENIZER = None


def _init_worker(tokenizer_id):
    global _TOKENIZER
    _TOKENIZER = AutoTokenizer.from_pretrained(tokenizer_id)
    # 分词器默认 model_max_length=4096，长文档会刷一条警告；我们不做 padding/truncation，
    # 真正的截断在写分片时按 shard-size 做，所以这里把上限放开，日志干净
    _TOKENIZER.model_max_length = int(1e9)


def _encode_batch(items):
    """在 worker 里跑：[(tag, text)] -> [(tag, ids)]，整批过一遍分词器快得多。"""
    tags = [t for t, _ in items]
    texts = [x for _, x in items]
    ids_list = _TOKENIZER(texts, add_special_tokens=False)["input_ids"]
    return list(zip(tags, ids_list))


def batched(it, n):
    buf = []
    for x in it:
        buf.append(x)
        if len(buf) >= n:
            yield buf
            buf = []
    if buf:
        yield buf


def open_source(s):
    """本地 parquet 优先，否则走 HF 流式。"""
    files = s.get("files")
    if files:
        return iter(load_dataset("parquet", data_files={"train": list(files)}, split="train",
                                 streaming=True))
    return iter(load_dataset(s["name"], s["config"], split=s["split"], streaming=True))


def mixed_stream(sources, weights):
    """按权重轮流取文档：每次选「折算进度」最小的那个源，某源读完自动跳过。

    权重按「源」给出（同一语言平分），但某源读完后它的份额要转给同语言的其它源：
    否则 chinese-c4（约 0.97B）耗尽以后，中文只剩 fineweb-edu 一个源、却还按半个源
    的权重推进，中文实际只能拿到目标的一半（50% 掉到 33%）。所以进度用
    「已读字符 / 该源当前有效权重」累加，有效权重 = 该语言总配额 / 该语言还活着的源数。
    """
    iters = [open_source(s) for s in sources]
    tags = [s["tag"] for s in sources]
    lang_total = {}
    for t, w in zip(tags, weights):
        lang_total[t] = lang_total.get(t, 0.0) + w

    progress = [0.0] * len(sources)
    done = [False] * len(sources)
    doc_index = [0] * len(sources)

    while not all(done):
        alive = [i for i in range(len(sources)) if not done[i] and weights[i] > 0]
        if not alive:
            return
        alive_per_lang = {}
        for i in alive:
            alive_per_lang[tags[i]] = alive_per_lang.get(tags[i], 0) + 1
        eff = {i: lang_total[tags[i]] / alive_per_lang[tags[i]] for i in alive}

        i = min(alive, key=lambda j: progress[j])
        try:
            doc = next(iters[i])
        except StopIteration:
            done[i] = True
            print(f"  [data] 源 {sources[i]['name']} 已读完（{doc_index[i]} 篇），"
                  f"配额转给同语言的其它源", flush=True)
            continue
        text = doc.get(sources[i]["text_field"]) or ""
        yield i, doc_index[i], text
        doc_index[i] += 1
        progress[i] += max(len(text), 1) / eff[i]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tokenizer", default="01-ai/Yi-6B", help="HF 仓库名或本地分词器目录")
    ap.add_argument("--out-dir", default="zh_en_mix")
    ap.add_argument("--total-tokens", type=float, default=4e9, help="训练集总 token 预算")
    ap.add_argument("--shard-size", type=int, default=int(1e8), help="每个分片的 token 数")
    ap.add_argument("--zh-ratio", type=float, default=0.75, help="中文在训练集里的 token 占比（默认中文为主）")
    ap.add_argument("--val-docs", type=int, default=2000, help="每个源拿来当 val 的文档数")
    ap.add_argument("--zh-parquet", nargs="+", default=None,
                    help="本地中文 parquet 的 glob，可给多个（每个算一个源，平分中文配额）")
    ap.add_argument("--en-parquet", nargs="+", default=None, help="本地英文 parquet 的 glob，可给多个")
    ap.add_argument("--num-proc", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--batch-size", type=int, default=32, help="每个 worker 一次分词多少篇")
    args = ap.parse_args()

    tok = AutoTokenizer.from_pretrained(args.tokenizer)
    tok.model_max_length = int(1e9)
    vocab_size = len(tok)
    assert vocab_size <= 65535, f"词表 {vocab_size} 超过 uint16 上限，请换更小的分词器"
    eot = tok.eos_token_id
    assert eot is not None, "分词器没有 eos token，无法作为文档分隔符"
    print(f"分词器 {args.tokenizer}：词表 {vocab_size}，分隔符 {tok.eos_token} id={eot}")
    print(f"目标 {args.total_tokens/1e9:.2f}B token，中文占比 {args.zh_ratio:.0%}，"
          f"分片 {args.shard_size/1e6:.0f}M，val 每源 {args.val_docs} 篇")

    os.makedirs(args.out_dir, exist_ok=True)

    # 本地 parquet 优先：给了 --zh-parquet / --en-parquet 就用本地文件，不再走 HF 流式
    sources = list(LANG_SOURCES)
    for lang, patterns in (("zh", args.zh_parquet), ("en", args.en_parquet)):
        if not patterns:
            continue
        sources = [s for s in sources if s["tag"] != lang]
        for k, pattern in enumerate(patterns):
            files = sorted(glob.glob(pattern, recursive=True))
            assert files, f"{pattern} 没匹配到文件，先跑 fetch_raw.py 下载"
            sources.append(dict(tag=lang, name=f"local-{lang}{k}", config="", split="train",
                                text_field="text", files=files))
            print(f"  {lang}: 本地 {len(files)} 个 parquet（{pattern}）")

    tags = [s["tag"] for s in sources]
    # 同一语言的多个来源平分该语言的配额
    n_zh = sum(1 for t in tags if t == "zh")
    n_en = sum(1 for t in tags if t == "en")
    weights = [args.zh_ratio / n_zh if t == "zh" else (1.0 - args.zh_ratio) / n_en for t in tags]

    # val 文本在 feed 推进的过程中顺手收集（val 就是每个源最开头那几篇）
    val_texts = {t: [] for t in set(tags)}

    def feed():
        for i, idx, text in mixed_stream(sources, weights):
            if idx < args.val_docs:
                val_texts[tags[i]].append(text)
                continue
            yield tags[i], text

    per_tag = {t: 0 for t in set(tags)}
    shard_index = 0
    saved = 0                       # 已经落盘的 token 数（含分隔符）
    buf = np.empty((args.shard_size,), dtype=np.uint16)
    n = 0

    def save_shard(count):
        nonlocal shard_index, saved
        path = os.path.join(args.out_dir, f"adelie_train_{shard_index:06d}.npy")
        np.save(path, buf[:count])
        print(f"  写入 {path}  {count/1e6:.1f}M token")
        shard_index += 1
        saved += count

    with Pool(args.num_proc, initializer=_init_worker, initargs=(args.tokenizer,)) as pool:
        for batch in pool.imap(_encode_batch, batched(feed(), args.batch_size), chunksize=4):
            for tag, ids in batch:
                if not ids:
                    continue
                if len(ids) >= args.shard_size:        # 单篇超长文档，截断保平安
                    ids = ids[: args.shard_size - 1]
                per_tag[tag] += len(ids)

                need = 1 + len(ids)                     # 前面还要放一个分隔符
                if n + need > args.shard_size:
                    # 先把这个分片填满再开新的
                    take = args.shard_size - n - 1
                    buf[n] = eot
                    buf[n + 1:n + 1 + take] = ids[:take]
                    save_shard(args.shard_size)
                    ids = ids[take:]
                    n = 0
                    if not ids:
                        continue
                    need = 1 + len(ids)

                buf[n] = eot
                buf[n + 1:n + 1 + len(ids)] = ids
                n += need

            if saved + n >= args.total_tokens:
                break

    # 尾巴太短就别单独成片：几十 KB 的分片会让训练端读到一个不够一个 batch 的数组
    if n >= 1000:
        save_shard(n)
    elif n:
        print(f"  丢弃末尾 {n} 个 token（不足 1000，不值得单独成片）")

    # ---- val 落盘 ----
    val_ids = []
    for t in tags:
        for text in val_texts[t]:
            val_ids.append(eot)
            val_ids.extend(tok(text, add_special_tokens=False)["input_ids"])
    val_path = os.path.join(args.out_dir, "adelie_val_000000.npy")
    np.save(val_path, np.asarray(val_ids, dtype=np.uint16))
    print(f"  写入 {val_path}  {len(val_ids)/1e6:.2f}M token"
          f"（zh {len(val_texts['zh'])} 篇 / en {len(val_texts['en'])} 篇）")

    print("\n完成：")
    print(f"  train 分片 {shard_index} 个，共 {saved/1e9:.2f}B token"
          f"（中文 {per_tag['zh']/1e9:.2f}B / 英文 {per_tag['en']/1e9:.2f}B）")
    if saved:
        print(f"  实际中文占比 {per_tag['zh']/sum(per_tag.values()):.1%}（目标 {args.zh_ratio:.0%}）")
    print(f"  下一步：DATA_DIR={args.out_dir} python train.py")


if __name__ == "__main__":
    main()
