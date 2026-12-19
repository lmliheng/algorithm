
#include "../op_kernel/dot_lh_tiling.h"
#include "register/op_def_registry.h"
#include "tiling/tiling_api.h"

namespace optiling {

ge::graphStatus TilingFunc(gert::TilingContext* context)
{
    // 1. 获取输入 shape
    const gert::StorageShape* shape = context->GetInputShape(0);
    uint64_t N = shape->GetOriginShape().GetDim(0);  // 64位索引

    // 2. 填充 TilingData（直接赋值，不是 setter）
    DotLhTilingData tiling;
    tiling.totalLength = N;

    // 3. 计算切分参数
    constexpr uint32_t TILE_SIZE = 2048;
    constexpr uint32_t MAX_BLOCK_DIM = 8;
    tiling.tileNum = (N + TILE_SIZE - 1) / TILE_SIZE;
    tiling.blockDim = std::min(tiling.tileNum, MAX_BLOCK_DIM);
    if (tiling.blockDim == 0) tiling.blockDim = 1;

    // workspace = blockDim * sizeof(float)
    tiling.workspaceSize = tiling.blockDim * sizeof(float);

    // 4. 设置 blockDim
    context->SetBlockDim(tiling.blockDim);

    // 5. 序列化（需要 buffer 指针 + size 两个参数）
    uint8_t* tilingDataPtr = context->GetRawTilingData();
    size_t tilingDataSize = context->GetRawTilingDataSize(); // 或者直接用 sizeof(DotLhTilingData)
    tiling.SaveToBuffer(tilingDataPtr, tilingDataSize);

    return ge::GRAPH_SUCCESS;
}

} // namespace optiling

namespace ops {
class DotLh : public OpDef {
public:
    explicit DotLh(const char* name) : OpDef(name)
    {
        Input("x")
            .ParamType(REQUIRED)
            .DataType({ge::DT_FLOAT16})
            .Format({ge::FORMAT_ND});
        Input("y")
            .ParamType(REQUIRED)
            .DataType({ge::DT_FLOAT16})
            .Format({ge::FORMAT_ND});
        Output("z")
            .ParamType(REQUIRED)
            .DataType({ge::DT_FLOAT16})
            .Format({ge::FORMAT_ND});
    }
};
OP_ADD(DotLh);
} // namespace ops