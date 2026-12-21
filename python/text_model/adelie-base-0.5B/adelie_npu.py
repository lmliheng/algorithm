import math
import inspect
import time
import os
import torch
import torch.nn as nn
try:
    import torch_npu  # 注册 torch.npu 设备后端
except ImportError:
    torch_npu = None
from torch.nn import functional as F
from tokenizers import Tokenizer
import torch.distributed as dist
from torch.distributed import init_process_group, destroy_process_group
from torch.nn.parallel import DistributedDataParallel as DDP
import numpy as np

# device and DDP
ddp = int(os.environ.get('RANK', -1)) != -1  # torchrun 启动时会自动注入 RANK, LOCAL_RANK, WORLD_SIZE
if ddp:
    assert torch_npu is not None and torch.npu.is_available(), "DDP requires NPU (torch_npu)"
    init_process_group(backend='hccl')  # 昇腾多卡通信后端
    ddp_rank = int(os.environ['RANK'])
    ddp_local_rank = int(os.environ['LOCAL_RANK'])
    ddp_world_size = int(os.environ['WORLD_SIZE'])
    device = f'npu:{ddp_local_rank}'
    torch.npu.set_device(device)
    master_process = (ddp_rank == 0)  # 只有 rank 0 负责日志和保存
else:
    # 普通单进程模式：优先 NPU，回退到 CUDA/MPS/CPU
    ddp_rank = 0
    ddp_local_rank = 0
    ddp_world_size = 1
    master_process = True
    device='cpu'
    # 检测硬件
    if torch_npu is not None and torch.npu.is_available():
        torch.npu.set_device(0)
        device = "npu:0"
    elif torch.cuda.is_available():
        device = "cuda"
    elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available(): # apple backend
        device = "mps"
    print(f"use device:{device}")

# Data
class dataloader_lite:
        def __init__(self,B,T,process_rank,num_processes,split):
            self.B=B
            self.T=T
            self.process_rank=process_rank
            self.num_processes=num_processes
            assert split in {"train","val"}
            
            data_root="data"
            shards=os.listdir(data_root)
            shards=[s for s in shards if split in s]
            shards=sorted(shards)
            shards=[os.path.join(data_root,s) for s in shards]
            self.shards=shards
            assert len(shards)>0,f'{split}不存在分片'
            if master_process:
                print(f"{split}中有{len(shards)}个shards ")
                
            self.current_shard=0
            self.tokens=self.load_tokens(self.shards[self.current_shard])
            self.current_position=self.B*self.T*self.process_rank
        def next_batch(self):
            B,T=self.B,self.T
            buf=self.tokens[self.current_position:self.current_position+B*T+1]
            x=buf[:-1].view(B,T)
            y=buf[1:].view(B,T)
            self.current_position+=B*T*self.num_processes
            if self.current_position+B*T*self.num_processes+1>len(self.tokens):
                self.current_shard=(self.current_shard+1)%len(self.shards)
                self.tokens=self.load_tokens(self.shards[self.current_shard])
                self.current_position=B*T*self.process_rank
            return x,y
        @staticmethod
        def load_tokens(filename):
            npt=np.load(filename)
            ptt=torch.tensor(npt,dtype=torch.long)
            return ptt

class LayerNorm(nn.Module): # 加了bias=False的归一化层
    def __init__(self, ndim, bias):
        super().__init__()
        self.weight = nn.Parameter(torch.ones(ndim))
        self.bias = nn.Parameter(torch.zeros(ndim)) if bias else None
    def forward(self, input):
        return F.layer_norm(input, self.weight.shape, self.weight, self.bias, 1e-5)

class CausalSelfAttention(nn.Module):
    def __init__(self, config):
        super().__init__()
        assert config.n_embd % config.n_head == 0
        # key, query, value projections for all heads, but in a batch
        self.c_attn = nn.Linear(config.n_embd, 3 * config.n_embd, bias=config.bias)
        # output projection
        self.c_proj = nn.Linear(config.n_embd, config.n_embd, bias=config.bias)
        # regularization
        self.attn_dropout = nn.Dropout(config.dropout)
        self.resid_dropout = nn.Dropout(config.dropout)
        self.n_head = config.n_head
        self.n_embd = config.n_embd
        self.dropout = config.dropout
        # flash attention make GPU go brrrrr but support is only in PyTorch >= 2.0
        self.flash = hasattr(torch.nn.functional, 'scaled_dot_product_attention')
        if not self.flash:
            print("WARNING: using slow attention. Flash Attention requires PyTorch >= 2.0")
            # causal mask to ensure that attention is only applied to the left in the input sequence
            self.register_buffer("bias", torch.tril(torch.ones(config.block_size, config.block_size))
                                        .view(1, 1, config.block_size, config.block_size))
    def forward(self, x):
        B, T, C = x.size() # batch size, sequence length, embedding dimensionality (n_embd)
        # calculate query, key, values for all heads in batch and move head forward to be the batch dim
        q, k, v  = self.c_attn(x).split(self.n_embd, dim=2)
        k = k.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        q = q.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        v = v.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) # (B, nh, T, hs)
        # causal self-attention; Self-attend: (B, nh, T, hs) x (B, nh, hs, T) -> (B, nh, T, T)
        if self.flash:
            # efficient attention using Flash Attention CUDA kernels
            y = torch.nn.functional.scaled_dot_product_attention(q, k, v, attn_mask=None, dropout_p=self.dropout if self.training else 0, is_causal=True)
        else:
            # manual implementation of attention
            att = (q @ k.transpose(-2, -1)) * (1.0 / math.sqrt(k.size(-1)))
            att = att.masked_fill(self.bias[:,:,:T,:T] == 0, float('-inf'))
            att = F.softmax(att, dim=-1)
            att = self.attn_dropout(att)
            y = att @ v # (B, nh, T, T) x (B, nh, T, hs) -> (B, nh, T, hs)
        y = y.transpose(1, 2).contiguous().view(B, T, C) # re-assemble all head outputs side by side

        # output projection
        y = self.resid_dropout(self.c_proj(y))
        return y

class MLP(nn.Module):
    def __init__(self, config):
        super().__init__()
        self.c_fc    = nn.Linear(config.n_embd, 4 * config.n_embd, bias=config.bias)
        self.gelu    = nn.GELU()
        self.c_proj  = nn.Linear(4 * config.n_embd, config.n_embd, bias=config.bias)
        self.dropout = nn.Dropout(config.dropout)
    def forward(self, x):
        x = self.c_fc(x)
        x = self.gelu(x)
        x = self.c_proj(x)
        x = self.dropout(x)
        return x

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

class AdelieConfig:
    def __init__(self):

        self.block_size=16384  # 1024,4096,
        self.vocab_size=151936 # 50257
        self.n_layers=48
        self.n_head=24
        self.n_embd=768
        
        self.total_batch_size = 524288 # 2**19, ~0.5M, 梯度累计
        self.B = 16 # micro batch size 5090设置B=16以上会显存不足
        self.T = 1024 # sequence length
        self.dropout=0.0
        self.bias=False # GPT-2论文 层归一化层没有偏置

        # Train
        self.max_lr = 6e-4          # 峰值学习率（GPT-2 级别常用 3e-4 ~ 6e-4）
        self.min_lr = self.max_lr/10      # 最小学习率（通常 = max_lr / 10）
        self.max_steps = 19073     # 总训练步数
        self.warmup_steps = 700      # 预热步数
        
    def __repr__(self):
        args = ", ".join(f"{k}={v}" for k, v in self.__dict__.items())
        return f"{self.__class__.__name__}({args})"


class Adelie(nn.Module):
    def __init__(self,config):
        super().__init__()
        self.tokenizer=Tokenizer.from_pretrained("Qwen/Qwen3-0.6B-Base") 
        self.config=config
        self.lm_head=nn.Linear(config.n_embd,config.vocab_size,bias=False)
        self.transformer=nn.ModuleDict(dict(
            # wte=nn.Embedding(config.vocab_size,config.n_embd), 采用权重绑定，减少参数量
            wte=nn.Embedding(config.vocab_size,config.n_embd),
            wpe=nn.Embedding(config.block_size,config.n_embd),
            h=nn.ModuleList([Block(config) for _ in range(config.n_layers)]),
            ln_f=LayerNorm(config.n_embd,config.bias)
        ))
        self.lm_head.weight=self.transformer.wte.weight
        self.apply(self.__init__weights)
    # 使用nn.init 权重初始化，大致符合高斯分布, std=1/sqrt(n_embd) 大概是0.02
    # attention 缩放因子还没做
    def __init__weights(self,module): 
        std=0.02
        # if getattr(module, "scale_flag", False):
        #     std*=(2*self.config.n_layers)**(-0.5)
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
        return logits,loss # (B,T,vocab_size) 
    
    def configure_optimizers(self, weight_decay, learning_rate, device, log=True):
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
        if log: # 是否是ddp模式
            print(f"num decayed parameter tensors: {len(decay_params)}, with {num_decay_params:,} parameters")
            print(f"num non-decayed parameter tensors: {len(nodecay_params)}, with {num_nodecay_params:,} parameters")
        # Create AdamW optimizer and use the fused version if step is available
        fused_available = 'fused' in inspect.signature(torch.optim.AdamW).parameters
        use_fused = fused_available and 'cuda' in device
        if log:
            print(f"using fused AdamW: {use_fused}")
        optimizer = torch.optim.AdamW(optim_groups, lr=learning_rate, betas=(0.9, 0.95), eps=1e-8, fused=use_fused)
        return optimizer

    def get_lr(self,step):
        warmup_steps=self.config.warmup_steps
        max_steps=self.config.max_steps
        min_lr=self.config.min_lr
        max_lr=self.config.max_lr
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


        
    @torch.no_grad()
    def estimate_loss(self, model, val_loader, device, ddp, eval_iters=20):
        model.eval()
        device_type = device.split(":")[0]
        losses = torch.zeros(eval_iters, device=device)
        for k in range(eval_iters):
            x, y = val_loader.next_batch()
            x, y = x.to(device), y.to(device)
            with torch.autocast(device_type=device_type, dtype=torch.bfloat16):
                _, loss = model(x, y)
            losses[k] = loss.detach()
        # DDP: 多卡平均 val_loss
        val_loss = losses.mean()
        if ddp:
            dist.all_reduce(val_loss, op=dist.ReduceOp.AVG)
        model.train()
        return val_loss.item()
    
    def fit(self):
        config=self.config
        print("开始训练：",config)
        torch.manual_seed(1337)
        torch.set_float32_matmul_precision('high')
       
        assert config.total_batch_size % (config.B * config.T * ddp_world_size) == 0, "make sure total batch size is divisible by B * T * 进程数"
        grad_accum_steps = config.total_batch_size // (config.B * config.T * ddp_world_size)
        if master_process:
            print(f"总批次是: {config.total_batch_size}")
            print(f"计算得到的梯度累计步数: {grad_accum_steps}")
        train_loader=dataloader_lite(config.B,config.T,process_rank=ddp_rank,num_processes=ddp_world_size,split="train")
        val_loader=dataloader_lite(config.B,config.T,process_rank=ddp_rank,num_processes=ddp_world_size,split="val")
        self.to(device)
        # model=torch.compile(self) 
        model=self
        if ddp:
            model=DDP(model,device_ids=[ddp_local_rank])
        optim = self.configure_optimizers(weight_decay=0.1, learning_rate=config.max_lr, device=device, log=master_process)
        resume_path = os.environ.get("RESUME_CKPT", "ckpt.pt")
        device_type = device.split(":")[0]
        start_step = 0
        def fast_forward(loader, n_tokens):
            remaining = int(n_tokens)
            if remaining <= 0:
                return
            while remaining > 0:
                shard_len = len(loader.tokens)
                avail = shard_len - loader.current_position
                if remaining <= avail:
                    loader.current_position += remaining
                    break
                remaining -= avail
                loader.current_shard = (loader.current_shard + 1) % len(loader.shards)
                loader.tokens = train_loader.load_tokens(loader.shards[loader.current_shard])
                loader.current_position = loader.B * loader.T * loader.process_rank
        if os.path.exists(resume_path):
            ckpt = torch.load(resume_path, map_location="cpu", weights_only=False)
            raw = model.module if ddp else model
            raw = getattr(raw, "_orig_mod", raw)          # 剥掉 torch.compile
            missing, unexpected = raw.load_state_dict(ckpt["model"], strict=False)
            optim.load_state_dict(ckpt["optimizer"])
            start_step = int(ckpt["step"]) + 1
            if master_process:
                print(f"续训：{resume_path} step={ckpt['step']} loss={ckpt['loss']:.4f} "
                      f"lr={optim.param_groups[0]['lr']:.3e} -> 从第 {start_step} 步开始")
                print(f"      missing={list(missing)[:4]} unexpected={list(unexpected)[:4]}")
            ckpt = None
            # 数据接着走：前 start_step 步共看过 start_step * total_batch_size 个 token
            fast_forward(train_loader, start_step * config.total_batch_size)
            if master_process:
                print(f"数据位置：shard {train_loader.current_shard}/{len(train_loader.shards)} "
                      f"offset {train_loader.current_position}")
        else:
            if master_process:
                print(f"没找到 {resume_path}，从头训练")
        model.train()
        for i in range(start_step, config.max_steps):
            s=time.time()
            optim.zero_grad()
            loss_add=0
            for microstep in range(grad_accum_steps):
                x,y=train_loader.next_batch()
                x,y=x.to(device),y.to(device)
                with torch.autocast(device_type=device_type, dtype=torch.bfloat16): # forward use bf16
                    logits, loss = model(x, y)
                loss/=grad_accum_steps
                loss_add+=loss.detach() # 从计算图中摘除
                # 多个进程批次都结束的时候才同步loss并求取平均值
                if ddp:  
                    model.require_backward_grad_sync=(microstep==grad_accum_steps-1)
                loss.backward()
            if ddp:
                dist.all_reduce(loss_add,op=dist.ReduceOp.AVG)
            lr = self.get_lr(i)
            for param_group in optim.param_groups:
                param_group['lr'] = lr
            norm=torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)  # 梯度范数裁剪，求所有参数的梯度的范数，超过
            optim.step()
            # if i%10==0:
            if device.startswith("npu"):
                torch.npu.synchronize() # wait for the NPU to finish work
            elif device.startswith("cuda"):
                torch.cuda.synchronize() # wait for the GPU to finish work
            e=time.time()
            
            if i % 100 == 0:                                   # 所有 rank 都要进
                val_loss = self.estimate_loss(model, val_loader, device, ddp)
                if master_process:                             # 只有 rank0 打印
                    print(f"step {i:>5d} | val_loss: {val_loss:.4f} | perplexity: {math.exp(val_loss):.2f}")
                    
            if master_process:
                print(f"{i:>5d}轮 | lr: {lr:.2e}| loss: {loss_add.item():>7.3f}| norm: {norm:>7.4f} | time: {(e-s)*1000:>7.2f}ms | token/s : {config.B*config.T*grad_accum_steps*ddp_world_size/(e-s):>7.2f}")
            # 续训
            if master_process and i % 1000 == 0:
                raw = model.module if ddp else model
                raw = getattr(raw, "_orig_mod", raw)          # 同样要剥掉 compile
                tmp = "ckpt.pt.tmp"
                torch.save({'step': i, 'model': raw.state_dict(),
                            'optimizer': optim.state_dict(), 'loss': loss_add.item()}, tmp)
                os.replace(tmp, "ckpt.pt")      
        if ddp:
            destroy_process_group()
        return self
        

    @torch.no_grad()
    def generate(self, idx, max_new_tokens, temperature=1.0, top_k=None):
        """
        推理，要在eval条件下。generate前需要tokenizer后进入generate
        """
        if not isinstance(idx, torch.Tensor):
            idx = torch.tensor(idx, dtype=torch.long)
        for _ in range(max_new_tokens):
            # idx是(batch_size,seq_len)格式的张量，超出上下文block_size 截取。 比如[[3,1,2,3,5]]截取为[[3,1,2,3]]
            idx_cond = idx if idx.size(1) <= self.config.block_size else idx[:, -self.config.block_size:]
            logits, _ = self(idx_cond)  # forward (batch_size,Seq_len,vocab_size)
            logits = logits[:, -1, :] / temperature  
            if top_k is not None:
                v, _ = torch.topk(logits, min(top_k, logits.size(-1)))
                logits[logits < v[:, [-1]]] = -float('Inf')
            probs = F.softmax(logits, dim=-1)
            idx_next = torch.multinomial(probs, num_samples=1) # 采样
            idx = torch.cat((idx, idx_next), dim=1)  # 预测token加到idx进入下一个预测循环
        return idx
    