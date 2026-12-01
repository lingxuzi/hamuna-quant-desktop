package api

import (
	"net/http"
	"runtime"
	"strconv"
)

// 分钟查询的并发闸。
//
// /v1/minute 的多日多标查询是 CPU 密集的：每个分区都要窄读解码（1~2s/分区/批），
// 与核数强相关。客户端回补全市场历史时会连发大量这种重请求；若不限并发，
// 一个用户的回补就能把所有核吃满，拖垮别人的日常看盘（同 accounts.go 对
// bcrypt 风暴的担忧）。
//
// 策略：
//   - 重请求（cost 大）才抢信号量，容量 = 核数/2，把一半核留给日常小查询/实时。
//     实测(2026-12-01, 8 核中心): 容量=核数-1 时，2 客户端 12 路回补只挡 3 个，
//     7 个重请求仍吃满 7 核，日常查询 p50 0.77→1.44s(2x 变慢)；容量=核数/2(4) 时
//     重请求最多占 4 核，日常查询有 4 核可调度，p95 拉回接近空闲基线。
//   - 小查询（单票或少量票的短窗）直接放行，不排队 —— 日常看盘永不因回补变慢；
//   - 抢不到槽立即 503 + Retry-After，不堆积等待 —— 客户端退避重试，
//     系统在高负载下保持「快速失败」而非雪崩式排队。
//
// 为什么不做大排队：排队会让延迟无界增长且占着连接；快速失败 + 客户端重试
// 把压力回馈给调用方，多用户公平共享固定核数。
const (
	// minuteHeavyCost: symbols×spanDays 超过它才算「重请求」需抢槽。
	// 单票 30 日看盘 = 1×30 = 30；1000 票 1 日回补 = 1000。阈值取 3000，
	// 即「1000 票 × 3 日以内」的小批都直放，只有真正的批量回补才受限。
	minuteHeavyCost = 3000
)

// minuteSem 限制重分钟请求的并发。容量在 New 时按核数定，nil 表示不限。
var minuteSem chan struct{}

func init() {
	// 容量 = 核数/2 (至少 1): 重请求最多占一半核, 另一半留给日常小查询/实时,
	// 保证回补期间看盘不被拖慢。见上方策略注释的实测依据。
	n := runtime.GOMAXPROCS(0) / 2
	if n < 1 {
		n = 1
	}
	minuteSem = make(chan struct{}, n)
}

// acquireMinuteSlot 为重分钟请求抢一个并发槽。
//
// heavy=false（小查询）直接返回 true，从不阻塞。heavy=true 时非阻塞尝试；
// 拿到返回 true，拿不到返回 false（调用方应回 503 + Retry-After）。
// 返回的 release 在拿到槽时非 nil，调用方 defer 之。
func acquireMinuteSlot(heavy bool) (release func(), ok bool) {
	if !heavy {
		return func() {}, true
	}
	select {
	case minuteSem <- struct{}{}:
		return func() { <-minuteSem }, true
	default:
		return nil, false
	}
}

// minuteRequestHeavy 根据请求的 symbols 数与日期跨度估算成本，判定是否重请求。
// 缺 start 或 end（未限定窗口）视为全历史扫描 —— 一定重。
func minuteRequestHeavy(symbols []string, start, end int32) bool {
	if start == 0 || end == 0 {
		return true
	}
	span := int(end - start + 1)
	if span < 1 {
		span = 1
	}
	n := len(symbols)
	if n == 0 {
		n = 1 // 全市场无 symbols = 最重
	}
	return n*span > minuteHeavyCost
}

// retryAfterSeconds 回给被拒客户端的退避提示（秒）。
const retryAfterSeconds = 2

func writeBusy(w http.ResponseWriter) {
	w.Header().Set("Retry-After", strconv.Itoa(retryAfterSeconds))
	writeErr(w, http.StatusServiceUnavailable, "分钟查询繁忙, 请退避重试")
}
