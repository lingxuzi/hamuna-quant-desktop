package api

import (
	"bytes"
	"encoding/json"
	"net/http"
	"strconv"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
)

// 单次响应的行数上限。全市场全历史日线有 560 万行（918MB JSON），
// 无上限的端点等于给自己开了一个 DoS 面，也会把客户端打 OOM。
// 客户端应按分区/日期范围增量拉取；命中上限时返回的数量即上限，调用方看
// "是否等于 limit" 判断要不要缩小范围。
const (
	maxRows    = 200_000
	flushBatch = 2_000
)

// rowLimit 从查询参数读 limit，钳制在 [1, maxRows]。
func rowLimit(r *http.Request) int {
	n, err := strconv.Atoi(r.URL.Query().Get("limit"))
	if err != nil || n <= 0 || n > maxRows {
		return maxRows
	}
	return n
}

// rowOffset 从查询参数读 offset。分页用：全市场单日分钟有 134 万行，
// 超过 20 万上限时客户端靠 offset 续取。
func rowOffset(r *http.Request) int {
	n, err := strconv.Atoi(r.URL.Query().Get("offset"))
	if err != nil || n < 0 {
		return 0
	}
	return n
}

// streamWalk 边遍历边序列化，不构造中间切片。
//
// 走 snapshot.Vec.Walk：日期裁剪在分区粒度完成（一次比较决定 5000 行），
// 只给出 symbols 时直接按下标索引取，不会「先复制全表再过滤」。
func streamWalk[T, O any](
	w http.ResponseWriter,
	v *snapshot.Vec[T],
	symbols []string,
	start, end int32,
	limit, offset int,
	conv func(*T) O,
) int {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(http.StatusOK)
	flusher, _ := w.(http.Flusher)

	var buf bytes.Buffer
	buf.WriteByte('[')
	seen, written, pending := 0, 0, 0

	// 分页契约：返回行数 == limit 就表示可能还有，客户端用 offset 续取；
	// 续取到少于 limit 即结束。
	forward := func(row *T) bool {
		if seen < offset {
			seen++
			return true
		}
		if written >= limit {
			return false
		}
		body, err := json.Marshal(conv(row))
		if err != nil {
			return true // 单行编码失败不拖垮整个响应
		}
		if written > 0 {
			buf.WriteByte(',')
		}
		buf.Write(body)
		seen++
		written++
		pending++
		if pending >= flushBatch {
			if _, err := w.Write(buf.Bytes()); err != nil {
				return false
			}
			buf.Reset()
			if flusher != nil {
				flusher.Flush()
			}
			pending = 0
		}
		return true
	}

	v.Walk(symbols, start, end, forward)
	buf.WriteByte(']')
	_, _ = w.Write(buf.Bytes())
	if flusher != nil {
		flusher.Flush()
	}
	return written
}

// streamSlice 用于已经是切片的响应（adj_factor / instruments / financial）。
// offset 与 streamWalk 同一契约：跳过前 offset 行再写 limit 行。
func streamSlice[T any](w http.ResponseWriter, rows []T, limit, offset int) int {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(http.StatusOK)
	flusher, _ := w.(http.Flusher)

	var buf bytes.Buffer
	buf.WriteByte('[')
	if offset > len(rows) {
		offset = len(rows)
	}
	rows = rows[offset:]
	if len(rows) > limit {
		rows = rows[:limit]
	}
	for i := range rows {
		body, err := json.Marshal(&rows[i])
		if err != nil {
			continue
		}
		if i > 0 {
			buf.WriteByte(',')
		}
		buf.Write(body)
		if (i+1)%flushBatch == 0 {
			if _, err := w.Write(buf.Bytes()); err != nil {
				return i + 1
			}
			buf.Reset()
			if flusher != nil {
				flusher.Flush()
			}
		}
	}
	buf.WriteByte(']')
	_, _ = w.Write(buf.Bytes())
	if flusher != nil {
		flusher.Flush()
	}
	return len(rows)
}
