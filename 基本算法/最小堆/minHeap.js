/**
 * @最小堆
 * 一种数组模拟完全二叉树的数据结构，父节点小于等于子节点，通过上浮和下沉满足堆的性质
 * Math.floor((i-1)/2)是其父节点 2*i+1是子左节点 2*i+2是子右节点
 * 堆顶是最小元素
 */

class minHeap {
    constructor() {
        this.heap = []
    }
    // 元素入堆并重排
    push(val) {
        this.heap.push(val)
        this.up(this.heap.length - 1)
    }
    // 堆顶元素出堆，返回堆顶值
    pop() {
        this.swap(0, this.heap.length - 1)
        let peak = this.heap.pop()
        this.down(0)
        return peak
    }
    // 堆的大小
    size() {
        return this.heap.length
    }
    // peak查看堆顶元素 不弹出
    peak() {
        if (this.heap.length === 0) {
            return null
        }
        return this.heap[0]
    }

    // 上浮和下沉
    up(index) {
        // Math.floor(2 * index - 1) 可以写成(index-1)>>1
        while (index > 0 && this.heap[(index - 1) >> 1] > this.heap[index]) {
            // 父节点和上浮节点交换 swap
            this.swap(index, (index - 1) >> 1)
            index = (index - 1) >> 1
        }
    }
    down(index) {
        while (index * 2 + 1 < this.heap.length) {
            let left = index * 2 + 1 // 左子节点
            let right = index * 2 + 2 // 右子节点
            let min = left
            if (right < this.heap.length && this.heap[right] < this.heap[left]) {
                min = right
            }
            if (this.heap[index] > this.heap[min]) {
                this.swap(index, min)
                index = min
            } else {
                break
            }
        }
    }
    // a,b都是索引
    swap(a, b) {
        [this.heap[a], this.heap[b]] = [this.heap[b], this.heap[a]]
    }


}

export { minHeap }