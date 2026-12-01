"""历史财务回补 fetcher 的合成自检 (无网络)。

验证 ``sync_financials_history`` 把三表 + 指标拉到多期, 覆盖四个易错点:
  1. 三表 ``limit=N`` 每只只调 1 次 (拉多期不增请求数);
  2. 指标每历史期各调一次 indicators;
  3. bps 只填每只票最新期, 历史期留空 (不伪造);
  4. ``_merge_write`` 内容未变不刷 mtime。
"""

from __future__ import annotations

import polars as pl

from ingest.fetchers.financial import (
    _merge_write,
    _metrics,
    _statements,
    sync_financials_history,
)


def _ms(y: int, m: int, d: int) -> int:
    """北京日期零点 epoch ms 足够用 (iso_of_ms 只做日换算)。"""
    import calendar
    from datetime import date
    return (calendar.timegm(date(y, m, d).timetuple()) - 28_800) * 1000


class _FakeFuyao:
    """最小扶摇替身: income 返多期, 其它表返单期, indicators 按 report 返固定指标。"""

    def __init__(self, symbols: list[str], periods: list[tuple[int, str, int, int]]):
        self._symbols = symbols
        self._periods = periods  # [(year, fiscal_period, month, day)]
        self.stmt_calls: list[tuple[str, str, int]] = []
        self.ind_calls: list[tuple[str, str]] = []

    def financial_statements(self, stmt: str, thscode: str, limit: int = 1):
        self.stmt_calls.append((stmt, thscode, limit))
        rows = []
        for year, fp, m, d in self._periods[:limit]:
            rows.append({
                "period_end_ms": _ms(year, m, d),
                "report_date_ms": _ms(year, m, d),
                "fiscal_year": year,
                "fiscal_period": fp,
                "basic_eps": 1.0,
            })
        return rows

    def financial_indicators(self, thscode: str, report: str):
        self.ind_calls.append((thscode, report))
        return [{"indicators": [
            {"index_id": "index_weighted_avg_roe", "value": 12.5},
        ]}]

    # valuation snapshots used by _derive_bps — return price/pb so bps is derivable
    def valuations_snapshot(self, codes):
        return [{"thscode": c, "pb_mrq": 2.0} for c in codes]

    def price_snapshot_batch(self, codes):
        return [{"thscode": c, "last_price": 20.0} for c in codes]


_PERIODS = [(2026, "Q3", 9, 30), (2026, "Q2", 6, 30), (2025, "FY", 12, 31)]


def test_statements_multiperiod_single_call(tmp_path):
    client = _FakeFuyao(["600519.SH", "000001.SZ"], _PERIODS)
    df = _statements(client, "income", ["600519.SH", "000001.SZ"], limit=20)
    # 每只 1 次 income 调用 (即便要 20 期), 行数 = 票数 × 期数
    income_calls = [c for c in client.stmt_calls if c[0] == "income"]
    assert len(income_calls) == 2
    assert all(c[2] == 20 for c in income_calls)
    assert df.height == 2 * len(_PERIODS)


def test_metrics_bps_latest_only_and_per_period_indicators():
    client = _FakeFuyao(["600519.SH"], _PERIODS)
    df = _metrics(client, ["600519.SH"], limit=20)[0].sort("period_end", descending=True)
    # 历史每期各调一次 indicators
    assert len(client.ind_calls) == len(_PERIODS)
    # 最新期 (2026-12-31, period_end 最大) 有 bps; 历史期为 None
    latest = df.row(0, named=True)
    assert latest["bps"] == 10.0  # 20.0 / 2.0
    others = df.to_dicts()[1:]
    assert all(r["bps"] is None for r in others)
    # eps_basic 各期皆有
    assert all(r["eps_basic"] == 1.0 for r in df.to_dicts())
    # roe 映射成功
    assert all(r["roe"] == 12.5 for r in df.to_dicts())


def test_sync_financials_history_full(tmp_path):
    client = _FakeFuyao(["600519.SH"], _PERIODS)
    out = sync_financials_history(client, tmp_path, ["600519.SH"])
    assert set(out["rows"]) == {"income", "balance_sheet", "cash_flow", "metrics"}
    for table in ("income", "balance_sheet", "cash_flow"):
        df = pl.read_parquet(tmp_path / "financials" / table / "part.parquet")
        assert df.height == len(_PERIODS)
    # 汇总如实汇报每表 ok, 不再用退码 0 冒充成功
    assert out["summary"]["metrics"]["ok"] == 1
    assert out["summary"]["metrics"]["quota"] == 0


def test_metrics_quota_aborts_and_reports(monkeypatch):
    """撞 4001 配额立即中止, 已拿到的行保留, quota 计数如实上报。"""
    from ingest import fuyao

    client = _FakeFuyao(["600519.SH", "000001.SZ", "000002.SZ"], _PERIODS)

    real = client.financial_statements

    def fake(stmt, thscode, limit=1):
        if thscode == "000002.SZ":  # 第 3 只票起配额耗尽
            raise fuyao.FuyaoError("quota", code=4001)
        return real(stmt, thscode, limit)

    monkeypatch.setattr(client, "financial_statements", fake)
    df, st = _metrics(client, client._symbols, limit=20)
    assert st["ok"] == 2          # 前两只已完成
    assert st["quota"] == 1       # 第三只撞配额
    assert st["failed"] == 0
    # 已补的前两只行都保留下来了
    assert set(df["symbol"].unique().to_list()) == {"600519.SH", "000001.SZ"}


def test_metrics_resume_skips_filled(tmp_path):
    """resume: 已满 periods 期的票被跳过, 不重复烧配额。"""
    client = _FakeFuyao(["600519.SH", "000001.SZ"], _PERIODS)
    sync_financials_history(client, tmp_path, ["600519.SH"])
    # 第二次跑: 600519 已满 3 期被跳过, 只补 000001
    client2 = _FakeFuyao(["600519.SH", "000001.SZ"], _PERIODS)
    out = sync_financials_history(client2, tmp_path, ["600519.SH", "000001.SZ"],
                                  periods=len(_PERIODS))
    m = out["summary"]["metrics"]
    assert m["skipped"] == 1      # 600519 跳过
    assert m["ok"] == 1           # 000001 新补
    # 指标步只对未跳过的 000001 调 indicators (ind_calls 仅 metrics 步填充)
    assert {sym for sym, _ in client2.ind_calls} == {"000001.SZ"}


def test_merge_write_skips_mtime_when_unchanged(tmp_path):
    client = _FakeFuyao(["600519.SH"], _PERIODS)
    df = _statements(client, "income", ["600519.SH"], limit=20)
    _merge_write(tmp_path, "income", df)
    path = tmp_path / "financials" / "income" / "part.parquet"
    mtime = path.stat().st_mtime_ns
    # 同一份内容再写一次: mtime 不变 (中心不白重建)
    _merge_write(tmp_path, "income", df)
    assert path.stat().st_mtime_ns == mtime
