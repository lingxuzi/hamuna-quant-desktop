package api

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
)

// 控制台是手写单页, 编译期不校验; 这几条锁住「同步面板该有的东西没被改丢」。
func consoleBody(t *testing.T) string {
	t.Helper()
	s := New(snapshot.NewTestSnapshot(nil, 0), "", Options{Token: "root"})
	w := httptest.NewRecorder()
	s.Handler().ServeHTTP(w, httptest.NewRequest("GET", "/console", nil))
	if w.Code != http.StatusOK {
		t.Fatalf("/console = %d", w.Code)
	}
	return w.Body.String()
}

func TestConsoleRendersAggregateProgress(t *testing.T) {
	body := consoleBody(t)
	for _, want := range []string{`id="agg"`, `id="aggbar"`, "renderAgg", "总 进 度"} {
		if !strings.Contains(body, want) {
			t.Fatalf("控制台缺少总进度元素 %q", want)
		}
	}
}

func TestConsoleRendersPerTaskProgress(t *testing.T) {
	body := consoleBody(t)
	// 每个任务行要有自己的进度条与百分比列, 否则「每类型进度监控」只剩状态字
	for _, want := range []string{`class="bar-fill"`, `class="pct"`, "job.progress", "job.stage"} {
		if !strings.Contains(body, want) {
			t.Fatalf("控制台缺少单任务进度元素 %q", want)
		}
	}
	// 进度条是 <span>: 少了 display:block, width/height 不生效 —— 渲染出来永远是空条,
	// 但 DOM 断言与截图都不一定看得出, 所以在这里锁死。
	for _, want := range []string{".bar-track { display: block;", ".bar-fill { display: block;"} {
		if !strings.Contains(body, want) {
			t.Fatalf("进度条缺少 display:block (span 上的宽高不生效): %q", want)
		}
	}
}

func TestConsoleHasNoExternalAssets(t *testing.T) {
	// 页面不带令牌本身, 但用户会在同源页面里贴令牌; 引外链脚本等于把令牌交给第三方。
	body := consoleBody(t)
	for _, bad := range []string{"<script src=", "href=\"http", "src=\"http", "cdn."} {
		if strings.Contains(body, bad) {
			t.Fatalf("控制台引用了外部资源 %q", bad)
		}
	}
}
