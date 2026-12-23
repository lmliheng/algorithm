import os
import math
import time
import inspect
import mindspore
import mindspore.nn as nn
import mindspore.ops as ops
import mindspore.ops.functional as F
from mindspore import amp
from mindspore.common.initializer import initializer, Normal, Zero
from tokenizers import Tokenizer


import mindspore
# 运行设备：Ascend NPU（没有 NPU 时改成 "CPU"）
# 新版本用 set_device；老版本退回 set_context，并显式用 PYNATIVE_MODE 方便写 Python 训练循环
if hasattr(mindspore, "set_device"):
    mindspore.set_device("Ascend")
else:
    mindspore.set_context(mode=mindspore.PYNATIVE_MODE, device_target="Ascend")


class CausalSelfAttention(nn.Cell):
    def __init__(self, config):
        super().__init__()
        assert config.n_embd % config.n_head == 0
        self.c_attn = nn.Dense(config.n_embd, 3 * config.n_embd)
        # output projection
        self.c_proj = nn.Dense(config.n_embd, config.n_embd)
        self.c_proj.scale_flag = True  # 标记：残差投影按 1/sqrt(2*n_layers) 初始化
        # regularization
        self.n_head = config.n_head
        self.n_embd = config.n_embd
        # 因果掩码：上三角（未来位置）为 1，算 attention 时加到 scores 上再减掉
        self.causal_mask = ops.triu(
            ops.ones((config.block_size, config.block_size), dtype=mindspore.float32), 1
        )

    def construct(self, x):
        B, T, C = x.shape
        qkv = self.c_attn(x)
        # 注意：MindSpore 的 ops.split 传整数时是「每块的大小」而不是块数，这里直接用切片拆 q/k/v
        q, k, v = qkv[:, :, :C], qkv[:, :, C:2 * C], qkv[:, :, 2 * C:]
        # (B, T, nh, hs) -> (B, nh, T, hs)
        k = ops.transpose(k.reshape((B, T, self.n_head, C // self.n_head)), (0, 2, 1, 3))
        q = ops.transpose(q.reshape((B, T, self.n_head, C // self.n_head)), (0, 2, 1, 3))
        v = ops.transpose(v.reshape((B, T, self.n_head, C // self.n_head)), (0, 2, 1, 3))
        # attention (materializes the large (T,T) matrix for all the queries and keys)
        att = ops.matmul(q, ops.transpose(k, (0, 1, 3, 2))) * (1.0 / math.sqrt(k.shape[-1]))
        # 未来位置加一个很大的负数（不用 -inf，避免 softmax 反向出 nan）
        mask = self.causal_mask[:T, :T].astype(att.dtype) * 1e4
        att = ops.softmax(att - mask, -1)
        y = ops.matmul(att, v)  # (B, nh, T, T) x (B, nh, T, hs) -> (B, nh, T, hs)
        y = ops.transpose(y, (0, 2, 1, 3)).reshape((B, T, C))  # 各头拼回 (B, T, C)
        # output projection
        y = self.c_proj(y)
        return y


class FeedFoward(nn.Cell):
    def __init__(self, config):
        super().__init__()
        self.c_fc = nn.Dense(config.n_embd, config.n_embd * 4)
        self.gelu = nn.GELU()  # 默认就是 tanh 近似，和 GPT-2 一致
        self.c_proj = nn.Dense(config.n_embd * 4, config.n_embd)  # Context Projection
        self.c_proj.scale_flag = True  # 标记：残差投影按 1/sqrt(2*n_layers) 初始化

    def construct(self, x):
        x = self.c_fc(x)
        x = self.gelu(x)
        x = self.c_proj(x)
        return x


class Block(nn.Cell):
    def __init__(self, config):
        super().__init__()
        self.ln_1 = nn.LayerNorm((config.n_embd,))
        self.ln_2 = nn.LayerNorm((config.n_embd,))
        self.attention = CausalSelfAttention(config)
        self.mlp = FeedFoward(config)

    def construct(self, x):
        x = x + self.attention(self.ln_1(x))
        x = x + self.mlp(self.ln_2(x))
        return x


class AdelieConfig:
    def __init__(self):
        # model
        self.block_size = 1024
        self.vocab_size = 151936  # Qwen3-0.6B 分词器实际 151665，向上补齐到 128 的倍数
        self.n_layers = 12
        self.n_head = 12
        self.n_embd = 768
        # Train
        self.total_batch_size = 524288  # ~0.5M，梯度累积
        self.B = 16  # micro batch size
        self.T = 1024  # sequence length
        # 学习率调度：预热 + 余弦退火
        self.max_lr = 6e-4  # 峰值学习率
        self.min_lr = 6e-5  # 最小学习率（max_lr / 10）
        self.warmup_steps = 10  # 预热步数（调试用小值）
        self.max_steps = 50  # 总训练步数

    def __repr__(self):
        args = ", ".join(f"{k}={v}" for k, v in dict(self.__dict__).items())
        return f"{self.__class__.__name__}({args})"


class dataloader_lite:
    """顺序取 token：本地文本文件一次性编码；流式数据集按需编码进 token 缓冲。"""
    def __init__(self, B, T, data_path=None, dataset=None, tokenizer=None):
        self.B = B
        self.T = T
        if tokenizer is None:
            tokenizer = Tokenizer.from_pretrained("Qwen/Qwen3-0.6B-Base")
            if hasattr(tokenizer, "compile"):   # tokenizers 1.0.0 需要 compile() 且要接收返回值
                tokenizer = tokenizer.compile()
        self.tk = tokenizer
        self.tokens = []  # 当前可用的 token 缓冲（Python list[int]）
        self.pos = 0      # 下一个窗口的起点
        self.dataset = None
        self.it = None
        if data_path is not None:
            with open(data_path, "r", encoding="utf-8") as f:
                text = f.read()
            self.tokens = self.tk.encode(text).ids
            if len(self.tokens) < B * T + 1:
                raise ValueError(f"语料太短: {len(self.tokens)} tokens < B*T+1={B*T+1}")
        elif dataset is not None:
            self.dataset = dataset
            self.it = iter(dataset)
        else:
            raise ValueError("data_path 和 dataset 至少要传一个")

    def _refill(self, need):
        # 流式数据集：不够 need 个 token 就继续读下一条文本并编码
        while len(self.tokens) - self.pos < need:
            try:
                row = next(self.it)
            except StopIteration:
                self.it = iter(self.dataset)  # 一轮读完就从头循环
                row = next(self.it)
            self.tokens.extend(self.tk.encode(row["text"]).ids)
        if self.pos > 1_000_000:
            # 丢掉已用完的前缀，避免缓冲一直变大
            del self.tokens[:self.pos]
            self.pos = 0

    def next_batch(self):
        B, T = self.B, self.T
        need = B * T + 1
        if self.dataset is not None:
            self._refill(need)
        elif self.pos + need > len(self.tokens):
            self.pos = 0  # 本地语料读完从头循环
        # cross_entropy 的 target 只支持 int32，Embedding 支持 int32/int64，这里统一用 int32
        buf = mindspore.tensor(self.tokens[self.pos:self.pos + need], dtype=mindspore.int32)
        self.pos += B * T
        x = buf[:-1].reshape((B, T))
        y = buf[1:].reshape((B, T))
        return x, y


class Adelie(nn.Cell):
    def __init__(self, config):
        super().__init__()
        self.config = config
        self.lm_head = nn.Dense(config.n_embd, config.vocab_size, has_bias=False)
        self.wte = nn.Embedding(config.vocab_size, config.n_embd)
        self.wpe = nn.Embedding(config.block_size, config.n_embd)
        self.h = nn.CellList([Block(config) for _ in range(config.n_layers)])
        self.ln_f = nn.LayerNorm((config.n_embd,))
        # 权重绑定：lm_head 和 wte 用同一个 Parameter（parameters_and_names 会按对象去重）
        self.lm_head.weight = self.wte.embedding_table
        self._init_weights()

    def _init_weights(self):
        # 正态初始化，std=0.02；残差投影再乘 1/sqrt(2*n_layers)
        std = 0.02
        for _, cell in self.cells_and_names():
            cell_std = std * (2 * self.config.n_layers) ** (-0.5) if getattr(cell, "scale_flag", False) else std
            if isinstance(cell, nn.Dense):
                # 注意：Normal(...) 是 Initializer 对象，要用 initializer() 包一层传 shape/dtype
                cell.weight.set_data(initializer(Normal(sigma=cell_std), cell.weight.shape, cell.weight.dtype))
                bias = getattr(cell, "bias", None)
                if bias is not None:
                    bias.set_data(initializer(Zero(), bias.shape, bias.dtype))
            elif isinstance(cell, nn.Embedding):
                cell.embedding_table.set_data(
                    initializer(Normal(sigma=cell_std), cell.embedding_table.shape, cell.embedding_table.dtype)
                )

    def construct(self, idx, target=None):
        B, T = idx.shape
        assert T <= self.config.block_size, f"cannot construct sequence of length {T}"
        pos = ops.arange(0, T, dtype=mindspore.int32)
        token_emb = self.wte(idx)  # (B, T, C)
        pos_emb = self.wpe(pos)    # (T, C)
        x = token_emb + pos_emb
        for block in self.h:
            x = block(x)
        x = self.ln_f(x)
        logits = self.lm_head(x)
        loss = None
        if target is not None:
            # ops.cross_entropy：input 只支持 float16/float32，类别索引 target 只支持 int32
            logits_fp32 = logits.astype(mindspore.float32)
            loss = ops.cross_entropy(
                logits_fp32.reshape((-1, logits_fp32.shape[-1])),
                target.reshape(-1).astype(mindspore.int32),
            )
        return logits, loss

    def get_lr(self, step):
        warmup_steps = self.config.warmup_steps
        max_steps = self.config.max_steps
        min_lr = self.config.min_lr
        max_lr = self.config.max_lr
        # 1) warmup 阶段：线性从 0 升到 max_lr
        if step < warmup_steps:
            return max_lr * (step + 1) / warmup_steps
        # 2) 超过 max_steps 后保持 min_lr
        if step >= max_steps:
            return min_lr
        # 3) cosine decay：从 max_lr 平滑降到 min_lr
        decay_ratio = (step - warmup_steps) / (max_steps - warmup_steps)
        assert 0 <= decay_ratio <= 1
        coeff = 0.5 * (1.0 + math.cos(math.pi * decay_ratio))
        return min_lr + coeff * (max_lr - min_lr)

    # 权重衰减：2D 权重衰减，偏置和 LayerNorm 不衰减
    def configure_optimizers(self, weight_decay, learning_rate, params=None):
        if params is None:
            params = self.trainable_params()  # 已按对象去重（weight tying 不会重复计入）
        decay_params = [p for p in params if p.ndim >= 2]
        nodecay_params = [p for p in params if p.ndim < 2]
        num_decay_params = sum(p.size for p in decay_params)
        num_nodecay_params = sum(p.size for p in nodecay_params)
        print(f"num decayed parameter tensors: {len(decay_params)}, with {num_decay_params:,} parameters")
        print(f"num non-decayed parameter tensors: {len(nodecay_params)}, with {num_nodecay_params:,} parameters")
        # MindSpore 没有 nn.AdamW，对应的是 nn.AdamWeightDecay，支持参数分组与动态学习率
        optimizer = nn.AdamWeightDecay(
            [{"params": decay_params, "weight_decay": weight_decay},
             {"params": nodecay_params, "weight_decay": 0.0}],
            learning_rate=learning_rate, beta1=0.9, beta2=0.95, eps=1e-8, weight_decay=weight_decay,
        )
        return optimizer
    
    def parameters(self):
        # for p,name in model.parameters_and_names():
        #     print(f'{p}==={name.nelement()}')
        return sum(name.nelement() for p,name in model.parameters_and_names())

    def train(self):
        cfg = self.config
        B, T = cfg.B, cfg.T
        total_batch_size = cfg.total_batch_size
        max_steps = cfg.max_steps
        assert total_batch_size % (B * T) == 0, "make sure total batch size is divisible by B * T"
        grad_accum_steps = total_batch_size // (B * T)
        self.set_train(True)
        # 可选混合精度：先用 fp32 跑通；需要 bf16 时把 USE_AMP 改成 True
        USE_AMP = False
        net = self
        if USE_AMP:
            # MindSpore 没有 torch.autocast 这种上下文，要套在网络外面（O1：Dense/MatMul 等用 bf16）
            net = amp.auto_mixed_precision(self, amp_level="O1", dtype=mindspore.bfloat16)
            net.set_train(True)
        # 优化器：第 i 步取 lr_schedule[i]，传 list 给 MindSpore 就是动态学习率
        lr_schedule = [self.get_lr(i) for i in range(max_steps)]
        optimizer = self.configure_optimizers(weight_decay=0.1, learning_rate=lr_schedule,
                                              params=net.trainable_params())
        params = optimizer.parameters

        # 数据：优先用前面 cell 加载好的中文流式数据集 ds，没有再用本地语料
        if "ds" in globals():
            dl = dataloader_lite(B, T, dataset=globals()["ds"])
        elif os.path.exists("../data/input.txt"):
            dl = dataloader_lite(B, T, data_path="../data/input.txt")
        else:
            raise ValueError("没有找到流式数据集 ds，也没有 ../data/input.txt")
        def forward_fn(x, y):
            _, loss = net(x, y)
            return loss
        # MindSpore 用函数式自动微分，没有 loss.backward()
        grad_fn = mindspore.value_and_grad(forward_fn, None, weights=params)
        for i in range(max_steps):
            t0 = time.time()
            loss_sum = 0.0
            grads_sum = None
            for _ in range(grad_accum_steps):
                x, y = dl.next_batch()
                loss, grads = grad_fn(x, y)
                loss_sum += loss.item() / grad_accum_steps
                grads_sum = grads if grads_sum is None else tuple(a + g for a, g in zip(grads_sum, grads))
            # 梯度取平均
            grads_sum = tuple(g / grad_accum_steps for g in grads_sum)
            # 全局 L2 范数 + 梯度裁剪（等价于 torch.nn.utils.clip_grad_norm_(..., 1.0)）
            sq_sum = ops.sum(grads_sum[0].astype(mindspore.float32) ** 2)
            for g in grads_sum[1:]:
                sq_sum = sq_sum + ops.sum(g.astype(mindspore.float32) ** 2)
            total_norm_value = ops.sqrt(sq_sum).item()
            clip_coef = min(1.0, 1.0 / (total_norm_value + 1e-6))
            if clip_coef < 1.0:
                grads_sum = tuple(g * clip_coef for g in grads_sum)
            optimizer(grads_sum)
            e = time.time()
            lr = self.get_lr(i)
            print(f"{i:>5d}轮 | loss: {loss_sum:>7.4f} | lr: {lr:.2e} | norm: {total_norm_value:>7.4f} | "
                  f"time: {(e - t0) * 1000:>7.2f}ms | token/s: {B * T * grad_accum_steps / (e - t0):>9.2f}")
        print("over")
    def infer(self):
        pass