
激活虚拟环境：source /opt/jupyter/venv/bin/activate
长任务进程查看：ps aux | grep python
python demo_pt.py > output.log 覆盖写
python demo_pt.py >> output.log 追加写
python demo_pt.py > output.log 2>&1 输出和错误都加

1. 模型类型: 因果语言模型，分类模型，世界模型(JEPA)
1. transformer
Decoder-only

2.注意力
Attention(Q, K, V) = softmax(QKᵀ / √d + mask) · V
上下文读取机制 ：Dense(因果全连接)，window(滑动窗口)，sparse(稀疏注意力)，SSM，GQA，MLA



## PreTrain
### 训练文件
模型配置，训练(单机或者分布式，支持npu/cuda)，续训，推理，日志(本地log/云端swanlab) 一个文件实现

### pre_train knowledge

1. nn zero to hero-gpt2
2. tiny-llm-zh / mini_qwen
3. minimind
5. Nvidia Megatron-LM
6. 清华-Puro-2B
7. Apple：OpenELM(270M/450M/1.1B/3B)

### 小模型的问题
先学中英文的百度百科常识
1. 复读机
2. 无逻辑
3. 语言不通

### base各项能力
通用，代码，安全

### 示例
####  gpt2
最初： 相对位置嵌入，LayerNorm，GELU，wpe和lm_head共享权重，full_attention
nanochat:  RoPE 取代位置嵌入、RMSNorm 取代 LayerNorm、relu² 取代 GELU、QK norm、滑窗注意力、 值嵌入、logit softcap



## SFT
Supervised Fine-Tuning，监督微调，少量高质量 (prompt, response) 对，学“收到这类指令该怎么回”，通常只对 assistant 回答部分算 loss，prompt 部分 mask 掉


## RLHF
RLHF： Reinforcement Learning from Human Feedback，基于人类反馈的强化学习。教会模型偏好/安全/质量
分为DPO，PPO，GRPO

方法	核心思想	需要奖励模型？	训练信号来源
PPO​	用强化学习（策略梯度）直接优化，靠 Reward Model 打分	 需要单独的 RM	Reward Model 的标量分数
DPO​	把 RL 问题变成分类问题，直接用偏好对训练	 不需要 RM	偏好数据（chosen > rejected）

GRPO​	PPO 的变体，用组内相对排名代替绝对分数，省掉 RM	 不需要 RM	同一 prompt 多个输出的组内对比
RLVR 


演变过程：PPO(GPT)->DPO(2023)->GRPO(deepseek)
PPO采用四个模型，DPO去掉Reward Model，直接让chosen>reject，

