# 参数	说明
# 1. type=int	指定参数类型
# default='默认值'	设置默认值
# choices=['a','b']	限制可选值
# required=True	必填参数
# help='说明'	帮助信息
# action='store_true'	开关标志（存在为True）

import argparse
# 1. 创建解析器
parser = argparse.ArgumentParser(description='这是一个示例程序')
# 2. 添加参数
parser.add_argument('name', help='你的名字')          # 位置参数
parser.add_argument('-a', '--age', type=int, help='年龄')  
parser.add_argument('-v', '--verbose', action='store_true', help='详细输出')
# 3. 解析参数
args = parser.parse_args()
# 4. 使用参数:  python argparse_.py -h
print(f'你好 {args.name}！')
if args.age:
    print(f'你{args.age}岁了')
if args.verbose:
    print('详细模式已开启')