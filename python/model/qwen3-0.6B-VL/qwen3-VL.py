import json
import os
from dataclasses import dataclass, asdict
import torch
import torch.nn as nn
import torch.nn.functional as F
from transformers import CLIPVisionModel
try:  # 注册 torch.npu 后端
    import torch_npu  # noqa: F401
except ImportError:  # pragma: no cover
    torch_npu = None
from pathlib import Path
from torch.utils.data import Dataset
from PIL import Image
from torch.utils.data import DataLoader
from functools import partial

"""
Qwen3 Attention 添加padding mask 不能看无效的补齐 Token。

阶段	CLIP	Projector	Qwen3
第一阶段：视觉对齐	冻结	训练	冻结
第二阶段：多模态指令微调	冻结	训练	选择性解冻
第三阶段：可选增强	冻结或部分解冻	训练	LoRA 或全参数微调
第一阶段的目标是：让 Projector 学会把 CLIP 提取的图像特征转换成 Qwen3 能够利用的视觉表示。
"""

@dataclass
class Qwen3Config:
    vocab_size: int = 151936
    hidden_size: int = 1024
    intermediate_size: int = 3072  
    num_hidden_layers: int = 28
    num_attention_heads: int = 16
    num_key_value_heads: int = 8
    head_dim: int = 128
    rms_norm_eps: float = 1e-6
    rope_theta: float = 1000000.0
    max_position_embeddings: int = 32768
    tie_word_embeddings: bool = True

    @classmethod
    def from_json(cls, path):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        fields = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**fields)

    def to_dict(self):
        return asdict(self)


def pick_device(requested=None):
    if requested:
        print(f"device:{requested}")
        return torch.device(requested)
    if torch_npu is not None and hasattr(torch, "npu") and torch.npu.is_available():
        print(f"device:npu")
        return torch.device("npu:0")
    if torch.cuda.is_available():
        print(f"device:cuda")
        return torch.device("cuda:0")
    print(f"device:cpu")
    return torch.device("cpu")


class RMSNorm(nn.Module):
    """Qwen3RMSNorm：fp32 内归一化后转回输入 dtype，再乘 weight（与 HF 实现一致）。"""
    def __init__(self, dim, eps=1e-6):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(dim))
        self.eps = eps

    def forward(self, x):
        dtype = x.dtype
        xf = x.float()
        y = xf * torch.rsqrt(xf.pow(2).mean(dim=-1, keepdim=True) + self.eps)
        return self.weight * y.to(dtype)


class RoPECache(nn.Module):
    """预计算 RoPE cos/sin（fp32 存），形状 (max_position_embeddings, head_dim)。"""
    def __init__(self, config):
        super().__init__()
        dim = config.head_dim
        inv_freq = 1.0 / (config.rope_theta ** (torch.arange(0, dim, 2, dtype=torch.float32) / dim))
        t = torch.arange(config.max_position_embeddings, dtype=torch.float32)
        freqs = torch.outer(t, inv_freq)
        emb = torch.cat([freqs, freqs], dim=-1)          # (max_pos, dim)
        self.register_buffer("cos", emb.cos(), persistent=False)
        self.register_buffer("sin", emb.sin(), persistent=False)

    def get(self, start_pos, T, device, dtype):
        cos = self.cos[start_pos:start_pos + T].to(device=device, dtype=dtype)
        sin = self.sin[start_pos:start_pos + T].to(device=device, dtype=dtype)
        return cos.unsqueeze(0).unsqueeze(0), sin.unsqueeze(0).unsqueeze(0)  # (1,1,T,dim)


def apply_rope(x, cos, sin):
    """x: (B, H, T, D)；cos/sin: (1, 1, T, D)。标准 rotate_half。"""
    x1, x2 = x.chunk(2, dim=-1)
    rotated = torch.cat((-x2, x1), dim=-1)
    return x * cos + rotated * sin


class Qwen3Attention(nn.Module):
    """GQA(16/8 头, head_dim 128) + per-head QK RMSNorm（RoPE 之前）+ RoPE + causal SDPA。"""
    def __init__(self, config):
        super().__init__()
        self.n_head = config.num_attention_heads
        self.n_kv_head = config.num_key_value_heads
        self.head_dim = config.head_dim
        self.n_rep = self.n_head // self.n_kv_head
        h = config.hidden_size
        self.q_proj = nn.Linear(h, self.n_head * self.head_dim, bias=False)
        self.k_proj = nn.Linear(h, self.n_kv_head * self.head_dim, bias=False)
        self.v_proj = nn.Linear(h, self.n_kv_head * self.head_dim, bias=False)
        self.o_proj = nn.Linear(self.n_head * self.head_dim, h, bias=False)
        self.q_norm = RMSNorm(self.head_dim, config.rms_norm_eps)
        self.k_norm = RMSNorm(self.head_dim, config.rms_norm_eps)

    def forward(self, x, cos, sin, cache=None, use_cache=False,attention_mask=None,):
        B, T, _ = x.shape
        q = self.q_norm(self.q_proj(x).view(B, T, self.n_head, self.head_dim)).transpose(1, 2)
        k = self.k_norm(self.k_proj(x).view(B, T, self.n_kv_head, self.head_dim)).transpose(1, 2)
        v = self.v_proj(x).view(B, T, self.n_kv_head, self.head_dim).transpose(1, 2)
        q = apply_rope(q, cos, sin)
        k = apply_rope(k, cos, sin)
        if cache is not None:
            past_len = cache[0].size(2)
            # 推理：cache=(k, v) 为历史；注意力在 NPU 上用 repeat_interleave 展开 kv 头
            k_all = torch.cat([cache[0], k], dim=2)
            v_all = torch.cat([cache[1], v], dim=2)
        else:
            past_len = 0
            k_all, v_all = k, v
        if self.n_rep > 1:
            k_att = k_all.repeat_interleave(self.n_rep, dim=1)
            v_att = v_all.repeat_interleave(self.n_rep, dim=1)
        else:
            k_att, v_att = k_all, v_all
        key_len = k_all.size(2)
        # attention mask
        need_mask = (attention_mask is not None or (cache is not None and T > 1))
        if need_mask:
            query_pos = (past_len + torch.arange(T, device=x.device)) # Query 的绝对位置
            key_pos = torch.arange(key_len, device=x.device)  # Key 的绝对位置
            # Causal Mask：Query 只能关注当前位置及之前的位置
            causal_mask = (key_pos.unsqueeze(0)<= query_pos.unsqueeze(1))
            # 扩展成 (1, 1, T, S)
            causal_mask = causal_mask[None, None, :, :]
            if attention_mask is not None:
                if not torch.all((attention_mask == 0) | (attention_mask == 1)):
                    raise ValueError("attention_mask 只能包含 0 和 1")
                if attention_mask.shape != (B, key_len):
                    raise ValueError(f"attention_mask 应为 {(B, key_len)},实际收到 {tuple(attention_mask.shape)}" )
                # 1 = 有效 Token，0 = Padding
                key_valid = attention_mask.to(device=x.device,dtype=torch.bool,)
                # (B, 1, 1, S)
                key_valid = key_valid[:, None, None, :]
                # 同时满足 Causal 和 Padding 约束
                attn_mask = causal_mask & key_valid
            else:
                attn_mask = causal_mask
            is_causal = False
        else:
            # 无 Padding、无历史 Cache：使用 SDPA 内置 Causal Mask
            attn_mask = None
            is_causal = (cache is None and T > 1)
        y = F.scaled_dot_product_attention(q, k_att, v_att,attn_mask=attn_mask, dropout_p=0.0,is_causal=is_causal)
        y = y.transpose(1, 2).contiguous().view(B, T, self.n_head * self.head_dim)
        return self.o_proj(y), ((k_all, v_all) if use_cache else None)

class Qwen3MLP(nn.Module):
    """SwiGLU：down_proj(silu(gate_proj(x)) * up_proj(x))，hidden 1024 → 3072 → 1024。"""
    def __init__(self, config):
        super().__init__()
        h, inter = config.hidden_size, config.intermediate_size
        self.gate_proj = nn.Linear(h, inter, bias=False)
        self.up_proj = nn.Linear(h, inter, bias=False)
        self.down_proj = nn.Linear(inter, h, bias=False)

    def forward(self, x):
        return self.down_proj(F.silu(self.gate_proj(x)) * self.up_proj(x))


class Qwen3Block(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.input_layernorm = RMSNorm(config.hidden_size, config.rms_norm_eps)
        self.self_attn = Qwen3Attention(config)
        self.post_attention_layernorm = RMSNorm(config.hidden_size, config.rms_norm_eps)
        self.mlp = Qwen3MLP(config)

    def forward(self, x, cos, sin, cache=None, use_cache=False,attention_mask=None,):
        a, new_cache = self.self_attn(self.input_layernorm(x), cos, sin, cache, use_cache,attention_mask=attention_mask,)
        x = x + a
        x = x + self.mlp(self.post_attention_layernorm(x))
        return x, new_cache


class Qwen3ForCausalLM(nn.Module):
    def __init__(self, config: Qwen3Config):
        super().__init__()
        self.config = config
        self.tok_emb = nn.Embedding(config.vocab_size, config.hidden_size)
        self.rope = RoPECache(config)
        self.blocks = nn.ModuleList([Qwen3Block(config) for _ in range(config.num_hidden_layers)])
        self.norm = RMSNorm(config.hidden_size, config.rms_norm_eps)
        self.lm_head = nn.Linear(config.hidden_size, config.vocab_size, bias=False)
        if config.tie_word_embeddings:
            self.lm_head.weight = self.tok_emb.weight

    def forward_hidden(self, input_ids=None, inputs_embeds=None, start_pos=0, past=None, use_cache=False,attention_mask=None,):
        """返回 (hidden, new_past)。inputs_embeds 可传入外部 embedding（多模态注入视觉特征时用）。"""
        if inputs_embeds is not None:
            h = inputs_embeds
        else:
            h = self.tok_emb(input_ids)
        if h.dim() != 3:
            raise ValueError(f"输入需要 3 维 (B, T, hidden)，收到 {tuple(h.shape)}")
        T = h.size(1)
        cos, sin = self.rope.get(start_pos, T, h.device, h.dtype)
        new_past = [] if use_cache else None
        for i, block in enumerate(self.blocks):
            cache_i = past[i] if past is not None else None
            h, c = block(h, cos, sin, cache_i, use_cache,attention_mask)
            if use_cache:
                new_past.append(c)
        h = self.norm(h)
        return h, new_past

    def forward(self, input_ids=None, inputs_embeds=None, labels=None, start_pos=0,
                past=None, use_cache=False,attention_mask=None,):
        """返回 (logits, loss, new_past)；labels=None 时 loss=None。
        past: 每层 (k, v) 的 list（推理 KV cache）；use_cache=True 时返回 new_past。
        """
        h, new_past = self.forward_hidden(input_ids, inputs_embeds, start_pos, past, use_cache,attention_mask,)
        logits = self.lm_head(h)
        loss = None
        if labels is not None:
            # 训练用：fp32 交叉熵；序列长时注意 logits float32 缓冲 (~T*vocab*4B)
            loss = F.cross_entropy(logits.reshape(-1, logits.size(-1)).float(),
                                   labels.reshape(-1), ignore_index=-100)
        return logits, loss, new_past

    @torch.inference_mode()
    def generate(self, input_ids, max_new_tokens=32, temperature=0.0, top_k=None,
                 eos_token_id=None):
        """KV cache 自回归生成；temperature<=0 贪心解码。input_ids: (1, T) 或 (B, T)。"""
        logits, _, past = self.forward(input_ids, past=None, use_cache=True)
        out = input_ids
        pos = input_ids.size(1)
        for _ in range(max_new_tokens):
            step = logits[:, -1, :].float()
            if temperature is not None and temperature > 0:
                step = step / temperature
                if top_k is not None:
                    v, _ = torch.topk(step, min(top_k, step.size(-1)))
                    step[step < v[:, [-1]]] = float("-inf")
                probs = F.softmax(step, dim=-1)
                nxt = torch.multinomial(probs, num_samples=1)
            else:
                nxt = step.argmax(dim=-1, keepdim=True)
            out = torch.cat([out, nxt], dim=1)
            if eos_token_id is not None and int(nxt[0, 0]) == eos_token_id:
                break
            if out.size(1) >= self.config.max_position_embeddings:
                break
            logits, _, past = self.forward(nxt, start_pos=pos, past=past, use_cache=True)
            pos += 1
        return out


# ===== 权重加载 =====

def convert_hf_state_dict(sd):
    """官方 safetensors key → 本实现命名：
    model.embed_tokens.weight -> tok_emb.weight
    model.layers.{i}.xxx      -> blocks.{i}.xxx
    model.norm.weight         -> norm.weight
    lm_head.weight            -> lm_head.weight（Qwen3-0.6B tie_word_embeddings=True 时文件里没有，用 tok_emb 补）
    """
    out = {}
    for k, v in sd.items():
        if k == "model.embed_tokens.weight":
            out["tok_emb.weight"] = v
        elif k == "model.norm.weight":
            out["norm.weight"] = v
        elif k == "lm_head.weight":
            out["lm_head.weight"] = v
        elif k.startswith("model.layers."):
            idx, _, tail = k[len("model.layers."):].partition(".")
            out[f"blocks.{idx}.{tail}"] = v
        else:
            raise KeyError(f"未知权重 key: {k}")
    return out


def load_qwen3(ckpt_dir, device=None, dtype=None):
    """从本地目录加载 Qwen3-0.6B-Base（目录下需有 config.json + model.safetensors）。
    device: None 时自动选 npu:0 / cuda:0 / cpu；dtype: None 时 CPU 用 fp32、加速卡用 bf16。
    """
    device = pick_device(device) if not isinstance(device, torch.device) else device
    if dtype is None:
        dtype = torch.float32 if device.type == "cpu" else torch.bfloat16
    config = Qwen3Config.from_json(os.path.join(ckpt_dir, "config.json"))
    model = Qwen3ForCausalLM(config)
    st_path = os.path.join(ckpt_dir, "model.safetensors")
    if os.path.isfile(st_path):
        from safetensors import safe_open
        sd = {}
        with safe_open(st_path, framework="pt") as f:
            for k in f.keys():
                sd[k] = f.get_tensor(k)
    else:
        single = os.path.join(ckpt_dir, "pytorch_model.bin")
        if not os.path.isfile(single):
            raise FileNotFoundError(f"{ckpt_dir} 下找不到 model.safetensors 或 pytorch_model.bin")
        sd = torch.load(single, map_location="cpu", weights_only=True)
    sd = convert_hf_state_dict(sd)
    if config.tie_word_embeddings and "lm_head.weight" not in sd:
        sd["lm_head.weight"] = sd["tok_emb.weight"]
    missing, unexpected = model.load_state_dict(sd, strict=False)
    if missing or unexpected:
        raise RuntimeError(f"权重加载不匹配：missing={missing} unexpected={unexpected}")
    model.to(device=device, dtype=dtype)
    model.rope.float()   # RoPE cos/sin 缓存保持 fp32（get() 时再按输入 dtype 转换）
    return model.eval()


# def load_tokenizer(ckpt_dir):
#     """用 tokenizers 直接读目录里的 tokenizer.json（不依赖 transformers）。"""
#     from tokenizers import Tokenizer
#     return Tokenizer.from_file(os.path.join(ckpt_dir, "tokenizer.json"))
def load_tokenizer(ckpt_dir):
    """使用 tokenizers 加载 tokenizer，并读取真实的 EOS Token ID。"""
    from tokenizers import Tokenizer
    tokenizer_path = os.path.join(ckpt_dir, "tokenizer.json")
    config_path = os.path.join(ckpt_dir, "tokenizer_config.json")
    tokenizer = Tokenizer.from_file(tokenizer_path)
    if not os.path.isfile(config_path):
        raise FileNotFoundError(f"找不到 tokenizer_config.json：{config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        tokenizer_config = json.load(f)
    eos_token = tokenizer_config.get("eos_token")
    # 某些配置中的 eos_token 是对象，而不是字符串
    if isinstance(eos_token, dict):
        eos_token = eos_token.get("content")
    if not eos_token:
        raise ValueError("tokenizer_config.json 中没有有效的 eos_token")
    eos_token_id = tokenizer.token_to_id(eos_token)
    if eos_token_id is None:
        raise ValueError(f"Tokenizer 词表中找不到 EOS Token：{eos_token}")
    return tokenizer, eos_token_id

"""
视觉编码器：CLIP ViT-L/14
1. 加载预训练 CLIP Vision Transformer
2. 接收预处理后的图片张量
3. 提取最后一层视觉特征
4. 去掉 CLS Token，保留图像 Patch Token
输出：(B, 256, 1024)
"""
class VisionEncoder(nn.Module):

    def __init__(self,model_name="openai/clip-vit-large-patch14",freeze=True):
        super().__init__()
        self.vision_model = CLIPVisionModel.from_pretrained(model_name)
        self.hidden_size = self.vision_model.config.hidden_size
        self.image_size =self.vision_model.config.image_size
        self.patch_size = self.vision_model.config.patch_size
        # 是否冻结视觉编码器
        self.freeze = freeze
        if self.freeze:
            self.vision_model.requires_grad_(False)
        # 冻结时使用 eval 模式
        if self.freeze:
            self.vision_model.eval()
    def forward(self, pixel_values):

        """
        pixel_values:(B, 3, 224, 224)
        return:(B, 256, 1024)
        """
        if self.freeze: # 但更稳妥的做法是在 train() 里重写，外层train()如果有链式效果会让编码器处于训练模式？
            self.vision_model.eval()
            with torch.no_grad():
                outputs = self.vision_model(pixel_values=pixel_values)
        else:
            outputs = self.vision_model(pixel_values=pixel_values)
        # 最后一层隐藏状态 (B, 257, 1024)
        hidden_states = outputs.last_hidden_state
        # 去掉第一个 CLS Token (B, 256, 1024)
        patch_features = hidden_states[:, 1:, :]
        return patch_features
    def train(self, mode: bool = True):
        super().train(mode)
        # CLIP 冻结时，始终保持 Eval 模式
        if self.freeze:
            self.vision_model.eval()
        return self

"""
Vision Projector
将 CLIP 视觉特征映射到 Qwen3 的隐藏空间。
输入：(B, 256, 1024)，输出：(B, 256, 1024)
"""

class VisionProjector(nn.Module):
    def __init__(self,vision_hidden_size=1024,llm_hidden_size=1024,projector_hidden_size=2048,):
        super().__init__()
        self.projector = nn.Sequential(
            # 第一层：扩展特征维度
            nn.Linear(vision_hidden_size,projector_hidden_size),
            nn.GELU(),
            # 第二层：映射到 Qwen3 隐藏维度
            nn.Linear(projector_hidden_size,llm_hidden_size),
        )

    def forward(self, image_features):

        """
        image_features:(B, N, vision_hidden_size)
        return:(B, N, llm_hidden_size)
        """
        if image_features.dim() != 3:
            raise ValueError("视觉特征必须是三维张量 (B, N, D)")
        return self.projector(image_features)


class Qwen3VL(nn.Module):
    """
    Qwen3 多模态模型。
    图像 -> CLIP -> Projector -> 视觉 Embedding
    文本 -> Qwen3 Token Embedding -> 文本 Embedding
    拼接后送入 Qwen3 Transformer。
    """

    def __init__(self,llm: Qwen3ForCausalLM,vision_encoder: VisionEncoder,vision_projector: VisionProjector,):
        super().__init__()
        self.llm = llm
        self.vision_encoder = vision_encoder
        self.vision_projector = vision_projector
    def build_labels(self, input_ids, answer_start):
        """
        input_ids: (B, T)，answer_start: 回答开始的位置
        问题部分设为 -100，回答部分保留真实 token ID
        """
        labels = torch.full_like(input_ids, -100)
        labels[:, answer_start:] = input_ids[:, answer_start:]
        return labels
    def forward(self, pixel_values, input_ids,attention_mask=None,labels=None):
        """
        pixel_values: (B, 3, 224, 224),input_ids:(B, T),labels:(B, T)不参与计算损失的位置为 -100
        返回： text_logits: (B, T, vocab_size)，loss,new_past
        """
        # 检查
        if pixel_values.dim() != 4:
            raise ValueError(f"pixel_values 应为四维张量 (B, 3, H, W)，实际收到 {tuple(pixel_values.shape)}")
        if input_ids.dim() != 2:
            raise ValueError(f"input_ids 应为二维张量 (B, T)，实际收到 {tuple(input_ids.shape)}")
        batch_size, text_len = input_ids.shape
        if pixel_values.size(0) != batch_size:
            raise ValueError(f"图像和文本的 Batch Size 不一致：{pixel_values.size(0)} != {batch_size}" )
        if attention_mask is not None:
            if not torch.all((attention_mask == 0) | (attention_mask == 1)):
                raise ValueError("attention_mask 只能包含 0 和 1")
            if attention_mask.shape != input_ids.shape:
                raise ValueError(f"attention_mask 应为 {tuple(input_ids.shape)}，实际收到 {tuple(attention_mask.shape)}")
        if labels is not None:
            if labels.shape != input_ids.shape:
                raise ValueError(f"labels 应为 {tuple(input_ids.shape)}，实际收到 {tuple(labels.shape)}")
        # 1. 提取视觉特征(B, 3, 224, 224) -> (B, 256, 1024) 
        image_features = self.vision_encoder(pixel_values)
        # 2. 将视觉特征映射到 LLM 特征空间(B, 256, 1024) -> (B, 256, 1024)
        vision_embeds = self.vision_projector(image_features)
        # 3. 获取文本 Embedding(B, T) -> (B, T, 1024)
        text_embeds = self.llm.tok_emb(input_ids)
        # 4. 拼接视觉和文本 Embedding(B, 256 + T, 1024)
        inputs_embeds = torch.cat([vision_embeds, text_embeds],dim=1)
        batch_size = input_ids.size(0)
        vision_len = vision_embeds.size(1)
        if attention_mask is None:
            attention_mask = torch.ones_like(input_ids)
        vision_mask = torch.ones((batch_size, vision_len),dtype=attention_mask.dtype,device=attention_mask.device,)
        vl_attention_mask = torch.cat([vision_mask, attention_mask],dim=1,)
        logits, _, new_past = self.llm(inputs_embeds=inputs_embeds,attention_mask=vl_attention_mask,) # llm对象需要开放这个字段，可直接传入张量化的embeds
        text_logits = logits[:, vision_len:, :]
        loss=None # 文本模型loss
        if labels is not None:
            shift_logits=text_logits[:, :-1, :].contiguous() #(B, T-1, vocab_size)
            shift_labels = labels[:, 1:].contiguous() # (B,T-1)
            loss=F.cross_entropy(
                shift_logits.reshape(-1,shift_logits.size(-1)).float(),#  (B*(T-1), vocab_size)
                shift_labels.reshape(-1),
                ignore_index=-100,
                ) 
        return text_logits, loss, new_past
    @torch.inference_mode()
    def prefill(self, pixel_values, input_ids,attention_mask=None,):
        # 检查
        if pixel_values.dim() != 4:
            raise ValueError("pixel_values 必须是四维张量")
        if input_ids.dim() != 2:
            raise ValueError("input_ids 必须是二维张量")
        batch_size = input_ids.size(0)
        if pixel_values.size(0) != batch_size:
            raise ValueError("图像和文本的 Batch Size 不一致")
        if attention_mask is None:
            attention_mask = torch.ones_like(input_ids)
        if attention_mask.shape != input_ids.shape:
            raise ValueError("attention_mask 与 input_ids 形状不一致")
        # 1. 提取图片特征
        image_features = self.vision_encoder(pixel_values)
        # 2. 将视觉特征映射到 Qwen3 的隐藏空间
        vision_embeds = self.vision_projector(image_features)
        # 3. 获取问题文本的 Embedding
        text_embeds = self.llm.tok_emb(input_ids)
        # 4. 拼接视觉 Token 和文本 Token
        inputs_embeds = torch.cat([vision_embeds, text_embeds],dim=1,)
        vision_len = vision_embeds.size(1)
        vision_mask = torch.ones((batch_size, vision_len),dtype=attention_mask.dtype,device=attention_mask.device,)
        vl_attention_mask = torch.cat(
            [vision_mask, attention_mask],
            dim=1,
        )
        # 5. 首次前向传播，建立 KV Cache
        logits, _, past = self.llm(inputs_embeds=inputs_embeds,start_pos=0,past=None,use_cache=True,attention_mask=vl_attention_mask,)
        # 找到每条样本最后一个有效 Token 的 位置，右侧 Padding。
        last_token_indices = attention_mask.sum(dim=1) - 1 
        if torch.any(last_token_indices < 0):
            raise ValueError("attention_mask 中不能存在全 Padding 的样本")
        # 提取每条样本对应位置的 logits
        batch_indices = torch.arange(batch_size,device=logits.device,)
        next_logits = logits[batch_indices,vision_len+last_token_indices,:]
        # 7. 记录当前序列总长度
        seq_len = inputs_embeds.size(1)
        return next_logits, past, seq_len, vl_attention_mask
    @torch.inference_mode()
    def decode_step(self, input_ids, past, seq_len,attention_mask,):
        # 检查输入
        if input_ids.dim() != 2:
            raise ValueError(f"input_ids 应为二维张量 (B, T)，实际收到 {tuple(input_ids.shape)}")
        if past is None:
            raise ValueError("decode_step 必须提供历史 KV Cache")
        if not isinstance(seq_len, int) or seq_len < 1:
            raise ValueError(f"seq_len 不合法：{seq_len}")
        batch_size, current_len = input_ids.shape
        if current_len < 1:
            raise ValueError("当前输入不能为空")
        # 检查 KV Cache 层数
        if len(past) != self.llm.config.num_hidden_layers:
            raise ValueError(f"KV Cache 层数错误：期望 {self.llm.config.num_hidden_layers}，实际收到 {len(past)}")
        # 检查每层 KV Cache
        for layer_idx, (key, value) in enumerate(past):
            if key.dim() != 4 or value.dim() != 4:
                raise ValueError(f"第 {layer_idx} 层 KV Cache 必须是四维张量")
            if key.shape != value.shape:
                raise ValueError(f"第 {layer_idx} 层 Key 和 Value 形状不一致")
            if key.size(0) != batch_size:
                raise ValueError(f"第 {layer_idx} 层 Cache Batch Size 不匹配")
            if key.size(2) != seq_len:
                raise ValueError(f"第 {layer_idx} 层 Cache 长度错误：期望 {seq_len}，实际 {key.size(2)}")
            if key.device != input_ids.device:
                raise ValueError(f"第 {layer_idx} 层 Key Cache 与 input_ids 不在同一设备")
            if value.device != input_ids.device:
                raise ValueError(f"第 {layer_idx} 层 Value Cache 与 input_ids 不在同一设备")
            if key.dtype != value.dtype:
                raise ValueError(f"第 {layer_idx} 层 Key 和 Value 数据类型不一致")
            if not key.is_floating_point() or not value.is_floating_point():
                raise TypeError( f"第 {layer_idx} 层 KV Cache 必须是浮点张量")
            # 检查注意力头数量
            expected_heads = self.llm.config.num_key_value_heads
            if key.size(1) != expected_heads:
                raise ValueError(f"第 {layer_idx} 层 KV Cache 头数量错误：期望 {expected_heads}，实际 {key.size(1)}")
            # 检查每个注意力头的维度
            expected_head_dim =self.llm.config.head_dim # (self.llm.config.hidden_size// self.llm.config.num_attention_heads)
            if key.size(3) != expected_head_dim:
                raise ValueError(f"第 {layer_idx} 层 KV Cache head_dim 错误：期望 {expected_head_dim}，实际 {key.size(3)}")
        # 检查上下文长度
        max_length = self.llm.config.max_position_embeddings
        if seq_len + current_len > max_length:
            raise ValueError(f"超过模型最大上下文长度：{seq_len + current_len} > {max_length}")
        # 检查历史 Attention Mask
        if attention_mask.shape != (batch_size, seq_len):
            raise ValueError(f"attention_mask 应为 {(batch_size, seq_len)}，实际收到 {tuple(attention_mask.shape)}")
        if attention_mask.device != input_ids.device:
            raise ValueError("attention_mask 与 input_ids 不在同一设备")
        # 当前生成的 Token 都是有效 Token
        current_mask = torch.ones(
            (batch_size, current_len),
            dtype=attention_mask.dtype,
            device=attention_mask.device,
        )
        # 历史 Mask + 当前 Token 的 Mask
        new_attention_mask = torch.cat([attention_mask, current_mask],dim=1,)
        # 使用 KV Cache 进行增量推理
        logits, _, new_past = self.llm(
            input_ids=input_ids,
            start_pos=seq_len,
            past=past,
            use_cache=True,
            attention_mask=new_attention_mask,
        )
        # 6. 获取最后一个输入 Token 的预测结果
        next_logits = logits[:, -1, :]
        # 7. 更新序列长度
        new_seq_len = seq_len + current_len
        return next_logits, new_past, new_seq_len, new_attention_mask
    @torch.inference_mode()
    def generate(self,pixel_values,input_ids,max_new_tokens=128,temperature=0.0,top_k=None,eos_token_id=None,return_metadata=False,attention_mask=None,):
        """
        eos_token_id EOS停止id
        return_metadata=False, 生成结果元数据
        """
        was_training = self.training
        self.eval()
        try:
            # 检查
            if not isinstance(pixel_values, torch.Tensor):
                raise TypeError("pixel_values 必须是 torch.Tensor")
            if not isinstance(input_ids, torch.Tensor):
                raise TypeError("input_ids 必须是 torch.Tensor")
            if pixel_values.dim() != 4:
                raise ValueError("pixel_values 必须是四维张量 (B, C, H, W)")
            if input_ids.dim() != 2:
                raise ValueError("input_ids 必须是二维张量 (B, T)")
            # 检查 Batch 是否一致
            if pixel_values.size(0) != input_ids.size(0):
                raise ValueError("图像和文本的 Batch Size 必须一致")
            # 检查输入序列是否为空
            if input_ids.size(1) == 0:
                raise ValueError("input_ids 不能为空")
            # 检查 Token ID 类型
            if input_ids.dtype not in (
                torch.int8,
                torch.int16,
                torch.int32,
                torch.int64,
                torch.uint8,
            ):
                raise TypeError("input_ids 必须使用整数类型")
            # 检查设备是否一致
            if pixel_values.device != input_ids.device:
                raise ValueError( "pixel_values 和 input_ids 必须位于同一设备")
            # 检查 Token ID 是否在词表范围内
            vocab_size = self.llm.config.vocab_size
            if input_ids.min().item() < 0:
                raise ValueError("input_ids 不能包含负数 Token ID")
            if input_ids.max().item() >= vocab_size:
                raise ValueError(f"input_ids 包含超出词表范围的 Token ID，词表大小为 {vocab_size}")
            if eos_token_id is not None:
                if isinstance(eos_token_id, bool) or not isinstance(eos_token_id, int):
                    raise TypeError("eos_token_id 必须是整数或 None")
                if not 0 <= eos_token_id < vocab_size:
                    raise ValueError(f"eos_token_id 必须在 [0, {vocab_size - 1}] 范围内")
            if not isinstance(max_new_tokens, int) or max_new_tokens < 0:
                raise ValueError("max_new_tokens 必须是非负整数")
            if temperature is not None and temperature < 0:
                raise ValueError("temperature 不能小于 0")
            if top_k is not None:
                if not isinstance(top_k, int) or top_k <= 0:
                    raise ValueError("top_k 必须是正整数")
            
            # Prefill：处理图片和问题，建立 KV Cache
            next_logits, past, seq_len,attention_mask = self.prefill(pixel_values,input_ids,attention_mask=attention_mask)
            # 检查 Prefill 后的上下文长度
            max_length = self.llm.config.max_position_embeddings
            if seq_len > max_length:
                raise ValueError(f"输入序列长度 {seq_len} 超过模型最大上下文长度 {max_length}")
            # 计算实际允许生成的 Token 数量
            available_tokens = max_length - seq_len
            actual_max_new_tokens = min(max_new_tokens,available_tokens,)
            generated_tokens = []
            generated_lengths = torch.zeros( 
                input_ids.size(0),
                dtype=torch.long,
                device=input_ids.device,
            )# 每条样本实际生成的 Token 数量
            
            finished = torch.zeros( 
                input_ids.size(0),
                dtype=torch.bool,
                device=input_ids.device,
            )# 记录每条样本是否已经生成 EOS
            # 2. 自回归生成
            for _ in range(actual_max_new_tokens):
                logits = next_logits.float()
                # 3. 贪心解码或温度采样
                if temperature is not None and temperature > 0:
                    logits = logits / temperature
                    # Top-K 
                    if top_k is not None and top_k < logits.size(-1):
                        values, _ = torch.topk(logits, top_k, dim=-1) 
                        threshold = values[:, -1].unsqueeze(-1)  
                        logits = logits.masked_fill( logits < threshold, float("-inf"),)
                    if torch.isnan(logits).any() or torch.isposinf(logits).any():
                        raise FloatingPointError("logits 包含 NaN 或正无穷")
                    probs = F.softmax(logits, dim=-1)
                    if not torch.isfinite(probs).all():
                            raise FloatingPointError("采样概率包含非法数值")
                    if (probs.sum(dim=-1) <= 0).any():
                            raise FloatingPointError("采样概率总和必须大于 0")
                    next_token = torch.multinomial(probs,num_samples=1,)
                else:
                    next_token = logits.argmax(dim=-1, keepdim=True)
                #  EOS
                active = ~finished # 该批次是否结束
                if eos_token_id is not None:
                    next_token = next_token.masked_fill(finished.unsqueeze(-1), eos_token_id,) # 已经结束的样本，后续强制输出 EOS
                    finished |= next_token.squeeze(-1).eq(eos_token_id) # 更新每条样本的完成状态
                generated_lengths += active.long() #没结束的加上token
                # 保存生成结果
                generated_tokens.append(next_token)
                # 如果整个 Batch 都结束，则停止生成
                if eos_token_id is not None and finished.all():
                    break
                # 检查上下文长度
                if seq_len >= self.llm.config.max_position_embeddings:
                    break
                # Decode：更新 KV Cache，预测下一个 Token
                next_logits, past, seq_len,attention_mask = self.decode_step(next_token, past,seq_len,attention_mask)

            # 返回
            if len(generated_tokens) == 0:
                sequences = torch.empty((input_ids.size(0), 0),dtype=input_ids.dtype,device=input_ids.device,)
            else:
                sequences = torch.cat(generated_tokens, dim=1)
            if not return_metadata:
                return sequences
            # 返回完整生成信息(开启元信息)
            return {
                "sequences": sequences,
                "generated_lengths": generated_lengths,
                "finished": finished,
            }
        finally:
            self.train(was_training) # 恢复调用前的模型状态

def decode_generation_batch(tokenizer,result,skip_special_tokens=True,):
    """
    解码 Batch 生成结果。
    Args:
        tokenizer: tokenizers.Tokenizer
        result: generate(return_metadata=True) 返回的字典
        skip_special_tokens: 是否跳过特殊 Token
    Returns:
        List[str]: 每条样本对应的生成文本
    """
    sequences = result["sequences"]
    generated_lengths = result["generated_lengths"]
    if sequences.dim() != 2:
        raise ValueError("sequences 必须是二维张量")
    if generated_lengths.dim() != 1:
        raise ValueError("generated_lengths 必须是一维张量")
    if sequences.size(0) != generated_lengths.size(0):
        raise ValueError("Batch Size 不一致")
    decoded_texts = []
    for i in range(sequences.size(0)):
        # 只取当前样本真正生成的 Token
        valid_length = int(generated_lengths[i].item())
        token_ids = sequences[i, :valid_length].tolist()
        # 使用 tokenizers 库解码
        text = tokenizer.decode(
            token_ids,
            skip_special_tokens=skip_special_tokens,
        )
        decoded_texts.append(text)
    return decoded_texts
      
                                 

# {"image": "cat_001.jpg", "question": "图片中是什么动物？", "answer": "这是一只猫。"}
# {"image": "dog_001.jpg", "question": "图片中是什么动物？", "answer": "这是一只狗。"}
def collate_fn(batch, pad_token_id): 
    #创建 DataLoader 时，将加载的 eos_token_id 传给 collate_fn，作为 pad_token_id。
    if not batch:
        raise ValueError("当前 Batch 为空")

    # 1. 检查每个样本的文本和标签长度
    for i, item in enumerate(batch):
        if item["input_ids"].size(0) != item["labels"].size(0):
            raise ValueError(f"第 {i} 个样本的 input_ids 和 labels 长度不一致")
    # 1. 图像张量直接堆叠
    pixel_values = torch.stack([ item["pixel_values"] for item in batch])
    input_ids = [item["input_ids"] for item in batch]
    labels = [item["labels"] for item in batch]
    # 2. 找到当前 Batch 的最大文本长度
    max_len = max(ids.size(0) for ids in input_ids)
    padded_input_ids = []
    padded_labels = []
    attention_masks = []
    # 3. 对每条样本进行右侧 Padding
    for ids, target in zip(input_ids, labels):
        pad_len = max_len - ids.size(0)
        padded_ids = torch.cat([ids,torch.full((pad_len,),pad_token_id,dtype=torch.long,device=ids.device,),])
        padded_target = torch.cat([target,torch.full((pad_len,),-100,dtype=torch.long,device=ids.device,),])
        attention_mask = torch.cat([
            torch.ones(ids.size(0), dtype=torch.long,device=ids.device,),
            torch.zeros(pad_len, dtype=torch.long,device=ids.device,),
        ])
        padded_input_ids.append(padded_ids)
        padded_labels.append(padded_target)
        attention_masks.append(attention_mask)
    # 4. 返回 Batch
    return {
        "pixel_values": pixel_values,
        "input_ids": torch.stack(padded_input_ids),
        "attention_mask": torch.stack(attention_masks),
        "labels": torch.stack(padded_labels),
    }



class ImageTextDataset(Dataset):
    def __init__(
        self,
        jsonl_path,
        tokenizer,
        image_processor,
        image_root,
        max_length=512,
        eos_token_id=None,
    ):
        self.tokenizer = tokenizer
        self.image_processor = image_processor
        self.image_root = Path(image_root)
        self.max_length = max_length
        self.eos_token_id = eos_token_id

        if self.eos_token_id is None:
            raise ValueError("必须提供 eos_token_id")

        if self.max_length < 2:
            raise ValueError("max_length 至少为 2")

        self.samples = []

        with open(jsonl_path, "r", encoding="utf-8") as f:
            for line_number, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue

                sample = json.loads(line)

                if not isinstance(sample, dict):
                    raise ValueError(f"第 {line_number} 行数据不是 JSON 对象")

                self.samples.append(sample)

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, index):
        sample = self.samples[index]

        # 1. 检查文本数据
        question = sample.get("question")
        answer = sample.get("answer")

        if not isinstance(question, str) or not question.strip():
            raise ValueError(f"第 {index} 个样本的 question 为空或格式错误")

        if not isinstance(answer, str) or not answer.strip():
            raise ValueError(f"第 {index} 个样本的 answer 为空或格式错误")

        # 2. 加载图片
        image_name = sample.get("image")

        if not isinstance(image_name, str) or not image_name.strip():
            raise ValueError(f"第 {index} 个样本的 image 路径为空或格式错误")

        image_path = self.image_root / image_name

        if not image_path.is_file():
            raise FileNotFoundError(f"图片不存在：{image_path}")

        with Image.open(image_path) as image:
            image = image.convert("RGB")

        pixel_values = self.image_processor(
            images=image,
            return_tensors="pt",
        )["pixel_values"].squeeze(0)

        # 3. 构造文本
        prompt = f"用户：{question}\n助手："
        full_text = prompt + answer
        prompt_length = len(prompt)

        # 4. 对完整文本进行一次编码，获取 Token 和字符偏移
        encoding = self.tokenizer.encode(
            full_text,
            add_special_tokens=True,
        )

        full_ids = encoding.ids
        offsets = encoding.offsets

        eos_token_id = self.eos_token_id

        # 5. 移除 Tokenizer 自动添加的末尾 EOS
        # 只有它确实是特殊 Token 时才移除
        if (
            full_ids
            and full_ids[-1] == eos_token_id
            and offsets[-1] == (0, 0)
        ):
            full_ids = full_ids[:-1]
            offsets = offsets[:-1]

        # 6. 根据字符偏移构造 labels
        labels = []

        for token_id, (start, end) in zip(full_ids, offsets):
            # 特殊 Token 不参与监督
            if start == end:
                labels.append(-100)

            # 完全属于 Prompt 的 Token 不参与监督
            elif end <= prompt_length:
                labels.append(-100)

            # 属于 Answer 的 Token 参与监督
            else:
                labels.append(token_id)

        # 7. 找到第一个属于 Answer 的 Token
        answer_start = next(
            (i for i, (start, end) in enumerate(offsets) if start != end and end > prompt_length),
            len(full_ids),
        )

        # 8. 保证完整 Prompt 不被截断，并为 EOS 预留位置
        if answer_start >= self.max_length-1:
            raise ValueError(f"第 {index} 个样本的 Prompt 太长，无法保留完整内容和 EOS：{answer_start}")

        available_length = self.max_length - 1
        # 只截断 Answer，不截断 Prompt
        full_ids = full_ids[:available_length]
        labels = labels[:available_length]

        # 9. 手动添加 EOS
        full_ids.append(eos_token_id)
        labels.append(eos_token_id)

        # 10. 转换 Tensor
        input_ids = torch.tensor(full_ids, dtype=torch.long)
        labels = torch.tensor(labels, dtype=torch.long)

        return {
            "pixel_values": pixel_values,
            "input_ids": input_ids,
            "labels": labels,
        }





def train_one_epoch(model, train_loader, optimizer, device):
    model.train()
    total_loss = 0.0
    for batch in train_loader:
        pixel_values = batch["pixel_values"].to(device) # 将 Batch 移动到设备
        input_ids = batch["input_ids"].to(device)
        attention_mask = batch["attention_mask"].to(device)
        labels = batch["labels"].to(device)

        optimizer.zero_grad(set_to_none=True)
        _, loss, _ = model(
            pixel_values=pixel_values,
            input_ids=input_ids,
            attention_mask=attention_mask,
            labels=labels,
        )

        if loss is None or not torch.isfinite(loss):
            raise ValueError(f"训练 Loss 异常：{loss}")

        loss.backward()
        optimizer.step()
        print(f"batch:{batch} | loss:{loss}")
        total_loss += loss.detach().item()

    return total_loss / len(train_loader)


if __name__=='__main__':
    from transformers import CLIPVisionModel, CLIPImageProcessor
    qwen_ckpt_dir = "./Qwen3-0.6B-Base"
    clip_model_name = "./clip-vit-large-patch14" #openai/clip-vit-large-patch14
    device = pick_device()
    tokenizer, eos_token_id = load_tokenizer(qwen_ckpt_dir)
    image_processor = CLIPImageProcessor.from_pretrained(clip_model_name)
    llm = load_qwen3(
        qwen_ckpt_dir,
        device=device,
        dtype=torch.float32,
    )
    # 加载 CLIP 视觉编码器
    vision_encoder = VisionEncoder(
        model_name=clip_model_name,
        freeze=True,
    ).to(device)

    # 创建视觉投影层
    vision_projector = VisionProjector(
        vision_hidden_size=vision_encoder.hidden_size,
        llm_hidden_size=llm.config.hidden_size,
    ).to(device)

    # 组装完整多模态模型
    model = Qwen3VL(
        llm=llm,
        vision_encoder=vision_encoder,
        vision_projector=vision_projector,
    ).to(device)

    llm.requires_grad_(False) # 冻结llm
    # 只优化需要训练的参数
    trainable_params = [
        param
        for param in model.parameters()
        if param.requires_grad
    ]

    optimizer = torch.optim.AdamW(
        trainable_params,
        lr=2e-5,
        weight_decay=0.01,
    )

    # print(model)

    # 创建 Dataset
    train_dataset = ImageTextDataset(
        jsonl_path="train.jsonl",
        tokenizer=tokenizer,
        image_processor=image_processor,
        image_root="images",
        max_length=512,
        eos_token_id=eos_token_id,
    )

    # 创建 DataLoader
    train_loader = DataLoader(
        train_dataset,
        batch_size=2,
        shuffle=True,
        num_workers=0,
        collate_fn=partial(
            collate_fn,
            pad_token_id=eos_token_id,
        ),
    )
    loss = train_one_epoch(model, train_loader, optimizer, device)
    print("avg loss:", loss)
    torch.save(model.vision_projector.state_dict(), "projector.pt")