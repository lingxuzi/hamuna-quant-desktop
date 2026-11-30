"""内置扩展数据预设 — 概念/行业。

设计原则:
  - 出厂即写【完整可用的拉取配置】(URL / 鉴权 / 两级请求配方), 不是空壳。
    这样「数据」页展开表 → 拉取 就能看到一份真实可跑的配方, 照抄即可接入
    自有源; 也免去"点获取按钮才拉"的隐藏路径。
  - 扩展数据通用逻辑零改动 (ExtConfig / fetch_and_ingest / API / 前端均不动):
    概念/行业所需的「目录 → 逐条目」形态由 PullConfig.fanout 声明式表达,
    通用引擎 (ext_fanout) 执行, 无按 id 的特例分支。
  - 「只播种一次」: 预设仅在首次安装 (ext_data 下无播种标记) 时创建;
    之后缺失 = 用户删除过, 重启不复活 (用户可能已接自有概念/行业源,
    复活会叠加每日重复拉取)。标记独立于表目录, 删表不会误清。
  - 「已存在则跳过」: 绝不覆盖用户已有配置与数据, 老用户零影响。
  - 出厂值变更时定向迁移: 仅当现有配置的 pull 精确命中历代出厂值时整体替换,
    用户自定义过的一律不碰 (见 _RETIRED_FACTORY_PULLS)。迁移不受播种标记
    限制 — 存活表的出厂配方升级必须继续送达。
  - 出厂频率变更时定向迁移: 配方仍是出厂 + 频率仍是出厂(每天) → 跟着降频;
    用户自己调过频率的不碰。
  - 拉取失败只记 warning, 不阻断启动 (保持「没数据也能跑」)。

数据来源 (概念/行业共用): 团队数据中心 ``/v1/ext_board?id=<表 id>``。
  反向聚合 (板块→股票 → 股票→板块清单) 由中心 ingest 完成, 客户端一次
  GET 拿回全市场扁平表, 不再逐板块调 710 次上游。
  鉴权复用客户端登录拿到的中心 API Key (auth.key_ref = center_api_key)。

接入点: app.main.lifespan → ensure_builtin_presets(store.data_dir)
"""
from __future__ import annotations

import logging
from pathlib import Path

from app.services.ext_data import (
    ExtConfig,
    ExtConfigStore,
    ExtField,
    PullConfig,
)
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# 历史出厂源 (扶摇同花顺指数接口) —— 仅用于识别存量出厂配置并迁移, 不再请求。
_FUYAO_BASE = "https://fuyao.aicubes.cn"
_FUYAO_CATALOG_PATH = "/api/a-share-index/catalog/ths-index-list"
# 复用登录拿到的中心 API Key (secrets.json: center_api_key / 环境变量 CENTER_API_KEY)
_CENTER_KEY_REF = "center_api_key"
_CENTER_TIMEOUT_S = 30.0
# 出厂拉取频率: 7 天一轮。板块成分变动很慢 (同花顺行业/概念分类通常按月调整),
# 中心每天重算一次, 客户端跟着抓一次全市场扁平表已足够。
_FACTORY_SCHEDULE_MINUTES = 7 * 24 * 60
# 历代出厂频率 (每天) —— 存量出厂配置的降频迁移依据
_RETIRED_FACTORY_SCHEDULE_MINUTES = 1440

_PRESET_IDS = ("ext_gn_ths", "ext_hy_ths")

# 播种标记: 出厂预设只在标记缺失 (首次安装/老库首次升级到播种机制) 时创建。
_SEED_MARKER = ".builtin_presets_seeded"


# ---------------------------------------------------------------------------
# 预设定义: 字段结构 + 完整拉取配方
# ---------------------------------------------------------------------------

def _center_base() -> str:
    """中心地址 (Settings.center_url)。中心是唯一内置源, 正常必配。"""
    from app.config import settings

    return (settings.center_url or "").strip().rstrip("/")

def _center_auth() -> dict:
    """中心鉴权: Bearer 中心 API Key (登录时写入 secrets.json 的 center_api_key)。"""
    return {"type": "bearer", "header": "Authorization", "key_ref": _CENTER_KEY_REF}


def _concept_preset() -> ExtConfig:
    """扩展概念 (ext_gn_ths)。

    两级拉取: 板块目录 (tag=cn_concept) → 逐板块成分股, 反转为
    「股票 → 所属概念」, 多个概念以分号拼接。
    输出 schema: 股票代码 / 股票简称 / 所属概念 / symbol / code
    """
    return ExtConfig(
        id="ext_gn_ths",
        label="扩展概念",
        mode="snapshot",
        fields=[
            ExtField("symbol", "string", "标的代码"),
            ExtField("code", "string", "代码"),
            ExtField("股票代码", "string", "股票代码"),
            ExtField("股票简称", "string", "股票简称"),
            ExtField("所属概念", "string", "所属概念"),
        ],
        description="同花顺概念分类 (团队数据中心分发; 拉取配方见「拉取」页, 可照抄接自有源)",
        symbol_map={"type": "mapped", "col": "股票代码"},
        code_map={"type": "computed", "from": "symbol", "method": "strip_exchange"},
        pull=PullConfig(
            url=f"{_center_base()}/v1/ext_board?id=ext_gn_ths",
            method="GET",
            response_path="",
            auth=_center_auth(),
            timeout_seconds=int(_CENTER_TIMEOUT_S),
            schedule_minutes=_FACTORY_SCHEDULE_MINUTES,
            enabled=True,
        ),
    )


def _industry_preset() -> ExtConfig:
    """扩展行业 (ext_hy_ths)。

    中心分发的是扁平板块清单, 无一/二/三级层级路径, 单级粒度。
    输出 schema: 股票代码 / 股票简称 / 所属同花顺行业 / symbol / code
    """
    return ExtConfig(
        id="ext_hy_ths",
        label="扩展行业",
        mode="snapshot",
        fields=[
            ExtField("symbol", "string", "标的代码"),
            ExtField("code", "string", "代码"),
            ExtField("股票代码", "string", "股票代码"),
            ExtField("股票简称", "string", "股票简称"),
            ExtField("所属同花顺行业", "string", "所属同花顺行业"),
        ],
        description="同花顺行业分类 (团队数据中心分发, 扁平板块无层级; 拉取配方见「拉取」页)",
        symbol_map={"type": "mapped", "col": "股票代码"},
        code_map={"type": "computed", "from": "symbol", "method": "strip_exchange"},
        pull=PullConfig(
            url=f"{_center_base()}/v1/ext_board?id=ext_hy_ths",
            method="GET",
            response_path="",
            auth=_center_auth(),
            timeout_seconds=int(_CENTER_TIMEOUT_S),
            schedule_minutes=_FACTORY_SCHEDULE_MINUTES,
            enabled=True,
        ),
    )


def _presets() -> list[ExtConfig]:
    return [_concept_preset(), _industry_preset()]


def get_preset(config_id: str) -> ExtConfig | None:
    """按 id 取预设定义 (供 API 层校验 id 合法性)。"""
    for c in _presets():
        if c.id == config_id:
            return c
    return None


# 历代出厂 pull 配方指纹 — 命中即视为未改过的出厂值。
# 换源/改配方后, 老用户的出厂配置需要整体替换为新配方; 用户自己填过 URL 的不动。
# 凡是指向历史出厂源的 (整个 fuyao 域名) 都算出厂值 —— 用户不可能手打这个地址,
# 带 fanout 的两级配方也是出厂值, 不能因为「有 fanout」就当成自定义放过。
_RETIRED_FACTORY_PULLS: dict[str, tuple[dict, ...]] = {
    "ext_gn_ths": (
        # 换源前的自维护种子源
        {"url": "https://shy313.com/api/plugins/market_flow/exports/ths-concepts"},
    ),
    "ext_hy_ths": (
        {"url": "https://shy313.com/api/plugins/market_flow/exports/ths-industries"},
    ),
}
# 出厂 description 前缀 (历代文案) — 命中则同步为当前文案, 用户自定义描述不动
_FACTORY_DESC_PREFIXES = (
    "同花顺概念分类",
    "同花顺行业分类",
)


def _is_retired_factory_pull(config_id: str, pull: PullConfig | None) -> bool:
    """现有 pull 是否为历代出厂值 (不含当前配方), 需要补齐/替换为当前配方。

    True 的三种情形:
      - pull 为 None / 空 URL: 出厂空壳 (#199 之后、本次改动之前的形态)
      - URL 落在历史出厂源域名内 (fuyao, 含带 fanout 的两级配方)
      - URL 是中心配方但没有 fanout 且地址与当前出厂不符 (中心地址变更)
      - URL 命中历代出厂源指纹, 且未带 fanout
    其余带 fanout 的配置视为用户自建, 一律 False (绝不覆盖)。
    """
    if pull is None:
        return True
    url = (pull.url or "").strip()
    if not url:
        return True   # 空 URL 的空壳配置: 由出厂空壳演进而来, 需补齐
    if url.startswith(_FUYAO_BASE):
        return True   # 历史出厂源整域退役 (含带 fanout 的两级配方)
    if pull.fanout:
        return False  # 其余带 fanout 的两级配方 = 用户自建, 不碰
    factory = get_preset(config_id)
    if factory is not None and factory.pull is not None \
            and "/v1/ext_board" in url and url != factory.pull.url:
        return True   # 中心地址变更: 出厂 URL 跟着换
    return any(url == retired["url"] for retired in _RETIRED_FACTORY_PULLS.get(config_id, ()))


def _is_current_factory_pull(config_id: str, pull: PullConfig | None) -> bool:
    """现有 pull 是否仍是当前出厂配方 (url + fanout 逐字段一致)。

    用于「只改频率」的定向迁移: 配方没被动过 = 用户没自定义 = 频率可以跟着
    出厂值走; 改过 url 或 fanout 的不动。
    """
    if pull is None:
        return False
    factory = get_preset(config_id)
    if factory is None or factory.pull is None:
        return False
    if (pull.url or "").strip() != factory.pull.url:
        return False
    return (pull.fanout or {}) == (factory.pull.fanout or {})


async def ensure_builtin_presets(data_dir: Path) -> None:
    """启动时: 首次安装创建预设配置, 并把历代出厂空壳/旧配方补齐为当前配方。

    安全保证:
      - 创建仅发生在播种标记缺失时 (全新数据目录, 或老库首次升级到本机制);
        已播种后预设缺失 = 用户删除过, 绝不复活 (用户可能已接自有源,
        复活会叠加每日 710 次成分股调用)
      - 已存在且是用户自定义配置 → 跳过, 绝不覆盖用户数据
      - 仅当 pull 为空 / 命中历代出厂配方指纹时, 用当前完整配方替换
        (配方迁移不受播种标记限制, 存活表的出厂配方升级必须送达)
      - 频率: 仅当配方仍是出厂且频率仍是出厂(每天)时降频, 用户自定义不动
      - description 仅当命中出厂前缀时同步, 用户自定义描述不动
      - 只写 config.json (不拉数据), 失败只记 warning 不阻断启动

    数据获取: 由拉取调度器按 schedule_minutes 执行, 或用户在数据页点「拉取 → 执行」。
    """
    store = ExtConfigStore(data_dir)
    marker = data_dir / "ext_data" / _SEED_MARKER
    first_install = not marker.exists()
    for config in _presets():
        try:
            existing = store.get(config.id)
            if existing is None:
                if first_install:
                    store.upsert(config)
                    logger.info("内置扩展表 %s 配置已就绪 (含出厂拉取配方)", config.id)
                continue  # 已播种后缺失 = 用户删除过, 不复活

            changed = False
            if _is_retired_factory_pull(config.id, existing.pull):
                existing.pull = config.pull
                changed = True
            elif (
                existing.pull is not None
                and existing.pull.schedule_minutes == _RETIRED_FACTORY_SCHEDULE_MINUTES
                and _is_current_factory_pull(config.id, existing.pull)
            ):
                # 降频迁移: 只动「配方仍是出厂 + 频率仍是出厂(每天)」的存量配置。
                # 用户改过配方或自己调过频率 → 不碰。
                existing.pull.schedule_minutes = config.pull.schedule_minutes
                changed = True
            if not (existing.description or "").strip() or \
                    (existing.description or "").startswith(_FACTORY_DESC_PREFIXES):
                if existing.description != config.description:
                    existing.description = config.description
                    changed = True

            if changed:
                store.upsert(existing)
                logger.info("内置扩展表 %s 出厂配方已更新为当前版本", config.id)
        except Exception as e:  # noqa: BLE001 — 启动契约: 预设写入失败不阻断
            logger.warning("内置扩展表 %s 配置写入失败 (不影响启动): %s", config.id, e)
    if first_install:
        # 先建配置后落标记: 中途失败下次启动幂等重试 (已建的命中「已存在跳过」)
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(marker, "")
        except Exception as e:  # noqa: BLE001 — 启动契约: 标记失败不阻断
            logger.warning("内置预设播种标记写入失败 (下次启动会重试创建): %s", e)
