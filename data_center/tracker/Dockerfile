# tracker —— 公网 VPS 上的节点控制器。单二进制，无外部依赖、不存盘。
FROM golang:1.26-bookworm AS build
ARG GOPROXY=https://goproxy.cn,direct
ENV GOPROXY=${GOPROXY}
WORKDIR /src
COPY go.mod ./
COPY *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/tracker .

FROM alpine:3.21
RUN adduser -D -H -u 10001 tracker
COPY --from=build /out/tracker /tracker
USER tracker
EXPOSE 42100
ENTRYPOINT ["/tracker", "-addr", ":42100"]
