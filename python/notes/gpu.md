
### GPU / TPU
nvidia-smi

Navida L40S -48G
5090-32G 要求 torch 2.7.0  CUDA 12.8 wheel以上
4090-24G 任何torch wheel 都能跑

### 算力估计
(1) Dense decoder-only计算： 6*parameters*tokens , MFU算40%

1. 7B+100Btokens,6*7e9*100e9=4.2e21 FLOPS,
A100-80G,理想单卡训练天数：4.2e21/3.12e14/(3600*24)=155d
2. 124M+10Btokens,6 × 10¹⁰ × 124 × 10⁶= 7.44 × 10¹⁸
4*4090(24G),耗时：7.44 × 10¹⁸ / (165 × 10¹² × 4) / 3600= 3.13h

### 显存估计
总显存 ≈ 权重显存(常驻部分)
       + KV Cache(上下文×并发)
       + 激活/临时张量/logits
       + CUDA context + 框架开销(2~6GB)

公式：权重显存 = 常驻GPU的参数量 × 每参数字节
BF16（2 byte）：56.8e9 × 2 = 113.6 GB（≈106 GiB）
FP8（1 byte）：56.8 GB（但官方 FP8 版里 lm_head/embed 常保 BF16，实际约 60.2 GB）
INT4 / Q4（0.5 byte 等效）：约 28~36 GB

### 集群训练
DDP,模型一旦超过单卡能装下的规模，一卡一进程 的DDP就失效
Deepspeed

### FLOPs
卡型	显存	带宽	BF16/FP16 稠密(TFLOPs)	FP8 稠密	NVLink	备注
A100 80GB SXM	80G HBM2e	2.0 TB/s	312​	不支持	3.0 (600G)	7B 全参预训练老主力
A100 40GB	40G HBM2	1.55 TB/s	312	不支持	3.0	显存小，7B 全参吃紧
H100 PCIe	80G HBM2e	2.0 TB/s	756​	1513	4.0	比 SXM 弱约 23%
H100 SXM5	80G HBM3	3.35 TB/s	989​	1979	4.0 (900G)	当前训练甜点
H200 SXM	141G HBM3e	4.8 TB/s	989​	1979	4.0	算力同 H100，显存翻倍
B200 SXM	180~192G HBM3e	8 TB/s	2250​	4500	5.0 (1.8T)	Blackwell，FP4 另有 9000
L40S	48G GDDR6	864 GB/s	362	733	无	推理/微调向，多卡训练差
L4	24G GDDR6	300 GB/s	121	242	无	轻量推理
H20 96G	96G HBM3	4.0 TB/s	148	296	4.0	带宽强、算力弱，推理卡
RTX 3090	24G GDDR6X	936 GB/s	71（无 BF16 TC，FP16 稠密 71）	无	无
RTX 4090	24G GDDR6X	1.0 TB/s	165（FP16 累加模式标 330 是稀疏/特殊累加，训练按 165 算）	无原生	无
RTX 5090	32G GDDR7	1.79 TB/s	209	419	无
RTX 6000 Ada	48G GDDR6	960 GB/s	364	733	无
A6000 (Ampere)	48G GDDR6	768 GB/s	155	无	无
V100 SXM2​	16G / 32G HBM2	0.9 TB/s	FP16 125（无 BF16 TensorCore）	不支持	2.0（300 GB/s 双向）	老一代训练主力，现代 LLM 预训练已淘汰
V100 PCIe​	16G / 32G HBM2	0.9 TB/s	FP16 112（无 BF16）	不支持	无 NVLink（走 PCIe）	比 SXM2 略弱，多卡通信差
昇腾 910B（B1/B2/B3，64G）​	华为	64G HBM2e	1.6 TB/s	320~376（行业常取 320 保守，峰值 376）	不支持	HCCS ~392G	量产主力，CANN+MindSpore
昇腾 910B4	华为	32G	~1.2 TB/s	~270	不支持	HCCS	裁剪版
昇腾 910C​	华为	128G HBM2e	3.2 TB/s	640~800（双 die 合封，单卡口径分歧大）	不支持	HCCS ~784G	已量产，对标 H100 集群用
昇腾 950PR（Atlas 350）	华为	112~128G	1.4~1.6 TB/s	378~432（Cube）	757~865	—	2026 交付，训练向是 950DT
寒武纪 思元 590​	寒武纪	64G / 96G HBM2e	1.6~2.4 TB/s	256~345​	512（标称）	MLU-Link 200~400G	量产，训练约 A100 80%
寒武纪 思元 370-X8	寒武纪	48G LPDDR5	614 GB/s	256（X8）/96（X4）	—	MLU-Link	偏推理/微调
海光 DCU 深算三号 / K200​	海光	64G HBM2e / 128G HBM3e	1.6~2.4 TB/s	256（深算三号）/ K100 约 150	512（K200 标称）	RCCL（类 ROCm）	类 CUDA 迁移最省事
海光 K100	海光	64G HBM2e	1.2 TB/s	150	300	RCCL	企业级改造
壁仞 BR100 / 壁砺 166​	壁仞	64~128G HBM2e	2.3~2.4 TB/s	1024（BR100 标称）/ 256（166）​	2000（BR100）	BLink ~128~512G	BR100 纸面超 A100，生态弱
沐曦 曦云 C500	沐曦	64~128G HBM2e	3.2 TB/s	240~256	512	自研	训推一体
沐曦 C600	沐曦	144G HBM3e	—	未稳（标“优于 H20”）	支持	自研	2025 发布
昆仑芯 P800	百度	64~96G	~1.1 TB/s	345​	690	自研 XPU	训推一体
天数 天垓 150	天数智芯	64G HBM2e	—	~96（智铠100 口径）	支持 FP8 混精	—	通用 GPU 路线
摩尔线程 S4000	摩尔线程	48G GDDR6	768 GB/s	100~112	—	MUSA	图形+AI，训练弱
摩尔线程 S5000	摩尔线程	—	—	未公布稳口径	1000（标称）	MUSA	训推一体，对标 H100 宣传
燧原 云燧 L600	燧原	144G	—	未稳（原生 FP8）	支持	GCU-LARE 300G	自研架构不可迁 CUDA