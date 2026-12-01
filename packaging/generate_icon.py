"""生成客户端打包图标 — brand/icon.ico / brand/icon.icns / brand/png/logo-app-1024.png。

图形: 赭石方印里挖出字母 H (白文印)。全直角, 与 frontend_v2/src/components/Logo.tsx
同一组比例 (方印 28–228/256, 立柱 64–100 与 156–192, 横梁 y 111–135)。
圆角只加在卡的外沿 (12.5%), 平台自己再裁一次也无碍。

跑法: uv run --with pillow python packaging/generate_icon.py
"""

from pathlib import Path

from PIL import Image, ImageDraw

BRAND = (143, 58, 17)  # #8F3A11 深赭石
INK = (255, 255, 255)
SS = 4  # 超采样倍率, 抗锯齿靠降采样

# 方印坐标 (256 网格) → 白文 H 的三块矩形
SEAL = (28, 28, 228, 228)
H_RECTS = [
    (64, 66, 100, 192),  # 左立柱
    (156, 66, 192, 192),  # 右立柱
    (100, 111, 156, 135),  # 横梁
]
RADIUS = 32  # 256 网格上的圆角 12.5%


def draw(size: int) -> Image.Image:
    """画一张 size×size 的图标: 赭石圆角卡 + 白 H。"""
    s = size * SS
    k = s / 256
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 圆角卡: 用超采样尺寸画圆角矩形, 一次画完
    d.rounded_rectangle(
        (SEAL[0] * k, SEAL[1] * k, SEAL[2] * k, SEAL[3] * k),
        radius=RADIUS * k,
        fill=BRAND,
    )
    for x0, y0, x1, y1 in H_RECTS:
        d.rectangle((x0 * k, y0 * k, x1 * k, y1 * k), fill=INK)
    return img.resize((size, size), Image.LANCZOS)


def write_icns(layers: dict[bytes, Image.Image], path: Path) -> None:
    """按 ICNS 容器格式写: 'icns' + 总长 + [类型 + 长度 + PNG 负载]*。"""
    import io
    import struct

    body = b""
    for typ, img in layers.items():
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        payload = buf.getvalue()
        body += typ + struct.pack(">I", len(payload) + 8) + payload
    path.write_bytes(b"icns" + struct.pack(">I", len(body) + 8) + body)


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    png_dir = root / "brand" / "png"
    png_dir.mkdir(parents=True, exist_ok=True)

    # 1024 母版 (透明底), 供后续任何尺寸重切
    master = draw(1024)
    master.save(png_dir / "logo-app-1024.png")

    # Windows .ico — Pillow 会为每个尺寸单独缩放出图
    ico = draw(256)
    icoSizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    ico.save(root / "brand" / "icon.ico", sizes=icoSizes)

    # macOS .icns — 标准 10 档
    write_icns(
        {
            b"icp4": draw(16),
            b"icp5": draw(32),
            b"ic11": draw(32),
            b"ic12": draw(64),
            b"ic07": draw(128),
            b"ic13": draw(256),
            b"ic08": draw(256),
            b"ic14": draw(512),
            b"ic09": draw(512),
            b"ic10": draw(1024),
        },
        root / "brand" / "icon.icns",
    )
    print("已生成 brand/icon.ico, brand/icon.icns, brand/png/logo-app-1024.png")


if __name__ == "__main__":
    main()