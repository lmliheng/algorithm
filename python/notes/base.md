
激活虚拟环境：source /opt/jupyter/venv/bin/activate
长任务进程查看：ps aux | grep python
python demo_pt.py > output.log 覆盖写
python demo_pt.py >> output.log 追加写
python demo_pt.py > output.log 2>&1 输出和错误都加

1. transform
Decoder-only

2. 上下文读取机制
Dense(因果全连接)，window，sparse(稀疏注意力)，SSM，GQA，MLA

3. 