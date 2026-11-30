# 中心 ingest —— 取数归一落 parquet + 刷 live JSON。
#
# 与 serve 分开: serve 只读 /data:ro, ingest 需要写 /data。
# 依赖锁自 uv.lock (eltdx / polars / pyarrow / httpx), 保证与开发机同版本。
FROM python:3.11-slim

# 国内镜像源: 官方 pypi 在本机内网不可达
ARG PYPI_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PYPI_FALLBACK=https://mirrors.aliyun.com/pypi/simple

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1

RUN if [ -n "$PYPI_INDEX" ]; then \
        pip config set global.index-url "$PYPI_INDEX" && \
        pip config set global.extra-index-url "$PYPI_FALLBACK"; \
    fi \
    && pip install --no-cache-dir uv

WORKDIR /app
# 先只拷依赖清单, 让依赖层可缓存
COPY pyproject.toml uv.lock* ./
RUN uv sync --frozen --no-dev || uv sync --no-dev

COPY ingest ./ingest

# 数据目录由 compose 挂载 (读写): ingest 是唯一写 data/ 的组件
ENV DATA_DIR=/data
# 3019: 实时快照 HTTP (供 serve 反向代理), 与取数主循环同进程、独立线程
EXPOSE 3019
ENTRYPOINT ["uv", "run", "python", "-m", "ingest"]
CMD ["--data", "/data", "--log-level", "INFO", "--live-port", "3019"]