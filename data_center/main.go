// 中心数据服务 (serve 进程) — 读 Python ingest 落好的 parquet，对外 HTTP 分发。
//
// 不做：取数（Python ingest 负责）、写 parquet、指标计算（客户端负责）。
// 只做：分区发现 → 内存快照 → gzip JSON 分发 + 实时端点反向代理。
package main

import (
	"context"
	"flag"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/hmcz/hquant-data-center/internal/account"
	"github.com/hmcz/hquant-data-center/internal/accountmirror"
	"github.com/hmcz/hquant-data-center/internal/api"
	"github.com/hmcz/hquant-data-center/internal/heartbeat"
	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
	"github.com/hmcz/hquant-data-center/internal/watcher"
)

// portOf 从监听地址 (":3020" / "127.0.0.1:3020") 取端口, 给心跳上报用。
func portOf(addr string) int {
	_, p, err := net.SplitHostPort(addr)
	if err != nil {
		return 3020
	}
	n, err := strconv.Atoi(p)
	if err != nil {
		return 3020
	}
	return n
}

func main() {
	var (
		addr        = flag.String("addr", ":3020", "监听地址")
		dataDir     = flag.String("data", "../data", "parquet 根目录（Python 侧的 data/）")
		token       = flag.String("token", os.Getenv("CENTER_TOKEN"), "鉴权令牌，空=不鉴权")
		realtimeURL = flag.String("realtime-url", os.Getenv("CENTER_REALTIME_URL"),
			"Python ingest 实时端点基址，如 http://127.0.0.1:3019")
		accountsPath = flag.String("accounts", os.Getenv("CENTER_ACCOUNTS"),
			"本地账号文件路径；仅用于首次迁移到 tracker，之后以镜像为准")
		budgetMB = flag.Int64("snapshot-budget-mb", envInt("CENTER_SNAPSHOT_BUDGET_MB", 2048),
			"分区行数据的 LRU 内存预算（MB）；0=默认 2048")
		trackerURL = flag.String("tracker-url", envStr("CENTER_TRACKER_URL", ""),
			"公网 tracker 地址; 账号镜像与心跳都打这里; 空=未入网")
		trackerToken = flag.String("tracker-token", os.Getenv("CENTER_TRACKER_TOKEN"),
			"tracker 运维令牌 (拉账号导出 + 中心心跳); 空=tracker 未开鉴权")
		centerIP = flag.String("mesh-ip", envStr("CENTER_MESH_IP", ""),
			"中心在网段内的地址 (如 10.144.0.2), 用于向 tracker 报到; 空=不报到")
	)
	flag.Parse()

	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{
		Level: slog.LevelInfo,
	})))

	abs, err := absPath(*dataDir)
	if err != nil {
		slog.Error("数据目录不可用", "dir", *dataDir, "err", err)
		os.Exit(1)
	}
	// 账号权威在 tracker; 中心只持只读镜像做数据面鉴权。
	// 镜像未启用 (无 tracker 地址) 时退回本地文件, 便于离线开发。
	var accts api.AccountStore
	if *trackerURL != "" {
		m := accountmirror.New()
		m.Run(strings.TrimRight(*trackerURL, "/")+"/v1/account/export",
			*trackerToken, 60*time.Second, nil)
		accts = m
	} else if *accountsPath != "" {
		st, err := account.Open(*accountsPath)
		if err != nil {
			slog.Error("本地账号文件加载失败", "path", *accountsPath, "err", err)
			os.Exit(1)
		}
		accts = st
	}

	slog.Info("启动中心数据服务", "data", abs, "addr", *addr,
		"鉴权", *token != "", "实时上游", *realtimeURL != "",
		"账号镜像", *trackerURL != "", "tracker", *trackerURL,
		"快照预算MB", *budgetMB)

	snap := snapshot.New(abs, snapshot.Options{BudgetBytes: *budgetMB << 20})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	w := watcher.New(snap, abs)
	go w.Run(ctx)

	srv := api.New(snap, abs, api.Options{
		Token:       *token,
		Accounts:    accts,
		RealtimeURL: *realtimeURL,
		DepthTTL:    3 * time.Second,
	})
	// 以 kind="center" 出现在 tracker 上, 让 /v1/candidates 能看出中心是否在线。
	heartbeat.Start(heartbeat.Config{
		TrackerURL: *trackerURL,
		MeshIP:     *centerIP,
		Token:      *trackerToken,
		Port:       portOf(*addr),
		Version:    "",
		DSFn: func() []string {
			var out []string
			for _, ds := range []string{"daily", "minute", "daily_etf", "minute_etf", "daily_index"} {
				if parts, err := store.NewCatalog(abs).Partitions(ds); err == nil && len(parts) > 0 {
					out = append(out, ds)
				}
			}
			return out
		},
	})

	httpSrv := &http.Server{
		Addr:              *addr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	go func() {
		slog.Info("监听中", "addr", *addr)
		if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			slog.Error("HTTP 服务异常退出", "err", err)
			os.Exit(1)
		}
	}()

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGINT, syscall.SIGTERM)
	<-stop
	slog.Info("收到退出信号，优雅关闭")
	cancel()
	shutCtx, shutCancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer shutCancel()
	_ = httpSrv.Shutdown(shutCtx)
}

// envStr 读字符串环境变量，空则用默认值。
func envStr(name, def string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return def
}

// envInt 读整数环境变量，缺失/非法时用默认值。
func envInt(name string, def int64) int64 {
	if v := os.Getenv(name); v != "" {
		if n, err := strconv.ParseInt(v, 10, 64); err == nil {
			return n
		}
	}
	return def
}

func absPath(p string) (string, error) {
	fi, err := os.Stat(p)
	if err != nil {
		return "", err
	}
	if !fi.IsDir() {
		return "", os.ErrInvalid
	}
	return p, nil
}
