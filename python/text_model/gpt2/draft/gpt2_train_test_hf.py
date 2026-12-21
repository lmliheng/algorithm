import torch
import torch.nn as nn
from torch.nn import functional as F
import math
import tiktoken
import time
import inspect

start=time.time()
class CausalSelfAttention(nn.Module):
    def __init__(self, config):
        super().__init__()
        assert config.n_embd % config.n_head == 0
        # key, query, value projections for all heads, but in a batch
        self.c_attn = nn.Linear(config.n_embd, 3 * config.n_embd)
        # output projection
        self.c_proj = nn.Linear(config.n_embd, config.n_embd)
        self.c_proj.scale_flag=True # 标记
        # regularization
        self.n_head = config.n_head
        self.n_embd = config.n_embd
        # not really a 'bias', more of a mask, but following the OpenAI/HF naming though
        self.register_buffer("bias", torch.tril(torch.ones(config.block_size, config.block_size))
                                     .view(1, 1, config.block_size, config.block_size))
    def forward(self, x):
        B, T, C = x.size() 
        # batch size, sequence length, embedding dimensionality (n_embd)
        # calculate query, key, values for all heads in batch and move head forward to be the batch dim
        # nh is "number of heads", hs is "head size", and C (number of channels) = nh * hs
        # e.g. in GPT-2 (124M), n_head=12, hs=64, so nh*hs=C=768 channels in the Transformer
        qkv = self.c_attn(x)
        q, k, v = qkv.split(self.n_embd, dim=2)
        k = k.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        q = q.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        v = v.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        # attention (materializes the large (T,T) matrix for all the queries and keys)
        att = (q @ k.transpose(-2, -1)) * (1.0 / math.sqrt(k.size(-1)))
        att = att.masked_fill(self.bias[:,:,:T,:T] == 0, float('-inf'))
        att = F.softmax(att, dim=-1)
        y = att @ v # (B, nh, T, T) x (B, nh, T, hs) -> (B, nh, T, hs)
        y = y.transpose(1, 2).contiguous().view(B, T, C) # re-assemble all head outputs side by side
        # output projection
        y = self.c_proj(y)
        return y

class FeedFoward(nn.Module):
    def __init__(self,config):
        super().__init__()
        self.c_fc=nn.Linear(config.n_embd,config.n_embd*4)
        self.gelu=nn.GELU(approximate="tanh")
        self.c_proj=nn.Linear(config.n_embd*4,config.n_embd) #Context Projection
        self.c_proj.scale_flag=True # 标记
    def forward(self,x):
        x=self.c_fc(x)
        x=self.gelu(x)
        x=self.c_proj(x)
        return x

class Block(nn.Module):
    def __init__(self,config):
        super().__init__()
        self.ln_1=nn.LayerNorm(config.n_embd)
        self.ln_2=nn.LayerNorm(config.n_embd)
        self.attention=CausalSelfAttention(config)
        self.mlp=FeedFoward(config)
    def forward(self,x):
        x=x+self.attention(self.ln_1(x))
        x=x+self.mlp(self.ln_2(x))
        return x
    
class GPTconfig:
    def __init__(self):
        self.block_size=1024
        self.vocab_size=50257
        self.n_layers=12
        self.n_head=12
        self.n_embd=768
    def __repr__(self):
        args = ", ".join(f"{k}={v}" for k, v in self.__dict__.items())
        return f"{self.__class__.__name__}({args})"
        

class GPT(nn.Module):
    def __init__(self,config):
        super().__init__()
        self.config=config
        self.lm_head=nn.Linear(config.n_embd,config.vocab_size,bias=False)
        self.transformer=nn.ModuleDict(dict(
            # wte=nn.Embedding(config.vocab_size,config.n_embd), 采用权重绑定，减少参数量
            wte=nn.Embedding(config.vocab_size,config.n_embd),
            wpe=nn.Embedding(config.block_size,config.n_embd),
            h=nn.ModuleList([Block(config) for _ in range(config.n_layers)]),
            ln_f=nn.LayerNorm(config.n_embd)
        ))
        self.lm_head.weight=self.transformer.wte.weight
        self.apply(self.__init__weights)
    # 使用nn.init 权重初始化，大致符合高斯分布, std=1/sqrt(n_embd) 大概是0.02
    # attention 缩放因子还没做
    def __init__weights(self,module): 
        std=0.02
        if getattr(module, "scale_flag", False):
            std*=(2*self.config.n_layers)**(-0.5)
        if isinstance(module,nn.Linear):
            nn.init.normal_(module.weight,mean=0,std=std)
            if module.bias is not None:
                nn.init.zeros_(module.bias)
        if isinstance(module,nn.Embedding):
            nn.init.normal_(module.weight,mean=0,std=std)
    def forward(self,idx,target=None):
        B,T=idx.shape
        assert T<= self.config.block_size,f'connot forward sequence of length {T}'
        pos=torch.arange(0,T,dtype=torch.long,device=idx.device)
        token_emb=self.transformer.wte(idx) # (B,T,C)
        pos_emb=self.transformer.wpe(pos) # (T,C)
        x=token_emb+pos_emb
        for block in self.transformer.h:
            x=block(x)
        x=self.transformer.ln_f(x)
        logits=self.lm_head(x)
        loss=None
        if target is not None:
            loss=F.cross_entropy(logits.view(-1,logits.size(-1)),target.view(-1))
        return logits,loss
        # if target is None:
        #     loss=None
        # else:
        #     B,T,C=logits.shape
        #     logits=logits.view(B*T,C)
        #     target=target.view(B*T)
        #     loss=F.cross_entropy(logits,target)
        # return logits,loss
    # def from_pretrained(self):

class dataloader_lite:
    def __init__(self,B,T):
        self.B=B
        self.T=T
        with open("data/input.txt") as f:
            text=f.read()
        tokenizer=tiktoken.get_encoding("gpt2")
        tokens=tokenizer.encode(text)
        self.tokens=torch.tensor(tokens,dtype=torch.long)
        self.current_position=0
    def next_batch(self):
        B,T=self.B,self.T
        buf=self.tokens[self.current_position:self.current_position+B*T+1]
        x=buf[:-1].view(B,T)
        y=buf[1:].view(B,T)
        self.current_position+=B*T+1
        if self.current_position+B*T+1>len(self.tokens):
            self.current_position=0
        return x,y

# 先预热再衰减，前 10% 步数线性升到峰值，再沿余弦曲线下降。Warmup 让梯度统计先稳定，避免训练初期爆炸
max_lr = 6e-4          # 峰值学习率（GPT-2 级别常用 3e-4 ~ 6e-4）
min_lr = 6e-5          # 最小学习率（通常 = max_lr / 10）
warmup_steps = 10      # 预热步数（正式训练建议 100~2000，调试用小值）
max_steps = 50     # 总训练步数
def get_lr(it):
    # 1) warmup 阶段：线性从 0 升到 max_lr
    if it < warmup_steps:
        return max_lr * (it + 1) / warmup_steps
    # 2) 超过 max_steps 后保持 min_lr
    if it >= max_steps:
        return min_lr
    # 3) cosine decay：从 max_lr 平滑降到 min_lr
    decay_ratio = (it - warmup_steps) / (max_steps - warmup_steps)
    assert 0 <= decay_ratio <= 1
    coeff = 0.5 * (1.0 + math.cos(math.pi * decay_ratio))
    return min_lr + coeff * (max_lr - min_lr)
# 权重衰减- 混合版 AdamW
def configure_optimizers(self, weight_decay, learning_rate, device):
    # start with all of the candidate parameters (that require grad)
    param_dict = {pn: p for pn, p in self.named_parameters()}
    param_dict = {pn: p for pn, p in param_dict.items() if p.requires_grad}
    # create optim groups. Any parameters that is 2D will be weight decayed, otherwise no.
    # i.e. all weight tensors in matmuls + embeddings decay, all biases and layernorms don't.
    decay_params = [p for n, p in param_dict.items() if p.dim() >= 2]
    nodecay_params = [p for n, p in param_dict.items() if p.dim() < 2]
    optim_groups = [
        {'params': decay_params, 'weight_decay': weight_decay},
        {'params': nodecay_params, 'weight_decay': 0.0}
    ]
    num_decay_params = sum(p.numel() for p in decay_params)
    num_nodecay_params = sum(p.numel() for p in nodecay_params)
    print(f"num decayed parameter tensors: {len(decay_params)}, with {num_decay_params:,} parameters")
    print(f"num non-decayed parameter tensors: {len(nodecay_params)}, with {num_nodecay_params:,} parameters")
    # Create AdamW optimizer and use the fused version if it is available
    fused_available = 'fused' in inspect.signature(torch.optim.AdamW).parameters
    use_fused = fused_available and 'cuda' in device
    print(f"using fused AdamW: {use_fused}")
    optimizer = torch.optim.AdamW(optim_groups, lr=learning_rate, betas=(0.9, 0.95), eps=1e-8, fused=use_fused)
    return optimizer


start=time.perf_counter()
model=GPT(GPTconfig())
device="cuda" if torch.cuda.is_available() else "cpu"
print("use device:",device)
# model.eval()
model.to(device)


# 调优
# B,T=4,32
# # torch.set_float32_matmul_precision("high")
# model.train()
# # optim=torch.optim.AdamW(model.parameters(),lr=max_lr,betas=(0.9,0.95))
# optim = model.configure_optimizers(weight_decay=0.1, learning_rate=6e-4, device=device)
# dataloader=dataloader_lite(B,T)
# for i in range(max_steps):
#     s=time.time()
#     lr = get_lr(i)
#     for param_group in optim.param_groups:
#         param_group['lr'] = lr
#     x,y=dataloader.next_batch()
#     x=x.to(device)
#     y=y.to(device)
#     optim.zero_grad()
#     with torch.autocast(device_type=device, dtype=torch.bfloat16): # forward use bf16
#         logits, loss = model(x, y)
#     loss.backward()
#     norm=torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)  # 梯度范数裁剪，求所有参数的梯度的范数，超过
#     optim.step()
#     # if i%10==0:
      # if device="cuda":
      #       torch.cuda.synchronize() # wait for the GPU to finish work
#     e=time.time()
#     print(f"{i:>5d}轮 | loss: {loss.item():>7.4f} |  lr: {lr:.2e} | norm: {norm:>7.4f} | time: {(e-s)*1000:>7.2f}ms")
# print("over")

total_batch_size = 524288 # 2**19, ~0.5M, 梯度累计，增加batch_size
B = 16 # micro batch size
T = 1024 # sequence length
assert total_batch_size % (B * T) == 0, "make sure total batch size is divisible by B * T"
grad_accum_steps = total_batch_size // (B * T) # 32
model.train()
optim = configure_optimizers(model,weight_decay=0.1, learning_rate=6e-4, device=device)
dataloader=dataloader_lite(B,T)
for i in range(max_steps):
    s=time.time()
    optim.zero_grad()
    loss_add=0
    for _ in range(grad_accum_steps):
        x,y=dataloader.next_batch()
        x,y=x.to(device),y.to(device)
        with torch.autocast(device_type=device, dtype=torch.bfloat16): # forward use bf16
            logits, loss = model(x, y)
        loss/=grad_accum_steps
        loss_add+=loss.detach() # 从计算图中摘除
        loss.backward()
    lr = get_lr(i)
    for param_group in optim.param_groups:
        param_group['lr'] = lr
    norm=torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)  # 梯度范数裁剪，求所有参数的梯度的范数，超过
    optim.step()
    # if i%10==0:
    if device=="cuda":
        torch.cuda.synchronize() # wait for the GPU to finish work
    e=time.time()
    print(f"{i:>5d}轮 | loss: {loss.item():>7.4f} |  lr: {lr:.2e}| loss_add: {loss_add:.2e}| norm: {norm:>7.4f} | time: {(e-s)*1000:>7.2f}ms | token/s : {B*T*grad_accum_steps/(e-s):>7.2f}")
print("over")

try:
    from train_util import notify
    notify(f"124M模型-{max_steps}轮单卡训练测试,耗时{(time.time()-start):.1f}s")
except Exception as e:
    print("通知/上传失败:", e)
