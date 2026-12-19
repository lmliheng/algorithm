


#include "kernel_operator.h"
#include "dot_lh_tiling.h"

using namespace AscendC;

constexpr uint32_t TILE_SIZE = 2048;

class KernelDotLh {
public:
    __aicore__ inline void Init(GM_ADDR x, GM_ADDR y, GM_ADDR z,
                                GM_ADDR workspace, GM_ADDR tiling) {
        // 1. 解析 tiling 数据
        tilingData.LoadFromBuffer(tiling);
        totalLength = tilingData.totalLength;
        blockDim = GetBlockDim();
        blockIdx = GetBlockIdx();

        // 2. 计算本核负责的范围
        uint32_t baseTilePerCore = tilingData.tileNum / blockDim;
        uint32_t remainder = tilingData.tileNum % blockDim;
        uint32_t tilePerCore = baseTilePerCore + (blockIdx < remainder ? 1 : 0);
        uint32_t startTile = baseTilePerCore * blockIdx + std::min(blockIdx, remainder);

        startOffset = startTile * TILE_SIZE;
        this->tileNum = tilePerCore;
        this->endOffset = std::min(startOffset + tilePerCore * TILE_SIZE, (uint64_t)totalLength);

        // 3. 建立 GM Tensor 映射
        xGm.SetGlobalBuffer((__gm__ half*)x + startOffset);
        yGm.SetGlobalBuffer((__gm__ half*)y + startOffset);
        zGm.SetGlobalBuffer((__gm__ half*)z);
        workspaceGm.SetGlobalBuffer((__gm__ float*)workspace + blockIdx);

        // 4. 初始化 Pipe（队列深度）
        pipe.InitBuffer(inQueueX, 1, TILE_SIZE * sizeof(half));
        pipe.InitBuffer(inQueueY, 1, TILE_SIZE * sizeof(half));
        pipe.InitBuffer(outQueueZ, 1, sizeof(float));

        // 5. 分配临时 buffer（fp32 精度用）
        pipe.InitBuffer(tmpXFp32, TILE_SIZE * sizeof(float));
        pipe.InitBuffer(tmpYFp32, TILE_SIZE * sizeof(float));
        pipe.InitBuffer(tmpMul, TILE_SIZE * sizeof(float));
        pipe.InitBuffer(tmpSum, 1 * sizeof(float));
    }

    __aicore__ inline void Process() {
        float localSum = 0.0f;

        // 按 tile 循环处理
        for (uint32_t i = 0; i < tileNum && startOffset + i * TILE_SIZE < totalLength; i++) {
            CopyIn(i);
            localSum += Compute();  // ★ 累加每个 tile 的部分和
        }

        // 将本核的部分和写入 workspace
        *workspaceGm.Get<float>() = localSum;

        // ★ 只有 blockIdx==0 做最终归约（等所有核完成）
        if (blockIdx == 0) {
            float total = 0.0f;
            // 注意：实际需要在 sync 后读取，这里简化处理
            // 完整版需要用 event/sync 保证多核写完
            for (uint32_t i = 0; i < blockDim; i++) {
                total += *((__gm__ float*)workspaceGm.Get<float>() + i);
            }
            // fp32 → fp16 写输出
            half result = static_cast<half>(total);
            zGm.SetValue(0, result);
        }
    }

private:
    __aicore__ inline void CopyIn(uint32_t tileIdx) {
        uint64_t offset = tileIdx * TILE_SIZE;
        uint64_t remainLen = std::min((uint64_t)TILE_SIZE, totalLength - offset - startOffset);

        LocalTensor<half> xLocal = inQueueX.AllocTensor<half>();
        LocalTensor<half> yLocal = inQueueY.AllocTensor<half>();

        DataCopy(xLocal, xGm[offset], remainLen);
        DataCopy(yLocal, yGm[offset], remainLen);

        inQueueX.EnQue(xLocal);
        inQueueY.EnQue(yLocal);
    }

    __aicore__ inline float Compute() {
        LocalTensor<half> xLocal = inQueueX.DeQue<half>();
        LocalTensor<half> yLocal = inQueueY.DeQue<half>();

        LocalTensor<float> xFp32 = tmpXFp32.Get<float>();
        LocalTensor<float> yFp32 = tmpYFp32.Get<float>();
        LocalTensor<float> mulFp32 = tmpMul.Get<float>();
        LocalTensor<float> sumFp32 = tmpSum.Get<float>();

        uint32_t calcLen = std::min((uint64_t)TILE_SIZE, totalLength - startOffset);

        // ★ fp16 → fp32 升精度
        Cast(xFp32, xLocal, RoundMode::CAST_NONE, calcLen);
        Cast(yFp32, yLocal, RoundMode::CAST_NONE, calcLen);

        // ★ fp32 下逐元素乘法
        Mul(mulFp32, xFp32, yFp32, calcLen);

        // ★ fp32 归约求和
        ReduceSum(sumFp32, mulFp32, tmpSumBuffer, calcLen);

        float partialSum = sumFp32.GetValue(0);

        inQueueX.FreeTensor(xLocal);
        inQueueY.FreeTensor(yLocal);

        return partialSum;
    }

    __aicore__ inline void CopyOut() {
        // 输出已在 Process 中处理
    }

private:
    TPipe pipe;
    TQue<QuePosition::VECIN, 1> inQueueX, inQueueY;
    TQue<QuePosition::VECOUT, 1> outQueueZ;

    GlobalTensor<half> xGm, yGm, zGm;
    GlobalTensor<float> workspaceGm;

    TBuf<QuePosition::VECCALC> tmpXFp32, tmpYFp32, tmpMul, tmpSum;
    TBuf<QuePosition::VECCALC> tmpSumBuffer;

    DotLhTilingData tilingData;
    uint64_t totalLength;
    uint64_t startOffset, endOffset;
    uint32_t tileNum;
    uint32_t blockDim, blockIdx;
};

//  核函数入口
extern "C" __global__ __aicore__ void dot_lh_custom(
    GM_ADDR x, GM_ADDR y, GM_ADDR z,
    GM_ADDR workspace, GM_ADDR tiling) {
    KernelDotLh op;
    op.Init(x, y, z, workspace, tiling);
    op.Process();
}