// 中心数据服务 (serve 进程) — 读 Python ingest 落好的 parquet，对外 HTTP 分发。
//
// 不做：取数（Python ingest 负责）、写 parquet、指标计算（客户端负责）。
// 只做：分区发现 → 内存快照 → gzip JSON 分发 + 实时端点反向代理。
package main

import (
	"context"
	"flag"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/hmcz/hquant-data-center/internal/account"
	"github.com/hmcz/hquant-data-center/internal/api"
	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/watcher"
)

func main() {
	var (
		addr        = flag.String("addr", ":3020", "监听地址")
		dataDir     = flag.String("data", "../data", "parquet 根目录（Python 侧的 data/）")
		token       = flag.String("token", os.Getenv("CENTER_TOKEN"), "鉴权令牌，空=不鉴权")
		realtimeURL = flag.String("realtime-url", os.Getenv("CENTER_REALTIME_URL"),
			"Python ingest 实时端点基址，如 http://127.0.0.1:3019")
		accountsPath = flag.String("accounts", os.Getenv("CENTER_ACCOUNTS"),
			"账号文件路径；空=账号功能关闭")
		inviteCode = flag.String("invite-code", os.Getenv("CENTER_INVITE_CODE"),
			"注册邀请码；空=开放注册")
		budgetMB = flag.Int64("snapshot-budget-mb", envInt("CENTER_SNAPSHOT_BUDGET_MB", 2048),
			"分区行数据的 LRU 内存预算（MB）；0=默认 2048")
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
	var accts *account.Store
	if *accountsPath != "" {
		accts, err = account.Open(*accountsPath)
		if err != nil {
			// 账号面开着却加载不了 = 部署错误。静默降级成「无账号」会让所有人
			// 拉不到数却看不出原因, 直接退出更快定位。
			slog.Error("账号文件加载失败", "path", *accountsPath, "err", err)
			os.Exit(1)
		}
		accts.InviteCode = *inviteCode
	}

	slog.Info("启动中心数据服务", "data", abs, "addr", *addr,
		"鉴权", *token != "", "实时上游", *realtimeURL != "",
		"账号", *accountsPath != "", "邀请码", *inviteCode != "",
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
