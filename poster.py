"""把光秃秃的二维码做成一张投喂海报：金额、平台、有效期、感谢语都在上面。

依赖 Pillow；中文字体走 Noto CJK（找不到就顺着候选表往下退，最后退回默认字体，
排版塌一点也不至于发不出去）。
"""

from __future__ import annotations

import os
import time
from pathlib import Path

W, H = 800, 1000

BG_TOP = (255, 246, 249)
BG_BOTTOM = (255, 223, 236)
INK = (92, 74, 82)
INK_SOFT = (124, 104, 113)
PINK = (232, 106, 139)
PINK_DEEP = (214, 74, 116)
GREY = (163, 146, 154)
WHITE = (255, 255, 255)

# 字体候选：(路径模板, ttc 里的索引)。Noto CJK 合集里 0=JP 1=KR 2=SC 3=TC 4=HK（各家打包不完全一致，
# 所以索引只作为提示，装不上就往下走）。窗/macOS 各留一条，插件在别人机器上也能出图。
_FONT_CANDIDATES = [
    ("/usr/share/fonts/noto-cjk/NotoSansCJK-{w}.ttc", 2),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-{w}.ttc", 2),
    ("/usr/share/fonts/google-noto-cjk/NotoSansCJK-{w}.ttc", 2),
    ("/usr/share/fonts/truetype/noto/NotoSansCJK-{w}.ttc", 2),
    ("/usr/share/fonts/noto-cjk/NotoSansCJKsc-{w}.otf", 0),
    ("/usr/share/fonts/opentype/noto/NotoSansCJKsc-{w}.otf", 0),
    ("/System/Library/Fonts/PingFang.ttc", 0),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ("C:/Windows/Fonts/msyh.ttc", 0),
    ("C:/Windows/Fonts/simhei.ttf", 0),
]
_SERIF_CANDIDATES = [
    ("/usr/share/fonts/noto-cjk/NotoSerifCJK-{w}.ttc", 2),
    ("/usr/share/fonts/opentype/noto/NotoSerifCJK-{w}.ttc", 2),
    ("/usr/share/fonts/google-noto-cjk/NotoSerifCJK-{w}.ttc", 2),
    ("/usr/share/fonts/truetype/noto/NotoSerifCJK-{w}.ttc", 2),
    ("/usr/share/fonts/noto-cjk/NotoSerifCJKsc-{w}.otf", 0),
    ("/usr/share/fonts/opentype/noto/NotoSerifCJKsc-{w}.otf", 0),
    ("/System/Library/Fonts/Songti.ttc", 0),
    ("C:/Windows/Fonts/simsun.ttc", 0),
]
# 兜底：系统里任意一款能写中文的字体（Noto CJK 没装但装了思源/文泉驿/小米字体）
_FALLBACK_FONTS = [
    "/usr/share/fonts/adobe-source-han-sans/SourceHanSansCN-Regular.otf",
    "/usr/share/fonts/adobe-source-han-sans/SourceHanSansCN-Bold.otf",
    "/usr/share/fonts/opentype/source-han-sans/SourceHanSansCN-Regular.otf",
    "/usr/share/fonts/wenquanyi/wqy-microhei/wqy-microhei.ttc",
    "/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc",
    "/usr/share/fonts/TTF/MiSans VF.ttf",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
]

_cache: dict = {}


def _try_font(path: str, size: int, index: int = 0):
    from PIL import ImageFont
    if not os.path.exists(path):
        return None
    try:
        return ImageFont.truetype(path, size, index=index)
    except Exception:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            return None


def _font(size: int, weight: str = "Regular", serif: bool = False):
    """按 weight（Regular/Bold）与字体类型找一款可用的中文字体。"""
    key = (size, weight, serif)
    if key in _cache:
        return _cache[key]

    from PIL import ImageFont

    # 粗体缺失时退回同族常规体，比位图字体好看得多
    weights = [weight] if weight == "Regular" else [weight, "Regular"]
    for w in weights:
        table = _SERIF_CANDIDATES if (serif and w == "Regular") else _FONT_CANDIDATES
        for tpl, idx in table:
            f = _try_font(tpl.format(w=w), size, idx)
            if f is not None:
                _cache[key] = f
                return f
    for p in _FALLBACK_FONTS:
        f = _try_font(p, size, 0)
        if f is not None:
            _cache[key] = f
            return f

    f = ImageFont.load_default(size)
    _cache[key] = f
    return f


def _gradient(w: int, h: int, top, bottom):
    from PIL import Image
    img = Image.new("RGB", (w, h))
    px = img.load()
    for y in range(h):
        t = y / max(1, h - 1)
        c = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        for x in range(w):
            px[x, y] = c
    return img


def _decor(canvas):
    """右上、左下两团很淡的圆，给平铺的渐变一点层次。"""
    from PIL import Image, ImageDraw
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.ellipse((-140, -180, 420, 380), fill=(255, 255, 255, 70))
    d.ellipse((560, 720, 980, 1140), fill=(232, 106, 139, 26))
    return Image.alpha_composite(canvas.convert("RGBA"), layer).convert("RGB")


def _gradient_text(canvas, xy, text, font, c1, c2, anchor="mm"):
    """用渐变填充文字：先画遮罩，再用遮罩把渐变贴上去。"""
    from PIL import Image, ImageDraw
    mask = Image.new("L", canvas.size, 0)
    ImageDraw.Draw(mask).text(xy, text, font=font, fill=255, anchor=anchor)
    grad = _gradient(canvas.width, canvas.height, c1, c2)
    canvas.paste(grad, (0, 0), mask)


def _wrap(draw, text: str, font, max_w: int) -> list:
    """按像素宽度折行，中文逐字断，英文按空格断（空格断不开时才退化成逐字）。"""
    out = []
    for raw in str(text).split("\n"):
        line = ""
        for ch in raw:
            probe = line + ch
            if not line or draw.textlength(probe, font=font) <= max_w:
                line = probe
                continue
            # 英文尽量在空格处断
            if " " in line and ch != " ":
                cut = line.rfind(" ")
                if cut > 0:
                    out.append(line[:cut])
                    line = line[cut + 1:] + ch
                    continue
            out.append(line)
            line = ch
        out.append(line)
    return out


def make_poster(qr_path: str, out_path: str, amount: str, expire_at,
                order_id: str = "", platform: str = "DeepSeek",
                thanks: str = "谢谢投喂喵～糖分已经收到了",
                title: str = "给晴月投喂", tz_offset_hours: int = 8,
                method: str = "WECHAT") -> str:
    from PIL import Image, ImageDraw

    canvas = _decor(_gradient(W, H, BG_TOP, BG_BOTTOM))

    # 所有文字都先画在一层 RGBA 上，最后整体合成，
    # 免得半透明的圆角矩形标签被后面的文字盖住
    text_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(text_layer)

    f_badge = _font(22)
    f_title = _font(52, "Bold")
    f_amount = _font(66, "Bold")
    f_meta = _font(22)
    f_exp = _font(24)
    f_thanks = _font(30, serif=True)
    f_foot = _font(18)

    cx = W // 2

    # ── 顶部小标签 ──
    label = f"{platform} · 饭钱罐子"
    tw = d.textlength(label, font=f_badge)
    bh = 38
    bw = tw + 36
    d.rounded_rectangle((cx - bw / 2, 46, cx + bw / 2, 46 + bh), radius=bh / 2,
                        fill=(232, 106, 139, 30))
    d.text((cx, 46 + bh / 2), label, font=f_badge, fill=INK_SOFT + (255,), anchor="mm")

    # ── 标题 ──
    d.text((cx, 142), title, font=f_title, fill=INK + (255,), anchor="mm")

    # ── 金额（渐变）──
    try:
        shown = "%.2f" % float(amount)
    except Exception:
        shown = str(amount)
    amount_text = f"¥ {shown}"
    mask = Image.new("L", canvas.size, 0)
    ImageDraw.Draw(mask).text((cx, 222), amount_text, font=f_amount, fill=255, anchor="mm")
    text_layer.paste(_gradient(W, H, PINK_DEEP, PINK).convert("RGBA"), (0, 0), mask)

    # ── 二维码卡片（这一块是实心的，直接画在主画布上）──
    card = (72, 286, W - 72, 812)
    shadow = (card[0] + 5, card[1] + 10, card[2] + 5, card[3] + 10)
    ImageDraw.Draw(canvas).rounded_rectangle(shadow, radius=36, fill=(236, 212, 224))
    ImageDraw.Draw(canvas).rounded_rectangle(card, radius=36, fill=WHITE)

    qr = Image.open(qr_path).convert("RGB")
    side = 424
    qr = qr.resize((side, side), Image.NEAREST)
    canvas.paste(qr, ((W - side) // 2, card[1] + 46))

    way = {"WECHAT": "微信", "ALIPAY": "支付宝", "CMB_UNIONPAY": "云闪付"}.get(
        str(method or "").upper(), str(method or "").capitalize())
    tail = (order_id or "")[-6:]
    meta = f"{way}扫码 · 订单 …{tail}" if tail else f"{way}扫码投喂"
    d.text((cx, card[3] - 46), meta, font=f_meta, fill=GREY + (255,), anchor="mm")

    # ── 有效期 ──
    try:
        exp = time.strftime("%m-%d %H:%M",
                            time.gmtime(int(expire_at) + int(tz_offset_hours) * 3600))
    except Exception:
        exp = "2 小时内"
    d.text((cx, 856), f"有效期至 {exp}", font=f_exp, fill=INK_SOFT + (255,), anchor="mm")

    # ── 感谢语（最多两行，行距 42，压不到页脚）──
    y = 900
    for line in _wrap(d, thanks, f_thanks, W - 180)[:2]:
        d.text((cx, y), line.strip(), font=f_thanks, fill=PINK + (255,), anchor="mm")
        y += 42

    d.text((cx, H - 16), "晴月 · CelestMoon", font=f_foot, fill=GREY + (255,), anchor="mm")

    canvas = Image.alpha_composite(canvas.convert("RGBA"), text_layer).convert("RGB")

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, "PNG")
    return str(out)
