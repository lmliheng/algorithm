### 指令微调

Supervised Fine-Tuning，监督微调，少量高质量 (prompt, response) 对，学“收到这类指令该怎么回”，通常只对 assistant 回答部分算 loss，prompt 部分 mask 掉