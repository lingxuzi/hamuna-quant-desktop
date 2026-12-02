// 整分区文件分发面（P2P 方案 P2）。
//
// 客户端回补整段历史时，逐个 `/v1/minute` JSON 请求会被固定开销拖死；
// 直接拉 `date=YYYY-MM-DD/part.parquet` 原文件，本地 read_parquet 后过滤，
// 单分区 ~1.2s（实测 13.4MB/s，EasyTier 直连）。
//
// 契约：
//
//	GET  /v1/files?dataset=minute&date=2026-08-17    → parquet 原文件
//	HEAD 同上                                        → 200 + X-Content-SHA256 / 404
//	GET  /v1/files/index?dataset=minute              → 日期清单 + 已缓存 sha256
//
// sha256 走响应头 lazy 下发，不预先全量计算：1522 个分钟分区全算一遍要读 24GB。
// 缓存键含 mtime+size，中心重算某天后自动失效。
package api

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"sync"

	"github.com/hmcz/hquant-data-center/internal/store"
)

var dateRe = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}$`)

// fileSHACache 缓存分区文件的 sha256。键 = 路径|mtime|size，文件重写后自然失效。
// 无上限：条目数 ≈ 分区数（万级）× 百字节，可忽略。
var fileSHACache sync.Map

func shaCacheKey(p string, st os.FileInfo) string {
	return p + "|" + strconv.FormatInt(st.ModTime().UnixNano(), 10) + "|" +
		strconv.FormatInt(st.Size(), 10)
}

// sha256Of 计算文件 sha256，结果进缓存。
func sha256Of(p string) (string, error) {
	st, err := os.Stat(p)
	if err != nil {
		return "", err
	}
	key := shaCacheKey(p, st)
	if v, ok := fileSHACache.Load(key); ok {
		return v.(string), nil
	}
	f, err := os.Open(p)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	sum := hex.EncodeToString(h.Sum(nil))
	fileSHACache.Store(key, sum)
	return sum, nil
}

// resolvePartition 把 (dataset, date) 翻译成磁盘路径。
// 走 Catalog.Partitions 白名单查找，绝不拼接用户输入的路径。
func (s *Server) resolvePartition(dataset, date string) (string, error) {
	if !dateRe.MatchString(date) {
		return "", errors.New("date 需为 YYYY-MM-DD")
	}
	parts, err := s.cat.Partitions(dataset)
	if err != nil {
		return "", err
	}
	for _, p := range parts {
		if p.Date == date {
			return p.Path, nil
		}
	}
	return "", os.ErrNotExist
}

// files 按数据集 + 日期下发整分区 parquet。
func (s *Server) files(w http.ResponseWriter, r *http.Request) {
	ds := r.URL.Query().Get("dataset")
	date := r.URL.Query().Get("date")
	if ds == "" || date == "" {
		writeErr(w, http.StatusBadRequest, "缺少 dataset / date 参数")
		return
	}
	if internal, ok := store.ResolveDataset(ds, r.URL.Query().Get("asset")); ok {
		ds = internal
	}
	p, err := s.resolvePartition(ds, date)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			writeErr(w, http.StatusNotFound, "分区不存在")
			return
		}
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}

	sum, err := sha256Of(p)
	if err != nil {
		writeErr(w, http.StatusInternalServerError, "读取分区失败")
		return
	}
	w.Header().Set("X-Content-SHA256", sum)
	// 分区写完即不可变（重算会改 mtime，sha 随之变），可长缓存。
	w.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
	w.Header().Set("Content-Type", "application/octet-stream")

	f, err := os.Open(p)
	if err != nil {
		writeErr(w, http.StatusInternalServerError, "打开分区失败")
		return
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		writeErr(w, http.StatusInternalServerError, "读取分区属性失败")
		return
	}
	// ServeContent 处理 Range / If-Modified-Since / HEAD。
	http.ServeContent(w, r, filepath.Base(p), st.ModTime(), f)
}

// filesIndex 返回日期清单 + 已知 sha256。客户端用它决定「还缺哪些天」。
// sha256 只回已缓存过的（含本次请求触发过的），未算过的留空 —— 客户端下完
// 用响应头校验即可，不依赖这里。
func (s *Server) filesIndex(w http.ResponseWriter, r *http.Request) {
	ds := r.URL.Query().Get("dataset")
	if ds == "" {
		writeErr(w, http.StatusBadRequest, "缺少 dataset 参数")
		return
	}
	if internal, ok := store.ResolveDataset(ds, r.URL.Query().Get("asset")); ok {
		ds = internal
	}
	parts, err := s.cat.Partitions(ds)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	dates := make([]string, 0, len(parts))
	shas := make(map[string]string, len(parts))
	for _, p := range parts {
		dates = append(dates, p.Date)
		st, err := os.Stat(p.Path)
		if err != nil {
			continue
		}
		if v, ok := fileSHACache.Load(shaCacheKey(p.Path, st)); ok {
			shas[p.Date] = v.(string)
		}
	}
	sort.Strings(dates)
	var latest string
	if n := len(dates); n > 0 {
		latest = dates[n-1]
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"dataset": ds,
		"dates":   dates,
		"latest":  latest,
		"sha256":  shas,
	})
}
