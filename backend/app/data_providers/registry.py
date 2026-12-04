"""内置数据源注册表 —— 内置 provider 类的唯一真相源。

内置源 = 随应用分发、无需用户额外配置的行情源。当前唯一内置源是 center
(团队数据中心插件, 实现见 app/plugins/center)。eltdx 内置源已移除。账号与
入网在公网 tracker, 数据面在中心; 两者任一配置了就走 center 模式, 都不配则
本地密码 + 本地数据源。

实例仍由 app.data_providers.custom.loader 持有 (ManagedProvider 负责热替换与
在途请求保护); 本模块只回答「哪个名字对应哪个类」。数据源插件 (tdxquant/
自定义) 机制不变, 它们仍通过插件清单动态加载。
"""
from __future__ import annotations

from app.plugins.center.provider import CenterProvider

_PROVIDERS = {
    "center": CenterProvider,
}


def builtin_names() -> set[str]:
    """内置源名字集合。"""
    return set(_PROVIDERS)


def provider_class(name: str):
    """内置 provider 类; 名字不是内置源时返回 None (调用方自行回退)。"""
    return _PROVIDERS.get((name or "").lower())
