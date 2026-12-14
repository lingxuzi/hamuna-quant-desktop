"""回测输入指纹及有限次时间因果检查。只在正式回测 worker 中启用。

检查固定本次输入、参数和预热起点，比较截断/扰动未来后的历史输出；
它不能证明上游供应商数据本身满足 point-in-time，也不替代样本外验证。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from app.backtest.matrix import MarketDataMatrix, SignalMatrix, slice_market_data_matrix

# 抽几个时点做截断/扰动重算。每个时点要复制整张矩阵 (10 年全市场约 362 MiB),
# 所以 3 → 2 直接省掉一份全程驻留。取 2 而不是 1: linspace(0, n-1, 1) 只落在
# 最早一天, 那时没有历史可泄露, 检查形同虚设; 首尾两点才既覆盖早期又覆盖
# 有完整历史积累、真能测出未来函数的末端。
_SAMPLES = 2
_EXAMPLES = 5
_RUN_ID = re.compile(r"[0-9a-f]{10,32}\Z")
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024


def json_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, allow_nan=False).encode()
    ).hexdigest()


def _array_digest(array: np.ndarray) -> str:
    digest = hashlib.sha256()
    digest.update(str(array.dtype).encode())
    digest.update(str(array.shape).encode())
    # memmap 和非连续视图分块处理，避免为整个回测矩阵再复制一份。
    for start in range(0, len(array), 256):
        block = np.ascontiguousarray(array[start:start + 256])
        digest.update(memoryview(block).cast("B"))
    return digest.hexdigest()


def fingerprint_matrix(market: MarketDataMatrix) -> dict:
    fields = {
        name: _array_digest(getattr(market, name))
        for name in (
            "timestamps", "session_ids", "open", "high", "low", "close", "volume",
            "tradable", "limit_up_locked", "limit_down_locked",
        )
    }
    fields.update({f"field:{key}": _array_digest(value) for key, value in sorted(market.fields.items())})
    identity = {"timestamps": market.timestamp_labels, "symbols": market.symbols, "names": market.names}
    return {
        "sha256": json_digest({"identity": identity, "fields": fields}),
        "fields": fields,
        "rows": market.shape[0] * market.shape[1],
        "symbols": len(market.symbols),
        "start": market.timestamp_labels[0] if market.timestamp_labels else None,
        "end": market.timestamp_labels[-1] if market.timestamp_labels else None,
    }


def fingerprint_frame(frame: pl.DataFrame) -> dict:
    keys = [name for name in ("symbol", "date", "datetime") if name in frame.columns]
    # 公告/股本表同一标的有多行；补齐排序键，避免物理行序变化被误判为内容变化。
    frame = frame.sort(keys + sorted(set(frame.columns) - set(keys)))
    fields = {}
    for name in sorted(frame.columns):
        digest = hashlib.sha256(str(frame.schema[name]).encode())
        for block in frame.select(name).iter_slices(65536):
            buffer = io.BytesIO()
            block.rechunk().write_ipc(buffer)
            digest.update(buffer.getbuffer())
        fields[name] = digest.hexdigest()
    time_col = next((col for col in ("datetime", "date") if col in frame.columns), None)
    return {
        "sha256": json_digest({"rows": frame.height, "fields": fields}),
        "fields": fields,
        "rows": frame.height,
        "symbols": frame["symbol"].n_unique() if "symbol" in frame.columns else None,
        "start": str(frame[time_col].min()) if time_col and frame.height else None,
        "end": str(frame[time_col].max()) if time_col and frame.height else None,
    }


def _cutoffs(values: list) -> list:
    if not values:
        return []
    indices = np.linspace(0, len(values) - 1, min(_SAMPLES, len(values)), dtype=int)
    return [values[int(i)] for i in indices]


def _scalar(value):
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not np.isfinite(value):
        return None
    return value


def _different(left: np.ndarray, right: np.ndarray) -> np.ndarray:
    if left.shape != right.shape:
        raise ValueError("重算输出形状与基线不一致")
    numeric = left.dtype.kind in "iufb" and right.dtype.kind in "iufb"
    # 分块比较: np.isclose 对 (2429, 5583) float32 一次要吃 200+ MiB 临时数组
    # (减法/绝对值/容差/比较各一份), 这比被比较的数据本身还大。按行切块后
    # 临时量只跟块高有关, 结果逐位相同。
    out = np.empty(left.shape, dtype=bool)
    for start in range(0, left.shape[0], 256):
        block = slice(start, start + 256)
        if numeric:
            out[block] = ~np.isclose(
                left[block], right[block], rtol=1e-6, atol=1e-7, equal_nan=True,
            )
        else:
            out[block] = ~(
                (left[block] == right[block])
                | ((left[block] == None) & (right[block] == None))  # noqa: E711
            )
    return out


def _report(checks: list[dict]) -> dict:
    differences = sum(c.get("differences", 0) for c in checks)
    status = (
        "error" if any(c["kind"] == "repeat" and c["status"] == "error" for c in checks)
        else "failed" if differences else "error" if any(c["status"] == "error" for c in checks)
        else "passed" if any(c.get("compared_values", 0) > 0 for c in checks) else "insufficient"
    )
    return {"status": status, "checks": checks, "differences": differences}


def _check(kind: str, cutoff, compare: Callable[[], dict]) -> dict:
    try:
        return {"kind": kind, "cutoff": str(cutoff), "status": "completed", **compare()}
    except Exception as exc:  # noqa: BLE001 — 用户策略异常必须转为可见的检查失败。
        return {
            "kind": kind, "cutoff": str(cutoff), "status": "error",
            "error": f"重算未完成（{type(exc).__name__}）",
            "differences": 0, "compared_values": 0, "examples": [],
        }


def _perturb_matrix(market: MarketDataMatrix, cutoff: int) -> MarketDataMatrix:
    def change(array):
        if array.ndim != 2 or array.dtype.kind not in "fiu":
            return array
        values = array.copy()
        scale = 1.5 + np.arange(len(values) - cutoff - 1)[:, None] * 0.03
        future = values[cutoff + 1:]
        values[cutoff + 1:] = (future * scale + (future == 0)).astype(array.dtype)
        values.flags.writeable = False
        return values

    return replace(
        market,
        **{name: change(getattr(market, name)) for name in ("open", "high", "low", "close", "volume")},
        fields={name: change(value) for name, value in market.fields.items()},
        _valid_bars=None,
    )


_SIGNAL_FIELDS = ("entry", "exit", "score", "entry_signal_code", "exit_signal_code")


def _compare_signals(
    expected: SignalMatrix,
    actual: SignalMatrix,
    market: MarketDataMatrix,
    *,
    row_offset: int,
    row_count: int,
    cutoff_label: str,
    mask: np.ndarray | None = None,
) -> dict:
    """逐字段比较两段信号的同一批行。

    row_offset 是被比较的行在整张矩阵里的起始下标 (窗口化时窗口不是从 0 开始);
    mask 给出参与比较的行 (整段重算时只比 start..cutoff 之间的行)。
    """
    count, compared, examples = 0, 0, []
    for name in _SIGNAL_FIELDS:
        left = getattr(expected, name)[:row_count]
        right = getattr(actual, name)[:row_count]
        diff = _different(left, right)
        if mask is not None:
            diff = diff & mask[:, None]
        count += int(diff.sum())
        compared += int(mask.sum()) * market.shape[1] if mask is not None else row_count * market.shape[1]
        for t, a in np.argwhere(diff)[:max(0, _EXAMPLES - len(examples))]:
            examples.append({
                "date": market.timestamp_labels[row_offset + t], "symbol": market.symbols[a],
                "field": name, "baseline": _scalar(left[t, a]),
                "recomputed": _scalar(right[t, a]), "cutoff": cutoff_label,
            })
    return {"differences": count, "compared_values": compared, "examples": examples}


def _mode(windowed: bool) -> str:
    return "window" if windowed else "full"


def _has_comparable_signal(signals: SignalMatrix, rows: int) -> bool:
    """窗口里有没有值得逐值比较的内容 (信号本身或非零分数)。

    全是空信号 + 全零分数时, 逐值比较必然「无差异」, 那不是「查过没问题」,
    而是根本没得比 —— 这种情况报 insufficient。
    """
    return bool(
        signals.entry[:rows].any()
        or signals.exit[:rows].any()
        or (signals.score[:rows] != 0).any()
    )


def _matrix_window(market: MarketDataMatrix, cutoff: int, window: int, warmup: int) -> tuple[int, int]:
    """cutoff 附近的行区间 [cutoff-window-warmup, cutoff+window] (裁剪到矩阵内)。

    warmup 段是给特征留的历史: 窗口左边界没有更早的数据, 滚动/EMA 在那里是空值,
    两侧逐值相消, 不会造成假阳性。
    """
    count = len(market.timestamp_labels)
    return max(0, cutoff - window - warmup), min(count, cutoff + window + 1)


def audit_matrix(
    market: MarketDataMatrix,
    baseline: SignalMatrix,
    evaluate: Callable[[MarketDataMatrix], SignalMatrix],
    *, start: str, end: str, cancel_event=None,
    window_bars: int | None = None, warmup_bars: int | None = None,
) -> dict:
    """前视检查: 每个 cutoff 重算一次, 与基线逐值对比。

    window_bars 给定时改为「窗口内对照」: 只取 cutoff 附近若干行重算再比, 不重算
    整段历史; warmup_bars 是窗口左侧额外保留的历史行数 (给滚动/EMA 预热)。

    为什么窗口化不会削弱「偷看未来」的检出: 截断变体删掉了 cutoff 之后的数据, 扰动
    变体改写了 cutoff 之后的数据, 两者在 cutoff 当天必然与窗口基线不同; 策略只要在
    cutoff 当天用了未来, 差异就落在 cutoff 这一行, 窗口覆盖 cutoff 前几行即可。

    丢掉的是两类更弱的检出: 只在离 cutoff 很远的行才显现的依赖 (长前视窗口只对更早
    的行生效), 以及全样本统计量那类「差异幅度随未来长度变小」的敏感度 —— 未来被缩到
    窗口长度后, 全样本均值的偏移变小, 可能低于比较容差。

    收益: 每次重算的规模从「整段历史 × 全市场」降到「(2×window+warmup) × 全市场」,
    峰值内存和耗时同步下降 (面板路径的 audit_frame 已是同一做法, 见其 docstring)。
    """
    candidates = [
        i for i, label in enumerate(market.timestamp_labels[:-1])
        if start <= label[:10] <= end
    ]
    checks = []
    window = max(int(window_bars or 0), 0)
    warmup = max(int(warmup_bars or 0), 0)
    windowed = window > 0
    # 同一 cutoff 的 truncate/perturb 共用窗口基线; 只留最近一个, 免得两块整矩阵常驻。
    cached: tuple[int, int, SignalMatrix] | None = None

    def window_base(lo: int, hi: int) -> SignalMatrix:
        nonlocal cached
        if cached is not None and cached[0] == lo and cached[1] == hi:
            return cached[2]
        base = evaluate(slice_market_data_matrix(market, lo, hi))
        cached = (lo, hi, base)
        return base

    def compare(kind, cutoff):
        label = market.timestamp_labels[cutoff]
        if windowed:
            lo, hi = _matrix_window(market, cutoff, window, warmup)
            base = window_base(lo, hi)
            if kind == "repeat":
                data = slice_market_data_matrix(market, lo, hi)
            elif kind == "truncate":
                data = slice_market_data_matrix(market, lo, cutoff + 1)
            else:
                data = _perturb_matrix(slice_market_data_matrix(market, lo, hi), cutoff - lo)
            actual = evaluate(data)
            if actual.shape[0] > base.shape[0] or actual.shape[1] != base.shape[1]:
                raise ValueError("重算信号形状不匹配")
            rows = cutoff - lo + 1
            report = _compare_signals(
                base, actual, market, row_offset=lo, row_count=rows, cutoff_label=label,
            )
            # 窗口里没有任何有效信号时, 逐值比较其实什么都没比: 报 insufficient,
            # 不能算成 passed (否则窗口选小了会被误读成「查过且没问题」)。
            if not _has_comparable_signal(base, rows):
                report.update(differences=0, compared_values=0, examples=[])
            return report
        if kind == "repeat":
            data = market
        elif kind == "truncate":
            data = slice_market_data_matrix(market, 0, cutoff + 1)
        else:
            data = _perturb_matrix(market, cutoff)
        actual = evaluate(data)
        if actual.shape != data.shape:
            raise ValueError("重算信号形状不匹配")
        rows = np.array([start <= t[:10] <= label[:10] for t in market.timestamp_labels[:cutoff + 1]])
        return _compare_signals(
            baseline, actual, market, row_offset=0, row_count=cutoff + 1,
            cutoff_label=label, mask=rows,
        )

    for cutoff in _cutoffs(candidates):
        label = market.timestamp_labels[cutoff]
        for kind in ("truncate", "perturb"):
            if cancel_event is not None and cancel_event.is_set():
                return {**_report(checks), "status": "cancelled", "mode": _mode(windowed)}

            checks.append(_check(kind, label, lambda kind=kind, cutoff=cutoff: compare(kind, cutoff)))
    if any(check["differences"] for check in checks):
        # 先排除非确定性/带状态策略，避免把随机变化直接解释为未来数据依赖。
        kind = "repeat"
        cutoff = max(i for i, label in enumerate(market.timestamp_labels) if start <= label[:10] <= end)
        label = market.timestamp_labels[cutoff]
        control = _check(kind, label, lambda: compare("repeat", cutoff))
        if control["differences"]:
            control.update(status="error", error="相同输入重算结果不一致，无法归因于未来数据")
        checks.append(control)
    return {
        **_report(checks),
        "mode": _mode(windowed),
        "window_bars": window or None,
        "warmup_bars": warmup or None,
    }


_PERTURB_RANK = "_audit_rank"


def _perturb_frame(frame: pl.DataFrame, time_col: str, cutoff) -> pl.DataFrame:
    future = pl.col(time_col) > cutoff
    # dense rank 只算一次落成列: 原来每个数值列各自再排一遍, 全市场 10 年面板上
    # 相当于多占十几份整列临时量 (实测扰动一步就抬 1.8 GiB 峰值)。算术完全不变。
    ranked = frame.with_columns(pl.col(time_col).rank("dense").alias(_PERTURB_RANK))
    return ranked.with_columns([
        pl.when(future).then(
            pl.col(name) * (1.5 + pl.col(_PERTURB_RANK) * 0.03) + (pl.col(name) == 0)
        )
        .otherwise(pl.col(name)).cast(dtype).alias(name)
        for name, dtype in frame.schema.items()
        if dtype.is_numeric() and name != time_col
    ]).drop(_PERTURB_RANK)


def _compare_frames(baseline, actual, time_col, start, cutoff):
    keys = ["symbol", time_col]
    bounds = (pl.col(time_col) >= start) & (pl.col(time_col) <= cutoff)
    left_keys, right_keys = baseline.select(keys).filter(bounds), actual.select(keys).filter(bounds)
    if left_keys.is_duplicated().any() or right_keys.is_duplicated().any():
        raise ValueError("检查输出包含重复时间和标的")
    names = [
        name for name, dtype in baseline.schema.items()
        if name not in keys and (dtype.is_numeric() or dtype == pl.Boolean)
    ]
    if any(name not in actual.columns for name in names):
        raise ValueError("重算输出缺少字段")
    if left_keys.equals(right_keys):
        # 两侧逐行同键: full join 只是把同一批行按 keys 重排一遍, 逐列按行比结果等价,
        # 但 join 要同时持有 2×列宽的整表 (全市场 10 年面板实测是审计峰值的主要来源)。
        # 这里只留两个键列, 其余列逐列取 numpy 比较, 瞬时量降到一列宽。
        left_mask = baseline[time_col].is_between(start, cutoff)
        right_mask = actual[time_col].is_between(start, cutoff)
        count, examples = 0, []
        for name in names:
            expected = baseline[name].filter(left_mask).to_numpy()
            observed = actual[name].filter(right_mask).to_numpy()
            diff = _different(expected, observed)
            count += int(diff.sum())
            for row in np.flatnonzero(diff)[:max(0, _EXAMPLES - len(examples))]:
                examples.append({
                    "date": str(left_keys[time_col][int(row)]), "symbol": left_keys["symbol"][int(row)],
                    "field": name,
                    "baseline": _scalar(expected[row]), "recomputed": _scalar(observed[row]),
                    "cutoff": str(cutoff),
                })
        return {
            "differences": count,
            "compared_values": left_keys.height * (len(names) + 1),
            "examples": examples,
        }
    left, right = baseline.filter(bounds), actual.filter(bounds)
    # full join 能发现消失或新增的历史信号，而不只检查两边都存在的行。
    joined = (
        left.select(*keys, *names).with_columns(pl.lit(True).alias("_present"))
        .join(
            right.select(*keys, *names).with_columns(pl.lit(True).alias("_present")),
            on=keys, how="full", coalesce=True, suffix="__audit",
        ).sort(keys)
    )
    count, examples = 0, []
    for name in ["_present", *names]:
        expected, observed = joined[name].to_numpy(), joined[f"{name}__audit"].to_numpy()
        diff = _different(expected, observed)
        count += int(diff.sum())
        for row in np.flatnonzero(diff)[:max(0, _EXAMPLES - len(examples))]:
            examples.append({
                "date": str(joined[time_col][int(row)]), "symbol": joined["symbol"][int(row)],
                "field": "signal_presence" if name == "_present" else name,
                "baseline": _scalar(expected[row]), "recomputed": _scalar(observed[row]),
                "cutoff": str(cutoff),
            })
    return {"differences": count, "compared_values": joined.height * (len(names) + 1), "examples": examples}


def _window_slice(raw: pl.DataFrame, time_col: str, keep_from, keep_until) -> pl.DataFrame:
    """截取 [keep_from, keep_until] 的行; keep_until=None 表示直到末尾。"""
    bounds = pl.col(time_col) >= keep_from
    if keep_until is not None:
        bounds = bounds & (pl.col(time_col) <= keep_until)
    return raw.filter(bounds)


def audit_frame(
    raw: pl.DataFrame, baseline: pl.DataFrame, evaluate: Callable[[pl.DataFrame], pl.DataFrame],
    *, start, end, time_col: str = "date", cancel_event=None, window_bars: int | None = None,
) -> dict:
    """前视检查: 每个 cutoff 重算一次, 与基线逐值对比。

    window_bars 给定时改为「窗口内对照」: 两侧都在同一段 [cutoff-window,
    cutoff+window] 上重算再比, 只比较该窗口内的行。

    为什么这样仍然有效: 窗口开头的预热缺口 (滚动的前 N 根是 null, ewm 从窗口首
    根起算) 在两侧**完全相同**, 逐值相消, 所以不会产生假阳性; 而被检出的差异
    只能来自 cutoff 之后的数据 —— 正是要查的东西。实测依据: 直接拿裁剪后的
    重算结果去比整段基线, 2026-12-04 那个 cutoff 会误报 1.86 亿处差异 (差异
    全落在窗口开头 18/165/194 根, 之后逐位一致), 换成窗口对照后为 0。

    收益是峰值内存: 重算帧从「整段历史 × 全市场」降到「2×window_bars × 全市场」。
    在这台机器、全市场 10 年面板 (1039 万行) 上实测: 审计增量从 +2.4 GiB 降到
    0 (峰值等于 baseline 自身的 4.27 GiB), 耗时 109s -> 15s。

    已知盲区: 窗口化后只能发现「跨 cutoff 及以后」的泄漏。若某列依赖窗口左边界
    更早的历史 (如 shift(400) 而 window_bars=120), 两侧都被同样截断, 相消后
    查不出来。这类问题不是未来数据泄漏, 是策略声明与实际依赖不符, 由窗口取值
    (warmup 的 2 倍以上) 兜住主要情形。
    """
    times = raw[time_col].unique().sort().to_list()
    if times and isinstance(start, str) and not isinstance(times[0], str):
        start = type(times[0]).fromisoformat(start)
        end = type(times[0]).fromisoformat(end)
    candidates = [t for t in times[:-1] if start <= t <= end]
    bar_index = {t: i for i, t in enumerate(times)}
    windowed = bool(window_bars and window_bars > 0)
    if windowed:
        # 历史不足 window_bars 根的 cutoff 在窗口内无法预热 (窗口会退到 index 0,
        # 扰动就要整段复制 —— 全市场 10 年面板上那一步是 +2.4 GiB 峰值)。这类
        # cutoff 本来也证明不了什么 (策略自己的 warmup 都没满足), 从候选里剔除;
        # 剔除后不足两个候选时退回原样, 保持小面板/短区间的旧行为。
        warmed = [
            t for t in candidates
            if bar_index[t] >= int(window_bars) and bar_index[t] + int(window_bars) < len(times)
        ]
        if len(warmed) >= 2:
            candidates = warmed
        else:
            windowed = False
    checks = []
    # 同一 cutoff 的 truncate/perturb 共用窗口基线; 只留最近一个, 免得两块整帧常驻。
    cached: tuple[Any, pl.DataFrame, pl.DataFrame] | None = None

    def window_bounds(cutoff):
        """[keep_from, keep_until]: cutoff 前后各 window_bars 根。

        后段必须一起裁: 只裁前段时, 早期 cutoff 的窗口会一路拉到面板末尾,
        扰动副本大小不减反增 (实测 6.6 GiB 峰值就是这么来的)。
        """
        index = bar_index[cutoff]
        lo = max(0, index - int(window_bars))
        hi = min(len(times) - 1, index + int(window_bars))
        return lo, hi

    def window_base(cutoff):
        nonlocal cached
        lo, hi = window_bounds(cutoff)
        if lo == 0 and hi == len(times) - 1:
            # 窗口覆盖全部历史时, 重算结果就是 baseline 本身 —— 再算一份纯属浪费。
            return raw, baseline
        key = (times[lo], times[hi])
        if cached is not None and cached[0] == key:
            return cached[1], cached[2]
        sliced = _window_slice(raw, time_col, times[lo], times[hi])
        base = evaluate(sliced)
        cached = (key, sliced, base)
        return sliced, base

    def compare(kind, cutoff):
        # variant 只在 evaluate 期间被引用: 不给它起名字, 重算返回即释放, 比较阶段
        # 少持有一整份原始面板 (截断/扰动变体各是 raw 的一整份拷贝)。
        if kind == "repeat":
            return _compare_frames(baseline, evaluate(raw), time_col, start, cutoff)
        if not windowed:
            if kind == "truncate":
                actual = evaluate(raw.filter(pl.col(time_col) <= cutoff))
            else:
                actual = evaluate(_perturb_frame(raw, time_col, cutoff))
            return _compare_frames(baseline, actual, time_col, start, cutoff)
        sliced, wbase = window_base(cutoff)
        if kind == "truncate":
            actual = evaluate(sliced.filter(pl.col(time_col) <= cutoff))
        else:
            actual = evaluate(_perturb_frame(sliced, time_col, cutoff))
        return _compare_frames(wbase, actual, time_col, sliced[time_col][0], cutoff)

    for cutoff in _cutoffs(candidates):
        for kind in ("truncate", "perturb"):
            if cancel_event is not None and cancel_event.is_set():
                return {**_report(checks), "status": "cancelled"}

            checks.append(_check(kind, cutoff, lambda kind=kind, cutoff=cutoff: compare(kind, cutoff)))
    if any(check["differences"] for check in checks):
        kind, cutoff = "repeat", end
        control = _check(kind, cutoff, lambda: compare("repeat", cutoff))
        if control["differences"]:
            control.update(status="error", error="相同输入重算结果不一致，无法归因于未来数据")
        checks.append(control)
    return _report(checks)


def _manifest_path(data_dir: Path, run_id: str) -> Path:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("回测编号无效")
    root = Path(data_dir).resolve()
    path = root / "backtest_runs" / f"{run_id}.json"
    if path.resolve() != path:
        raise ValueError("回测记录目录无效")
    return path


def save_evidence(data_dir: Path, evidence: dict) -> None:
    from app.services.fs_utils import atomic_write_text

    path = _manifest_path(data_dir, evidence["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(evidence, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str)
    if len(content.encode()) > _MAX_MANIFEST_BYTES:
        raise ValueError("回测版本记录超过大小限制")
    # 先占用同编号写锁，防止两个 worker 的检查与原子替换之间发生覆盖。
    lock_path = path.with_suffix(".lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        if path.exists():
            raise FileExistsError("回测版本记录已存在")
        atomic_write_text(path, content)
    finally:
        lock_path.unlink(missing_ok=True)


def load_evidence(data_dir: Path, run_id: str) -> dict:
    path = _manifest_path(data_dir, run_id)
    if path.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ValueError("回测版本记录超过大小限制")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != 1 or value.get("run_id") != run_id:
        raise ValueError("回测版本记录无效")
    return value


def audit_trade_timing(trades: list[dict], config: dict, backend: str) -> dict:
    """检查已记录的信号日与成交日，不把期末估值记录当成次日信号成交。"""
    differences, compared, examples = 0, 0, []
    for trade in trades:
        for side in ("entry", "exit"):
            signal = trade.get(f"{side}_signal_date")
            fill = trade.get(f"{side}_date")
            if not signal or not fill:
                continue
            signal, fill = str(signal)[:10], str(fill)[:10]
            next_open = config.get(f"{side}_fill") == "open_t+1"
            if side == "entry" and backend == "minute_filter":
                next_open = False  # 分钟策略按触发分钟入场，忽略日线 entry_fill。
            if side == "exit" and trade.get("exit_reason") != "signal":
                next_open = False
            compared += 1
            if signal > fill or (next_open and signal == fill):
                differences += 1
                if len(examples) < _EXAMPLES:
                    examples.append({
                        "symbol": trade["symbol"], "side": side,
                        "signal_date": signal, "fill_date": fill,
                    })
    return {
        "status": "failed" if differences else "passed" if compared else "insufficient",
        "compared_values": compared, "differences": differences, "examples": examples,
    }


def definition_versions(data_dir: Path, strategy) -> dict:
    """只读取策略及定义目录；绝不扫描偏好、密钥或环境变量。"""
    files = {}
    if strategy.file_path is not None:
        files["strategy"] = _file_digest(Path(strategy.file_path))
    for directory in ("custom_factors", "custom_signals", "position_policies"):
        root = Path(data_dir) / "user_data" / directory
        for path in sorted(root.glob("*")):
            if path.is_file() and path.suffix in {".json", ".py"}:
                files[f"{directory}/{path.name}"] = _file_digest(path)
    return {"sha256": json_digest(files), "files": files}


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def runtime_version() -> dict:
    from app import __version__

    root = Path(__file__).resolve().parents[1]
    paths = [
        "backtest/evidence.py", "backtest/engine.py", "backtest/strategy.py",
        "backtest/matrix.py", "backtest/fundamentals.py", "backtest/minute_replay.py",
        "strategy/engine.py", "strategy/scoring.py", "indicators/pipeline.py",
    ]
    files = {
        name: _file_digest(root / name)  # 冻结发行版可能只携带字节码。
        for name in paths
    }
    return {
        "application": __version__, "python": sys.version.split()[0],
        "polars": pl.__version__, "numpy": np.__version__,
        "code_sha256": json_digest(files), "code_files": files,
    }


class EvidenceRecorder:
    """一次回测专属的观察器，不进入共享缓存，也不保存全量行情副本。"""

    def __init__(self, data_dir: Path, config, strategy, strategy_engine, cancel_event=None):
        self.data_dir = data_dir
        self.config = config
        self.strategy = strategy
        self.cancel_event = cancel_event
        self.datasets: dict[str, dict] = {}
        self.outputs: dict[str, dict] = {}
        self.reports: list[dict] = []
        # 各检查的耗时 (毫秒): 让正式回测能看出「审计占掉多少时间」。
        self.timings: dict[str, float] = {}
        self.raw_panel: pl.DataFrame | None = None
        self.prepare_panel: Callable | None = None
        self.definitions = definition_versions(data_dir, strategy)
        self.runtime = runtime_version()
        self.children = []
        if strategy.composite is not None:
            for child in strategy.composite.children:
                child_def = strategy_engine.get(child.strategy_id)
                self.children.append({
                    "id": child.strategy_id, "weight": child.weight,
                    "definitions": definition_versions(data_dir, child_def),
                })

    def record_frame(self, name: str, frame: pl.DataFrame) -> None:
        self.datasets[name] = fingerprint_frame(frame)

    def capture_panel(self, raw, prepare, auxiliaries) -> None:
        self.raw_panel, self.prepare_panel = raw, prepare
        self.record_frame("daily_base", raw)
        for name, frame in auxiliaries.items():
            if frame is not None:
                self.record_frame(name, frame)

    def check_matrix(
        self, market, signals, evaluate, *, window_bars: int | None = None,
        warmup_bars: int | None = None,
    ) -> None:
        started = time.perf_counter()
        self.datasets["daily_matrix"] = fingerprint_matrix(market)
        fingerprint_ms = round((time.perf_counter() - started) * 1000, 1)
        started = time.perf_counter()
        report = audit_matrix(
            market, signals, evaluate, start=str(self.config.start), end=str(self.config.end),
            cancel_event=self.cancel_event, window_bars=window_bars, warmup_bars=warmup_bars,
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        self.timings["daily_signals"] = elapsed_ms
        self.timings["daily_signals_fingerprint"] = fingerprint_ms
        self.reports.append({
            "scope": "daily_signals",
            **report,
            "elapsed_ms": elapsed_ms,
            "fingerprint_ms": fingerprint_ms,
        })

    def check_panel(self, baseline, evaluate, *, window_bars: int | None = None) -> None:
        self.outputs["daily_features_and_signals"] = fingerprint_frame(baseline)
        if self.raw_panel is None or self.prepare_panel is None:
            self.reports.append({"scope": "daily_signals", "status": "error", "checks": [], "differences": 0})
            return
        started = time.perf_counter()
        report = audit_frame(
            self.raw_panel, baseline, lambda raw: evaluate(self.prepare_panel(raw)),
            start=self.config.start, end=self.config.end, cancel_event=self.cancel_event,
            window_bars=window_bars,
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        self.timings["daily_features_and_signals"] = elapsed_ms
        self.reports.append({
            "scope": "daily_features_and_signals",
            **report,
            "elapsed_ms": elapsed_ms,
        })
        # 检查完成后释放对大面板及准备上下文的引用。
        self.raw_panel, self.prepare_panel = None, None

    def check_minute(self, history, result, evaluate) -> None:
        dtype = history.schema["datetime"]

        def decisions(value):
            rows = []
            for row in value.rows:
                timestamp = row.get("last_datetime")
                if timestamp is None:
                    raise ValueError("分钟信号缺少触发时间，无法检查")
                if isinstance(timestamp, str):
                    timestamp = datetime.fromisoformat(timestamp)
                rows.append({
                    "symbol": str(row["symbol"]), "datetime": timestamp,
                    "close": row.get("close"), "score": value.scores.get(str(row["symbol"]), 0.0),
                })
            return pl.DataFrame(rows, schema={
                "symbol": pl.Utf8, "datetime": dtype, "close": pl.Float64, "score": pl.Float64,
            })

        try:
            report = audit_frame(
                history, decisions(result), lambda variant: decisions(evaluate(variant)),
                start=history["datetime"].min(), end=history["datetime"].max(),
                time_col="datetime", cancel_event=self.cancel_event,
            )
        except (ValueError, TypeError, pl.exceptions.PolarsError):
            report = {"status": "error", "checks": [], "differences": 0}
        self.reports.append({"scope": "minute_signals", **report})

    @staticmethod
    def minute_sample_days(days):
        return set(_cutoffs(days))

    def finish(self, result, effective_config: dict) -> dict:
        checks = [check for report in self.reports for check in report["checks"]]
        summary = _report(checks)
        if any(r["status"] == "cancelled" for r in self.reports):
            summary["status"] = "cancelled"
        elif any(r["status"] == "error" for r in self.reports) and summary["status"] != "failed":
            summary["status"] = "error"
        elif any(r["status"] == "insufficient" for r in self.reports) and summary["status"] == "passed":
            summary["status"] = "partial"
        definitions_after = definition_versions(self.data_dir, self.strategy)
        data_digest = json_digest({key: value["sha256"] for key, value in sorted(self.datasets.items())})
        config_digest = json_digest(effective_config)
        strategy = {
            "id": self.config.strategy_id, "backend": self.strategy.execution_backend,
            "meta": self.strategy.meta, "definitions": self.definitions, "children": self.children,
            "changed_during_run": definitions_after != self.definitions,
        }
        strategy["sha256"] = json_digest(strategy)
        runtime = self.runtime
        return {
            "schema_version": 1, "run_id": result.run_id,
            "created_at": datetime.now(UTC).isoformat(),
            "runtime": runtime,
            "config": effective_config, "config_sha256": config_digest,
            "strategy": strategy,
            "data": {
                "sha256": data_digest, "origin": "local_normalized_snapshot",
                "asset_type": self.config.asset_type, "daily_price_basis": "qfq",
                "datasets": self.datasets,
            },
            "reproducibility_sha256": json_digest({
                "data": data_digest, "strategy": strategy["sha256"], "config": config_digest, "runtime": runtime,
            }),
            "lookahead": {**summary, "reports": self.reports, "sampled": True},
            "execution_timing": audit_trade_timing(result.trades, effective_config, self.strategy.execution_backend),
            "outputs": self.outputs,
            "result_summary": {
                key: _scalar(result.stats.get(key)) for key in (
                    "total_return", "annual_return", "max_drawdown", "sharpe", "win_rate", "n_trades",
                )
            },
            "limitations": [
                "按交易时间抽样检查本次加载的输入、特征和信号，不是全时点无未来数据证明。",
                "供应商历史修订、历史股票池及静态维表的时点正确性需另行核实。",
                "记录内容指纹和有效参数，不归档全量行情；原始数据被覆盖后不能仅凭指纹还原。",
            ],
        }
