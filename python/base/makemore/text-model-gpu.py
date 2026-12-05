import torch
import torch.nn as nn
from torch.nn import functional as F
import time
torch.manual_seed(1337)

# time记录，eval-loss记录
start = time.perf_counter()

# gpu
device = 'cuda' if torch.cuda.is_available() else 'cpu'
print("using device:", device)
if device == 'cuda':
    print(torch.cuda.get_device_name(0))

# model
n_embd = 384         # embedding 维度
block_size = 256      # 预测时的最大上下文长度（context length）
n_head=6
n_blocks=6
dropout=0.2 # 丢弃概率

# train
batch_size = 32     # 并行处理多少条独立序列
max_steps=3500
eval_interval = 500 # 每隔多少步评估一次
learning_rate = 1e-3 
eval_iters = 200    # 评估时平均多少次 loss

with open('input.txt', 'r', encoding='utf-8') as f:
    text = f.read()
vocab = sorted(list(set(text)))
vocab_size = len(vocab)
stoi={ch:i for i,ch in enumerate(vocab)}
itos={i:ch for i,ch in enumerate(vocab)}
encode=lambda s:[stoi[c] for c in s]
decode=lambda l:"".join([itos[i] for i in l])
data=torch.tensor(encode(text),dtype=torch.long,device=device)
n=int(0.9*len(data))
train_data=data[:n]
valid_data=data[n:]


def get_batch(split):
    data=train_data if split=="train" else valid_data
    ix=torch.randint(len(data)-block_size,(batch_size,)) # -block_size防止y生成时越界
    x=torch.stack([data[i:i+block_size] for i in ix])
    y=torch.stack([data[i+1:i+1+block_size]for i in ix])
    return x.to(device), y.to(device)
# x,y=get_batch("train")

@torch.no_grad()
def estimate_loss():
    out={}
    model.eval()
    for split in ["train","valid"]:
        losses=torch.zeros(eval_iters,device=device)
        
        for k in range(eval_iters):
            X,Y=get_batch(split)
            logits,loss=model(X,Y)
            losses[k]=loss 
        out[split]=losses.mean().item()
    model.train()
    return out


class Head(nn.Module):
    """ one head of self-attention """

    def __init__(self, head_size):
        super().__init__()
        self.key   = nn.Linear(n_embd, head_size, bias=False)
        self.query = nn.Linear(n_embd, head_size, bias=False)
        self.value = nn.Linear(n_embd, head_size, bias=False)
        self.register_buffer('tril', torch.tril(torch.ones(block_size, block_size)))
        self.dropout=nn.Dropout(dropout)
    def forward(self, x):
        B, T, C = x.shape          # x: (B, T, C)  C = n_embd
        k = self.key(x)            # (B, T, head_size)
        q = self.query(x)          # (B, T, head_size)
        # compute attention scores ("affinities")
        wei = q @ k.transpose(-2, -1) * k.shape[-1]**-0.5   # (B, T, T)
        wei = wei.masked_fill(self.tril[:T, :T] == 0, float('-inf'))
        wei = F.softmax(wei, dim=-1)              # (B, T, T)
        wei=self.dropout(wei)
        # weighted aggregation of the values
        v = self.value(x)          # (B, T, head_size)
        out = wei @ v              # (B, T, head_size)
        return out


class MultiHeadAttention(nn.Module):
    def __init__(self,num_heads,head_size):
            super().__init__()
            self.heads=nn.ModuleList([Head(head_size) for _ in range(num_heads)])
            self.proj=nn.Linear(n_embd,n_embd) # 投影层
            self.dropout=nn.Dropout(dropout)
    def forward(self,x):
        out =torch.cat([h(x) for h in self.heads],dim=-1)
        out=self.dropout(self.proj(out))
        return out

# 论文里写的前馈层
# 注意力只做加权混合，FFN 做特征变换,使用非线性激活函数提供非线性
class FeedFoward(nn.Module):
    def __init__(self,n_embd):
        super().__init__()
        self.net=nn.Sequential(
            nn.Linear(n_embd,4*n_embd),
            nn.ReLU(),
            nn.Linear(4*n_embd,n_embd),
            nn.Dropout(dropout)
        )
    def forward(self,x):
        return self.net(x)

# 注意力模块
class Block(nn.Module):
    def __init__(self,n_embd,n_head):
        super().__init__()
        head_size=n_embd//n_head
        self.sa_head=MultiHeadAttention(n_head,head_size)
        self.ffw=FeedFoward(n_embd)
        self.ln1=nn.LayerNorm(n_embd)
        self.ln2=nn.LayerNorm(n_embd)
        
    def forward(self,x):
        x=x+self.sa_head(self.ln1(x))     # 残差连接    
        x=x+self.ffw(self.ln2(x))
        return x

class BigramLanguageModel(nn.Module):
    def __init__(self):
        super().__init__()
        self.token_embedding_table=nn.Embedding(vocab_size,n_embd) # (Vocab,C)
        self.postion_embedding_table=nn.Embedding(block_size,n_embd) # (B,C) 位置信息表
       
        # self.sa_head=MultiHeadAttention(n_head,n_embd//n_head) # self-attention head
        # self.ffw=FeedFoward(n_embd)
        self.blocks=nn.Sequential(*[Block(n_embd,n_head) for _ in range(n_blocks) ])
        self.lm_head=nn.Linear(n_embd,vocab_size) #language modeling head，语言建模头
        self.ln=nn.LayerNorm(n_embd)
    def forward(self,idx,target=None):
        B,T=idx.shape
        token_emb=self.token_embedding_table(idx) # (B,T,C)
        pos_emb=self.postion_embedding_table(torch.arange(T,device=idx.device)) # (T,C)
        x=token_emb+pos_emb
        x=self.blocks(x)
        x=self.ln(x)
        logits=self.lm_head(x)
        
        if target is None:
            loss=None
        else:
            B,T,C=logits.shape
            logits=logits.view(B*T,C)
            target=target.view(B*T)
            loss=F.cross_entropy(logits,target)
        return logits,loss
    def generate(self,idx,max_new_tokens):
        # idx (B,T)
        for _ in range(max_new_tokens):

            idx_cond=idx[:,-block_size:] # 防止
            logits,loss=self(idx_cond)
            logits=logits[:,-1,:] # 取BTC中的最后一个T，变成(B,C)
            probs=F.softmax(logits,dim=-1) # 沿C做softmax，(B,1)
            idx_next=torch.multinomial(probs,num_samples=1)
            idx=torch.cat((idx,idx_next),dim=1) # (B,T+1)
        return idx
model= BigramLanguageModel().to(device)
print("总参数：",sum(p.numel() for p in model.parameters()))
# print(model)

optim=torch.optim.AdamW(model.parameters(),lr=learning_rate)
for step in range(max_steps):
    xb,yb=get_batch("train")
    logits,loss=model(xb,yb)
    optim.zero_grad(set_to_none=True)
    loss.backward()
    optim.step()
    if step%eval_interval==0:
        losses=estimate_loss()
        print(losses)
print("over")

CKPT = "BigramLanguageModel_10M.pt"      
checkpoint = {
    # "model_state": model.state_dict(),
    "model_state": {k: v.cpu() for k, v in model.state_dict().items()}, #状态搬回 CPU
    "config": {
        # data
        "vocab_size": vocab_size,
        # model
        "n_embd": n_embd,
        "n_head": n_head,
        "n_blocks": n_blocks,
        "block_size": block_size,
        "dropout": dropout,
        # train
        "batch_size":batch_size,
        "max_steps":max_steps,
    },
    "vocab":vocab
}
torch.save(checkpoint, CKPT)


try:
    from train_util import notify, upload_file
    notify(f"10M模型训练完成,耗时{(time.perf_counter()-start):.1f}s")
    upload_file(CKPT)
except Exception as e:
    print("通知/上传失败:", e)


