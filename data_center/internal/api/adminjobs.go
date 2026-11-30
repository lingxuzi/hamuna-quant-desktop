package api

import (
	"bytes"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"time"
)

// 手动同步任务面（管理面）。
//
// 任务真正跑在 Python ingest 进程里 —— 它持有 eltdx 连接，也知道 DATA 目录。
// Go 只是管理入口，把请求透过去、把状态捞回来；任务队列与互斥都在 ingest 侧，
// 两边各存一份状态只会漂移。
//
// 不复用 realtimeCache: 它只支持 GET、超时 120s、且过期仍返回旧体。对「按了
// 按钮到底跑没跑」这类要立刻生效的请求，旧数据是有害的，所以直连、短超时。
const jobFetchTimeout = 5 * time.Second

// adminJobs 返回各手动任务的状态（GET /v1/admin/jobs）。
func (s *Server) adminJobs(w http.ResponseWriter, r *http.Request) {
	s.proxyIngest(w, http.MethodGet, "/api/internal/jobs", nil)
}

// adminStartJob 触发一个手动任务（POST /v1/admin/jobs/{task}）。
func (s *Server) adminStartJob(w http.ResponseWriter, r *http.Request) {
	task := r.PathValue("task")
	if task == "" {
		writeErr(w, http.StatusBadRequest, "缺少任务名")
		return
	}
	body, _ := json.Marshal(map[string]string{"task": task})
	s.proxyIngest(w, http.MethodPost, "/api/internal/jobs", body)
}

// proxyIngest 把请求原样转给 ingest，并把它的状态码与响应体透出去。
//
// 不透传上游状态码会让控制台没法区分「任务已在跑 (409)」和「任务名不存在」。
func (s *Server) proxyIngest(w http.ResponseWriter, method, path string, body []byte) {
	if s.rt.base == "" {
		writeErr(w, http.StatusServiceUnavailable, "未配置实时上游（--realtime-url），无法调度同步任务")
		return
	}
	req, err := http.NewRequest(method, s.rt.base+path, bytes.NewReader(body))
	if err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	if len(body) > 0 {
		req.Header.Set("Content-Type", "application/json")
	}
	client := &http.Client{Timeout: jobFetchTimeout}
	resp, err := client.Do(req)
	if err != nil {
		slog.Warn("同步任务回源失败", "path", path, "err", err)
		writeErr(w, http.StatusServiceUnavailable, "取数服务不可达: "+err.Error())
		return
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		writeErr(w, http.StatusBadGateway, "读取取数服务响应失败")
		return
	}
	if !json.Valid(raw) {
		writeErr(w, http.StatusBadGateway, "取数服务返回了非法 JSON")
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(resp.StatusCode)
	_, _ = w.Write(raw)
}
