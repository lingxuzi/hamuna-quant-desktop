# H-Quant 品牌资产

图形：**赭石方印里挖出字母 H**（白文印）。全直角，方印 `#8F3A11`，H 挖空透底。
与 `frontend_v2/src/components/Logo.tsx`、`frontend_v2/public/favicon.svg`、
`website/assets/logo.svg` 同一组比例（256 网格：方印 28–228，立柱 64–100 / 156–192，
横梁 y 111–135）。

## 打包图标（唯一来源：`packaging/generate_icon.py`）

```bash
uv run --with pillow python packaging/generate_icon.py
```

| 文件 | 用途 |
| --- | --- |
| `icon.ico` | Windows 应用图标（16/24/32/48/64/128/256 七档，只在外沿加 12.5% 圆角） |
| `icon.icns` | macOS 应用图标（16–1024 十档） |
| `png/logo-app-1024.png` | 1024 透明底母版，供以后任何尺寸重切 |

不要手工编辑上面三个文件，改 `generate_icon.py` 里的 `BRAND` / `SEAL` / `H_RECTS` 后重跑。

## 旧版资产（方括号 + K 线，品牌紫）

`logo.svg`、`logo-dark.svg`、`logo-white.svg`、`logo-badge.svg`、
`logo-tile-{light,dark}.svg`、`logo-title.svg`、`logo-dark-title.svg`、
`png/logo-*.png`、`png/logo-badge-*.png`、`png/logo-tile-*`、`png/menu-icons-preview.png`
以及 `logo-proposals.html` 仍是旧标识，**仅历史留档**，新界面不要再引用。

## 使用规范

- 最小可用尺寸 16px；小于 32px 用预缩 PNG，不要把大图交给浏览器缩放
- 图形外保留 ≥ 1/8 图形宽度的净空
- 单色使用：印面用 `#8F3A11`（浅底）或纯白（深底/品牌色底），H 永远透底或反色
- 不要在印面上叠加渐变、描边、投影