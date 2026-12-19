/* -------------------------------------------------------------------------
 * This file is part of the MindStudio project.
 * Copyright (c) 2025 Huawei Technologies Co.,Ltd.
 *
 * MindStudio is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *
 *          http://license.coscl.org.cn/MulanPSL2
 *
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 * ------------------------------------------------------------------------- */


#ifndef DOT_LH_TILING_H
#define DOT_LH_TILING_H

#include "tiling/tiling_api.h"

namespace optiling {

struct DotLhTilingData {
    uint64_t totalLength = 0;   // 输入总长度 N（64位！）
    uint32_t tileNum = 0;       // tile 总数
    uint32_t blockDim = 1;      // 使用的 AI Core 数
    uint32_t bigCoreTileNum = 0;
    uint32_t smallCoreTileNum = 0;
    uint32_t workspaceSize = 0; // workspace 大小（字节）

    // 序列化：Host → Device
    void SaveToBuffer(uint8_t* buffer, size_t bufferSize) const {
        uint64_t* buf64 = reinterpret_cast<uint64_t*>(buffer);
        uint32_t* buf32 = reinterpret_cast<uint32_t*>(buffer + 64);
        buf64[0] = totalLength;
        buf32[0] = tileNum;
        buf32[1] = blockDim;
        buf32[2] = bigCoreTileNum;
        buf32[3] = smallCoreTileNum;
        buf32[4] = workspaceSize;
    }

    // 反序列化：Device ← Host
    void LoadFromBuffer(const uint8_t* buffer) {
        const uint64_t* buf64 = reinterpret_cast<const uint64_t*>(buffer);
        const uint32_t* buf32 = reinterpret_cast<const uint32_t*>(buffer + 64);
        totalLength = buf64[0];
        tileNum = buf32[0];
        blockDim = buf32[1];
        bigCoreTileNum = buf32[2];
        smallCoreTileNum = buf32[3];
        workspaceSize = buf32[4];
    }
};

} // namespace optiling

#endif // DOT_LH_TILING_H