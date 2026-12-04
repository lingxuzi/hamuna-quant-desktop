"""PyInstaller 运行时钩子 — lite 版打标。

只在 HQUANT_FRONTEND=lite 时被 hquant.spec 挂上 (runtime_hooks)。它在应用代码
之前执行, 把 PROFILE=lite 塞进环境变量, pydantic-settings 随后读到的
Settings.profile 就是 lite —— app/main.py 的 _LITE_ROUTERS 白名单才生效。

setdefault 而非直接赋值: 用户显式设了 PROFILE=full 时尊重用户的。
"""
import os

os.environ.setdefault("PROFILE", "lite")
