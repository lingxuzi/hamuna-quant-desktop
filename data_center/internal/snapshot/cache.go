// 分区级 LRU 缓存 —— 快照不再「全部常驻」，改为按预算淘汰、按需解码。
//
// ★ 为什么必须淘汰：
//
//    服务器实测 kline_minute 165 分区 / 1.09 亿行、kline_daily 8828 分区 /
//    1715 万行（24 年）。全量常驻 = 分钟 115B/行 + 日K 188B/行 ≈ 15.8GB，
//    而机器只有 7.6GB —— 内核直接 oom-kill 掉 center 进程两次（anon-rss
//    2.47GB / 2.52GB 就触发，因为还有 10 个别的容器在抢）。
//
//    所以「磁盘窗口取满」和「内存不爆」只能二选一；这里靠 LRU 同时拿到：
//    磁盘数据一行不少，内存只留最近访问过的分区。实测单分区解码成本：
//    分钟 922ms（129 万行）、日K 13ms（5578 行）—— 冷分区重解一次可以接受，
//    热分区（客户端天天要的那几天）留在缓存里。
//
// ★ 为什么淘汰是安全的：
//
//    rows 切片从不就地修改，快照只读。淘汰只是把 map 里的引用丢掉，正在
//    Walk 的 goroutine 手里的切片仍然有效，GC 等它用完再回收。不需要引用计数。

package snapshot

import (
	"container/list"
	"sync"
)

// partCache 是所有 Vec 共享的全局 LRU。key = 分区文件绝对路径（各数据集的
// 目录名不同，天然不冲突），值是 *loaded[T]。不放每 Vec 一个缓存：那样
// 每个 Vec 各自守预算，总量会失控。
type partCache struct {
	mu   sync.Mutex
	max  int64 // 字节预算
	used int64 // 已驻留字节（含索引估算）
	ll   *list.List
	m    map[string]*cacheItem
}

type cacheItem struct {
	key   string
	val   any
	size  int64
	el    *list.Element
	ready bool
	done  chan struct{} // 未就绪时等待者阻塞在这里
	err   error
}

func newPartCache(maxBytes int64) *partCache {
	return &partCache{
		max: maxBytes,
		ll:  list.New(),
		m:   make(map[string]*cacheItem),
	}
}

// get 返回 key 对应的已解码值；未命中则调用 load 解码一次。
// 同一 key 并发未命中只会解码一次（其余请求等第一个的结果）。
//
// 注意：解码在锁外做。整张 1.09 亿行的分钟表在冷启动时可能被多个请求同时
// 触发，但每个分区只解一次，且互不阻塞。
func (c *partCache) get(key string, nRows int, bytesPerRow int64, load func() (any, error)) (any, error) {
	for {
		c.mu.Lock()
		it, ok := c.m[key]
		if ok && it.ready {
			c.ll.MoveToFront(it.el)
			val := it.val
			c.mu.Unlock()
			return val, nil
		}
		if ok {
			done := it.done
			c.mu.Unlock()
			<-done // 别人正在解，等它
			continue
		}
		// 认领解码任务
		it = &cacheItem{key: key, done: make(chan struct{}), size: int64(nRows) * bytesPerRow}
		c.m[key] = it
		c.mu.Unlock()

		val, err := load()

		c.mu.Lock()
		it.val, it.ready, it.err = val, true, err
		if err != nil {
			// 失败结果也缓存（size=0，不占预算）：否则 50 个并发请求会各解一次
			// 同一个坏分区，把 CPU 打满。分区被改写会换 key，自然重试。
			it.val = nil
		} else {
			it.el = c.ll.PushFront(it)
			c.used += it.size
			c.evictLocked(key)
		}
		close(it.done)
		c.mu.Unlock()
		return val, err
	}
}

// evictLocked 从最久未用的尾部淘汰，直到回到预算内。
// protect 是刚装入的 key —— 单个分区就超过整个预算时也不能当场扔掉，
// 否则大查询会「解一个扔一个」，永远不命中。
func (c *partCache) evictLocked(protect string) {
	for c.used > c.max {
		el := c.ll.Back()
		if el == nil {
			return
		}
		it := el.Value.(*cacheItem)
		if it.key == protect {
			el = el.Prev()
			if el == nil {
				return
			}
			it = el.Value.(*cacheItem)
		}
		c.ll.Remove(it.el)
		delete(c.m, it.key)
		c.used -= it.size
	}
}

// stats 给控制台/探活用。
func (c *partCache) stats() (used, max int64, partitions int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.used, c.max, c.ll.Len()
}
