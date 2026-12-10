"""【可选】在中英混合语料上训练一个自己的 BPE 词表，产出 tokenizer.json。

主流程不用这个脚本：data.py / train.py / infer.py 默认直接用现成的双语分词器
01-ai/Yi-6B（63,992 词，中英都覆盖）。只有当你想要一个更小、更省显存的词表，
或者想完全掌控词表内容时，才需要跑这个，然后 TOKENIZER=tokenizer.json 指过去。

为什么不用 tiktoken 的 gpt2 词表：它是纯英文 BPE，一个汉字要被切成 2~3 个 byte 级 token，
中文的 token 利用率和上下文长度都被浪费。中英混合模型的词表必须在含中文的语料上重新训。

用法：
    python train_tokenizer.py                                  # 默认 32k 词表，中英各 20 万篇
    python train_tokenizer.py --vocab-size 32768 --docs-per-source 300000
    python train_tokenizer.py --out tokenizer.json

注意：词表训完再跑 data.py；改了词表就必须重新生成数据分片，两者必须配对。
"""

import argparse

from datasets import load_dataset
from tokenizers import Tokenizer, decoders, models, pre_tokenizers, trainers

# 训练词表用的语料，配比只影响词表里中英 token 的比例，不影响 data.py 的训练配比
SOURCES = [
    dict(name="opencsg/chinese-fineweb-edu", config="default",    split="train", text_field="text"),
    dict(name="HuggingFaceFW/fineweb-edu",    config="sample-10BT", split="train", text_field="text"),
]

EOF_TOKEN = "<|endoftext|>"


def iter_corpus(sources, docs_per_source):
    """从每个语料源流式取前 N 篇，按源交替，避免词表被某一门语言主导。"""
    iters = []
    for s in sources:
        ds = load_dataset(s["name"], s["config"], split=s["split"], streaming=True)
        iters.append((s, iter(ds)))
    for _ in range(docs_per_source):
        for s, it in iters:
            try:
                doc = next(it)
            except StopIteration:
                continue
            text = doc.get(s["text_field"]) or ""
            if len(text) >= 200:          # 太短的样本对 BPE 合并没有信息量
                yield text


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vocab-size", type=int, default=32768)
    ap.add_argument("--docs-per-source", type=int, default=200000, help="每个语料源读多少篇")
    ap.add_argument("--min-frequency", type=int, default=2)
    ap.add_argument("--out", default="tokenizer.json")
    args = ap.parse_args()

    tok = Tokenizer(models.BPE(unk_token=None))
    # ByteLevel：任何字节都有对应 token，中文/emoji/罕见字都不会 OOV
    tok.pre_tokenizer = pre_tokenizers.ByteLevel(add_prefix_space=False)
    tok.decoder = decoders.ByteLevel()

    trainer = trainers.BpeTrainer(
        vocab_size=args.vocab_size,
        min_frequency=args.min_frequency,
        special_tokens=[EOF_TOKEN],
        initial_alphabet=pre_tokenizers.ByteLevel.alphabet(),   # 先占满 256 个 byte
        show_progress=True,
    )
    tok.train_from_iterator(iter_corpus(SOURCES, args.docs_per_source), trainer=trainer)
    tok.save(args.out)

    print(f"\n词表大小: {tok.get_vocab_size()}  -> {args.out}")
    print(f"{EOF_TOKEN} 的 id: {tok.token_to_id(EOF_TOKEN)}")

    # 用同一句话对比新词表与 gpt2 词表的压缩率，确认中文确实变省了
    samples = [
        "深度学习模型的预训练需要大量高质量的文本数据。",
        "The quick brown fox jumps over the lazy dog.",
    ]
    try:
        import tiktoken
        gpt2 = tiktoken.get_encoding("gpt2")
    except Exception:
        gpt2 = None
    print("\n压缩率对比（tokens / 字符数）：")
    for s in samples:
        n_new = len(tok.encode(s).ids)
        n_old = len(gpt2.encode_ordinary(s)) if gpt2 else -1
        print(f"  {n_new:3d} vs {n_old:3d}  ← {s}")


if __name__ == "__main__":
    main()
