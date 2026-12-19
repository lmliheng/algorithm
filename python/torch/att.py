import math

def func():
    n,dk,dv=map(int,input().split())
    Q=[]
    for _ in range(n):
        row =list(map(float,input().split()))
        Q.append(row)
    K=[]
    for _ in range(n):
        row =list(map(float,input().split()))
        K.append(row)
    V=[]
    for _ in range(n):
        row =list(map(float,input().split()))
        V.append(row)
    mask=[]
    for _ in range(n):
        row =list(map(int,input().split()))
        mask.append(row)
    score=[[0.0 for _ in range(n)] for _ in range(n)]
    for i in range(n):
        for j in range(n):
            dot_sum=0.0
            for k in range(dk):
                dot_sum+=Q[i][k]*K[j][k]
            score[i][j]=dot_sum/ math.sqrt(dk)
    for i in range(n):
        for j in range(n):
            if mask[i][j]!=0:
                score[i][j]=-float('inf')
    att_w=[[0.0]*n for _ in range(n)]
    for i in range(n):
        valid_scores=[s for s in score[i] if s != -float('inf')]
        if not valid_scores:
            continue
        row_max=max(valid_scores)
        exp_sum=0.0
        temp_exp=[0.0]*n

        for j in range(n):
            if score[i][j]==-float('inf'):
                temp_exp[j]=0.0
            else:
                temp_exp[j]=math.exp(score[i][j]-row_max)
            # att_w[i][j]=temp_exp[j]
            exp_sum+=temp_exp[j]
        # 归一
        if exp_sum<1e-9:
            continue
        for j in range(n):
            att_w[i][j]=temp_exp[j]/exp_sum
    result=[[0.0 for _ in range(dv)] for _ in range(n)]
    for i in range(n):
        for j in range(dv):
            total=0.0
            for k in range(n):
                total+=att_w[i][k]*V[k][j]
            result[i][j]=total
    for row in result:
        print(' '.join([f'{val:.2f}' for val in row]))

if __name__ == "__main__":
    func()


# input:
# 2 2 2
# 1.0 2.0
# 3.0 4.0
# 5.0 6.0
# 7.0 8.0
# 9.0 10.0
# 11.0 12.0
# 0 0
# 0 0
# output:
# 10.97 11.97
# 11.00 12.00