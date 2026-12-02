package api

import (
	"compress/gzip"
	"net/http"
	"strings"
	"sync"
)

// gzip 池：gzip.Writer 每次 NewWriter 约分配 800KB，高并发下必须复用。
// BestSpeed（级别 1）而非默认 6：全市场日线 JSON 可达数 GB，默认级别实测
// 反而比不压缩更慢（CPU 成为瓶颈），级别 1 在压缩率损失约 15% 的前提下快数倍。
var gzipPool = sync.Pool{
	New: func() any {
		w, _ := gzip.NewWriterLevel(nil, gzip.BestSpeed)
		return w
	},
}

func gzipMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// parquet 已自压缩，再 gzip 只烧 CPU；且 Range / Content-Length /
		// sha256 校验都依赖原始字节，压缩后全部失真。整分区文件必须直出。
		if strings.HasPrefix(r.URL.Path, "/v1/files") {
			next.ServeHTTP(w, r)
			return
		}
		if !strings.Contains(r.Header.Get("Accept-Encoding"), "gzip") {
			next.ServeHTTP(w, r)
			return
		}
		gw := gzipPool.Get().(*gzip.Writer)
		gw.Reset(w)
		defer func() {
			gw.Close()
			gzipPool.Put(gw)
		}()
		w.Header().Set("Content-Encoding", "gzip")
		w.Header().Add("Vary", "Accept-Encoding")
		next.ServeHTTP(&gzipResponseWriter{ResponseWriter: w, gw: gw}, r)
	})
}

type gzipResponseWriter struct {
	http.ResponseWriter
	gw *gzip.Writer
}

func (g *gzipResponseWriter) Write(b []byte) (int, error) { return g.gw.Write(b) }

// Flush 让流式输出（大响应逐批写出）能及时落到客户端，而不是憋在 gzip 缓冲区。
func (g *gzipResponseWriter) Flush() {
	_ = g.gw.Flush()
	if f, ok := g.ResponseWriter.(http.Flusher); ok {
		f.Flush()
	}
}
