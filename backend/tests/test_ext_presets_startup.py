"""内置概念/行业 preset 启动契约。

出厂即带【完整可用的拉取配方】(中心 /v1/ext_board + Bearer Key), 不是空壳 —
「数据」页展开表 → 拉取 就能看到一份真实可跑的配方, 供接入自有源照抄。

ensure_builtin_presets 的契约:
  - 只创建/补齐 config.json, 不拉取数据 (数据由调度器或用户手动触发)
  - 创建仅发生在首次安装 (播种标记缺失); 已播种后删除的内置表不复活
  - 空壳 / 历代出厂配方 → 补齐/替换为当前配方 (不受播种标记限制)
  - 用户自定义过 pull (URL 非出厂值) 或 description → 一律不碰
  - 失败只记 warning, 不阻断启动
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from app.services.ext_data import ExtConfigStore, PullConfig
from app.services.ext_presets import (
    _FACTORY_SCHEDULE_MINUTES,
    _RETIRED_FACTORY_PULLS,
    _RETIRED_FACTORY_SCHEDULE_MINUTES,
    _concept_preset,
    _industry_preset,
    ensure_builtin_presets,
)

_PRESET_IDS = ("ext_gn_ths", "ext_hy_ths")


def test_builtin_presets_ship_with_complete_pull() -> None:
    """出厂 preset 自带完整拉取配方: 中心 /v1/ext_board + Bearer 中心 Key, 单次请求。"""
    for preset in (_concept_preset(), _industry_preset()):
        pull = preset.pull
        assert pull is not None, f"{preset.id} 出厂未带拉取配方"
        assert pull.url.endswith(f"/v1/ext_board?id={preset.id}"), f"{preset.id} 未指向中心"
        assert pull.response_path == "", f"{preset.id} 中心响应是裸数组, response_path 应为空"
        assert pull.auth and pull.auth.get("type") == "bearer", f"{preset.id} 缺少鉴权配置"
        # 凭据复用客户端登录拿到的中心 API Key
        assert pull.auth.get("key_ref") == "center_api_key", f"{preset.id} 未复用中心凭据"
        # 反向聚合已在中心完成, 客户端不再逐板块 fanout
        assert not pull.fanout, f"{preset.id} 不应再有 fanout"


def test_ensure_builtin_presets_writes_complete_configs(tmp_path: Path) -> None:
    """全新数据目录: 启动即落完整配方, 两张表都指向中心。"""
    asyncio.run(ensure_builtin_presets(tmp_path))

    store = ExtConfigStore(tmp_path)
    for cid in _PRESET_IDS:
        config = store.get(cid)
        assert config is not None, f"{cid} 配置未创建"
        assert config.pull is not None, f"{cid} 出厂配方未写入"
        assert config.pull.url.endswith(f"/v1/ext_board?id={cid}"), f"{cid} 未指向中心"


# ------------------------------------------------------- 只播种一次 (不复活)
def test_seed_marker_written_on_first_install_and_survives_delete(tmp_path: Path) -> None:
    """首次安装写播种标记; 标记在 ext_data 根下, 删除单表目录不会误清。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    marker = tmp_path / "ext_data" / ".builtin_presets_seeded"
    assert marker.exists(), "首次安装未写播种标记"

    assert ExtConfigStore(tmp_path).delete("ext_gn_ths") is True
    assert marker.exists(), "删除单表误清了播种标记"


def test_deleted_builtin_preset_is_not_resurrected(tmp_path: Path) -> None:
    """已播种后删除内置表 → 重启不复活 (用户可能已接自有概念/行业源)。

    复活会让两套表并存, 内置表每天再拉 710 次成分股调用。
    """
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)
    assert store.delete("ext_gn_ths") is True

    asyncio.run(ensure_builtin_presets(tmp_path))

    assert store.get("ext_gn_ths") is None, "已播种后被删除的内置表又被复活"
    assert store.get("ext_hy_ths") is not None, "存活的另一张表不应受影响"


def test_partial_install_fills_missing_once_then_stops(tmp_path: Path) -> None:
    """老库升级形态: 目录里已有部分预设但无标记 → 补齐缺失 + 落标记 (仅此一次)。"""
    store = ExtConfigStore(tmp_path)
    store.upsert(_industry_preset())

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path)
    assert refreshed.get("ext_gn_ths") is not None, "缺的预设未被补齐"
    assert refreshed.delete("ext_gn_ths") is True
    asyncio.run(ensure_builtin_presets(tmp_path))
    assert refreshed.get("ext_gn_ths") is None, "播种后再次删除仍被复活"


def test_ensure_builtin_presets_fills_empty_shell(tmp_path: Path) -> None:
    """空壳配置 (无 pull, #199 之后的形态) → 补齐为完整配方。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)
    config = store.get("ext_gn_ths")
    assert config is not None
    config.pull = None
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert refreshed is not None and refreshed.pull is not None
    assert refreshed.pull.url.endswith("/v1/ext_board?id=ext_gn_ths"), "空壳配置未被补齐为完整配方"


def test_ensure_builtin_presets_keeps_custom_user_pull(tmp_path: Path) -> None:
    """用户自定义过 pull (URL 不等于历代出厂值) → 一律不动, 即使 enabled=True。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)
    config = store.get("ext_gn_ths")
    assert config is not None

    config.pull = PullConfig(
        url="https://example.com/my-own-concepts", enabled=True
    )
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert refreshed is not None and refreshed.pull is not None
    assert refreshed.pull.url == "https://example.com/my-own-concepts"
    assert refreshed.pull.enabled is True, "自定义拉取配置被静默改写, 违反「绝不覆盖」原则"


def test_ensure_builtin_presets_replaces_retired_factory_pulls(tmp_path: Path) -> None:
    """pull.url 命中历代废弃出厂值 / fuyao 域名 → 替换为中心当前配方。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)

    for cid in _PRESET_IDS:
        config = store.get(cid)
        assert config is not None
        for retired in _RETIRED_FACTORY_PULLS[cid]:
            config.pull = PullConfig(url=retired["url"], enabled=True)
            store.upsert(config)

            asyncio.run(ensure_builtin_presets(tmp_path))

            refreshed = ExtConfigStore(tmp_path).get(cid)
            assert refreshed is not None and refreshed.pull is not None
            assert refreshed.pull.url.endswith(f"/v1/ext_board?id={cid}"), (
                f"{cid} 旧出厂配方 {retired['url']} 未替换为中心配方"
            )


def test_ensure_builtin_presets_replaces_fuyao_fanout_pull(tmp_path: Path) -> None:
    """带 fanout 的 fuyao 两级配方也是出厂值 → 整体替换 (不能因有 fanout 就放过)。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)
    config = store.get("ext_gn_ths")
    assert config is not None
    config.pull = PullConfig(
        url="https://fuyao.aicubes.cn/api/a-share-index/catalog/ths-index-list?tag=cn_concept",
        enabled=True,
        fanout={"url": "https://fuyao.aicubes.cn/api/a-share-index/constituents/ths-stock-list"},
    )
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert refreshed is not None and refreshed.pull is not None
    assert refreshed.pull.url.endswith("/v1/ext_board?id=ext_gn_ths")
    assert not refreshed.pull.fanout

def test_ensure_builtin_presets_syncs_retired_factory_description(tmp_path: Path) -> None:
    """description 命中出厂前缀 → 同步为当前文案; 用户自定义描述不动。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)

    config = store.get("ext_gn_ths")
    assert config is not None
    old_factory_desc = "同花顺概念分类 (首次启动自动拉取, 可在扩展数据页手动更新)"
    config.description = old_factory_desc
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert refreshed is not None
    assert refreshed.description == _concept_preset().description, "旧出厂文案未同步"

    # 用户自定义描述 (非出厂前缀) → 不动
    refreshed.description = "我自己的概念表, 别动"
    store.upsert(refreshed)
    asyncio.run(ensure_builtin_presets(tmp_path))
    final = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert final is not None
    assert final.description == "我自己的概念表, 别动"


# ------------------------------------------------------- 出厂频率降频迁移
def test_factory_schedule_is_weekly() -> None:
    """出厂频率 7 天一轮: 板块成分按月调整, 每天 710 次调用纯属浪费。"""
    for preset in (_concept_preset(), _industry_preset()):
        assert preset.pull is not None
        assert preset.pull.schedule_minutes == _FACTORY_SCHEDULE_MINUTES
    assert _FACTORY_SCHEDULE_MINUTES == 7 * 24 * 60


def test_ensure_builtin_presets_downgrades_legacy_factory_schedule(tmp_path: Path) -> None:
    """存量出厂配方 + 出厂频率(每天) → 跟着降频。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)

    for cid in _PRESET_IDS:
        config = store.get(cid)
        assert config is not None and config.pull is not None
        config.pull.schedule_minutes = _RETIRED_FACTORY_SCHEDULE_MINUTES
        store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    for cid in _PRESET_IDS:
        refreshed = ExtConfigStore(tmp_path).get(cid)
        assert refreshed is not None and refreshed.pull is not None
        assert refreshed.pull.schedule_minutes == _FACTORY_SCHEDULE_MINUTES, (
            f"{cid} 存量出厂频率未降频"
        )


def test_ensure_builtin_presets_keeps_custom_schedule(tmp_path: Path) -> None:
    """用户自己调过频率 → 不动 (哪怕配方还是出厂的)。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)

    config = store.get("ext_gn_ths")
    assert config is not None and config.pull is not None
    config.pull.schedule_minutes = 60
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert refreshed is not None and refreshed.pull is not None
    assert refreshed.pull.schedule_minutes == 60, "用户自定义频率被静默改写"
