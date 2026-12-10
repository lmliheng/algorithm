"""Adelie 的自包含模型定义，给 Hugging Face 发布用。

训练侧（model.py）的 Adelie 是直接 nn.Module，HF 的 from_pretrained 不认。这个文件把
同一个结构包成 PretrainedConfig + PreTrainedModel，权重名与训练侧完全一致
（transformer.wte / transformer.h.* / lm_head 等），所以 train.py 存的 ckpt
可以直接 load 进来，不需要转换脚本改键名。

发布后别人这样用：
    from transformers import AutoModelForCausalLM, AutoTokenizer
    m = AutoModelForCausalLM.from_pretrained("lmliheng/adelie-base-135m-zh", trust_remote_code=True)
    t = AutoTokenizer.from_pretrained("lmliheng/adelie-base-135m-zh")
"""

import torch
import torch.nn as nn
import torch.nn.functional as F
from transformers import GenerationMixin, PretrainedConfig, PreTrainedModel
from transformers.modeling_outputs import CausalLMOutputWithPast


class AdelieConfig(PretrainedConfig):
    model_type = "adelie"

    def __init__(self, vocab_size=64000, block_size=1024, n_layers=12, n_head=12,
                 n_embd=768, dropout=0.0, bias=False, **kwargs):
        super().__init__(**kwargs)
        self.vocab_size = vocab_size
        self.block_size = block_size
        self.n_layers = n_layers
        self.n_head = n_head
        self.n_embd = n_embd
        self.dropout = dropout
        self.bias = bias
        # HF 生态（DynamicCache、generate、显存估算）按这些名字读，和训练侧的字段名并存
        self.hidden_size = n_embd
        self.num_hidden_layers = n_layers
        self.num_attention_heads = n_head
        self.num_key_value_heads = n_head
        self.head_dim = n_embd // n_head
        self.max_position_embeddings = block_size


class LayerNorm(nn.Module):
    def __init__(self, ndim, bias):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(ndim))
        self.bias = nn.Parameter(torch.zeros(ndim)) if bias else None

    def forward(self, x):
        return F.layer_norm(x, self.weight.shape, self.weight, self.bias, 1e-5)


class CausalSelfAttention(nn.Module):
    def __init__(self, config):
        super().__init__()
        assert config.n_embd % config.n_head == 0
        self.c_attn = nn.Linear(config.n_embd, 3 * config.n_embd, bias=config.bias)
        self.c_proj = nn.Linear(config.n_embd, config.n_embd, bias=config.bias)
        self.attn_dropout = nn.Dropout(config.dropout)
        self.resid_dropout = nn.Dropout(config.dropout)
        self.n_head = config.n_head
        self.n_embd = config.n_embd
        self.dropout = config.dropout

    def forward(self, x):
        B, T, C = x.size()
        q, k, v = self.c_attn(x).split(self.n_embd, dim=2)
        k = k.view(B, T, self.n_head, C // self.n_head).transpose(1, 2)
        q = q.view(B, T, self.n_head, C // self.n_head).transpose(1, 2)
        v = v.view(B, T, self.n_head, C // self.n_head).transpose(1, 2)
        y = F.scaled_dot_product_attention(
            q, k, v, attn_mask=None,
            dropout_p=self.dropout if self.training else 0.0, is_causal=True)
        y = y.transpose(1, 2).contiguous().view(B, T, C)
        return self.resid_dropout(self.c_proj(y))


class MLP(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.c_fc = nn.Linear(config.n_embd, 4 * config.n_embd, bias=config.bias)
        self.gelu = nn.GELU()
        self.c_proj = nn.Linear(4 * config.n_embd, config.n_embd, bias=config.bias)
        self.dropout = nn.Dropout(config.dropout)

    def forward(self, x):
        return self.dropout(self.c_proj(self.gelu(self.c_fc(x))))


class Block(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.ln_1 = LayerNorm(config.n_embd, bias=config.bias)
        self.attn = CausalSelfAttention(config)
        self.ln_2 = LayerNorm(config.n_embd, bias=config.bias)
        self.mlp = MLP(config)

    def forward(self, x):
        x = x + self.attn(self.ln_1(x))
        x = x + self.mlp(self.ln_2(x))
        return x


class Adelie(PreTrainedModel, GenerationMixin):
    config_class = AdelieConfig
    base_model_prefix = "transformer"
    _no_split_modules = ["Block"]
    supports_gradient_checkpointing = True
    # 5.x 要求「目标键 -> 源键」的映射，save_pretrained 靠它去掉重复的 lm_head
    _tied_weights_keys = {"lm_head.weight": "transformer.wte.weight"}

    def __init__(self, config):
        super().__init__(config)
        self.lm_head = nn.Linear(config.n_embd, config.vocab_size, bias=False)
        self.transformer = nn.ModuleDict(dict(
            wte=nn.Embedding(config.vocab_size, config.n_embd),
            wpe=nn.Embedding(config.block_size, config.n_embd),
            h=nn.ModuleList([Block(config) for _ in range(config.n_layers)]),
            ln_f=LayerNorm(config.n_embd, config.bias),
        ))
        self.apply(self._init_weights)
        self.post_init()          # 5.x 在这里注册 all_tied_weights_keys 等，不调 from_pretrained 会报错

    def _init_weights(self, module):
        std = 0.02
        if isinstance(module, nn.Linear):
            nn.init.normal_(module.weight, mean=0.0, std=std)
            if module.bias is not None:
                nn.init.zeros_(module.bias)
        elif isinstance(module, nn.Embedding):
            nn.init.normal_(module.weight, mean=0.0, std=std)

    def get_input_embeddings(self):
        return self.transformer.wte

    def set_input_embeddings(self, value):
        self.transformer.wte = value
        self.lm_head.weight = value.weight

    def forward(self, input_ids=None, attention_mask=None, position_ids=None,
                past_key_values=None, labels=None, use_cache=None,
                cache_position=None, **kwargs):
        # 不实现 KV cache：每次全序列前向，正确但慢。135M 模型、100 token 级别够用。
        B, T = input_ids.shape
        if T > self.config.block_size:
            input_ids = input_ids[:, -self.config.block_size:]
            if labels is not None:
                labels = labels[:, -self.config.block_size:]
            T = self.config.block_size
        if position_ids is None:
            position_ids = torch.arange(0, T, dtype=torch.long, device=input_ids.device)
        x = self.transformer.wte(input_ids) + self.transformer.wpe(position_ids)
        for block in self.transformer.h:
            x = block(x)
        x = self.transformer.ln_f(x)
        logits = self.lm_head(x)

        loss = None
        if labels is not None:
            loss = F.cross_entropy(
                logits.view(-1, logits.size(-1)).float(),
                labels.view(-1), ignore_index=-100)
        return CausalLMOutputWithPast(loss=loss, logits=logits)

    def prepare_inputs_for_generation(self, input_ids, past_key_values=None,
                                      attention_mask=None, **kwargs):
        return {"input_ids": input_ids, "attention_mask": attention_mask}
