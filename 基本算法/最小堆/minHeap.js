/**
 * @最小堆
 * 堆顶是最小元素
 */

class minHeap {
    constructor() {
        this.heap = []
    }
    // 入堆
    push(val) {
        this.heap.push(val)
        this._bubbleUp(this.heap[this.heap.length - 1])
    }
    // 出堆
    pop() {
        if (this.heap.length === 0) return null
        const top = this.heap[0]
        const last = this.heap.pop()
        if (this.heap.length > 0) {
            this.heap[0] = last
            this._sinkDown(0)
        }
        return top
    }
    // 堆的大小
    size() {

    }

    // 辅助函数
    _bubbleUp(index) {
        while (index > 0) {
            const parent = Math.floor((index - 1) / 2)
            // 按和的大小比较
            if (this.heap[index][0] + this.heap[index][1] <
                this.heap[parent][0] + this.heap[parent][1]) {
                [this.heap[index], this.heap[parent]] = [this.heap[parent], this.heap[index]]
                index = parent
            } else break
        }
    }

    _sinkDown(index) {
        const length = this.heap.length
        while (true) {
            let smallest = index
            const left = 2 * index + 1
            const right = 2 * index + 2

            if (left < length &&
                this.heap[left][0] + this.heap[left][1] <
                this.heap[smallest][0] + this.heap[smallest][1]) {
                smallest = left
            }

            if (right < length &&
                this.heap[right][0] + this.heap[right][1] <
                this.heap[smallest][0] + this.heap[smallest][1]) {
                smallest = right
            }

            if (smallest !== index) {
                [this.heap[index], this.heap[smallest]] = [this.heap[smallest], this.heap[index]]
                index = smallest
            } else break
        }
    }
}

export { minHeap }