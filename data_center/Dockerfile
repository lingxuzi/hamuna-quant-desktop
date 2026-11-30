# 中心数据服务 —— 只读挂载 Python ingest 落好的 parquet 目录。
#
# 构建：docker build -t hquant-center:0.1.0 .
# 运行：docker run -d --name hquant-center \
#         -p 3020:3020 \
#         -v /srv/hquant/data:/data:ro \
#         -e CENTER_TOKEN=xxx \
#         -e CENTER_REALTIME_URL=http://127.0.0.1:3019 \
#         hquant-center:0.1.0
FROM golang:1.26-bookworm AS build
# 默认可用的国内代理；海外网络可直接 --build-arg GOPROXY=https://proxy.golang.org,direct
ARG GOPROXY=https://goproxy.cn,direct
ENV GOPROXY=${GOPROXY}
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
# 静态编译：运行镜像不需要 glibc 或 Go 工具链
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/center .

FROM alpine:3.21
# 静态二进制不需要 glibc；alpine 只是为了有 /etc/passwd 可切非 root。
RUN adduser -D -H -u 10001 center
# 账号库落 /state (可写卷); 预建并属主给 center, 免得首次注册写 0600 文件时
# 因宿主机卷默认属主 root 而失败。
RUN mkdir -p /state && chown 10001:10001 /state
COPY --from=build /out/center /center
USER center
EXPOSE 3020
# data/ 只读；/state 可写 (账号库); healthz 供编排探活
ENTRYPOINT ["/center", "-data", "/data", "-addr", ":3020"]
