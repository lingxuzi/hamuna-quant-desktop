"""美股夜盘取数层单测。

客户端已改为向中心要预抓好的 us_overnight.json (eltdx.ex 直连已移除)。这里钉:
  - fetch_overnight 从 /v1/us_overnight 取 JSON, 中心不可用 (404/异常) → None;
  - premarket 对夜盘结果的消费口径 (内置优先、腾讯补位、us10y 优先)。
"""
from __future__ import annotations

from app.services import premarket, us_overnight


def test_fetch_overnight_reads_center_json(monkeypatch):
    """fetch_overnight 原样返回中心 JSON (结构与 ingest us_overnight.json 一致)。"""
    payload = {
        "indices": [{"code": "A_SPX", "name": "标普 500", "region": "美国",
                     "close": 5000.0, "previous_close": 4800.0, "pct": 4.17}],
        "futures": [], "leaders": [], "treasuries": [], "us10y": 4.92,
        "as_of": "2026-11-24 08:00", "source": "eltdx",
    }
    from app.plugins.center import provider as cp

    monkeypatch.setattr(cp.CenterProvider, "_get", lambda self, path, params: payload)
    assert us_overnight.fetch_overnight() == payload


def test_fetch_overnight_returns_none_when_center_unavailable(monkeypatch):
    """中心未产出 (404) / 请求失败 → None, 由 premarket 回退腾讯/新浪。"""
    from app.plugins.center.provider import CenterProvider, ProviderRequestError
    from app.plugins.center import provider as cp

    def _boom(self, path, params):
        raise ProviderRequestError("404 not produced")

    monkeypatch.setattr(cp.CenterProvider, "_get", _boom)
    assert us_overnight.fetch_overnight() is None
    assert CenterProvider  # 确保导入路径存在


def test_overnight_rows_merge_ahead_of_tencent_and_reuse_keys(monkeypatch):
    """内置源成功的 key 不再被腾讯覆盖; 腾讯只补内置源给不了的。"""
    over = {
        "indices": [{"code": "A_SPX", "name": "标普 500", "region": "美国",
                     "close": 5000.0, "previous_close": 4800.0, "pct": 4.17}],
        "futures": [{"code": "CNY0", "name": "富时中国 A50 期指",
                     "close": 12700.0, "previous_close": 12800.0, "pct": -0.78}],
        "leaders": [], "treasuries": [], "us10y": 4.92,
        "as_of": "2026-11-24 08:00", "source": "eltdx",
    }
    tencent = [
        {"key": "usINX", "name": "标普 500", "region": "美国", "kind": "index",
         "close": 9999.0, "previous_close": 1.0, "pct": 1.0, "state": "fresh"},
        {"key": "hkHSI", "name": "恒生指数", "region": "中国香港", "kind": "index",
         "close": 22219.0, "previous_close": 22000.0, "pct": 1.0, "state": "fresh"},
    ]
    markets = premarket._overnight_markets(over)
    have = {m["key"] for m in markets}
    merged = [*markets, *[m for m in tencent if m["key"] not in have]]

    by_key = {m["key"]: m for m in merged}
    assert by_key["usINX"]["close"] == 5000.0          # 中心优先
    assert by_key["hkHSI"]["close"] == 22219.0         # 腾讯补位
    assert by_key["future:CNY0"]["pct"] == -0.78


def test_us10y_prefers_internal_over_fred(monkeypatch):
    """FRED 是日频且要 3s; 中心夜盘有实时 10Y 就用它, 没有才回 FRED。"""
    over = {"indices": [], "futures": [], "leaders": [], "treasuries": [],
            "us10y": 4.92, "as_of": "2026-11-24 08:00", "source": "eltdx"}
    monkeypatch.setattr(us_overnight, "fetch_overnight", lambda: over)
    monkeypatch.setattr(premarket, "_get", lambda *a, **k: "")
    monkeypatch.setattr(premarket, "_fetch_fred", lambda _c, s: 4.88 if s == "DGS10" else None)
    premarket.reset_cache()
    assert premarket.fetch_all()["macro"]["us10y"] == 4.92

    over = {**over, "us10y": None}
    monkeypatch.setattr(us_overnight, "fetch_overnight", lambda: over)
    assert premarket.fetch_all()["macro"]["us10y"] == 4.88
    premarket.reset_cache()