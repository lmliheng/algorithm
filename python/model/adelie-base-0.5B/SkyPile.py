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

# 假设你用 modelscope download 下到了这个目录（见下方命令）
# modelscope download --dataset modelscope/SkyPile-150B \
#   --include "data/2020-40_zh_head_00*.jsonl" \
#   --local_dir /workspace/adelie/data
# modelscope download --dataset modelscope/SkyPile-150B \
#   --include "data/2020-*_zh_head_*.jsonl" \
#   --local_dir /workspace/adelie/data
SKYPILE_DIR = "/workspace/adelie/"
jsonl_files = sorted(glob.glob(os.path.join(SKYPILE_DIR, "**", "*.jsonl"), recursive=True))
assert jsonl_files, f"没找到 jsonl 文件，检查 {SKYPILE_DIR}"
print(f"找到 {len(jsonl_files)} 个 jsonl 分片")

fw = load_dataset(
    "json",
    data_files=jsonl_files,
    split="train",
    streaming=True,
)

enc = Tokenizer.from_pretrained("Qwen/Qwen3-0.6B-Base")  
tok = enc.compile() if hasattr(enc, "compile") else enc   # tokenizers 1.0.0 需要 compile() 并接收返回值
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
    nprocs = max(1, os.cpu_count() // 2)
    with mp.Pool(nprocs) as pool:
        shard_index = 0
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