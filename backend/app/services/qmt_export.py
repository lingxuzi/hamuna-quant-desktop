"""把策略翻译成可直接拷进 QMT（迅投）运行的单文件脚本。

两种来源，同一套驱动层：

- ``matrix_native``：内联 ``qmt_shim``（纯 numpy 复刻 ``app/backtest/matrix.py``
  的算子），再把策略文件 AST 剥掉类型注解后原样粘贴 —— 不翻译逻辑，策略
  代码一个字不改。
- ``polars_expr``：polars 在 QMT 不存在，但 ``ENTRY_SIGNALS``/``EXIT_SIGNALS``
  是声明式条件表（``{left, op, right, leftDays, rightDays}``），可以由 shim 用
  纯 numpy 重算。导出时只搬这份声明，**不搬 filter()**。因此要求 filter()
  不引入信号之外的额外收窄，否则导出的策略会比回测宽松 —— 见
  ``_filter_covered_by_signals``。

口径不漂移由 ``tests/test_qmt_shim_parity.py`` 与 ``tests/test_qmt_export.py``
保证。
"""
from __future__ import annotations

import ast
from pathlib import Path

from app.services import qmt_shim

# 目标环境是 QMT 内嵌的 Python 3.6：没有 dataclass、没有下标式类型注解。
_UNSUPPORTED_BACKENDS = {
    # 注意: 没有 "factor_rank" —— 因子排名策略渲染出的 EXECUTION_BACKEND 就是
    # matrix_native (见 app/strategy/factor_rank_render.py), 不经过这个表。
    # 它引用的 FactorRankResearchMatrixStrategy 由 qmt_shim 同名复刻提供。
    "python_history_legacy": "旧式 filter_history 策略依赖仓库的指标管线，无矩阵等价物",
    "composite": "叠加策略引用其他策略，请分别导出各子策略",
}

_ALLOWED_IMPORT_ROOTS = {"numpy"}

_UNKNOWN_STRATEGY = "未实现的策略类型"


class QmtExportError(ValueError):
    """策略无法导出为 QMT 脚本时抛出（API 层转 400）。"""


# ── 策略源码处理 ─────────────────────────────────────────────────
# 这些常量的唯一来源是 _constants(), 它已经合并了用户 override。策略源文件里
# 的同名赋值必须剥掉 —— 导出脚本里常量块在前、策略体在后, 留着源文件的赋值
# 会在 exec 时把 override 值覆盖回去, 于是设置里改的风控静默失效。
_RISK_CONSTANTS = frozenset({
    "STOP_LOSS",
    "TAKE_PROFIT",
    "EXIT_ON_PROFIT_OPEN",
    "TRAILING_STOP",
    "TRAILING_TAKE_PROFIT_ACTIVATE",
    "TRAILING_TAKE_PROFIT_DRAWDOWN",
    "MAX_HOLD_DAYS",
})


def _is_risk_constant_assign(node: ast.stmt) -> bool:
    """顶层 `NAME = ...` 且 NAME 是风控常量（含多重赋值 `A = B = 1`）。"""
    if not isinstance(node, ast.Assign):
        return False
    return all(
        isinstance(target, ast.Name) and target.id in _RISK_CONSTANTS
        for target in node.targets
    )


def _strip_module(source: str) -> str:
    """删除仓库内部 import、剥掉所有类型注解，返回可执行源码。"""
    tree = ast.parse(source)
    kept: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root not in _ALLOWED_IMPORT_ROOTS:
                continue
        elif isinstance(node, ast.Import):
            if not all(
                alias.name.split(".")[0] in _ALLOWED_IMPORT_ROOTS
                for alias in node.names
            ):
                continue
        elif _is_risk_constant_assign(node):
            continue
        kept.append(_strip_node(node))
    tree.body = kept
    return ast.unparse(tree)


class _AnnotationStripper(ast.NodeTransformer):
    """剥掉类型注解。AnnAssign 换成 Assign —— ast.unparse 的 visit_AnnAssign
    无条件遍历 node.annotation, 置 None 会 AttributeError(None._fields)。
    无值的纯注解 ``x: int`` 对 QMT 无意义, 换成 ``x = None`` 保持语句完整。
    """

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        node.returns = None
        for arg in _all_args(node.args):
            arg.annotation = None
        self.generic_visit(node)
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        return self.visit_FunctionDef(node)  # type: ignore[arg-type]

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        converted = ast.Assign(
            targets=[self.visit(node.target)],
            value=(
                self.visit(node.value) if node.value is not None
                else ast.Constant(None)
            ),
            type_comment=None,
        )
        return ast.copy_location(converted, node)


def _strip_node(node: ast.AST) -> ast.AST:
    return _AnnotationStripper().visit(node)


def _all_args(arguments: ast.arguments):
    for arg in list(arguments.posonlyargs) + list(arguments.args):
        yield arg
    if arguments.vararg is not None:
        yield arguments.vararg
    for arg in arguments.kwonlyargs:
        yield arg
    if arguments.kwarg is not None:
        yield arguments.kwarg


# ── polars_expr：把声明式信号搬到 QMT ───────────────────────────
def _effective_signal_columns(default: list[str], overrides: dict, key: str) -> list[str]:
    """用户覆盖优先 (与 backtest._effective_signals 同口径), 归一成列名。"""
    value = overrides.get(key)
    names = [str(v) for v in value if v] if isinstance(value, list) else list(default or [])
    return [
        n if n.startswith(("signal_", "csg_", "csgi_")) else "signal_" + n
        for n in names
    ]


def _signal_definitions(data_dir: Path, columns: list[str]) -> list[dict]:
    """把 signal_* / csgi_* 列名解析成仓库里的信号定义（含条件表）。

    日线信号按 (symbol, date) 逐日求值；csgi_ 盘中信号在 1 分钟轴上求值，
    语义是「当日条件的上升沿」，所以定义里带 ``edge: True``，由 QMT 侧
    signal_column 在条件组合之后取 false→true 的那根 bar。
    """
    from app.strategy import custom_signals

    loaded = custom_signals.load_all(data_dir)
    daily_by_column = {
        custom_signals.resolve_column(sig): sig
        for sig in loaded
        if sig.get("timeframe") != custom_signals.TIMEFRAME_INTRADAY
    }
    intraday_by_column = {
        custom_signals.intraday_column_name(sig["id"]): sig
        for sig in loaded
        if sig.get("timeframe") == custom_signals.TIMEFRAME_INTRADAY
    }
    missing = [
        c for c in columns
        if c not in daily_by_column and c not in intraday_by_column
    ]
    if missing:
        raise QmtExportError(
            "找不到信号定义: %s; 导出需要信号以 {id, conditions} 形式存在 "
            "user_data/custom_signals/ 下" % ", ".join(missing)
        )
    # 只留求值需要的最小字段 —— 名字是中文, 塞进 GBK 脚本无意义。
    # 右值在仓库侧是 "field:ma60" / "20" 这类字符串, 这里解析成
    # ('field', 'ma60') / ('const', 20.0), QMT 侧不必再带一份解析器。
    parsed: list[dict] = []
    for column in columns:
        intraday = column in intraday_by_column
        sig = intraday_by_column[column] if intraday else daily_by_column[column]
        conditions = []
        for cond in sig["conditions"]:
            left = cond["left"]
            if not intraday and left in custom_signals._string_ext_fields():
                raise QmtExportError(
                    "信号 %s 引用了字符串扩展字段 %s, QMT 侧没有该数据"
                    % (sig["id"], left)
                )
            if intraday:
                kind, value = custom_signals._parse_right_intraday(cond["right"])
            else:
                kind, value = custom_signals._parse_right(cond["right"])
            op = cond["op"]
            if op in ("cross_up", "cross_down"):
                # 上穿 = 当前满足 且 上一根不满足; 拆成两条 AND 条件。
                conditions.append({
                    "left": left, "op": ">" if op == "cross_up" else "<",
                    "right": (kind, value), "leftDays": 0, "rightDays": 0,
                })
                conditions.append({
                    "left": left, "op": "<=" if op == "cross_up" else ">=",
                    "right": (kind, value), "leftDays": 1, "rightDays": 1,
                })
                continue
            conditions.append({
                "left": left,
                "op": op,
                "right": (kind, value),
                "leftDays": int(cond.get("leftDays") or 0),
                "rightDays": int(cond.get("rightDays") or 0),
            })
        parsed.append({
            "id": sig["id"],
            "conditions": conditions,
            "edge": intraday,
        })
    return parsed

def _minute_filter_equivalence_error(strategy, params: dict, entry_columns: list[str]) -> str | None:
    """证明 filter_minute_history() 的入场等价于「声明盘中信号的 OR」。

    QMT 导出不运行这个函数，只按 ENTRY_SIGNALS 的 csgi_ 信号在 1 分钟 K 上
    重算。函数里若夹带了价格/量比等自算条件，导出后会买得比回测多。
    这里用合成分钟帧truth-table 验证：每个标的只在该标的任一信号为真时出现。
    """
    fn = getattr(strategy, "filter_minute_history_fn", None)
    if fn is None:
        return None
    from app.strategy.intraday_features import INTRADAY_FEATURES

    scoring = strategy.meta.get("scoring") or {}
    unknown = sorted(set(map(str, scoring)) - set(INTRADAY_FEATURES))
    if unknown:
        return (
            "META.scoring 引用了分钟帧没有的字段: " + ", ".join(unknown)
            + "; QMT 侧只有盘中特征列, 评分会算不出来"
        )
    import polars as pl

    if not entry_columns:
        return "分钟策略必须在 ENTRY_SIGNALS 声明 csgi_ 盘中信号"
    if len(entry_columns) > 6:
        return "ENTRY_SIGNALS 超过 6 个盘中信号，导出真值表校验成本过高"
    rows = 1 << len(entry_columns)
    symbols = ["S%02d" % index for index in range(rows)]
    data: dict[str, list] = {
        "symbol": [], "datetime": [], "date": [],
        "open": [], "high": [], "low": [], "close": [], "volume": [], "amount": [],
    }
    for column in entry_columns:
        data[column] = []
    import datetime as dt

    base = dt.datetime(2026, 1, 5, 10, 0)
    for index, symbol in enumerate(symbols):
        for offset in (0, 1):
            data["symbol"].append(symbol)
            data["datetime"].append(base + dt.timedelta(minutes=offset))
            data["date"].append(base.date())
            data["open"].append(10.0)
            data["high"].append(10.1)
            data["low"].append(9.9)
            data["close"].append(10.0)
            data["volume"].append(100.0)
            data["amount"].append(100000.0)
            for bit, column in enumerate(entry_columns):
                # 第一根全 False, 第二根按真值表置位 —— 模拟「最后一根触发」。
                data[column].append(bool(offset and (index >> bit) & 1))
    frame = pl.DataFrame(data)
    try:
        out = fn(frame, params)
    except Exception as exc:  # noqa: BLE001 — 求值失败即无法证明
        return "filter_minute_history() 在导出校验时无法求值: %s" % exc
    if not isinstance(out, pl.DataFrame) or "symbol" not in out.columns:
        return "filter_minute_history() 必须返回含 symbol 列的 DataFrame"
    missing_columns = [name for name in ("close", "last_datetime") if name not in out.columns]
    if missing_columns:
        return (
            "filter_minute_history() 返回值缺少列 " + ", ".join(missing_columns)
            + " (分钟回测按触发分钟收盘价入场, 用 last_datetime 记录触发时间)"
        )
    actual = set(str(value) for value in out["symbol"].to_list())
    expected = {symbol for index, symbol in enumerate(symbols) if index}
    if actual != expected:
        extra = sorted(actual - expected)
        missing = sorted(expected - actual)
        detail = []
        if extra:
            detail.append("多出 %d 只（函数里有信号之外的条件）" % len(extra))
        if missing:
            detail.append("漏掉 %d 只（信号没有被正确使用）" % len(missing))
        return (
            "filter_minute_history() 与 ENTRY_SIGNALS 的 OR 不一致: "
            + "，".join(detail)
            + "。导出只按声明的盘中信号下单，会与回测不同"
        )
    return None

def _filter_equivalence_error(strategy, params: dict, entry_columns: list[str]) -> str | None:
    """证明策略的 ``filter()`` 等价于「声明入场信号的 OR」，否则返回错误。

    导出会丢掉 filter()（QMT 没有 polars），只按信号声明下买单。若 filter()
    还夹带了信号之外的收窄（例如再要求 close > ma20），导出后买得比回测多 ——
    静默失真。这里穷举真值表证明等价，而不是凭肉眼看代码。

    调用 filter() 时必须给一个「信号列齐全」的帧: 真实运行期信号列都在，
    只喂空帧会让策略走 `if 列不存在: return pl.lit(True)` 的兜底分支，
    恰好掩盖掉导出后放宽的问题。
    """
    if strategy.filter_fn is None:
        return None
    import polars as pl

    from app.strategy import custom_signals

    columns = sorted(set(entry_columns))
    if not columns:
        return (
            "polars_expr 策略的入场全靠 filter() 表达式，而 QMT 导出只重算"
            " ENTRY_SIGNALS 声明的信号; 请把入场条件写成已注册信号并列入 "
            "ENTRY_SIGNALS，或改用 matrix_native 后端"
        )
    if len(columns) > 8:
        return "ENTRY_SIGNALS 超过 8 个信号，导出真值表校验成本过高"

    other = sorted(custom_signals.allowed_fields())
    rows = 1 << len(columns)
    frame_data: dict[str, list] = {c: [False] * rows for c in columns}
    for index in range(rows):
        for bit, column in enumerate(columns):
            frame_data[column][index] = bool(index >> bit & 1)
    for name in other:
        if name not in frame_data:
            frame_data[name] = [None] * rows
    frame = pl.DataFrame(frame_data, strict=False)

    try:
        expr = strategy.filter_fn(frame, params)
    except Exception as exc:  # noqa: BLE001 — 求值失败即无法证明
        return "filter() 在导出校验时无法求值: %s" % exc
    if expr is None:
        return None
    roots = set(expr.meta.root_names())
    extra = sorted(roots - set(columns))
    if extra:
        return (
            "filter() 还引用了信号之外的列: " + ", ".join(extra)
            + "; 这些列在 QMT 侧无定义, 导出会丢掉该条件导致买得比回测多"
        )
    actual = frame.select(expr.fill_null(False).cast(pl.Boolean).alias("_f"))["_f"]
    expected = frame.select(
        pl.any_horizontal([pl.col(c) for c in columns]).alias("_e")
    )["_e"]
    if not actual.equals(expected):
        return (
            "filter() 的筛选结果与 ENTRY_SIGNALS 的 OR 不一致: 导出只按信号下单, "
            "会与回测结果不同。请让 filter() 只返回声明信号的组合"
        )
    return None


# ── 驱动层模板 ───────────────────────────────────────────────────
_DRIVER = '''

# ══════════════════════════════════════════════════════════════════
# 以下是 QMT 驱动层，不需要修改
# ══════════════════════════════════════════════════════════════════
_BAR_FIELDS = ["open", "high", "low", "close", "volume", "amount", "preClose"]
_INSTRUMENT_CACHE = {}


def _xt(name, *args, **kwargs):
    """优先走 xtquant 原生接口。

    ContextInfo 在部分客户端是 pybind11 绑定 (python/_PyContextInfo.py), 它的
    返回值转不成 Python 对象 —— get_market_data_ex 会报 "Unable to convert
    function return value to a Python type"; 原生接口返回纯 dict, 一定可用。
    拿不到 (没有 xtquant / 服务没开) 时返回 None, 由调用方退回 ContextInfo。
    """
    if xtdata is None:
        return None
    func = getattr(xtdata, name, None)
    if func is None:
        return None
    try:
        return func(*args, **kwargs)
    except Exception as exc:
        warned = globals().setdefault("_XT_FAILED", set())
        if name not in warned:
            warned.add(name)
            print("[qmt-export] xtquant.%s 调用失败, 回退 ContextInfo: %s"
                  % (name, exc))
        return None


# ── 股票池 ────────────────────────────────────────────────────────
def _sector_codes(C, sector):
    codes = _xt("get_stock_list_in_sector", sector)
    if codes is None:
        codes = C.get_stock_list_in_sector(sector)
    return list(codes or [])


def _tradable_codes(C):
    pool = CONFIG["universe"]
    if pool in ("沪深A股", "沪深京A股"):
        codes = _sector_codes(C, "沪深A股")
        if pool == "沪深京A股":
            codes += _sector_codes(C, "京市A股")
    else:
        codes = _sector_codes(C, pool)
    # 剔除可转债 / 逆回购：它们混在A股板块里但语义完全不同
    result = []
    for code in codes:
        code_id = code.split(".")[0]
        if code_id.startswith(("11", "13", "204", "131")):
            continue
        result.append(code)
    if not result:
        # 板块名不存在时 QMT 返回空列表而不报错 —— 空跑比报错更难查
        print("ERROR: 股票池 %r 取到 0 只标的, 请核对 QMT 板块名称"
              % pool)
    return result


def _instrument_detail(C, code):
    """取合约信息。xtquant 原生接口只有一个参数, 没有 iscomplete 的版本差异。"""
    detail = _xt("get_instrument_detail", code)
    if detail:
        return detail
    getter = (getattr(C, "get_instrument_detail", None)
              or getattr(C, "get_instrumentdetail", None))
    if getter is None:
        return {}
    try:
        return getter(code, True) or {}
    except TypeError:
        # 老版本客户端的签名是 get_instrument_detail(stockcode)
        return getter(code) or {}

def _shares(C, code, detail):
    """流通股本 / 总股本。

    先用合约信息里的字段 —— 那是本地数据, 零网络访问; 低等级客户端的字段名
    可能是 FloatVolumn / TotalVolumn。字段缺失时才退到 ContextInfo 的
    get_last_volume / get_total_share, 那两个要问行情服务器, 可能被 QMT
    的网络访问策略拦下。
    """
    float_volume = float(detail.get("FloatVolume")
                          or detail.get("FloatVolumn") or 0.0)
    total_volume = float(detail.get("TotalVolume")
                          or detail.get("TotalVolumn") or 0.0)
    if float_volume and total_volume:
        return float_volume, total_volume
    if hasattr(C, "get_last_volume") and hasattr(C, "get_total_share"):
        try:
            float_volume = float(C.get_last_volume(code) or 0.0) or float_volume
            total_volume = float(C.get_total_share(code) or 0.0) or total_volume
        except (TypeError, ValueError):
            pass
    return float_volume, total_volume

def _stock_meta(C, codes):
    """名称 / 流通股本 / 总股本，逐标的缓存。"""
    names = []
    float_shares = []
    total_shares = []
    for code in codes:
        row = _INSTRUMENT_CACHE.get(code)
        if row is None:
            detail = _instrument_detail(C, code)
            float_volume, total_volume = _shares(C, code, detail)
            row = (str(detail.get("InstrumentName") or ""),
                   float_volume, total_volume)
            _INSTRUMENT_CACHE[code] = row
        names.append(row[0])
        float_shares.append(row[1])
        total_shares.append(row[2])
    return names, float_shares, total_shares


# ── 取数 ──────────────────────────────────────────────────────────
def _fetch(C, codes, count, end_time, adjust):
    """取日线。优先走 xtquant 原生接口 (见 _xt 的说明)。

    ContextInfo 版只在原生接口不可用时兜底, 且不订阅 (subscribe=False):
    订阅会向行情服务器发起连接, 「Python 进程访问了网络地址」会被 QMT
    直接中止策略; 订阅数量还有上限 (日线约 300 只), 全市场订阅不完。
    """
    data = _xt("get_market_data_ex", _BAR_FIELDS, codes, period="1d",
               end_time=end_time, count=count, dividend_type=adjust,
               fill_data=False)
    if data is not None:
        return data
    return C.get_market_data_ex(_BAR_FIELDS, codes, period="1d",
                                end_time=end_time, count=count,
                                dividend_type=adjust, fill_data=False,
                                subscribe=False)


def _panel(raw, codes, field):
    """dict[code -> DataFrame] → (T, N) 矩阵，行轴取并集，停牌日留 NaN。"""
    import pandas as pd

    series = {}
    for code in codes:
        frame = raw.get(code)
        if frame is None or len(frame) == 0 or field not in frame.columns:
            continue
        series[code] = frame[field].astype(float)
    if not series:
        return None, None
    frame = pd.DataFrame({code: series[code] for code in codes if code in series})
    return frame.values.astype(np.float32), [code for code in codes if code in series]


def _build_market(C, codes, count, end_time):
    """取全市场日线，拼成 MarketDataMatrix。"""
    adjusted = _fetch(C, codes, count, end_time, "front_ratio")
    raw_quote = _fetch(C, codes, count, end_time, "none")
    if not adjusted or not raw_quote:
        return None

    open_, symbols = _panel(adjusted, codes, "open")
    close, _ = _panel(adjusted, symbols, "close")
    if open_ is None or close is None:
        return None
    high, _ = _panel(adjusted, symbols, "high")
    low, _ = _panel(adjusted, symbols, "low")
    volume, _ = _panel(adjusted, symbols, "volume")
    raw_close, raw_symbols = _panel(raw_quote, symbols, "close")
    import pandas as pd

    frame = pd.DataFrame(adjusted[symbols[0]]).index
    for code in symbols[1:]:
        frame = frame.union(pd.DataFrame(adjusted[code]).index)
    for code in raw_symbols:
        frame = frame.union(pd.DataFrame(raw_quote[code]).index)
    frame = frame.sort_values()

    def align(raw, field):
        result = np.full((len(frame), len(symbols)), np.nan, dtype=np.float32)
        for column, code in enumerate(symbols):
            data = raw.get(code)
            if data is None or len(data) == 0 or field not in data.columns:
                continue
            row_index = frame.get_indexer(data.index)
            keep = row_index >= 0
            result[row_index[keep], column] = data[field].astype(float).values[keep]
        return result

    open_ = align(adjusted, "open")
    high = align(adjusted, "high")
    low = align(adjusted, "low")
    close = align(adjusted, "close")
    volume = align(adjusted, "volume")
    amount = align(adjusted, "amount")
    raw_close = align(raw_quote, "close")

    names, float_shares, total_shares = _stock_meta(C, symbols)
    float_vector = np.array(float_shares, dtype=np.float32)
    total_vector = np.array(total_shares, dtype=np.float32)

    valid = np.isfinite(close) & np.isfinite(open_) & (close > 0)
    volume = np.where(valid, volume, np.nan).astype(np.float32)

    trade_dates = []
    for stamp in frame:
        digits = "".join(ch for ch in str(stamp) if ch.isdigit())
        trade_dates.append(int(digits[:8]))

    shape = close.shape
    fields = {}
    fields["raw_close"] = raw_close.astype(np.float32)
    fields["float_shares"] = np.broadcast_to(
        float_vector, shape).astype(np.float32)
    fields["total_shares"] = np.broadcast_to(
        total_vector, shape).astype(np.float32)
    turnover = np.full(shape, np.nan, dtype=np.float32)
    with np.errstate(invalid="ignore", divide="ignore"):
        np.divide(volume * np.float32(10000.0),
                  fields["float_shares"], out=turnover,
                  where=valid & (fields["float_shares"] > 0))
    fields["turnover_rate"] = turnover
    fields["amount"] = amount.astype(np.float32)

    market = MarketDataMatrix(
        open_, high, low, close, volume, valid, None, None, fields,
        symbols, names, trade_dates,
    )
    limits = _price_limit_pct_matrix(market, trade_dates)
    limits[~valid] = np.nan
    fields["price_limit_pct"] = limits
    pre_close = align(raw_quote, "preClose")
    previous = np.full(close.shape, np.nan, dtype=np.float32)
    previous[1:] = raw_close[:-1]
    reference = np.where(np.isfinite(pre_close) & (pre_close > 0),
                         pre_close, previous).astype(np.float32)
    fields["consecutive_limit_ups"] = _consecutive_limit_ups(
        market, reference, raw_close, limits)
    market.tradable = valid
    return market


def _limit_streaks(raw_close, limits_up):
    """涨停连板数：不复权收盘 >= 交易所涨停价即封板，按连续计数。"""
    locked = (np.isfinite(raw_close) & np.isfinite(limits_up)
              & (raw_close > 0) & (raw_close >= limits_up - np.float32(0.005)))
    cumulative = np.cumsum(locked, axis=0, dtype=np.int64)
    zeroed = np.where(locked, 0, cumulative)
    base = np.maximum.accumulate(zeroed, axis=0)
    streak = (cumulative - base).astype(np.float32)
    streak[~np.isfinite(raw_close)] = np.nan
    return locked, streak


def _consecutive_limit_ups(market, pre_close, raw_close, limits):
    """与 indicators.pipeline 同口径：不复权收盘 >= 涨停价即封板。

    顺带把涨停/跌停价与连跌数落进 fields —— 信号条件表里直接引用这几个列,
    不落的话 polars 路径能算的信号在 QMT 侧会缺列。
    """
    limits_up = limit_price(pre_close, limits, up=True)
    limits_down = limit_price(pre_close, limits, up=False)
    # 与 indicators.pipeline 的判定价口径一致: 上轨 -0.005 / 下轨 +0.005 容差,
    # 信号条件里是直接拿 raw_close 和这两列比的。
    market.fields["limit_up_price"] = (limits_up - np.float32(0.005)).astype(
        np.float32)
    market.fields["limit_down_price"] = (limits_down + np.float32(0.005)).astype(
        np.float32)
    locked, streak = _limit_streaks(raw_close, limits_up)
    market.limit_up_locked = locked
    market.limit_down_locked = (
        np.isfinite(raw_close) & np.isfinite(limits_down) & (raw_close > 0)
        & (raw_close <= limits_down + np.float32(0.005)))
    market.fields["consecutive_limit_downs"] = _limit_streaks(
        raw_close, limits_down)[1]
    return streak


# ── 信号 ──────────────────────────────────────────────────────────
def _signals(market):
    """入场/出场/打分。

    两条来源共用同一套口径: 矩阵策略自带 compute_signals; 表达式策略没有
    可执行的 filter(), 入场/出场完全由 ENTRY_SIGNALS/EXIT_SIGNALS 的声明
    重算 (导出期已证明 filter() 与声明等价)。
    """
    if HAS_MATRIX_STRATEGY:
        signals = MATRIX_STRATEGY.compute_signals(market, dict(PARAMS))
        entry_mask, exit_mask = signals.entry.astype(bool), signals.exit.astype(bool)
        fallback = signals.score
        band_low = getattr(signals, "entry_price_low", None)
        band_high = getattr(signals, "entry_price_high", None)
    else:
        entry_mask = declared_signal_mask(market, SIGNAL_DEFS_ENTRY)
        exit_mask = declared_signal_mask(market, SIGNAL_DEFS_EXIT)
        fallback = np.zeros(market.shape, dtype=np.float32)
        band_low = None
        band_high = None

    basic = dict(BASIC_FILTER or {})
    if not basic.get("enabled", True):
        basic = {}
    mask = build_basic_filter_mask(market, basic) if basic else None
    if mask is None:
        mask = np.ones(market.shape, dtype=bool)
    entry = (entry_mask & mask).astype(np.uint8)
    score = build_matrix_score(
        market, entry.astype(bool), SCORING, ORDER_BY, DESCENDING,
        fallback=fallback, directions=SCORING_DIRECTIONS,
    )
    return entry, exit_mask, score, band_low, band_high


# ── 下单 ──────────────────────────────────────────────────────────
_ORDER_PREFIX = "qmt-export_"
_ORDER_OPEN = (49, 50, 55)
_ORDER_PENDING_CANCEL = (51, 52)
_ORDER_CANCELED = (53, 54)
_DIR_BUY = 48


def _account(C):
    """资金账号: 优先导出配置, 其次取 QMT 注入的全局 account
    (trading_function.md: 策略交易界面运行时 account 会被赋值为策略配置账号)。"""
    return (CONFIG.get("account_id")
            or globals().get("account", "")
            or getattr(C, "account", "") or "")


def _account_rows(C):
    account = _account(C)
    if not account:
        return []
    try:
        return get_trade_detail_data(account, "stock", "account") or []
    except Exception:
        return []


def _account_ready(C):
    """能取到账户记录才算已登录; 未登录时 get_trade_detail_data 可能返回空。"""
    return bool(_account_rows(C))


def _positions(C):
    account = _account(C)
    if not account:
        return {}
    try:
        rows = get_trade_detail_data(account, "stock", "position") or []
    except Exception:
        return {}
    result = {}
    for item in rows:
        code = "%s.%s" % (item.m_strInstrumentID, item.m_strExchangeID)
        volume = int(item.m_nCanUseVolume)
        if volume <= 0:
            continue
        result[code] = {
            "volume": volume,
            "cost": float(item.m_dOpenPrice),
        }
    return result


def _available_cash(C):
    data = _account_rows(C)
    if not data:
        return 0.0
    return float(data[0].m_dAvailable) / 100.0


def _lots(price, amount):
    """按金额折手数，取整到 100 股。"""
    if not np.isfinite(price) or price <= 0:
        return 0
    return int(amount / price / 100.0) * 100


def _order_remark(code):
    _STATE.order_seq += 1
    stamp = time.strftime("%Y%m%d%H%M%S")
    sym = str(code).split(".")[0][:6]
    return "%s%s_%s_%d" % (_ORDER_PREFIX, sym, stamp, _STATE.order_seq)


def _remark_of(rec):
    return getattr(rec, "m_strRemark", "") or ""


def _order_rows(C):
    """只认领本策略备注前缀的委托, 避免误撤手工单或其他策略单。"""
    account = _account(C)
    if not account:
        return []
    try:
        rows = get_trade_detail_data(account, "stock", "order") or []
    except Exception:
        return []
    return [rec for rec in rows if _remark_of(rec).startswith(_ORDER_PREFIX)]


def _emit_order(C, op, code, volume):
    remark = _order_remark(code)
    quick = 0 if getattr(C, "do_back_test", False) else 2
    passorder(op, 1101, _account(C), code, 14, -1, int(volume),
              CONFIG["strategy_name"], quick, remark, C)
    _STATE.submitted[remark] = {
        "code": code, "op": op, "volume": int(volume),
        "ts": time.time(), "resubmits": 0,
    }
    print("[order] %s %s %d @ rival %s" % (
        "BUY" if op == 23 else "SELL", code, int(volume), remark))
    return remark


def _buy(C, code, price, cash_left, volume=None):
    if volume is None:
        volume = _lots(price, min(CONFIG["amount"], cash_left))
    volume = int(volume)
    if volume < 100:
        return 0.0
    if not CONFIG["live_trade"]:
        print("[dry-run] BUY %s %d @ %.2f" % (code, volume, price))
    else:
        _emit_order(C, 23, code, volume)
    return volume * price


def _sell(C, code, price, volume):
    if not CONFIG["live_trade"]:
        print("[dry-run] SELL %s %d @ %.2f" % (code, volume, price))
    else:
        _emit_order(C, 24, code, volume)


def _queue_refill(code, price, volume):
    """卖单回笼资金未到账时, 把未买满的目标数量入队, 由 2s 定时器非阻塞补买。"""
    volume = int(volume)
    if volume < 100:
        return
    for item in _STATE.refill_queue:
        if item["code"] == code:
            if volume > item["volume"]:
                item["volume"] = volume
                item["price"] = price
            return
    _STATE.refill_queue.append({"code": code, "price": price, "volume": volume})


def _pending_buy(code):
    for info in _STATE.submitted.values():
        if info["op"] == 23 and info["code"] == code:
            return True
    return False


def _process_refill(C):
    if not _STATE.refill_queue:
        return
    cash_left = _available_cash(C)
    held = set(_positions(C)) | set(_STATE.band_filled)
    for code, rec in _STATE.book.items():
        if int(rec.get("volume", 0)) > 0:
            held.add(code)
    max_positions = int(CONFIG["max_positions"])
    remaining = []
    for item in _STATE.refill_queue:
        code = item["code"]
        price = float(item["price"])
        volume = int(item["volume"])
        if volume < 100 or not np.isfinite(price) or price <= 0.0:
            continue
        if _pending_buy(code):
            remaining.append(item)
            continue
        if code in held:
            continue
        if len(held) >= max_positions:
            continue
        qty = min(volume, _lots(price, cash_left))
        if qty < 100:
            remaining.append(item)
            continue
        spent = _buy(C, code, price, cash_left, volume=qty)
        if spent <= 0.0:
            remaining.append(item)
            continue
        cash_left = max(0.0, cash_left - spent)
        _STATE.held_since[code] = int(time.strftime("%Y%m%d"))
        _STATE.peak[code] = 0.0
        held.add(code)
        if volume - qty >= 100:
            remaining.append({"code": code, "price": price, "volume": volume - qty})
        print("[refill] %s 补买 %d 股" % (code, qty))
    _STATE.refill_queue = remaining


def _clear_refill_on_sell_exhausted():
    if _STATE.refill_queue:
        print("[refill] 卖单撤重挂用尽, 放弃待补买计划: %s" % _STATE.refill_queue)
        _STATE.refill_queue = []


def _sweep_orders(C):
    """超时撤单 + 撤单剩余量重报(带次数上限), 2s 定时器调用。"""
    if not CONFIG["live_trade"] or not _STATE.submitted:
        return
    account = _account(C)
    if not account:
        return
    by_remark = {}
    for rec in _order_rows(C):
        by_remark[_remark_of(rec)] = rec
    ttl = float(CONFIG.get("order_ttl_sec", 30))
    cap = int(CONFIG.get("resubmit_limit", 5))
    now_ts = time.time()
    for remark in list(_STATE.submitted.keys()):
        info = _STATE.submitted[remark]
        rec = by_remark.get(remark)
        if rec is None:
            if now_ts - info["ts"] > max(ttl * 3.0, 120.0):
                _STATE.submitted.pop(remark, None)
            continue
        status = int(getattr(rec, "m_nOrderStatus", 0) or 0)
        if status in _ORDER_OPEN:
            sysid = getattr(rec, "m_strOrderSysID", "") or ""
            if sysid and sysid not in _STATE.cancel_requested and now_ts - info["ts"] > ttl:
                _STATE.cancel_requested.add(sysid)
                cancel(sysid, account, "stock", C)
                print("[order] 超时撤单 %s %s 已挂 %.0f 秒" % (
                    sysid, info["code"], now_ts - info["ts"]))
            continue
        if status in _ORDER_PENDING_CANCEL:
            continue
        if status in _ORDER_CANCELED:
            filled = int(getattr(rec, "m_nVolumeTraded", 0) or 0)
            original = int(getattr(rec, "m_nVolumeTotalOriginal", 0) or 0)
            if original <= 0:
                original = info["volume"]
            remain = original - filled
            _STATE.submitted.pop(remark, None)
            if remain < 100:
                continue
            key = (info["code"], info["op"])
            used = int(_STATE.resubmit_tally.get(key, 0))
            if info["resubmits"] >= cap or used >= cap:
                if info["op"] == 24:
                    _clear_refill_on_sell_exhausted()
                print("[order] %s %s 撤单重报达到上限 %d, 放弃" % (
                    info["code"], "SELL" if info["op"] == 24 else "BUY", cap))
                continue
            _STATE.resubmit_tally[key] = used + 1
            new_remark = _emit_order(C, info["op"], info["code"], remain)
            _STATE.submitted[new_remark]["resubmits"] = info["resubmits"] + 1
            print("[order] 撤单剩余 %d 股重报 %s" % (remain, new_remark))
            continue
        # 已成(56)/废单(57)等终态: 停止跟踪
        _STATE.submitted.pop(remark, None)


def _ranked_entries(C, market, entry_row, score_row):
    """按分数降序返回候选代码。"""
    candidates = []
    for column in range(market.shape[1]):
        if not entry_row[column]:
            continue
        candidates.append((float(score_row[column]), market.symbols[column]))
    candidates.sort(key=lambda item: -item[0])
    return [code for _, code in candidates]


def _held_bars(market, code, today):
    """持仓已过几个交易日；建仓日未知 (重启后旧仓) 返回 None。"""
    since = _STATE.held_since.get(code)
    if since is None:
        return None
    try:
        return market.trading_dates.index(today) - market.trading_dates.index(since)
    except ValueError:
        return None


def _exit_holds(market, exit_row, last_row, positions, today, open_row=None):
    """返回需要卖出的代码 → 原因。"""
    reasons = {}
    for code, info in positions.items():
        if code in market.symbols:
            column = market.symbols.index(code)
            if exit_row[column]:
                reasons[code] = "signal"
                continue
            price = float(last_row[column])
            if np.isfinite(price) and info["cost"] > 0:
                pnl = price / info["cost"] - 1.0
                if EXIT_ON_PROFIT_OPEN and open_row is not None:
                    op = float(open_row[column])
                    if np.isfinite(op) and op > 0 and op > info["cost"]:
                        reasons[code] = "take-profit-open"
                        continue
                # 止损符号不统一: 种子策略写 -0.05, 策略设置界面存 abs(v)/100 = 0.05。
                # 回测 (backtest/engine.py:981) 用的是 -abs(stop_loss_pct), 这里同口径,
                # 否则用户在设置里填 5% 会让每只票一建仓就「止损」。
                if STOP_LOSS is not None and pnl <= -abs(float(STOP_LOSS)):
                    reasons[code] = "stop-loss"
                    continue
                # 止盈 / 移动止损 / 回撤止盈: 回测 (app/backtest/strategy.py) 全都支持,
                # 导出脚本此前一个都没有, 于是回测按止盈离场、实盘却一直持有到信号。
                # 下面三项与回测的判定顺序一致: 固定止盈 → 移动止损 → 回撤止盈。
                if TAKE_PROFIT is not None and pnl >= float(TAKE_PROFIT):
                    reasons[code] = "take-profit"
                    continue
                peak = _STATE.peak.get(code)
                if peak is None or pnl > peak:
                    peak = pnl
                    _STATE.peak[code] = peak
                if TRAILING_STOP is not None and peak - pnl >= float(TRAILING_STOP):
                    reasons[code] = "trailing-stop"
                    continue
                if (
                    TRAILING_TAKE_PROFIT_ACTIVATE is not None
                    and TRAILING_TAKE_PROFIT_DRAWDOWN is not None
                    and peak >= float(TRAILING_TAKE_PROFIT_ACTIVATE)
                    and peak - pnl >= float(TRAILING_TAKE_PROFIT_DRAWDOWN)
                ):
                    reasons[code] = "trailing-take-profit"
                    continue
        if MAX_HOLD_DAYS is not None:
            held = _held_bars(market, code, today)
            # 建仓日未知时宁可不卖：无脑清仓比漏卖一个止盈更糟
            if held is not None and held >= int(MAX_HOLD_DAYS):
                reasons[code] = "max-hold"
    return reasons


def _entry_band(low_row, high_row, column):
    """该格入场价格区间 (低, 高); 双侧都无效返回 None (无区间条件)。"""
    low = float(low_row[column]) if low_row is not None else np.nan
    high = float(high_row[column]) if high_row is not None else np.nan
    low_ok = np.isfinite(low) and low > 0
    high_ok = np.isfinite(high) and high > 0
    if not low_ok and not high_ok:
        return None
    return (low if low_ok else None, high if high_ok else None)

def _scan_entry_band(bars, low, high):
    """按分钟 K 扫描入场价格区间, 返回首次触达价; 未触达返回 None。

    与仓库回测同口径: 开盘在区间内按开盘价; 低开等上触下沿按 low;
    高开等回落上沿按 high; 全天未触达不买, 不回退收盘价。
    """
    if bars is None or len(bars) == 0:
        return None
    has_low = low is not None and np.isfinite(low) and low > 0
    has_high = high is not None and np.isfinite(high) and high > 0
    if not has_low and not has_high:
        return None
    if has_low and has_high and low > high:
        return None
    for row in range(len(bars)):
        open_price = float(bars[row, 0])
        if not (0 < open_price < np.inf):
            continue
        raw_high = float(bars[row, 1])
        raw_low = float(bars[row, 2])
        bar_high = raw_high if np.isfinite(raw_high) else open_price
        bar_low = raw_low if np.isfinite(raw_low) else open_price
        if has_low and open_price < low:
            if bar_high >= low:
                return float(low)
            continue
        if has_high and open_price > high:
            if bar_low <= high:
                return float(high)
            continue
        return open_price
    return None

def _minute_bars_from_frame(frame, day):
    """当日 1 分钟 K → (N, 3) open/high/low; 无数据返回 None。"""
    if frame is None or len(frame) == 0:
        return None
    import pandas as pd
    try:
        frame = pd.DataFrame(frame)
        keep = frame.index.strftime("%Y%m%d") == str(day)
        frame = frame[keep]
    except (AttributeError, TypeError):
        return None
    if len(frame) == 0:
        return None
    if not all(name in frame.columns for name in ("open", "high", "low")):
        return None
    return np.column_stack([
        frame[name].astype(float).values for name in ("open", "high", "low")
    ])

def _minute_code_bars(C, code, day, end_time):
    raw = _fetch_minute(C, [code], 240, end_time)
    if not raw:
        return None
    return _minute_bars_from_frame(raw.get(code), day)

def _trade(C, market, entry_row, exit_row, last_row, today, open_row=None,
           entry_price_low=None, entry_price_high=None, exec_date=None,
           minute_end=""):
    if CONFIG["live_trade"] and not _account_ready(C):
        print("[guard] 未取到账户数据(可能尚未登录), 跳过本轮调仓")
        return
    positions = _positions(C)
    held = set(positions)
    cash_left = _available_cash(C)

    for code, reason in _exit_holds(
            market, exit_row, last_row, positions, today, open_row=open_row).items():
        column = market.symbols.index(code)
        price = float(last_row[column])
        if reason == "take-profit-open" and open_row is not None:
            price = float(open_row[column])
        if not np.isfinite(price):
            continue
        _sell(C, code, price, positions[code]["volume"])
        _STATE.held_since.pop(code, None)
        _STATE.peak.pop(code, None)
        held.discard(code)

    slots = int(CONFIG["max_positions"]) - len(held)
    if slots <= 0:
        return
    live = not bool(getattr(C, "do_back_test", False))
    for code in _ranked_entries(C, market, entry_row, last_row):
        if slots <= 0:
            break
        column = market.symbols.index(code)
        band = _entry_band(entry_price_low, entry_price_high, column)
        if band is not None:
            if live:
                # 盘中区间触发: 先挂起占位, 由每分钟定时器扫描当日 1 分钟 K,
                # 未触及全天不买 (不回退收盘价)。
                _STATE.band_pending.append(
                    {"code": code, "low": band[0], "high": band[1]})
                slots -= 1
                continue
            bars = _minute_code_bars(
                C, code, exec_date if exec_date is not None else today,
                minute_end)
            price = _scan_entry_band(bars, band[0], band[1])
            if price is None:
                continue
        else:
            price = float(last_row[column])
        if not np.isfinite(price):
            continue
        want = _lots(price, float(CONFIG["amount"]))
        spent = _buy(C, code, price, cash_left)
        bought = 0
        if spent > 0:
            if np.isfinite(price) and price > 0:
                bought = int(round(spent / price / 100.0)) * 100
            _STATE.held_since[code] = today
            # 建仓当日的浮盈从 0 起算, 不能继承上一轮持仓的峰值
            _STATE.peak[code] = 0.0
            cash_left -= spent
            slots -= 1
        if live and CONFIG["live_trade"]:
            remaining = want - bought
            if remaining >= 100:
                # 卖单回笼资金未到账或资金不足: 剩余量入非阻塞补买队列,
                # 不阻塞后续标的, 由 2s 定时器在资金可用后补买。
                _queue_refill(code, price, remaining)
                if bought <= 0:
                    slots -= 1


def _live_price_row(C, market):
    """实盘判断止损用的最新分笔价；取不到就退回昨收。

    只取持仓标的 —— 对全市场几千只调 get_full_tick 会让客户端向行情服务器
    请求全推, 触发 QMT 的网络访问拦截。买入价由 passorder 的 prType=14
    (对手价) 交给客户端, 这里的价格只用于判断止损与信号, 用昨收即可。
    """
    row = np.array(market.close[-1], dtype=np.float64, copy=True)
    held = [code for code in _positions(C) if code in market.symbols]
    if not held:
        return row
    ticks = _xt("get_full_tick", held)
    if ticks is None:
        try:
            ticks = C.get_full_tick(held)
        except Exception:
            return row
    for column, code in enumerate(market.symbols):
        if code not in held:
            continue
        tick = ticks.get(code) or {}
        price = tick.get("lastPrice")
        if price and float(price) > 0:
            row[column] = float(price)
    return row


# ── QMT 入口 ──────────────────────────────────────────────────────
# 注意: 状态必须放模块级对象, ContextInfo 的属性在每根 bar 结束时会回滚到
# 该 bar 开始前的深拷贝 (见 qmt-docs/user_attention.md 与
# question_answer.md「ContextInfo 逐 k 线保存的机制」)。挂在 C 上的缓存
# 会在下一个回调里变成 None, 回测预计算的整张面板会被静默丢弃。
class _State(object):
    def __init__(self):
        self.codes = []
        self.market = None
        self.entry = None
        self.exit = None
        self.last_date = None
        self.held_since = {}
        # 持仓期内的最大浮盈 (每只票一个), 移动止损与回撤止盈都按它算回撤
        self.peak = {}
        # 分钟回测: 当日已累积的 1 分钟 K (code -> DataFrame) 与所属交易日
        self.minute_raw = {}
        self.minute_date = None
        # 昨收缓存: 盘中每分钟都要当涨跌幅基准, 按 end_time 失效
        self.prev_close = {}
        self.prev_close_key = None
        # 分钟模式: 当日信号 → 次日待执行 (回测/实盘同口径 open_t+1)
        self.pending_buy = set()
        self.pending_sell = set()
        self.minute_exec_date = None
        # 矩阵策略盘中入场价格区间 (entry_price_low/high)
        self.band_low = None
        self.band_high = None
        self.band_pending = []
        self.band_filled = set()
        self.band_date = None
        # 实盘工程护栏: 委托跟踪 / 补买队列 / 成交账本 / 当日幂等
        self.boot_at = ""
        self.submitted = {}
        self.cancel_requested = set()
        self.resubmit_tally = {}
        self.order_seq = 0
        self.refill_queue = []
        self.book = {}
        self.seen_trades = set()
        self.last_open_date = None
        self.catchup_flag = False
        self.catchup_next_ts = 0.0
        self.snapshot_date = None
        self.kv_warned = False

_STATE = _State()


def _kv_base():
    tag = str(CONFIG.get("strategy_id") or "qmt-export")
    acct = str(CONFIG.get("account_id") or "default")
    return "qmt-export_%s_stock_%s" % (tag[:24], acct)


def _load_kv(key):
    try:
        raw, rc, err_txt = get_py_key(key)
        if rc != 0:
            print("[kv] 读取失败 %s errid=%s %s" % (key, rc, err_txt))
            return None
        return raw
    except Exception as exc:
        print("[kv] 读取异常 %s: %s" % (key, exc))
        return None


def _save_kv(key, value):
    try:
        rc, err_txt = save_py_key(key, value)
        if rc != 0:
            print("[kv] 写入失败 %s errid=%s %s" % (key, rc, err_txt))
            return False
        return True
    except Exception as exc:
        print("[kv] 写入异常 %s: %s" % (key, exc))
        return False


def _load_guard():
    raw = _load_kv(_kv_base() + "_OPEN")
    if raw:
        _STATE.last_open_date = str(raw).strip() or None
        print("[guard] 恢复当日调仓标记: %s" % _STATE.last_open_date)


def _commit_guard(day):
    if _save_kv(_kv_base() + "_OPEN", day):
        _STATE.last_open_date = day


def _load_book():
    raw = _load_kv(_kv_base())
    if not raw:
        _STATE.book = {}
        return
    try:
        parsed = json.loads(raw)
    except Exception:
        print("[book] 账本内容不是合法 JSON, 按空账本处理")
        _STATE.book = {}
        return
    book = {}
    if isinstance(parsed, dict):
        for code, rec in parsed.items():
            try:
                qty = int(rec.get("volume", 0))
            except Exception:
                qty = 0
            if qty > 0:
                book[str(code)] = {"volume": qty}
    _STATE.book = book
    print("[book] 恢复策略账本: %s" % _STATE.book)


def _save_book():
    try:
        encoded = json.dumps(_STATE.book, separators=(",", ":"))
    except Exception:
        return
    _save_kv(_kv_base(), encoded)


def _reconcile_on_boot(C):
    """启动对账: 先查 ACCOUNT 确认已登录, 防止未登录空持仓把账本清空。"""
    if getattr(C, "do_back_test", False):
        return
    if not _account_ready(C):
        print("[book] 未取到账户记录(可能尚未登录), 跳过启动对账以保护账本")
        return
    account = _account(C)
    actual = {}
    try:
        rows = get_trade_detail_data(account, "stock", "position") or []
    except Exception:
        rows = []
    for rec in rows:
        code = "%s.%s" % (
            getattr(rec, "m_strInstrumentID", ""),
            getattr(rec, "m_strExchangeID", ""))
        qty = int(getattr(rec, "m_nVolume", 0) or 0)
        if qty > 0:
            actual[code] = qty
    for code in list(_STATE.book.keys()):
        held = int(_STATE.book[code].get("volume", 0))
        if code not in actual or actual[code] <= 0:
            print("[book] 柜台已无 %s, 移出策略账本" % code)
            _STATE.book.pop(code, None)
        elif held > actual[code]:
            print("[book] %s 账本量 %d 高于柜台 %d, 收敛" % (code, held, actual[code]))
            _STATE.book[code]["volume"] = actual[code]
    _save_book()
    print("[book] 启动对账完成: %s" % _STATE.book)


def _cancel_stale_on_boot(C):
    """启动时撤销上次运行遗留的挂单(只撤本策略备注前缀的委托)。"""
    if not CONFIG["live_trade"] or getattr(C, "do_back_test", False):
        return
    boot = _STATE.boot_at or ""
    account = _account(C)
    if not account:
        return
    for rec in _order_rows(C):
        status = int(getattr(rec, "m_nOrderStatus", 0) or 0)
        if status not in _ORDER_OPEN:
            continue
        stamp = ((getattr(rec, "m_strInsertDate", "") or "")
                 + (getattr(rec, "m_strInsertTime", "") or ""))
        if boot and stamp >= boot:
            continue
        sysid = getattr(rec, "m_strOrderSysID", "") or ""
        if sysid:
            cancel(sysid, account, "stock", C)
            print("[guard] 撤销遗留委托 %s %s" % (sysid, stamp))


def _claim_deal(dealInfo):
    """认领本策略成交: 备注前缀 + 启动前过滤 + 成交号去重, 写入账本。"""
    remark = getattr(dealInfo, "m_strRemark", "") or ""
    if not remark.startswith(_ORDER_PREFIX):
        return
    boot = _STATE.boot_at or ""
    evt_stamp = ((getattr(dealInfo, "m_strTradeDate", "") or "")
                 + (getattr(dealInfo, "m_strTradeTime", "") or ""))
    if boot and evt_stamp and evt_stamp < boot:
        return
    qty = int(getattr(dealInfo, "m_nVolume", 0) or 0)
    if qty <= 0:
        return
    exec_id = getattr(dealInfo, "m_strTradeID", "") or ""
    if exec_id and exec_id in _STATE.seen_trades:
        return
    if exec_id:
        _STATE.seen_trades.add(exec_id)
    code = "%s.%s" % (
        getattr(dealInfo, "m_strInstrumentID", ""),
        getattr(dealInfo, "m_strExchangeID", ""))
    buy = int(getattr(dealInfo, "m_nOffsetFlag", 0) or 0) == _DIR_BUY
    prev = int(_STATE.book.get(code, {}).get("volume", 0))
    nxt = prev + qty if buy else prev - qty
    if nxt <= 0:
        _STATE.book.pop(code, None)
    else:
        _STATE.book[code] = {"volume": nxt}
    if buy:
        if nxt > 0 and code not in _STATE.held_since:
            _STATE.held_since[code] = int(time.strftime("%Y%m%d"))
            _STATE.peak.setdefault(code, 0.0)
    elif nxt <= 0:
        _STATE.held_since.pop(code, None)
        _STATE.peak.pop(code, None)
    print("[deal] %s %s %d -> %d" % (
        "BUY" if buy else "SELL", code, qty, max(nxt, 0)))
    _save_book()


def deal_callback(C, dealInfo):
    """QMT 成交回报入口; 回测不触发。"""
    if getattr(C, "do_back_test", False):
        return
    _claim_deal(dealInfo)


def _on_monitor(C):
    """2s 定时器: 盘中补跑/撤单超时/撤单重报/资金回笼补买/收盘清队列。"""
    if getattr(C, "do_back_test", False):
        return
    if not CONFIG["live_trade"]:
        return
    import datetime as dt
    now = dt.datetime.now()
    today = time.strftime("%Y%m%d")
    minutes = now.hour * 60 + now.minute
    if minutes >= 15 * 60 + 5:
        if _STATE.snapshot_date != today:
            _STATE.snapshot_date = today
            print("[close] %s 收盘快照: 可用资金 %.2f 可卖持仓=%s 账本=%s" % (
                today, _available_cash(C), sorted(_positions(C)), _STATE.book))
            _STATE.refill_queue = []
            _STATE.submitted = {}
            _STATE.cancel_requested = set()
        return
    if not _in_session(now):
        return
    if not _account_ready(C):
        return
    if _STATE.catchup_flag:
        now_ts = time.time()
        if now_ts >= _STATE.catchup_next_ts:
            _STATE.catchup_next_ts = now_ts + 60.0
            _on_open(C)
    _sweep_orders(C)
    _process_refill(C)


def init(C):
    """init 里禁止取板块与行情 (qmt-docs: 只能拿本地数据, 板块函数不可用)。"""
    if C.do_back_test:
        return
    import datetime as dt
    _STATE.boot_at = time.strftime("%Y%m%d%H%M%S")
    if CONFIG["live_trade"]:
        _load_book()
        _reconcile_on_boot(C)
        _load_guard()
        _cancel_stale_on_boot(C)
    if MINUTE_MODE:
        # 分钟模式: 实盘每 1 分钟重算一次当日分钟特征并择机下单。
        # 用新版 schedule_run (run_time 已是旧接口, qmt-lint 会拦);
        # 起始时间取今日 09:31, 已过点会立即触发第一根再按分钟重复。
        C.schedule_run(_on_minute, time.strftime("%Y%m%d") + "093100",
                       -1, dt.timedelta(minutes=1), "qmt-minute")
        C.schedule_run(_on_monitor, time.strftime("%Y%m%d") + "093100",
                       -1, dt.timedelta(seconds=2), "qmt-monitor")
        return
    # CONFIG["trade_time"] 是 strftime 模板, schedule_run 需要具体日期串
    # (yyyymmddHHMMSS) 或 datetime; 直接传模板会 strptime 失败。
    time_point = time.strftime(CONFIG["trade_time"])
    # 每日一次: interval=1 天 + repeat_times=-1 (不限次数)
    C.schedule_run(_on_open, time_point, -1,
                   dt.timedelta(days=1), "qmt-export")
    C.schedule_run(_on_monitor, time.strftime("%Y%m%d") + "093200",
                   -1, dt.timedelta(seconds=2), "qmt-monitor")
    if HAS_MATRIX_STRATEGY:
        # 盘中价格区间触发: 每分钟检查昨夜信号行上的 entry_price_low/high。
        # 没有待触发单时回调立刻返回, 不发行情请求。
        C.schedule_run(_on_entry_band, time.strftime("%Y%m%d") + "093200",
                       -1, dt.timedelta(minutes=1), "qmt-entry-band")
    now = dt.datetime.now()
    hms = now.strftime("%H%M%S")
    if time_point[8:14] < hms < "145700":
        # 盘中启动: 补跑当日开盘调仓(由 2s 定时器在登录后立即触发)
        _STATE.catchup_flag = True
        print("[boot] 盘中启动, 将在账户登录后补跑一次当日调仓")


def after_init(C):
    """一次性初始化: 取板块 + 回测预计算。板块函数仅在此与 handlebar 可用。"""
    _STATE.codes = _tradable_codes(C)
    if not C.do_back_test:
        return
    if MINUTE_MODE:
        # 分钟回测逐 bar 取当根 1 分钟 K, 不预取当日数据 (否则用了未来信息)
        return
    market = _build_market(C, _STATE.codes, -1, "")
    if market is None:
        print("warn: after_init got no market data")
        return
    entry, exit_, score, band_low, band_high = _signals(market)
    _STATE.market = market
    _STATE.entry = entry
    _STATE.exit = exit_
    _STATE.band_low = band_low
    _STATE.band_high = band_high
    print("warmup ok: %d bars x %d symbols" % market.shape)


def handlebar(C):
    """回测逐 K 线：只走当根日期，同一天多次回调只交易一次。"""
    if MINUTE_MODE:
        _handle_minute_bar(C)
        return
    if not C.do_back_test or _STATE.market is None:
        return
    digits = "".join(ch for ch in str(C.get_bar_timetag(C.barpos))
                     if ch.isdigit())
    trade_date = int(digits[:8]) if digits else None
    if trade_date is None or trade_date == _STATE.last_date:
        return
    try:
        row = _STATE.market.trading_dates.index(trade_date)
    except ValueError:
        return
    if row < int(WARMUP_BARS):
        return  # 与仓库回测同口径: 预热区间只喂指标, 不交易
    _STATE.last_date = trade_date
    band_low = _STATE.band_low[row] if _STATE.band_low is not None else None
    band_high = _STATE.band_high[row] if _STATE.band_high is not None else None
    _trade(C, _STATE.market, _STATE.entry[row], _STATE.exit[row],
           _STATE.market.close[row], trade_date, open_row=_STATE.market.open[row],
           entry_price_low=band_low, entry_price_high=band_high,
           exec_date=trade_date, minute_end=digits)


def _signal_row(market, entry_fill):
    """该交易哪一行: close_t 允许用今天, open_t+1 必须用今天之前。"""
    today = int(time.strftime("%Y%m%d"))
    last = market.shape[0] - 1
    if entry_fill == "close_t" and int(market.trading_dates[last]) == today:
        return last
    for row in range(last, -1, -1):
        if int(market.trading_dates[row]) < today:
            return row
    return last


def _on_open(C):
    """实盘盘前：重算最近窗口，按上一交易日收盘信号下单。"""
    if getattr(C, "do_back_test", False):
        return
    today = time.strftime("%Y%m%d")
    if _STATE.last_open_date == today:
        print("[guard] %s 当日调仓已执行, 跳过重复执行" % today)
        _STATE.catchup_flag = False
        return
    if CONFIG["live_trade"] and not _account_ready(C):
        print("[guard] 未取到账户数据(可能尚未登录), 本轮跳过, 等待补跑")
        _STATE.catchup_flag = True
        return
    # 股本每天可能变 (解禁 / 回购), 缓存跨天会拿到陈旧流通股本
    _INSTRUMENT_CACHE.clear()
    market = _build_market(C, _STATE.codes, int(WARMUP_BARS) + 5, "")
    if market is None:
        print("warn: no market data at open (本地没有该股票池的日线历史? "
              "需在 QMT 客户端下载)")
        _STATE.catchup_flag = True
        return
    entry, exit_, score, band_low, band_high = _signals(market)
    row = _signal_row(market, CONFIG.get("entry_fill", "open_t+1"))
    _STATE.band_pending = []
    _STATE.band_filled = set()
    _STATE.band_date = today
    _STATE.submitted = {}
    _STATE.cancel_requested = set()
    _STATE.resubmit_tally = {}
    _STATE.refill_queue = []
    _trade(C, market, entry[row], exit_[row],
           _live_price_row(C, market), int(market.trading_dates[row]),
           entry_price_low=band_low[row] if band_low is not None else None,
           entry_price_high=band_high[row] if band_high is not None else None,
           exec_date=int(today))
    _STATE.last_open_date = today
    _STATE.catchup_flag = False
    if CONFIG["live_trade"]:
        _commit_guard(today)

def _on_entry_band(C, now=None):
    """实盘每分钟: 扫描当日已走出的 1 分钟 K, 触发挂起的区间入场单。"""
    if C.do_back_test or not _STATE.band_pending:
        return
    import datetime as dt
    now = now or dt.datetime.now()
    today = time.strftime("%Y%m%d")
    if _STATE.band_date != today:
        _STATE.band_pending = []
        return
    if now.hour * 60 + now.minute >= 15 * 60:
        _STATE.band_pending = []
        return
    if not _in_session(now):
        return
    if CONFIG["live_trade"] and not _account_ready(C):
        return
    codes = [item["code"] for item in _STATE.band_pending]
    raw = _fetch_minute(C, codes, 240, "")
    if not raw:
        return
    cash_left = _available_cash(C)
    remaining = []
    for item in _STATE.band_pending:
        code = item["code"]
        bars = _minute_bars_from_frame(raw.get(code), today)
        price = _scan_entry_band(bars, item["low"], item["high"])
        if price is None:
            remaining.append(item)
            continue
        held = set(_positions(C)) | _STATE.band_filled
        if len(held) >= int(CONFIG["max_positions"]):
            continue  # 仓位已满: 视为错过, 不再挂起
        want = _lots(price, float(CONFIG["amount"]))
        spent = _buy(C, code, price, cash_left)
        if spent > 0:
            _STATE.held_since[code] = int(today)
            _STATE.peak[code] = 0.0
            _STATE.band_filled.add(code)
            cash_left -= spent
            if CONFIG["live_trade"] and np.isfinite(price) and price > 0:
                bought = int(round(spent / price / 100.0)) * 100
                _queue_refill(code, price, want - bought)
            continue
        remaining.append(item)
    _STATE.band_pending = remaining

# ── 分钟模式 (period="1m") ────────────────────────────────────────
def _fetch_minute(C, codes, count, end_time):
    data = _xt("get_market_data_ex", MINUTE_FIELDS, codes, period="1m",
               end_time=end_time, count=count, dividend_type="none",
               fill_data=False)
    if data is not None:
        return data
    return C.get_market_data_ex(MINUTE_FIELDS, codes, period="1m",
                                end_time=end_time, count=count,
                                dividend_type="none", fill_data=False,
                                subscribe=False)

def _prev_close(C, codes, end_time):
    """昨收: 优先用日线 preClose, 缺失时取倒数第二根日线收盘。

    盘中每分钟都要用, 按 end_time 缓存一份 —— 否则一天几百次日线请求。
    """
    # 昨收盘中不变: 按交易日缓存, 否则分钟回测每根 bar 都拉一次全市场日线
    key = (end_time or "")[:8] or time.strftime("%Y%m%d")
    if _STATE.prev_close_key == key and _STATE.prev_close:
        return _STATE.prev_close
    daily = _fetch(C, codes, 2, end_time, "none")
    result = {}
    for code in codes:
        frame = (daily or {}).get(code)
        value = None
        if frame is not None and len(frame) > 0:
            if "preClose" in frame.columns:
                try:
                    value = float(frame["preClose"].iloc[-1])
                except (TypeError, ValueError):
                    value = None
            if (value is None or not np.isfinite(value) or value <= 0) \
                    and "close" in frame.columns and len(frame) >= 2:
                try:
                    value = float(frame["close"].iloc[-2])
                except (TypeError, ValueError):
                    value = None
        result[code] = value if value and np.isfinite(value) and value > 0 else np.nan
    _STATE.prev_close = result
    _STATE.prev_close_key = key
    return result

def _rolling_ratio(values, n, start, end):
    """[start,end) 内的 N 根量和 / 前 N 根量和 (今日基准)。窗口不满为 NaN。

    与 polars rolling_sum(n).over(session) 同口径: 窗口内缺值 → NaN,
    前 N 根也没凑齐 → NaN。对拍见 tests/test_qmt_minute_export.py。
    """
    from numpy.lib.stride_tricks import sliding_window_view

    out = np.full(values.shape, np.nan, dtype=np.float32)
    seg = values[start:end]
    if seg.size < n * 2:
        return out
    win = np.full(seg.shape, np.nan, dtype=np.float64)
    win[n - 1:] = sliding_window_view(seg, n).sum(axis=1, dtype=np.float64)
    prev = np.full(seg.shape, np.nan, dtype=np.float64)
    prev[2 * n - 1:] = win[n - 1:-n]
    with np.errstate(invalid="ignore", divide="ignore"):
        ratio = np.where(prev > 0, win / prev, np.nan)
    out[start:end] = ratio.astype(np.float32)
    return out

def _first_valid(values):
    """每列第一个有限值 (缺失为 NaN)。"""
    out = np.full(values.shape[1], np.nan, dtype=np.float32)
    for column in range(values.shape[1]):
        index = np.flatnonzero(np.isfinite(values[:, column]))
        if index.size:
            out[column] = values[index[0], column]
    return out

def _cum_extreme(values, maximum=True):
    out = np.full(values.shape, np.nan, dtype=np.float32)
    for column in range(values.shape[1]):
        series = values[:, column]
        index = np.flatnonzero(np.isfinite(series))
        if not index.size:
            continue
        out[index, column] = (
            np.maximum.accumulate(series[index]) if maximum
            else np.minimum.accumulate(series[index])
        )
    return out

def _intraday_fields(market, minute_index, prev_close_map):
    """按 app/strategy/intraday_features.py 同口径算盘中特征 (T, N)。"""
    close = market.close
    open_ = market.open
    high = market.high
    low = market.low
    volume = market.volume
    amount = np.asarray(market.amount, dtype=np.float32)
    finite = np.isfinite(close)
    with np.errstate(invalid="ignore", divide="ignore"):
        cum_vol = np.cumsum(np.where(finite, volume, 0.0), axis=0)
        cum_amt = np.cumsum(np.where(np.isfinite(amount), amount, 0.0), axis=0)
        vwap = np.where(cum_vol > 0, cum_amt / (cum_vol * 100.0), np.nan)
        prev = np.array(
            [prev_close_map.get(code, np.nan) for code in market.symbols],
            dtype=np.float32)
        pct_prev = np.where(prev > 0, close / prev[None, :] - 1.0, np.nan)
        day_open = _first_valid(open_)
        pct_open = np.where(day_open[None, :] > 0, close / day_open[None, :] - 1.0, np.nan)
        cum_high = _cum_extreme(high, True)
        cum_low = _cum_extreme(low, False)
        high_dist = np.where(cum_high > 0, close / cum_high - 1.0, np.nan)
        low_dist = np.where(cum_low > 0, close / cum_low - 1.0, np.nan)

    hours = np.array([getattr(stamp, "hour", 0) for stamp in minute_index])
    afternoon = np.flatnonzero(hours >= 13)
    split = int(afternoon[0]) if afternoon.size else len(hours)
    vol_ratios = {}
    for n, name in ((1, "vol_ratio_1m_today"), (3, "vol_ratio_3m_today"),
                    (5, "vol_ratio_5m_today")):
        merged = np.full(market.shape, np.nan, dtype=np.float32)
        for column in range(market.shape[1]):
            series = np.where(np.isfinite(volume[:, column]), volume[:, column], np.nan)
            morning = _rolling_ratio(series, n, 0, split)
            afternoon_ratio = _rolling_ratio(series, n, split, len(series))
            merged[:, column] = morning
            merged[:, column] = np.where(
                np.isfinite(afternoon_ratio), afternoon_ratio, merged[:, column])
        vol_ratios[name] = merged

    open_high = np.full(market.shape, np.nan, dtype=np.float32)
    open_low = np.full(market.shape, np.nan, dtype=np.float32)
    if split >= 30:
        base_h = _cum_extreme(high[:30], True)[29]
        base_l = _cum_extreme(low[:30], False)[29]
        open_high[29:, :] = base_h[None, :]
        open_low[29:, :] = base_l[None, :]
    with np.errstate(invalid="ignore"):
        open_high_dist = np.where(open_high > 0, close / open_high - 1.0, np.nan)
        open_low_dist = np.where(open_low > 0, close / open_low - 1.0, np.nan)

    return {
        "price": close.astype(np.float32),
        "vwap": vwap.astype(np.float32),
        "pct_vs_prev_close": pct_prev.astype(np.float32),
        "pct_from_open": pct_open.astype(np.float32),
        "vol_ratio_1m_today": vol_ratios["vol_ratio_1m_today"],
        "vol_ratio_3m_today": vol_ratios["vol_ratio_3m_today"],
        "vol_ratio_5m_today": vol_ratios["vol_ratio_5m_today"],
        "day_high_dist": high_dist.astype(np.float32),
        "day_low_dist": low_dist.astype(np.float32),
        "open_30m_high_dist": open_high_dist.astype(np.float32),
        "open_30m_low_dist": open_low_dist.astype(np.float32),
    }

def _build_minute_market(C, raw, codes, end_time):
    """分钟 K 字典 → MarketDataMatrix; fields 全是盘中特征。

    end_time 用于取昨收涨跌幅基准; 非当日的 bar 一律剔除 (实时接口按
    count 回退时会带上前几天的数据)。
    """
    import pandas as pd

    usable = [
        code for code in codes
        if raw.get(code) is not None and len(raw.get(code)) > 0
        and "close" in raw.get(code).columns
    ]
    if not usable:
        return None
    index = pd.DataFrame(raw[usable[0]]).index
    for code in usable[1:]:
        index = index.union(pd.DataFrame(raw[code]).index)
    index = index.sort_values()
    try:
        today = end_time[:8] or time.strftime("%Y%m%d")
        index = index[index.strftime("%Y%m%d") == today]
    except (AttributeError, TypeError):
        pass  # 索引不是 datetime 时不过滤, 交给下游按 NaN 忽略
    if len(index) == 0:
        return None
    symbols = usable

    def align(field):
        result = np.full((len(index), len(symbols)), np.nan, dtype=np.float32)
        for column, code in enumerate(symbols):
            frame = raw.get(code)
            if frame is None or field not in frame.columns:
                continue
            rows = index.get_indexer(frame.index)
            keep = rows >= 0
            result[rows[keep], column] = frame[field].astype(float).values[keep]
        return result

    open_ = align("open")
    high = align("high")
    low = align("low")
    close = align("close")
    volume = align("volume")
    amount = align("amount")
    valid = np.isfinite(close) & (close > 0)
    volume = np.where(valid, volume, np.nan).astype(np.float32)
    names, float_shares, total_shares = _stock_meta(C, symbols)
    market = MarketDataMatrix(
        open_, high, low, close, volume, valid, None, None, {},
        symbols, names, list(index),
    )
    market.amount = amount
    fields = _intraday_fields(market, index, _prev_close(C, symbols, end_time))
    # basic_filter 的金额 / 市值门槛走这几列; 缺列会让 bound 被静默跳过。
    fields["amount"] = amount.astype(np.float32)
    fields["float_shares"] = np.broadcast_to(
        np.asarray(float_shares, dtype=np.float32), market.shape)
    fields["total_shares"] = np.broadcast_to(
        np.asarray(total_shares, dtype=np.float32), market.shape)
    market.fields = fields
    return market

def _minute_signals(market):
    """当日信号 → 次日待执行买卖单; 信号定义都带 edge (当日上升沿)。

    与仓库回测同口径: 分钟策略按「当日命中」筛出标的, 次日开盘成交
    (entry_fill=open_t+1)。所以这里按整日取 any, 不是最后一根 bar。
    """
    entry_mask = declared_signal_mask(market, SIGNAL_DEFS_ENTRY)
    basic = dict(BASIC_FILTER or {})
    if not basic.get("enabled", True):
        basic = {}
    mask = build_basic_filter_mask(market, basic) if basic else None
    if mask is None:
        mask = np.ones(market.shape, dtype=bool)
    entry_mask = entry_mask & mask
    entry = entry_mask.any(axis=0)
    if SIGNAL_DEFS_EXIT:
        exit_ = declared_signal_mask(market, SIGNAL_DEFS_EXIT).any(axis=0)
    else:
        exit_ = np.zeros(market.shape[1], dtype=bool)
    score = build_matrix_score(
        market, entry_mask, SCORING, ORDER_BY, DESCENDING,
        fallback=np.zeros(market.shape, dtype=np.float32),
        directions=SCORING_DIRECTIONS,
    )[-1]
    return entry, exit_, score

def _set_pending(market, entry, exit_):
    """当日命中写入次日待执行集合。"""
    _STATE.pending_buy = {
        code for code, hit in zip(market.symbols, entry) if hit}
    _STATE.pending_sell = {
        code for code, hit in zip(market.symbols, exit_) if hit}

def _execute_pending(C, market, today):
    """次日开盘: 按待执行信号买卖, 风控与换仓交给 _trade。"""
    if not (_STATE.pending_buy or _STATE.pending_sell):
        return
    if _STATE.minute_exec_date == str(today):
        return
    _STATE.minute_exec_date = str(today)
    entry = np.array(
        [code in _STATE.pending_buy for code in market.symbols], dtype=bool)
    exit_ = np.array(
        [code in _STATE.pending_sell for code in market.symbols], dtype=bool)
    _trade(C, market, entry, exit_, market.close[-1], int(today),
           open_row=market.open[-1])
    _STATE.pending_buy = set()
    _STATE.pending_sell = set()

def _in_session(now=None):
    import datetime as dt
    now = now or dt.datetime.now()
    minutes = now.hour * 60 + now.minute
    return ((9 * 60 + 30) <= minutes < (11 * 60 + 30)) or \
        ((13 * 60) <= minutes < (15 * 60))

def _on_minute(C):
    """实盘每 1 分钟: 早盘执行昨日信号, 尾盘(14:57)结算当日信号。"""
    import datetime as dt

    now = dt.datetime.now()
    today = time.strftime("%Y%m%d")
    if _STATE.minute_date != today:
        _STATE.minute_date = today
    raw = _fetch_minute(C, _STATE.codes, 240, "")
    if not raw:
        return
    market = _build_minute_market(C, raw, _STATE.codes, "")
    if market is None:
        return
    if _in_session(now):
        _execute_pending(C, market, int(today))
    if now.hour * 60 + now.minute >= 14 * 60 + 57:
        # 收盘前最后一轮口径: 当日已完成 bar 的命中, 次日开盘执行
        entry, exit_, _ = _minute_signals(market)
        _set_pending(market, entry, exit_)

def _finalize_minute_day(C, day):
    """回测换日: 上一交易日的分钟帧已完整, 结算成次日待执行集合。"""
    if not _STATE.minute_raw:
        return
    market = _build_minute_market(C, _STATE.minute_raw, _STATE.codes, day)
    if market is None:
        return
    entry, exit_, _ = _minute_signals(market)
    _set_pending(market, entry, exit_)

def _handle_minute_bar(C):
    """分钟回测: 逐 bar 累积当日 1 分钟 K, 不使用当日未来数据。

    换日时上一日已完整 → 结算信号; 当日第一根 bar 执行上一日的待执行单
    (与回测 open_t+1 同口径)。
    """
    if not C.do_back_test:
        return
    tag = "".join(ch for ch in str(C.get_bar_timetag(C.barpos)) if ch.isdigit())
    if not tag:
        return
    day = tag[:8]
    if _STATE.minute_date is None:
        _STATE.minute_date = day
    elif day != _STATE.minute_date:
        _finalize_minute_day(C, _STATE.minute_date)
        _STATE.minute_raw = {}
        _STATE.minute_date = day
    import pandas as pd

    raw = _fetch_minute(C, _STATE.codes, 1, tag)
    for code, frame in (raw or {}).items():
        if frame is None or len(frame) == 0:
            continue
        old = _STATE.minute_raw.get(code)
        _STATE.minute_raw[code] = (
            pd.DataFrame(frame) if old is None
            else pd.concat([old, pd.DataFrame(frame)]).groupby(level=0).last()
        )
    if not _STATE.minute_raw:
        return
    market = _build_minute_market(C, _STATE.minute_raw, _STATE.codes, tag)
    if market is None:
        return
    _execute_pending(C, market, int(day))
'''


# ── 组装 ─────────────────────────────────────────────────────────
def _header(strategy, strategy_id: str, meta: dict) -> str:
    name = meta.get("name") or strategy_id
    description = meta.get("description") or ""
    lines = [
        "#coding:gbk",
        '"""%s — 由 quant-workbench 导出' % name,
        "",
        description,
        "",
        "已知限制（导出快照，仓库改动不会自动同步）:",
        "1. 新股上市初期无涨跌幅窗口未实现，新股信号可能与仓库回测不一致",
        "2. basic_filter 的 exclude_new_days 未生效（仓库在 polars 层过滤，本文件无该口径）",
        "3. ST 判定用 export 时的当期简称，历史 ST 期间会被按板块带宽处理",
        "4. CONFIG['live_trade'] 默认为 False，只打印信号不下单",
        "5. 行情走 xtquant 原生接口 (xtdata) 取，不走 ContextInfo —— 后者在"
        "部分客户端是 pybind11 绑定，返回值转不成 Python 对象",
    ]
    if strategy.execution_backend == "minute_filter":
        lines.append(
            "6. 分钟策略的 filter_minute_history() 不随导出运行，买卖点只按 "
            "ENTRY_SIGNALS/EXIT_SIGNALS 的 csgi_ 盘中信号在 1 分钟 K 上重算"
            "（导出期已校验两者等价）")
        lines.append(
            "7. 分钟策略逐 bar 累积当日 1 分钟 K，信号在当日结束后确定、"
            "次日开盘按第一根 1m bar 价格成交（与回测 open_t+1 同口径）；"
            "max_hold_days 在分钟模式不生效（分钟轴没有交易日序列）")
    elif strategy.matrix_strategy is None:
        # 表达式策略没有可执行的 filter(), 入场/出场由 ENTRY/EXIT_SIGNALS 重算
        lines.append(
            "6. 表达式策略的 filter() 不随导出运行，买卖点只按 "
            "ENTRY_SIGNALS/EXIT_SIGNALS 重算（导出期已校验两者等价）")
    else:
        lines.append(
            "6. 矩阵策略声明了 entry_price_low/high 时，实盘由每分钟定时器扫描"
            "当日 1 分钟 K 触发（开盘在区间内/上触下沿/回落上沿），全天未触及"
            "不买；日线回测导出依赖本地 1 分钟数据，缺分钟不买（与仓库回测同口径）")
    lines += ['"""', ""]
    return "\n".join(lines)


def _effective_risk(overrides: dict, key: str, default, params: dict | None = None):
    """风控字段口径, 与回测 _risk_value 一致: overrides > META.params > 顶层常量。

    必须区分「override 里没这个 key」与「显式存了 None」: 前者回落策略参数/
    默认值, 后者表示用户在设置里清空了风控。用 `overrides.get(key, default)`
    会把显式 None 也当成缺省, 用户清空的止损会在导出脚本里复活。
    """
    if key in overrides:
        return overrides[key]
    if params is not None and key in params:
        return params[key]
    return default


def _constants(strategy, config: dict, params: dict, *, signals=None) -> str:
    meta = strategy.meta
    from app.strategy.scoring import effective_scoring, effective_scoring_directions

    overrides = config.pop("_overrides", None) or {}
    scoring = effective_scoring(meta.get("scoring"), overrides)
    directions = effective_scoring_directions(overrides)
    basic_filter = dict(strategy.basic_filter or {})
    if overrides.get("basic_filter"):
        basic_filter.update(overrides["basic_filter"])
    # 风控与回测同口径: 用户在策略设置里改的止损/最大持有日必须进导出脚本,
    # 否则回测按 -5% 算、实盘按源文件的 -8% 卖, 两边结果对不上。
    stop_loss = _effective_risk(overrides, "stop_loss", strategy.stop_loss, params)
    max_hold_days = _effective_risk(overrides, "max_hold_days", strategy.max_hold_days, params)
    take_profit = _effective_risk(
        overrides, "take_profit", getattr(strategy, "take_profit", None), params)
    trailing_stop = _effective_risk(
        overrides, "trailing_stop", getattr(strategy, "trailing_stop", None), params)
    ttp_activate = _effective_risk(
        overrides, "trailing_take_profit_activate",
        getattr(strategy, "trailing_take_profit_activate", None), params,
    )
    ttp_drawdown = _effective_risk(
        overrides, "trailing_take_profit_drawdown",
        getattr(strategy, "trailing_take_profit_drawdown", None), params,
    )
    exit_on_profit_open = bool(_effective_risk(
        overrides, "exit_on_profit_open",
        getattr(strategy, "exit_on_profit_open", False), params))

    entry_defs, exit_defs = signals or ([], [])
    # 用 repr（Python 字面量）而非 json.dumps —— json 的 true/false/null 在
    # QMT 的 Python 里是未定义名，`PARAMS = {"a": true}` 会 NameError。
    blocks = [
        "PARAMS = %r" % (_literal(params),),
        "CONFIG = %r" % (_literal(config),),
        "BASIC_FILTER = %r" % (_literal(basic_filter),),
        "SCORING = %r" % (_literal(
            {str(k): float(v) for k, v in scoring.items()}),),
        "SCORING_DIRECTIONS = %r" % (_literal(directions),),
        "ORDER_BY = %r" % (_literal(meta.get("order_by")),),
        "DESCENDING = %r" % bool(meta.get("descending", True)),
        "STOP_LOSS = %r" % (stop_loss if stop_loss is not None else None),
        "MAX_HOLD_DAYS = %r" % (max_hold_days if max_hold_days is not None else None),
        # 与回测 _normalize_pct 同口径: 正数小数 (0.1 = 10%)
        "TAKE_PROFIT = %r" % (take_profit if take_profit is not None else None),
        "EXIT_ON_PROFIT_OPEN = %r" % exit_on_profit_open,
        "TRAILING_STOP = %r" % (trailing_stop if trailing_stop is not None else None),
        "TRAILING_TAKE_PROFIT_ACTIVATE = %r" % (ttp_activate if ttp_activate is not None else None),
        "TRAILING_TAKE_PROFIT_DRAWDOWN = %r" % (ttp_drawdown if ttp_drawdown is not None else None),
        "WARMUP_BARS = %d" % int(config["warmup_bars"]),
        # 声明式信号（polars_expr 用）; 矩阵策略留空, 驱动层据此选分支:
        # 表达式策略的 body 里没有 MATRIX_STRATEGY, 分支体不求值所以不会 NameError
        "SIGNAL_DEFS_ENTRY = %r" % (_literal(entry_defs),),
        "SIGNAL_DEFS_EXIT = %r" % (_literal(exit_defs),),
        "HAS_MATRIX_STRATEGY = %r" % (signals is None),
        "MINUTE_MODE = %r" % (
            getattr(strategy, "execution_backend", "") == "minute_filter"),
        "MINUTE_FIELDS = %r" % (["open", "high", "low", "close", "volume", "amount"],),
    ]
    return "\n".join(blocks)


def _literal(value):
    """执行 eval() 可还原的 Python 字面量 —— 只保留内置容器类型。"""
    if isinstance(value, dict):
        return {_literal(k): _literal(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_literal(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return sorted(_literal(item) for item in value)
    return value


def _shim_source() -> str:
    """内联 shim —— 去掉模块 docstring 与 import，避免与文件头重复。"""
    tree = ast.parse(Path(qmt_shim.__file__).read_text(encoding="utf-8"))
    body = []
    for index, node in enumerate(tree.body):
        if index == 0 and isinstance(node, ast.Expr):
            continue  # 模块 docstring
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue  # numpy 由文件头统一 import
        body.append(node)
    tree.body = body
    return ast.unparse(tree)


def _supported(strategy) -> None:
    backend = strategy.execution_backend
    if backend == "matrix_native" and strategy.matrix_strategy is not None:
        return
    if backend == "polars_expr" and getattr(strategy, "filter_history_fn", None) is None:
        return  # 声明式信号直通, 见 _filter_equivalence_error
    if backend == "minute_filter" and getattr(
            strategy, "filter_minute_history_fn", None) is not None:
        if int(getattr(strategy, "minute_daily_bars", 0) or 0) > 0:
            # 导出侧只重算 csgi_ 盘中信号, 复现不了 filter_minute_history(daily=...)
            raise QmtExportError(
                "%s 的分钟策略声明了 daily_history_bars, 需要日线历史上下文; "
                "QMT 导出只按盘中信号重算, 无法保证与回测一致, 因此不导出"
                % strategy.meta.get("id", "?"))
        return  # 入场只按 ENTRY_SIGNALS 的 csgi_ 盘中信号重算, 见 _minute_filter_equivalence_error
    if backend in _UNSUPPORTED_BACKENDS:
        raise QmtExportError(
            "%s 策略暂不支持导出为 QMT 脚本：%s"
            % (strategy.meta.get("id", "?"), _UNSUPPORTED_BACKENDS[backend])
        )
    raise QmtExportError(
        "%s 策略的执行后端 %r 不支持导出为 QMT 脚本"
        % (strategy.meta.get("id", "?"), backend)
    )


def build_qmt_script(
    *,
    engine,
    data_dir: Path,
    strategy_id: str,
    config: dict,
) -> tuple[bytes, str]:
    """返回 (GBK 编码的脚本字节, 建议文件名)。"""
    try:
        strategy = engine.get(strategy_id)
    except ValueError as exc:
        raise QmtExportError(str(exc)) from exc
    if strategy.meta.get("research_only"):
        raise QmtExportError("unexported research strategy: %s" % strategy_id)
    _supported(strategy)
    path = strategy.file_path
    if path is None or not path.exists():
        raise QmtExportError("策略源文件不存在: %s" % strategy_id)

    from app.strategy import config as strategy_config

    overrides = strategy_config.load_override(data_dir, strategy_id)
    params = engine.resolve_params(strategy, config.pop("params", None),
                                   overrides)

    config = dict(config)
    config.setdefault("strategy_id", strategy_id)
    config.setdefault("strategy_name", strategy.meta.get("name") or strategy_id)
    config.setdefault("account_id", "")
    config.setdefault("live_trade", False)
    config.setdefault("amount", 10000.0)
    config.setdefault("max_positions", 5)
    config.setdefault("universe", "沪深A股")
    config.setdefault("trade_time", "%Y%m%d093200")
    config.setdefault("order_ttl_sec", 30)
    config.setdefault("resubmit_limit", 5)
    if int(config.get("warmup_bars") or 0) <= 0:
        # 与 app/backtest/strategy.py 同口径: max(60, 策略声明, 评分字段预热)
        from app.strategy.scoring import effective_scoring, scoring_warmup_bars

        scoring = effective_scoring(strategy.meta.get("scoring"), overrides)
        declared = (
            int(strategy.matrix_strategy.required_warmup_bars(params))
            if strategy.matrix_strategy is not None
            else int(strategy.lookback_days or 1)
        )
        config["warmup_bars"] = max(60, declared, scoring_warmup_bars(scoring))

    declared_signals: tuple[list[dict], list[dict]] | None = None
    if strategy.matrix_strategy is None:
        entry_columns = _effective_signal_columns(strategy.entry_signals, overrides, "entry_signals")
        exit_columns = _effective_signal_columns(strategy.exit_signals, overrides, "exit_signals")
        if strategy.execution_backend == "minute_filter":
            error = _minute_filter_equivalence_error(strategy, params, entry_columns)
        else:
            error = _filter_equivalence_error(strategy, params, entry_columns)
        if error:
            raise QmtExportError("%s 无法导出: %s" % (strategy_id, error))
        declared_signals = (
            _signal_definitions(data_dir, entry_columns),
            _signal_definitions(data_dir, exit_columns),
        )

    body = _strip_module(path.read_text(encoding="utf-8"))

    script = "\n".join([
        _header(strategy, strategy_id, strategy.meta),
        "import time",
        "import json",
        "import numpy as np",
        "",
        "# xtquant 原生接口: 返回值是纯 Python 对象, 能跨进程传;",
        "# ContextInfo 在部分客户端是 pybind11 绑定, 返回值转换会失败。",
        "try:",
        "    from xtquant import xtdata",
        "except Exception:",
        "    xtdata = None",
        "",
        _constants(strategy, dict(config, _overrides=overrides), params,
                   signals=declared_signals),
        "",
        "# ── Shim 层：纯 numpy 复刻仓库矩阵算子（勿改） ──",
        _shim_source(),
        "",
        "# ── 策略代码：由 %s 原样导出 ──" % strategy_id,
        body,
        "",
        _DRIVER,
    ])
    # 生成即自检：不只是语法，而是按 qmt-docs 的规范逐条过一遍。
    # 模板改动引入不合规写法时，在这里就炸，不会生成一份在 QMT 里跑不起来的文件。
    from app.services import qmt_lint

    issues = qmt_lint.lint_text(script)
    if issues:
        raise QmtExportError(
            "生成的脚本不符合 QMT 规范:\n"
            + "\n".join("  " + str(i) for i in issues))
    return script.encode("gbk"), "%s.qmt.py" % strategy_id