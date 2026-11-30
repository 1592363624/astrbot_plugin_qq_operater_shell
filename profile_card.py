"""
资料卡（群成员名片）渲染

左侧头像 + 右侧信息面板：
- 主色按性别取（女粉 / 男蓝 / 未知灰），面板分昼夜两套配色
- 群等级用皇冠/太阳/月亮/星星矢量图标表示，可再叠加群荣誉徽章
- 所有图标用 Pillow 矢量绘制（带竖向渐变），不依赖 emoji 字体，跨平台一致

绘制工具函数（字体、混色、折行、头像下载）复用 checkin_card，避免两份实现。
"""

from __future__ import annotations

import asyncio
import io
import math
import warnings
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw

from .checkin_card import (
    _mix as mix_color,
    _rgb as hex_rgb,
    _text_width,
    fetch_avatar,
    font,
)

W, H = 1080, 620
SS = 2  # 超采样倍数
PORTRAIT_W = 540
RADIUS = 26
PAD = 46  # 面板内边距

_DAY = {
    "panel_top": "#FFFFFF",
    "panel_bottom": "#EEF0F5",
    "text": "#1B1D23",
    "sub": "#8A8E99",
    "seam": (0, 0, 0, 16),
    "watermark": (0, 0, 0, 12),
}

_NIGHT = {
    "panel_top": "#2A2A30",
    "panel_bottom": "#131316",
    "text": "#F4F5F9",
    "sub": "#8D93A0",
    "seam": (0, 0, 0, 60),
    "watermark": (255, 255, 255, 10),
}

# 性别 -> (浅色端, 深色端)；白天用更深的色阶保证对比度
_ACCENTS = {
    "female": {"day": ("#F0568E", "#C92C6B"), "night": ("#FFA8C8", "#FF6D9F")},
    "male": {"day": ("#2F7FE0", "#1B5FBB"), "night": ("#96CBFF", "#4E9BFF")},
    "unknown": {"day": ("#6E7683", "#4C535E"), "night": ("#C3C9D6", "#98A0AE")},
}

_GOLD = ("#FFE9A8", "#EFA22A")
_GOLD_DEEP = "#B97710"

# 群荣誉 -> (图标名, 色调, 说明)，顺序即渲染顺序
HONORS: dict[str, tuple[str, str, str]] = {
    "talkative": ("crown", "ruby", "龙王"),
    "legend": ("flame", "gold", "群聊炽焰"),
    "performer": ("flame", "gold", "群聊之火"),
    "strong_newbie": ("bubble", "gold", "冒泡王"),
    "emotion": ("smiley", "gold", "快乐源泉"),
}

_ICON_CACHE: dict[tuple, Image.Image] = {}


# ---------------- 绘制工具 ----------------


def _paint(img: Image.Image, mask: Image.Image, top: str, bottom: str) -> None:
    """把 mask 区域填成竖向渐变，用于图标主体"""
    bbox = mask.getbbox()
    if not bbox:
        return
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    strip = Image.new("RGB", (1, h))
    c0, c1 = hex_rgb(top), hex_rgb(bottom)
    for y in range(h):
        strip.putpixel((0, y), mix_color(c0, c1, y / max(1, h - 1)))
    img.paste(strip.resize((w, h), Image.Resampling.BILINEAR), (bbox[0], bbox[1]), mask.crop(bbox))


def _star_points(cx, cy, ro, ri, n=5, rot=-math.pi / 2) -> list[tuple[float, float]]:
    pts = []
    for i in range(n * 2):
        angle = rot + i * math.pi / n
        radius = ro if i % 2 == 0 else ri
        pts.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return pts


def _fit(draw: ImageDraw.ImageDraw, text: str, f, max_width: float) -> str:
    """超宽时截断并补省略号"""
    text = str(text or "")
    if _text_width(draw, text, f) <= max_width:
        return text
    while text and _text_width(draw, text + "…", f) > max_width:
        text = text[:-1]
    return (text + "…") if text else "…"


def _paste_gradient_text(
    canvas: Image.Image, xy, text: str, f, colors: tuple[str, str], anchor="la"
) -> int:
    """按渐变填充文字（群名片主标题），返回文字宽度"""
    mask = Image.new("L", canvas.size, 0)
    ImageDraw.Draw(mask).text(xy, text, font=f, fill=255, anchor=anchor)
    bbox = mask.getbbox()
    if not bbox:
        return 0
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    strip = Image.new("RGB", (w, 1))
    c0, c1 = hex_rgb(colors[0]), hex_rgb(colors[1])
    for x in range(w):
        strip.putpixel((x, 0), mix_color(c0, c1, x / max(1, w - 1)))
    canvas.paste(strip.resize((w, h), Image.Resampling.BILINEAR), (bbox[0], bbox[1]), mask.crop(bbox))
    return w


# ---------------- 矢量图标 ----------------


def _draw_icon(name: str, s: int, tone: str = "gold") -> Image.Image:
    """在 s×s 画布上绘制图标（内部 4 倍超采样后缩回）；tone 仅影响皇冠配色"""
    scale = 4
    side = s * scale
    img = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def p(v: float) -> float:
        return v * side

    def mask_shape(draw_fn) -> Image.Image:
        m = Image.new("L", (side, side), 0)
        draw_fn(ImageDraw.Draw(m))
        return m

    gold_top, gold_bottom = _GOLD
    gold_deep = _GOLD_DEEP
    if name == "crown" and tone == "ruby":
        # 龙王：红色皇冠，避免和等级皇冠撞色
        gold_top, gold_bottom, gold_deep = "#FFC0B4", "#DB3A3A", "#A31F1F"

    if name == "star":
        pts = _star_points(p(0.5), p(0.52), p(0.47), p(0.19))
        _paint(img, mask_shape(lambda md: md.polygon(pts, fill=255)), *_GOLD)
        d.line(pts + [pts[0]], fill=_GOLD_DEEP, width=max(1, int(p(0.02))))
    elif name == "crown":
        pts = [
            (p(0.09), p(0.74)), (p(0.05), p(0.29)), (p(0.27), p(0.51)),
            (p(0.50), p(0.15)), (p(0.73), p(0.51)), (p(0.95), p(0.29)),
            (p(0.91), p(0.74)),
        ]
        m = mask_shape(
            lambda md: (
                md.polygon(pts, fill=255),
                md.rounded_rectangle(
                    (p(0.10), p(0.72), p(0.90), p(0.90)), radius=p(0.07), fill=255
                ),
            )
        )
        _paint(img, m, gold_top, gold_bottom)
        for cx, cy in ((0.05, 0.29), (0.50, 0.15), (0.95, 0.29)):
            r = p(0.055)
            d.ellipse(
                (p(cx) - r, p(cy) - r, p(cx) + r, p(cy) + r),
                fill="#FFF4CE" if tone != "ruby" else "#FFE6E0",
            )
    elif name == "sun":
        def _sun(md):
            md.ellipse(
                (p(0.24), p(0.24), p(0.76), p(0.76)), fill=255
            )
            for i in range(8):
                a = i * math.pi / 4
                cx, cy = p(0.5), p(0.5)
                r0, r1, half = p(0.33), p(0.49), p(0.055)
                tip = (cx + r1 * math.cos(a), cy + r1 * math.sin(a))
                left = (cx + r0 * math.cos(a - half / 0.33), cy + r0 * math.sin(a - half / 0.33))
                right = (cx + r0 * math.cos(a + half / 0.33), cy + r0 * math.sin(a + half / 0.33))
                md.polygon([tip, left, right], fill=255)
        _paint(img, mask_shape(_sun), *_GOLD)
    elif name == "moon":
        def _moon(md):
            md.ellipse((p(0.06), p(0.10), p(0.94), p(0.98)), fill=255)
            md.ellipse((p(0.32), p(-0.08), p(1.16), p(0.76)), fill=0)
        _paint(img, mask_shape(_moon), "#FFEFC0", "#F0A82E")
    elif name == "flame":
        def _flame(md):
            md.polygon([(p(0.50), p(0.03)), (p(0.76), p(0.52)), (p(0.24), p(0.52))], fill=255)
            md.ellipse((p(0.14), p(0.40), p(0.86), p(0.96)), fill=255)
        _paint(img, mask_shape(_flame), "#FFC45C", "#F04B23")
        d.ellipse((p(0.31), p(0.56), p(0.69), p(0.90)), fill="#FFE39A")
    elif name == "bubble":
        def _bubble(md):
            md.ellipse((p(0.06), p(0.06), p(0.94), p(0.78)), fill=255)
            md.polygon([(p(0.30), p(0.68)), (p(0.52), p(0.68)), (p(0.30), p(0.96))], fill=255)
        _paint(img, mask_shape(_bubble), "#9FD8FF", "#3D8BE0")
        for cx in (0.32, 0.50, 0.68):
            r = p(0.055)
            d.ellipse((p(cx) - r, p(0.36) - r, p(cx) + r, p(0.36) + r), fill="#FFFFFF")
    elif name == "smiley":
        for i in range(10):
            a = i * math.pi / 5
            cx, cy = p(0.5) + p(0.36) * math.cos(a), p(0.5) + p(0.36) * math.sin(a)
            r = p(0.13)
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill="#FFA9CC")
        d.ellipse((p(0.18), p(0.18), p(0.82), p(0.82)), fill="#FFDCE9")
        for cx in (0.38, 0.62):
            r = p(0.035)
            d.ellipse((p(cx) - r, p(0.43) - r, p(cx) + r, p(0.43) + r), fill="#B8446E")
        d.arc((p(0.31), p(0.40), p(0.69), p(0.72)), start=20, end=160, fill="#B8446E", width=max(1, int(p(0.03))))
    elif name == "gem":
        pts = [
            (p(0.50), p(0.04)), (p(0.93), p(0.28)), (p(0.93), p(0.54)),
            (p(0.50), p(0.96)), (p(0.07), p(0.54)), (p(0.07), p(0.28)),
        ]
        _paint(img, mask_shape(lambda md: md.polygon(pts, fill=255)), "#FFB3D8", "#D6357B")
        d.polygon(
            [(p(0.50), p(0.04)), (p(0.93), p(0.28)), (p(0.50), p(0.44)), (p(0.07), p(0.28))],
            fill=(255, 255, 255, 110),
        )
        d.line([(p(0.50), p(0.44)), (p(0.50), p(0.96))], fill=(255, 255, 255, 120), width=max(1, int(p(0.02))))
    elif name == "medal":
        pts = _star_points(p(0.5), p(0.5), p(0.48), p(0.35), n=12)
        _paint(img, mask_shape(lambda md: md.polygon(pts, fill=255)), "#FFDD8A", "#E08C15")
        d.ellipse((p(0.34), p(0.34), p(0.66), p(0.66)), fill="#FFF3CE")
        d.ellipse((p(0.42), p(0.42), p(0.58), p(0.58)), fill="#D98A12")
    elif name == "chat":
        def _chat(md):
            md.rounded_rectangle(
                (p(0.05), p(0.14), p(0.95), p(0.74)), radius=p(0.16), fill=255
            )
            md.polygon([(p(0.26), p(0.70)), (p(0.48), p(0.70)), (p(0.30), p(0.95))], fill=255)
        _paint(img, mask_shape(_chat), "#C6D2FF", "#7285E8")
        for cx in (0.28, 0.46, 0.64):
            r = p(0.045)
            d.ellipse((p(cx) - r, p(0.42) - r, p(cx) + r, p(0.42) + r), fill="#FFFFFF")
    elif name == "member":
        def _member(md):
            md.ellipse((p(0.21), p(0.12), p(0.51), p(0.42)), fill=255)
            md.pieslice((p(0.08), p(0.46), p(0.64), p(1.02)), start=180, end=360, fill=255)
            md.rounded_rectangle((p(0.70), p(0.52), p(0.92), p(0.60)), radius=p(0.04), fill=255)
            md.rounded_rectangle((p(0.77), p(0.45), p(0.85), p(0.67)), radius=p(0.04), fill=255)
        _paint(img, mask_shape(_member), "#B4EBCC", "#3F9E76")
    elif name == "planet":
        def _planet(md):
            md.ellipse((p(0.14), p(0.14), p(0.86), p(0.86)), fill=255)
        _paint(img, mask_shape(_planet), "#A8C6FF", "#4F6BD8")
        d.arc((p(0.02), p(0.40), p(0.98), p(0.66)), start=185, end=355, fill="#F1F4FF", width=max(1, int(p(0.05))))
    else:  # 兜底小圆点
        d.ellipse((p(0.2), p(0.2), p(0.8), p(0.8)), fill="#B0B6C2")

    return img.resize((s, s), Image.Resampling.LANCZOS)


def icon(name: str, size: int, tone: str = "gold") -> Image.Image:
    key = (name, size, tone)
    cached = _ICON_CACHE.get(key)
    if cached is None:
        cached = _draw_icon(name, size, tone)
        if len(_ICON_CACHE) > 256:
            _ICON_CACHE.clear()
        _ICON_CACHE[key] = cached
    return cached


def _gender_icon(sex: str, color: str, size: int) -> Image.Image:
    """男/女/未知 符号（线稿），尺寸较大时单独绘制避免缓存键冲突"""
    key = ("gender_" + sex, size, color)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached

    scale = 4
    side = size * scale
    img = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    rgb = hex_rgb(color) + (255,)
    width = max(2, int(side * 0.055))

    def p(v: float) -> float:
        return v * side

    if sex == "female":
        d.ellipse((p(0.20), p(0.06), p(0.66), p(0.52)), outline=rgb, width=width)
        d.line([(p(0.43), p(0.52)), (p(0.43), p(0.95))], fill=rgb, width=width)
        d.line([(p(0.26), p(0.80)), (p(0.60), p(0.80))], fill=rgb, width=width)
    elif sex == "male":
        d.ellipse((p(0.06), p(0.32), p(0.56), p(0.82)), outline=rgb, width=width)
        d.line([(p(0.44), p(0.44)), (p(0.80), p(0.08))], fill=rgb, width=width)
        d.line([(p(0.56), p(0.08)), (p(0.80), p(0.08))], fill=rgb, width=width)
        d.line([(p(0.80), p(0.08)), (p(0.80), p(0.32))], fill=rgb, width=width)
    else:
        d.ellipse((p(0.22), p(0.22), p(0.78), p(0.78)), outline=rgb, width=width)
        d.arc((p(0.40), p(0.36), p(0.60), p(0.56)), start=200, end=340, fill=rgb, width=width)

    out = img.resize((size, size), Image.Resampling.LANCZOS)
    _ICON_CACHE[key] = out
    return out


def level_icons(level: int, limit: int = 8) -> list[str]:
    """把群等级换算成 皇冠/太阳/月亮/星星（4 进制：4星=1月，4月=1日，4日=1冠）"""
    try:
        level = max(0, min(999, int(level)))
    except (TypeError, ValueError):
        return []
    icons = (
        ["crown"] * (level // 64)
        + ["sun"] * ((level % 64) // 16)
        + ["moon"] * ((level % 16) // 4)
        + ["star"] * (level % 4)
    )
    return icons[:limit]


# ---------------- 卡片数据 ----------------


@dataclass
class ProfileData:
    nickname: str = "群友"
    card_name: str = ""  # 群名片（空则用昵称）
    group_name: str = ""
    sex: str = "unknown"
    level: int = 0
    level_text: str = "LV.0"
    title: str = "成员"
    join_text: str = "-"
    last_text: str = "-"
    honors: list[str] = field(default_factory=list)
    footer: str = ""
    night: bool = False
    avatar: bytes | None = None
    label_level: str = "等级"
    label_join: str = "入群"
    label_title: str = "头衔"
    label_last: str = "发言"


def _cover(raw: bytes | None, width: int, height: int) -> Image.Image | None:
    """把图片裁成铺满区域的竖图；人像偏上裁切，避免切掉头部"""
    if not raw:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            src = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        return None
    if src.width < 2 or src.height < 2:
        return None
    scale = max(width / src.width, height / src.height)
    nw, nh = max(width, int(src.width * scale + 0.5)), max(height, int(src.height * scale + 0.5))
    src = src.resize((nw, nh), Image.Resampling.LANCZOS)
    left = (nw - width) // 2
    top = int((nh - height) * 0.30)
    return src.crop((left, top, left + width, top + height))


def _placeholder_portrait(nickname: str, size: tuple[int, int], accent) -> Image.Image:
    width, height = size
    img = Image.new("RGB", (width, height), accent[1])
    strip = Image.new("RGB", (width, 1))
    c0, c1 = hex_rgb(accent[0]), hex_rgb(accent[1])
    for x in range(width):
        strip.putpixel((x, 0), mix_color(c0, c1, x / max(1, width - 1)))
    img.paste(strip.resize((width, height), Image.Resampling.BILINEAR), (0, 0))
    d = ImageDraw.Draw(img)
    initial = (nickname or "?").strip()[:1] or "?"
    f = font(int(height * 0.34), bold=True)
    d.text((width / 2, height / 2), initial, font=f, fill=(255, 255, 255), anchor="mm")
    return img


def _render_sync(data: ProfileData, out_path: Path) -> Path:
    night = data.night
    theme = _NIGHT if night else _DAY
    accent = _ACCENTS.get(data.sex) or _ACCENTS["unknown"]
    accent = accent["night" if night else "day"]
    text_color = hex_rgb(theme["text"]) + (255,)
    sub_color = hex_rgb(theme["sub"]) + (255,)

    canvas = Image.new("RGBA", (W * SS, H * SS), (0, 0, 0, 0))

    # ---- 右侧面板：竖向渐变 ----
    panel_w = (W - PORTRAIT_W) * SS
    strip = Image.new("RGB", (1, H * SS))
    c0, c1 = hex_rgb(theme["panel_top"]), hex_rgb(theme["panel_bottom"])
    for y in range(H * SS):
        strip.putpixel((0, y), mix_color(c0, c1, y / (H * SS - 1)))
    canvas.paste(strip.resize((panel_w, H * SS), Image.Resampling.BILINEAR), (PORTRAIT_W * SS, 0))

    # ---- 左侧头像 ----
    portrait = _cover(data.avatar, PORTRAIT_W * SS, H * SS)
    if portrait is None:
        portrait = _placeholder_portrait(data.nickname, (PORTRAIT_W * SS, H * SS), accent)
    canvas.paste(portrait, (0, 0))

    # 接缝阴影：让左右两块自然过渡
    shadow_w = 56 * SS
    shadow = Image.new("RGBA", (shadow_w, H * SS), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    for x in range(shadow_w):
        alpha = int(theme["seam"][3] * (x / shadow_w) ** 1.6)
        sd.line([(x, 0), (x, H * SS)], fill=(0, 0, 0, alpha))
    canvas.alpha_composite(shadow, ((PORTRAIT_W) * SS - shadow_w, 0))

    draw = ImageDraw.Draw(canvas, "RGBA")

    # ---- 右上角性别符号（超出边界被圆角裁掉；性别未知时不画）----
    if data.sex in ("male", "female"):
        sym_size = 190 * SS
        symbol = _gender_icon(data.sex, accent[1], sym_size)
        canvas.alpha_composite(symbol, (W * SS - sym_size + 30 * SS, -26 * SS))

    # ---- 文本块 ----
    x0 = (PORTRAIT_W + PAD) * SS
    max_w = (W - PAD) * SS - x0
    name1 = (data.card_name or data.nickname or "群友").strip()
    name_font = font(int(42 * SS), bold=True)
    name1 = _fit(draw, name1, name_font, max_w)

    y = 104 * SS
    _paste_gradient_text(canvas, (x0, y), name1, name_font, accent)
    y += 60 * SS

    nickname = (data.nickname or "").strip()
    if nickname and nickname != name1:
        nick_font = font(int(34 * SS), bold=True)
        draw.text(
            (x0, y), _fit(draw, nickname, nick_font, max_w), font=nick_font, fill=text_color
        )
        y += 48 * SS
    else:
        y -= 4 * SS

    # ---- 徽章行：群荣誉 + 群等级图标 ----
    badge_y = max(y + 14 * SS, 224 * SS)
    badge_size = 34 * SS
    badge_gap = 7 * SS
    bx = x0
    for honor in data.honors:
        spec = HONORS.get(honor)
        if not spec:
            continue
        name, tone, _label = spec
        canvas.alpha_composite(icon(name, badge_size, tone), (int(bx), int(badge_y)))
        bx += badge_size + badge_gap
    for name in level_icons(data.level):
        canvas.alpha_composite(icon(name, badge_size), (int(bx), int(badge_y)))
        bx += badge_size + badge_gap

    # ---- 四项数据 ----
    label_font = font(int(20 * SS))
    value_font = font(int(24 * SS), bold=True)
    # 第一列只放短值（LV.x / 头衔），第二列放日期，按内容分配列宽
    col_widths = [180 * SS, 252 * SS]
    rows = [
        [
            ("gem", data.label_level, data.level_text),
            ("member", data.label_join, data.join_text),
        ],
        [
            ("medal", data.label_title, data.title),
            ("chat", data.label_last, data.last_text),
        ],
    ]
    for r, row in enumerate(rows):
        cy = (372 + r * 86) * SS
        for c, (icon_name, label, value) in enumerate(row):
            cx = x0 if c == 0 else x0 + col_widths[0] + 16 * SS
            icon_px = 26 * SS
            canvas.alpha_composite(icon(icon_name, icon_px), (int(cx), int(cy - icon_px / 2)))
            draw.text((cx + icon_px + 10 * SS, cy), label, font=label_font, fill=sub_color, anchor="lm")
            value_x = cx + icon_px + 10 * SS + 52 * SS
            value_max = cx + col_widths[c] - value_x
            # 日期这类长值先逐级缩小字号，实在放不下才截断
            size = 24
            value_font_cur = value_font
            while _text_width(draw, value, value_font_cur) > value_max and size > 18:
                size -= 2
                value_font_cur = font(int(size * SS), bold=True)
            draw.text(
                (value_x, cy),
                _fit(draw, value, value_font_cur, value_max),
                font=value_font_cur,
                fill=text_color,
                anchor="lm",
            )

    # ---- 底部文案 ----
    if data.footer:
        footer_font = font(int(18 * SS))
        draw.text(
            (x0, 552 * SS), _fit(draw, data.footer, footer_font, max_w), font=footer_font, fill=sub_color
        )

    # ---- 边框 + 圆角 ----
    draw.rounded_rectangle(
        (SS, SS, W * SS - SS, H * SS - SS),
        radius=RADIUS * SS,
        outline=hex_rgb(accent[0]) + (70 if night else 55,),
        width=max(1, int(1.5 * SS)),
    )
    mask = Image.new("L", canvas.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, W * SS - 1, H * SS - 1), radius=RADIUS * SS, fill=255
    )
    canvas.putalpha(mask)

    card = canvas.resize((W, H), Image.Resampling.LANCZOS)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    card.save(out_path, "PNG")
    return out_path


async def render_card(data: ProfileData, out_path: Path) -> Path:
    """渲染资料卡到指定路径（阻塞绘制放到线程池）"""
    return await asyncio.to_thread(_render_sync, data, Path(out_path))


__all__ = [
    "HONORS",
    "ProfileData",
    "fetch_avatar",
    "icon",
    "level_icons",
    "render_card",
]
