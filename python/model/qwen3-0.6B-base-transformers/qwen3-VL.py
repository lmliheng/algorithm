
import torch
import torch.nn as nn
import torch.nn.functional as F
from transformers import CLIPVisionModel
from qwen3 import Qwen3ForCausalLM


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
    def forward(self, pixel_values, input_ids,labels=None):
        """
        pixel_values: (B, 3, 224, 224),input_ids:(B, T),labels:(B, T)不参与计算损失的位置为 -100
        返回： text_logits: (B, T, vocab_size)，loss,new_past
        """
        # 1. 提取视觉特征(B, 3, 224, 224) -> (B, 256, 1024)
        image_features = self.vision_encoder(pixel_values)
        # 2. 将视觉特征映射到 LLM 特征空间(B, 256, 1024) -> (B, 256, 1024)
        vision_embeds = self.vision_projector(image_features)
        # 3. 获取文本 Embedding(B, T) -> (B, T, 1024)
        text_embeds = self.llm.tok_emb(input_ids)
        # 4. 拼接视觉和文本 Embedding(B, 256 + T, 1024)
        inputs_embeds = torch.cat([vision_embeds, text_embeds],dim=1)
        logits, _, new_past = self.llm(inputs_embeds=inputs_embeds) # llm对象需要开放这个字段，可直接传入张量化的embeds
        text_logits = logits[:, vision_embeds.size(1):, :]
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
    def prefill(self, pixel_values, input_ids):
        # 1. 提取图片特征
        image_features = self.vision_encoder(pixel_values)
        # 2. 将视觉特征映射到 Qwen3 的隐藏空间
        vision_embeds = self.vision_projector(image_features)
        # 3. 获取问题文本的 Embedding
        text_embeds = self.llm.tok_emb(input_ids)
        # 4. 拼接视觉 Token 和文本 Token
        inputs_embeds = torch.cat([vision_embeds, text_embeds],dim=1,)
        # 5. 首次前向传播，建立 KV Cache
        logits, _, past = self.llm(inputs_embeds=inputs_embeds,start_pos=0,past=None,use_cache=True,)
        # 6. 取最后一个位置的 logits，用于预测第一个答案 Token
        next_logits = logits[:, -1, :]
        # 7. 记录当前序列总长度
        seq_len = inputs_embeds.size(1)
        return next_logits, past, seq_len
        @torch.inference_mode()
    def decode_step(self, input_ids, past, seq_len):
        # 1. 检查位置是否超出模型上下文长度
        if seq_len >= self.llm.config.max_position_embeddings:
            raise ValueError("已经达到模型最大上下文长度")
        # 2. 输入当前 Token，利用历史 KV Cache 继续推理
        logits, _, new_past = self.llm(input_ids=input_ids,start_pos=seq_len,past=past, use_cache=True,)
        # 3. 取最后一个位置的预测分数
        next_logits = logits[:, -1, :]
        # 4. 当前序列长度增加
        seq_len += input_ids.size(1)
        return next_logits, new_past, seq_len
        @torch.inference_mode()
    def generate(self,pixel_values,input_ids,max_new_tokens=128,temperature=0.0,top_k=None,eos_token_id=None,):
        """
        eos_token_id EOS停止id
        """
        # 1. Prefill：处理图片和问题，建立 KV Cache
        next_logits, past, seq_len = self.prefill(pixel_values,input_ids,)
        generated_tokens = []
        # 2. 自回归生成
        for _ in range(max_new_tokens):
            logits = next_logits.float()
            # 3. 贪心解码或温度采样
            if temperature is not None and temperature > 0:
                logits = logits / temperature
                # Top-K 采样
                if top_k is not None:
                    k = min(top_k, logits.size(-1))
                    values, _ = torch.topk(logits, k, dim=-1)
                    logits[logits < values[:, -1:]] = float("-inf")
                probs = F.softmax(logits, dim=-1)
                next_token = torch.multinomial(probs,num_samples=1,)

            else:
                next_token = logits.argmax(dim=-1,keepdim=True,)
            # 4. 保存生成结果
            generated_tokens.append(next_token)
            # 5. 检查 EOS
            if eos_token_id is not None:
                if torch.all(next_token.squeeze(-1) == eos_token_id):
                    break

            # 6. 检查上下文长度
            if seq_len >= self.llm.config.max_position_embeddings:
                break
            # 7. Decode：更新 KV Cache，预测下一个 Token
            next_logits, past, seq_len = self.decode_step(next_token, past,seq_len,)

        # 返回
        if len(generated_tokens) == 0:
            return torch.empty((input_ids.size(0), 0),dtype=input_ids.dtype,device=input_ids.device,)
        return torch.cat(generated_tokens, dim=1)
                                 
