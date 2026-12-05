# tracker —— 公网 VPS 上的节点控制器 + 账号/入网配置入口。
# 唯一持久化的是 /data/accounts.json (0600)。
FROM golang:1.26-bookworm AS build
ARG GOPROXY=https://goproxy.cn,direct
ENV GOPROXY=${GOPROXY}
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
# console.html 是 go:embed 的资源, 少了它编译直接失败。
COPY *.go console.html ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/tracker .

FROM alpine:3.21
RUN adduser -D -H -u 10001 tracker
COPY --from=build /out/tracker /tracker
# 账号库落 /data (命名卷), 迁移源挂 /migrate (只读)。必须在 USER 之前建目录,
# 否则以非 root 运行的 RUN mkdir 会因根目录不可写而失败。
RUN mkdir -p /data /migrate && chown 10001:10001 /data
USER tracker
EXPOSE 42100
ENTRYPOINT ["/tracker", "-addr", ":42100", "-accounts", "/data/accounts.json"]
