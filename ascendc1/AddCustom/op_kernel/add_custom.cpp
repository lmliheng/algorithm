#include "kernel_operator.h"
#include "add_custom_tiling.h"

using namespace AscendC;

constexpr int32_t BUFFER_NUM = 2;

class KernelAdd {
public:
    __aicore__ inline KernelAdd() {}
    __aicore__ inline void Init(GM_ADDR x, GM_ADDR y, GM_ADDR z, AddCustomTilingData* tiling) {
        tilingData = tiling;
        int32_t blockIdx = GetBlockIdx();
        // 每个核处理的元素数
        int32_t coreLength = tilingData->totalLength / GetBlockNum();
        // 当前核的偏移
        int32_t offset = blockIdx * coreLength;
        
        xGm.SetGlobalBuffer((__gm__ half*)x + offset, coreLength);
        yGm.SetGlobalBuffer((__gm__ half*)y + offset, coreLength);
        zGm.SetGlobalBuffer((__gm__ half*)z + offset, coreLength);
        
        // tile 大小
        int32_t tileLength = coreLength / tilingData->tileNum;
        pipe.InitBuffer(inQueueX, BUFFER_NUM, tileLength * sizeof(half));
        pipe.InitBuffer(inQueueY, BUFFER_NUM, tileLength * sizeof(half));
        pipe.InitBuffer(outQueueZ, BUFFER_NUM, tileLength * sizeof(half));
        tileLength_ = tileLength;
        totalLoop_ = tilingData->tileNum * BUFFER_NUM;
    }
    __aicore__ inline void Process() {
        for (int32_t i = 0; i < totalLoop_; i++) {
            CopyIn(i);
            Compute(i);
            CopyOut(i);
        }
    }
private:
    __aicore__ inline void CopyIn(int32_t progress) {
        LocalTensor<half> xLocal = inQueueX.AllocTensor<half>();
        LocalTensor<half> yLocal = inQueueY.AllocTensor<half>();
        DataCopy(xLocal, xGm[progress * tileLength_], tileLength_);
        DataCopy(yLocal, yGm[progress * tileLength_], tileLength_);
        inQueueX.EnQue(xLocal);
        inQueueY.EnQue(yLocal);
    }
    __aicore__ inline void Compute(int32_t progress) {
        LocalTensor<half> xLocal = inQueueX.DeQue<half>();
        LocalTensor<half> yLocal = inQueueY.DeQue<half>();
        LocalTensor<half> zLocal = outQueueZ.AllocTensor<half>();
        Add(zLocal, xLocal, yLocal, tileLength_);
        outQueueZ.EnQue(zLocal);
        inQueueX.FreeTensor(xLocal);
        inQueueY.FreeTensor(yLocal);
    }
    __aicore__ inline void CopyOut(int32_t progress) {
        LocalTensor<half> zLocal = outQueueZ.DeQue<half>();
        DataCopy(zGm[progress * tileLength_], zLocal, tileLength_);
        outQueueZ.FreeTensor(zLocal);
    }
private:
    TPipe pipe;
    TQue<QuePosition::VECIN, BUFFER_NUM> inQueueX, inQueueY;
    TQue<QuePosition::VECOUT, BUFFER_NUM> outQueueZ;
    GlobalTensor<half> xGm, yGm, zGm;
    AddCustomTilingData* tilingData;
    int32_t tileLength_;
    int32_t totalLoop_;
};

extern "C" __global__ __aicore__ void add_custom(GM_ADDR x, GM_ADDR y, GM_ADDR z, GM_ADDR workspace, GM_ADDR tiling) {
    REGISTER_TILING_DEFAULT(AddCustomTilingData);
    GET_TILING_DATA(tilingData, tiling);
    KernelAdd op;
    op.Init(x, y, z, &tilingData);
    op.Process();
}
