

1. 预训练需要大量文本供模型学习
2. 我预期使用10B的tokens长度数据


#### 算力估计
Dense decoder-only计算量： 6*parameters*tokens

7B模型-100Btokens，6*7e9*100e9=4.2e21 FLOPS,
A100-80G,BF16 FLOPs是312 TFLOPs(3.12e14 FLOPs)
理想单卡训练天数：4.2e21/3.12e14/(3600*24)=155天
