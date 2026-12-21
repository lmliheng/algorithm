# ddp 并行计算测试

import os
import sys
import torch
from torch.distributed import init_process_group, destroy_process_group

# torchrun 启动时会自动注入 RANK, LOCAL_RANK, WORLD_SIZE
ddp = int(os.environ.get('RANK', -1)) != -1

if ddp:
    # DDP 模式强依赖 CUDA
    assert torch.cuda.is_available(), "DDP requires CUDA"
    init_process_group(backend='nccl')
    
    ddp_rank = int(os.environ['RANK'])
    ddp_local_rank = int(os.environ['LOCAL_RANK'])
    ddp_world_size = int(os.environ['WORLD_SIZE'])
    
    device = f'cuda:{ddp_local_rank}'
    torch.cuda.set_device(device)
    master_process = (ddp_rank == 0)  # 只有 rank 0 负责日志和保存
else:
    # 普通单进程模式（回退到单卡/CPU/MPS）
    ddp_rank = 0
    ddp_local_rank = 0
    ddp_world_size = 1
    master_process = True
    
    # 检测硬件
    if torch.cuda.is_available():
        device = "cuda"
    elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        device = "mps"
    else:
        device = "cpu"

print(f"using device: {device}")
torch.manual_seed(1337)
if torch.cuda.is_available():
    torch.cuda.manual_seed(1337)

total_batch_size = 524288      # 2**19, ~0.5M tokens (全局总批次大小)
B = 16                          # micro batch size (单步前向的批次大小)
T = 1024                        # sequence length (序列长度)

# 校验：总批次必须能被 (微批次 * 序列长 * 并行进程数) 整除
assert total_batch_size % (B * T * ddp_world_size) == 0, \
    "make sure total_batch_size is divisible by B * T * ddp_world_size"
# 梯度累积步数 = 总token数 / (每步处理的token数 * 进程数)
grad_accum_steps = total_batch_size // (B * T * ddp_world_size)

if master_process:
    print(f"total desired batch size: {total_batch_size}")
    print(f"=> calculated gradient accumulation steps: {grad_accum_steps}")
print(f"I am GPU / process rank {ddp_rank}")
print("Bye")

if ddp:
    destroy_process_group()

# 测试notify
from train_util import notify
if master_process:
    try:
        notify(f"分布式训练：主进程记录检查点测试")
    except Exception as e:
        print("通知/上传失败:", e)
        
import sys
sys.exit(0)