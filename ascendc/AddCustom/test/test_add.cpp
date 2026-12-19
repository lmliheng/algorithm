#include <acl/acl.h>
#include "aclnn_add_custom.h"
#include <iostream>
#include <vector>
#include <cmath>
#include <cstring>

using namespace std;

#define CHECK_ACL(ret) \
    if ((ret) != ACL_SUCCESS) { cout << "ACL error: " << ret << " at line " << __LINE__ << endl; return -1; }

int main() {
    aclError ret;
    ret = aclInit(nullptr);
    CHECK_ACL(ret);
    ret = aclrtSetDevice(0);
    CHECK_ACL(ret);

    // 你的 kernel 是 float16，totalLength = 16 * 1024
    constexpr int64_t totalLength = 16 * 1024;
    constexpr int64_t byteSize = totalLength * sizeof(aclFloat16);

    // Host 数据（float16）
    vector<aclFloat16> h_x(totalLength), h_y(totalLength), h_z(totalLength);
    for (int i = 0; i < totalLength; i++) {
        h_x[i] = aclFloatToFloat16((float)i);
        h_y[i] = aclFloatToFloat16((float)(i * 2));
    }
    // CHECK_ACL(ret)
    // aclnnAddCustomGetWorkspaceSize

    // Device 内存
    void *d_x, *d_y, *d_z;
    ret = aclrtMalloc(&d_x, byteSize, ACL_MEM_MALLOC_HUGE_FIRST);
    CHECK_ACL(ret);
    ret = aclrtMalloc(&d_y, byteSize, ACL_MEM_MALLOC_HUGE_FIRST);
    CHECK_ACL(ret);
    ret = aclrtMalloc(&d_z, byteSize, ACL_MEM_MALLOC_HUGE_FIRST);
    CHECK_ACL(ret);

    // Host → Device
    aclrtMemcpy(d_x, byteSize, h_x.data(), byteSize, ACL_MEMCPY_HOST_TO_DEVICE);
    aclrtMemcpy(d_y, byteSize, h_y.data(), byteSize, ACL_MEMCPY_HOST_TO_DEVICE);

    // 构建 tensor 维度（1维，长度 totalLength）
    int64_t dims[1] = {totalLength};
    int64_t stride[1] = {1};

    // 创建 aclTensor —— 注意类型是 ACL_FLOAT16（跟 kernel 一致！）
    aclTensor *xTensor = aclCreateTensor(
        dims, 1, ACL_FLOAT16, stride, 0, ACL_FORMAT_ND, dims, 1, d_x);
    aclTensor *yTensor = aclCreateTensor(
        dims, 1, ACL_FLOAT16, stride, 0, ACL_FORMAT_ND, dims, 1, d_y);
    aclTensor *zTensor = aclCreateTensor(
        dims, 1, ACL_FLOAT16, stride, 0, ACL_FORMAT_ND, dims, 1, d_z);

    if (!xTensor || !yTensor || !zTensor) {
        cout << "Failed to create aclTensor!" << endl;
        return -1;
    }

    // 创建流
    aclrtStream stream;
    ret = aclrtCreateStream(&stream);
    CHECK_ACL(ret);

    // ===== aclnn 两段式调用 =====
    uint64_t workspaceSize = 0;
    aclOpExecutor *executor = nullptr;
    ret = aclnnAddCustomGetWorkspaceSize(xTensor, yTensor, zTensor, &workspaceSize, &executor);
    if (ret != ACL_SUCCESS) {
    cout << "ACL error: " << ret << " at line " << __LINE__ << endl;
    cout << "Error msg: " << aclGetRecentErrMsg() << endl;
    return -1;
}
    cout << "workspaceSize = " << workspaceSize << endl;

    // 申请 workspace
    void *workspace = nullptr;
    if (workspaceSize > 0) {
        ret = aclrtMalloc(&workspace, workspaceSize, ACL_MEM_MALLOC_HUGE_FIRST);
        CHECK_ACL(ret);
    }

    // 执行
    ret = aclnnAddCustom(workspace, workspaceSize, executor, stream);
    CHECK_ACL(ret);
    aclrtSynchronizeStream(stream);

    // Device → Host
    aclrtMemcpy(h_z.data(), byteSize, d_z, byteSize, ACL_MEMCPY_DEVICE_TO_HOST);

    // 验证
    int errors = 0;
    for (int i = 0; i < totalLength; i++) {
        float expected = (float)i + (float)(i * 2);
        float actual = aclFloat16ToFloat(h_z[i]);
        if (fabsf(expected - actual) > 0.5) { errors++; }
    }
    cout << "Result: " << errors << " errors / " << totalLength << " elements" << endl;
    if (errors == 0) cout << "🎉 SUCCESS! Ascend C AddCustom works on NPU!" << endl;
    else cout << "❌ FAILED with " << errors << " errors" << endl;

    // 清理
    aclDestroyTensor(xTensor);
    aclDestroyTensor(yTensor);
    aclDestroyTensor(zTensor);
    aclrtFree(d_x); aclrtFree(d_y); aclrtFree(d_z);
    if (workspace) aclrtFree(workspace);
    aclrtDestroyStream(stream);
    aclrtResetDevice(0);
    aclFinalize();
    return 0;
}
