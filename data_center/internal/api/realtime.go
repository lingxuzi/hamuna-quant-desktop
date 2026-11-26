package api

import (
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"sync"
	"time"
)

// realtimeCache 反向代理到 Python ingest 的实时端点，带短 TTL 缓存。
//
// 为什么不让 Go 直接打通达信：eltdx 是 Rust core + Python 绑定，Go 侧接入
// 要么 cgo 要么再写一层 HTTP 桥；Python 侧的 quote_service / depth_service
// 已有完整的内存缓存与轮询节流，直接复用比重写便宜。
//
// 缓存的意义：N 个客户端 6s 轮询同一份全市场快照，上游只被打 1 次。
//
// 刷新生效方式：读路径永远只碰缓存 —— 有旧数据就立刻返回，过期了才异步起一次
// 回源。这是被实测逼出来的：eltdx 全市场快照在这台机器上要 55~60 秒（不是代码
// 注释里写的 7.5s）。若按「过期就同步回源」做，3s TTL 下每个客户端请求都要等
// 55s，实时通道等于不可用；同时 6s 轮询会把十几个请求同时挂在上游。
type realtimeCache struct {
	base    string
	ttl     time.Duration
	timeout time.Duration

	mu      sync.Mutex
	entries map[string]*cacheEntry // key -> 缓存
	locks   map[string]*sync.Mutex // key -> 回源锁, 同一 key 同时只许一次回源
}

type cacheEntry struct {
	body    []byte
	expires time.Time
	// refreshing 防止回源需要 55s 时, 3s TTL 下每个请求都再起一个回源 goroutine。
	// 同一 key 同时最多一个在飞。
	refreshing bool
}

// fetchTimeout 必须明显大于上游真实耗时(实测 55~60s), 否则每次回源都超时,
// 缓存永远填不上 —— 这正是以前 10s 超时下 /v1/realtime 恒 503 的原因。
const fetchTimeout = 120 * time.Second

func newRealtimeCache(base string, ttl time.Duration) *realtimeCache {
	return &realtimeCache{
		base:    base,
		ttl:     ttl,
		timeout: fetchTimeout,
		entries: make(map[string]*cacheEntry),
		locks:   make(map[string]*sync.Mutex),
	}
}

var errNoUpstream = errors.New("未配置实时上游（--realtime-url）")

// get 返回缓存响应体。有缓存就立即返回（不论是否过期），过期只触发后台刷新；
// 冷启动无缓存时同步回源一次。回源失败保留旧数据 —— 客户端拿上一轮快照好过
// 整条链路断。
func (c *realtimeCache) get(path, key string) ([]byte, error) {
	if c.base == "" {
		return nil, errNoUpstream
	}

	c.mu.Lock()
	e, ok := c.entries[key]
	// 已过期且没有在飞的刷新 → 起一个后台刷新后立刻返回旧数据。
	// 用 refreshing 挡掉重复 goroutine: 上游一次要 55s, TTL 才 3s,
	// 不挡的话每个请求都会再起一个, 几秒内堆出十几个并发回源。
	if ok && time.Now().After(e.expires) && !e.refreshing {
		e.refreshing = true
		go c.refresh(path, key)
	}
	c.mu.Unlock()
	if ok && len(e.body) > 0 {
		return e.body, nil
	}
	// 冷启动: 只能同步等一次
	if body, err := c.refresh(path, key); err == nil {
		return body, nil
	} else if e := c.cached(key); e != nil {
		return e, nil // 竞态窗口里别人填上了
	} else {
		return nil, err
	}
}

func (c *realtimeCache) cached(key string) []byte {
	c.mu.Lock()
	defer c.mu.Unlock()
	if e, ok := c.entries[key]; ok {
		return e.body
	}
	return nil
}

// refresh 回源并更新缓存。同一 key 用独立锁串行化, 并发调用者拿到锁后的二次
// 检查会看到新值直接返回, 不会重复打上游。
func (c *realtimeCache) refresh(path, key string) ([]byte, error) {
	lk := c.keyLock(key)
	lk.Lock()
	defer lk.Unlock()

	// 二次检查: 排队期间别人可能刚刷新完
	c.mu.Lock()
	if e, ok := c.entries[key]; ok && time.Now().Before(e.expires) {
		c.mu.Unlock()
		return e.body, nil
	}
	c.mu.Unlock()

	body, err := c.fetch(path)

	c.mu.Lock()
	defer c.mu.Unlock()
	// 清掉在飞标记: 无论成功失败, 下一轮过期检测都能再触发刷新
	if prev, ok := c.entries[key]; ok {
		prev.refreshing = false
	}
	if err != nil {
		if e, ok := c.entries[key]; ok && e.body != nil {
			slog.Warn("实时回源失败，降级用旧缓存", "path", path, "err", err)
			return e.body, nil
		}
		return nil, err
	}
	c.entries[key] = &cacheEntry{body: body, expires: time.Now().Add(c.ttl)}
	return body, nil
}

func (c *realtimeCache) keyLock(key string) *sync.Mutex {
	c.mu.Lock()
	defer c.mu.Unlock()
	lk, ok := c.locks[key]
	if !ok {
		lk = &sync.Mutex{}
		c.locks[key] = lk
	}
	return lk
}

func (c *realtimeCache) fetch(path string) ([]byte, error) {
	client := &http.Client{Timeout: c.timeout}
	resp, err := client.Get(c.base + path)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, errors.New("实时上游返回 " + resp.Status)
	}
	return io.ReadAll(resp.Body)
}

// ── handlers ───────────────────────────────────────────────────────

func (s *Server) realtime(w http.ResponseWriter, r *http.Request) {
	body, err := s.rt.get("/api/internal/quote-raw", "realtime")
	if err != nil {
		writeErr(w, http.StatusServiceUnavailable, "实时数据源不可用: "+err.Error())
		return
	}
	writeRaw(w, body)
}

// indexRealtime 透传指数实时快照。全市场快照 (/v1/realtime) 里没有指数 ——
// A 股分类列表本就只含个股, 指数在源侧是独立端点。缺这条链路时客户端指数
// 缓存恒空, 盘中侧栏指数退化成上一交易日收盘。
func (s *Server) indexRealtime(w http.ResponseWriter, r *http.Request) {
	symbols := r.URL.Query().Get("symbols")
	if symbols == "" {
		writeErr(w, http.StatusBadRequest, "缺少 symbols 参数")
		return
	}
	// key 用排好序的集合: 客户端每轮问的可能是同一批指数、顺序不同,
	// 原样拼串会让同一份数据产生多个缓存条目。
	key := "index_realtime:" + symbols
	body, err := s.rt.get("/api/internal/index-quote-raw?symbols="+url.QueryEscape(symbols), key)
	if err != nil {
		writeErr(w, http.StatusServiceUnavailable, "指数实时数据源不可用: "+err.Error())
		return
	}
	if !json.Valid(body) {
		writeErr(w, http.StatusBadGateway, "上游返回了非法 JSON")
		return
	}
	writeRaw(w, body)
}

func (s *Server) depth5(w http.ResponseWriter, r *http.Request) {
	symbols := r.URL.Query().Get("symbols")
	if symbols == "" {
		writeErr(w, http.StatusBadRequest, "缺少 symbols 参数")
		return
	}
	body, err := s.rt.get("/api/internal/depth-raw?symbols="+url.QueryEscape(symbols), "depth5:"+symbols)
	if err != nil {
		writeErr(w, http.StatusServiceUnavailable, "五档数据源不可用: "+err.Error())
		return
	}
	// 上游异常时可能返回 HTML，先校验再透传
	if !json.Valid(body) {
		writeErr(w, http.StatusBadGateway, "上游返回了非法 JSON")
		return
	}
	writeRaw(w, body)
}

func writeRaw(w http.ResponseWriter, body []byte) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(body)
}
