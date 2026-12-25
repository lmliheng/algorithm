import os
import glob
import multiprocessing as mp
import numpy as np
from datasets import load_dataset
from tqdm import tqdm
from tokenizers import Tokenizer
local_dir = "data"
shard_size = int(1e8)  # 100M tokens per shard
DATA_CACHE_DIR = os.path.join(os.path.dirname(__file__), local_dir)
os.makedirs(DATA_CACHE_DIR, exist_ok=True)


# modelscope download --dataset modelscope/SkyPile-150B \
#   --include "data/2020-40_zh_*.jsonl" \
#   --include "data/2020-45_zh_*.jsonl" \
#   --local_dir /workspace/adelie/data
# ls data/data/*.jsonl
# mkdir -p /workspace/done_jsonl && mv data/data/*.jsonl /workspace/done_jsonl/ 把解析过的jsonl挪位置
# 全量是 437 个 jsonl、665 GB，每个 jsonl 约 1.2GB，约 2.7 亿 token， 约 2.5 个 100M 分片


SKYPILE_DIR = "/workspace/adelie/"
jsonl_files = sorted(glob.glob(os.path.join(SKYPILE_DIR, "data", "data", "*.jsonl"))) # jsonal注意别把sft 数据带进去
assert jsonl_files, f"没找到 jsonl 文件，检查 {SKYPILE_DIR}"
print(f"找到 {len(jsonl_files)} 个 jsonl 分片")

fw = load_dataset(
    "json",
    data_files=jsonl_files,
    split="train",
    streaming=True,
)

enc = Tokenizer.from_pretrained("Qwen/Qwen3-0.6B-Base")  
tok= enc.compile()
eot = tok.get_vocab_size()

def tokenize(doc):
    tokens = [eot]
    tokens.extend(tok.encode(doc["text"],add_special_tokens=False).ids)
    tokens_np = np.array(tokens)
    VOCAB_SIZE = 151936          # 和 train.py 里 AdelieConfig.vocab_size 保持一致
    assert (0 <= tokens_np).all() and (tokens_np < VOCAB_SIZE).all(), \
    "token id out of vocab range"
    return tokens_np.astype(np.int32)


def write_datafile(filename, tokens_np):
    np.save(filename, tokens_np)


if __name__ == "__main__":
    nprocs = max(1, min(os.cpu_count() // 2, 16))
    train_shards = sorted(glob.glob(os.path.join(DATA_CACHE_DIR, "skypile_train_*.npy")))
    shard_index = int(os.path.basename(train_shards[-1])[14:20]) + 1 if train_shards else 0
    print(f"已有 {len(train_shards)} 个 train 分片，从 shard {shard_index} 开始写")
    with mp.Pool(nprocs) as pool:
        # shard_index = 0
        all_tokens_np = np.empty((shard_size,), dtype=np.int32)
        token_count = 0
        progress_bar = None

        for tokens in pool.imap(tokenize, fw, chunksize=16):
            if token_count + len(tokens) < shard_size:
                all_tokens_np[token_count:token_count + len(tokens)] = tokens
                token_count += len(tokens)
                if progress_bar is None:
                    progress_bar = tqdm(total=shard_size, unit="tokens",
                                        desc=f"Shard {shard_index}")
                progress_bar.update(len(tokens))
            else:
                split = "val" if shard_index == 0 else "train"
                filename = os.path.join(DATA_CACHE_DIR,
                                        f"skypile_{split}_{shard_index:06d}.npy")
                remainder = shard_size - token_count
                progress_bar.update(remainder)
                all_tokens_np[token_count:token_count + remainder] = tokens[:remainder]
                write_datafile(filename, all_tokens_np)
                shard_index += 1
                progress_bar = None
                all_tokens_np[0:len(tokens) - remainder] = tokens[remainder:]
                token_count = len(tokens) - remainder

        if token_count != 0:
            split = "val" if shard_index == 0 else "train"
            filename = os.path.join(DATA_CACHE_DIR,
                                    f"skypile_{split}_{shard_index:06d}.npy")
            write_datafile(filename, all_tokens_np[:token_count])