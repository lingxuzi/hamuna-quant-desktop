部署内网服务器 10.126.126.18
ssh用户名 hmcz
ssh密码 hmcz1234
项目代码目录 /home/hmcz/hamuna-quant-platform

公网VPS 116.62.181.59
用户名 hmcz
密码 hmcz1234
（sudo 需密码，与登录密码相同）

## 公网 VPS 上的节点控制器 (tracker)

已部署 2026-12-02。镜像 `hquant-tracker:latest`，容器名 `hquant-tracker`，
只监听 `42100/tcp`（ufw 已放行），内存上限 128MB / 0.5 核。

```bash
sudo -S docker ps --filter name=hquant-tracker          # 状态
sudo -S docker logs --tail 50 hquant-tracker            # 日志
. /opt/hquant-tracker/.env && echo $TRACKER_TOKEN       # 取令牌（勿外传）
```

更新镜像：本机 `docker build -t hquant-tracker:latest data_center/tracker` →
`docker save | gzip` → SFTP `/tmp` → VPS 上
`sudo -S bash -c 'gunzip -c /tmp/tracker.tar.gz | docker load'` →
`sudo -S docker rm -f hquant-tracker` → 用原来的 `docker run` 参数重起。

端点：`POST /v1/node/heartbeat`、`GET /v1/candidates`、`GET /v1/stats`、
`GET /healthz`。详见 `data_center/tracker/README.md`。
注意：VPS **不跑 docker build**（2 核/1.6G，另跑着 1Panel / easyTier / rustfs / zlmediakit）。
