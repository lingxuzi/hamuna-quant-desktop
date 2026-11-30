"""中心数据层 ingest: 从上游取数, 归一到与客户端一致的 parquet 契约, 原子落盘。

与 backend 的关系: 只共享「数据契约」, 不共享代码。契约由
``ingest/selfcheck.py`` 的列类型断言守护。
"""

__all__ = ["__version__"]

__version__ = "0.1.0"