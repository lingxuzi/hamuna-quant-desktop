// Package heartbeat 让中心自己作为 kind="center" 的节点出现在 tracker 上。
//
// 为什么中心也要报到: tracker 是「谁在线、谁有数据」的唯一目录。中心不出现,
// 运维看 /v1/candidates 就分不清「没有中心这个角色」还是「中心挂了」。
//
// 中心也参与选源排队 (peer_source 按 kind 分派协议: center → /v1/files +
// api_key, slave → /api/node/files)。客户端会真的从这条候选拉数据, 所以
// 心跳里的 port / ds_caps 必须准确, 否则会白探一次再回落。
package heartbeat

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"net/http"
	"os"
	"time"
)

const interval = 60 * time.Second

// Config 是心跳所需的最小配置。TrackerURL 或 MeshIP 为空则不起线程。
type Config struct {
	TrackerURL string
	MeshIP     string // 中心在网段内的地址, 如 10.144.0.2
	Token      string // tracker 运维令牌 (心跳鉴权用)
	Port       int
	Version    string
	DSFn       func() []string // 本机持有非空分区的数据集名
}

// Start 起后台心跳线程。配置不全时直接返回, 不报错 (中心没接网段是正常部署)。
func Start(cfg Config) {
	if cfg.TrackerURL == "" || cfg.MeshIP == "" {
		slog.Info("中心不上报 tracker", "tracker", cfg.TrackerURL != "", "网段地址", cfg.MeshIP != "")
		return
	}
	host, _ := os.Hostname()
	body := map[string]any{
		"node_id": host + "-" + cfg.MeshIP,
		"ip":      cfg.MeshIP,
		"port":    cfg.Port,
		"kind":    "center",
		"version": cfg.Version,
	}
	go func() {
		for {
			body["ds_caps"] = cfg.DSFn()
			send(cfg, body)
			time.Sleep(interval)
		}
	}()
	slog.Info("中心上报 tracker 已启动", "tracker", cfg.TrackerURL, "ip", cfg.MeshIP)
}

func send(cfg Config, body map[string]any) {
	raw, err := json.Marshal(body)
	if err != nil {
		return
	}
	req, err := http.NewRequest(http.MethodPost, cfg.TrackerURL+"/v1/node/heartbeat", bytes.NewReader(raw))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	if cfg.Token != "" {
		req.Header.Set("Authorization", "Bearer "+cfg.Token)
	}
	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		slog.Debug("tracker 心跳失败", "err", err)
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		slog.Warn("tracker 心跳被拒", "status", resp.StatusCode)
	}
}
