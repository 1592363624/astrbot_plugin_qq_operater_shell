"""
彩虹签到卡片渲染

用 Pillow 直接绘制签到卡片，不依赖浏览器/文转图服务：
- 16 色彩虹配色，默认按日期轮换（每日自动变色）
- 昼夜两套背景，可按本地时间自动切换
- 圆形头像 + 缺口光环、日期/星期、诗词文案、三格统计
"""

from __future__ import annotations

import asyncio
import io
import math
import os
import warnings
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# 16 种彩虹配色：(名称, 主色 HEX)。索引 0 起，配置里对外用 1-16。
PALETTE: list[tuple[str, str]] = [
    ("赤", "#E5484D"),
    ("朱砂", "#F2683C"),
    ("橙", "#F08A24"),
    ("金", "#DFA90B"),
    ("黄绿", "#9DB80F"),
    ("草绿", "#3FA34D"),
    ("青绿", "#12A594"),
    ("青", "#0E9AB0"),
    ("天蓝", "#2A9BE0"),
    ("蓝", "#3B6FE0"),
    ("靛蓝", "#4C56CE"),
    ("蓝紫", "#6C5CE7"),
    ("紫", "#9B51E0"),
    ("品红", "#D6409F"),
    ("玫红", "#EE5D8C"),
    ("珊瑚", "#FF7A6B"),
]

W, H = 720, 560
SS = 2  # 超采样倍数，先放大再缩小，消除锯齿

DAY_BG = "#FFFDFA"
NIGHT_BG = "#15171D"
DAY_TEXT = "#23252C"
DAY_SUBTEXT = "#8A8D98"
NIGHT_TEXT = "#F1F3F8"
NIGHT_SUBTEXT = "#9AA1B0"


def _rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _mix(a, b, t: float) -> tuple[int, int, int]:
    """按比例混合两色，t=0 取 a，t=1 取 b"""
    return (
        round(a[0] + (b[0] - a[0]) * t),
        round(a[1] + (b[1] - a[1]) * t),
        round(a[2] + (b[2] - a[2]) * t),
    )


def _luma(rgb: tuple[int, int, int]) -> float:
    r, g, b = (c / 255 for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def palette_color(index: int) -> tuple[str, str]:
    """按 1-16 取配色，越界时回落到赤"""
    idx = (index - 1) % len(PALETTE) if isinstance(index, int) else 0
    return PALETTE[idx]


# ---------------- 字体 ----------------

_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}

_FONT_CANDIDATES = {
    False: [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyhl.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ],
    True: [
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/msyh.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ],
}


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """取字体（带缓存）；找不到系统中文字体时退回 PIL 默认字体"""
    key = (size, bold)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached

    for path in _FONT_CANDIDATES[bold]:
        if os.path.isfile(path):
            try:
                loaded = ImageFont.truetype(path, size)
                _FONT_CACHE[key] = loaded
                return loaded
            except OSError:
                continue
    loaded = ImageFont.load_default(size)  # type: ignore[assignment]
    _FONT_CACHE[key] = loaded  # type: ignore[assignment]
    return loaded  # type: ignore[return-value]


def _text_width(draw: ImageDraw.ImageDraw, text: str, f) -> float:
    box = draw.textbbox((0, 0), text, font=f)
    return box[2] - box[0]


def _draw_tracked(
    draw: ImageDraw.ImageDraw, xy, text: str, f, fill, tracking: int
) -> None:
    """带字距的文字（用于小标题）"""
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=f, fill=fill)
        x += _text_width(draw, ch, f) + tracking


def _draw_center(
    draw: ImageDraw.ImageDraw, cx: float, y: float, text: str, f, fill
) -> None:
    draw.text((cx - _text_width(draw, text, f) / 2, y), text, font=f, fill=fill)


# ---------------- 头像 ----------------


def _circular_avatar(raw: bytes, diameter: int) -> Image.Image:
    """把任意图片裁成圆形头像，失败时抛异常由调用方兜底"""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        src = Image.open(io.BytesIO(raw)).convert("RGB")
    side = min(src.size)
    left = (src.width - side) // 2
    top = (src.height - side) // 2
    src = src.crop((left, top, left + side, top + side)).resize(
        (diameter, diameter), Image.Resampling.LANCZOS
    )

    mask = Image.new("L", (diameter * 4, diameter * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, diameter * 4 - 1, diameter * 4 - 1), fill=255)
    mask = mask.resize((diameter, diameter), Image.Resampling.LANCZOS)

    out = Image.new("RGBA", (diameter, diameter), (0, 0, 0, 0))
    out.paste(src, (0, 0), mask)
    return out


def _placeholder_avatar(nickname: str, diameter: int, color) -> Image.Image:
    """无头像时的占位：纯色圆 + 昵称首字"""
    out = Image.new("RGBA", (diameter, diameter), (0, 0, 0, 0))
    draw = ImageDraw.Draw(out)
    draw.ellipse((0, 0, diameter - 1, diameter - 1), fill=color + (255,))
    initial = (nickname or "?").strip()[:1] or "?"
    f = font(int(diameter * 0.42), bold=True)
    box = draw.textbbox((0, 0), initial, font=f)
    draw.text(
        (
            (diameter - (box[2] - box[0])) / 2 - box[0],
            (diameter - (box[3] - box[1])) / 2 - box[1],
        ),
        initial,
        font=f,
        fill=(255, 255, 255, 255),
    )
    return out


def _wrap(
    draw: ImageDraw.ImageDraw, text: str, f, max_width: float, max_lines: int = 2
) -> list[str]:
    """按宽度折行（逐字），超出最大行数时末行补省略号"""
    text = text.strip()
    if not text:
        return []
    lines: list[str] = []
    current = ""
    consumed = 0
    for ch in text:
        if _text_width(draw, current + ch, f) <= max_width:
            current += ch
            consumed += 1
            continue
        if current:
            lines.append(current)
            current = ch
            consumed += 1
        else:
            lines.append(ch)
            current = ""
            consumed += 1
        if len(lines) == max_lines:
            break
    if len(lines) < max_lines and current:
        lines.append(current)

    if consumed < len(text) and lines:
        last = lines[-1]
        while last and _text_width(draw, last + "…", f) > max_width:
            last = last[:-1]
        lines[-1] = last + "…"
    return lines


# ---------------- 卡片数据 ----------------


@dataclass
class CardData:
    nickname: str = "群友"
    date_text: str = ""
    weekday_text: str = ""
    total: int = 0  # 累计签到天数
    rank: int = 0  # 今日第几位签到
    active: int = 0  # 本月签到天数
    streak: int = 0  # 连续签到
    points: int = 0  # 积分
    quote: str = ""  # 诗词 / 一言 / 自定义文案
    footer: str = ""  # 底部文案模板渲染结果
    label_sign: str = "签到"
    label_rank: str = "排名"
    label_active: str = "活跃"
    color_index: int = 1  # 1-16
    night: bool = False
    watermark: str = ""  # 水印大字（一般是当天日号）
    avatar: bytes | None = None


def _render_sync(data: CardData, out_path: Path) -> Path:
    name, hex_color = palette_color(data.color_index)
    primary = _rgb(hex_color)
    night = data.night
    bg = _rgb(NIGHT_BG) if night else _rgb(DAY_BG)
    text_color = _rgb(NIGHT_TEXT) if night else _rgb(DAY_TEXT)
    sub_color = _rgb(NIGHT_SUBTEXT) if night else _rgb(DAY_SUBTEXT)

    if night:
        top = _mix(bg, primary, 0.22)
        bottom = _mix(bg, primary, 0.04)
        pill_bg = _mix(bg, primary, 0.26)
        pill_label = _mix(primary, (255, 255, 255), 0.55)
        pill_value = (255, 255, 255)
        watermark_alpha = 18
    else:
        top = _mix(bg, primary, 0.10)
        bottom = _mix(bg, primary, 0.015)
        pill_bg = _mix(_rgb("#FFFFFF"), primary, 0.14)
        pill_label = _mix(primary, (0, 0, 0), 0.22)
        pill_value = _mix(text_color, primary, 0.18)
        watermark_alpha = 13

    canvas = Image.new("RGB", (W * SS, H * SS), bg)

    # 背景竖向渐变
    strip = Image.new("RGB", (1, H * SS))
    strip_draw = ImageDraw.Draw(strip)
    for y in range(H * SS):
        strip_draw.point((0, y), fill=_mix(top, bottom, y / (H * SS - 1)))
    canvas.paste(strip.resize((W * SS, H * SS), Image.Resampling.BILINEAR), (0, 0))

    # 右上角水印大字（巨大日期数字，极低透明度）
    if data.watermark:
        # 半透明文字必须画在独立 RGBA 图层再合成，直接画在 RGB 画布上不会按 alpha 混合
        wm_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(wm_layer).text(
            (W * SS - 330 * SS, 10 * SS),
            data.watermark,
            font=font(int(300 * SS), bold=True),
            fill=primary + (watermark_alpha * 2,),
        )
        canvas = Image.alpha_composite(canvas.convert("RGBA"), wm_layer).convert("RGB")

    # 头像柔光
    cx, cy, r = W * SS // 2, 190 * SS, 74 * SS
    glow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse(
        (cx - r * 1.8, cy - r * 1.8, cx + r * 1.8, cy + r * 1.8),
        fill=primary + (34 if not night else 26,),
    )
    canvas = Image.alpha_composite(
        canvas.convert("RGBA"), glow.filter(ImageFilter.GaussianBlur(36 * SS / 2))
    ).convert("RGB")
    draw = ImageDraw.Draw(canvas, "RGBA")

    # 细边框
    draw.rectangle(
        (SS, SS, W * SS - SS, H * SS - SS),
        outline=primary + (60 if not night else 80,),
        width=SS,
    )

    # 左上品牌
    brand_font = font(int(21 * SS), bold=True)
    accent = primary if not night else _mix(primary, (255, 255, 255), 0.28)
    draw.text((44 * SS, 38 * SS), "群签到", font=brand_font, fill=accent)
    sub_font = font(int(11 * SS))
    _draw_tracked(
        draw,
        (46 * SS, 70 * SS),
        "GROUP CHECK-IN",
        sub_font,
        sub_color + (255,),
        int(2.2 * SS),
    )

    # 右上日期 / 星期
    date_font = font(int(23 * SS), bold=True)
    weekday_font = font(int(16 * SS))
    date_text = data.date_text
    weekday_text = data.weekday_text
    draw.text(
        (W * SS - 44 * SS - _text_width(draw, date_text, date_font), 38 * SS),
        date_text,
        font=date_font,
        fill=accent,
    )
    draw.text(
        (W * SS - 44 * SS - _text_width(draw, weekday_text, weekday_font), 72 * SS),
        weekday_text,
        font=weekday_font,
        fill=sub_color + (255,),
    )

    # 头像
    diameter = int(r * 2)
    if data.avatar:
        try:
            avatar = _circular_avatar(data.avatar, diameter)
        except Exception:
            avatar = _placeholder_avatar(data.nickname, diameter, primary)
    else:
        avatar = _placeholder_avatar(data.nickname, diameter, primary)

    ring_pad = 9 * SS
    draw.ellipse(
        (cx - r - ring_pad, cy - r - ring_pad, cx + r + ring_pad, cy + r + ring_pad),
        fill=(255, 255, 255, 255) if not night else _mix(bg, (255, 255, 255), 0.18) + (255,),
    )
    canvas.paste(avatar, (cx - diameter // 2, cy - diameter // 2), avatar)

    # 缺口光环 + 端点圆点
    halo_r = r + ring_pad + 7 * SS
    draw.arc(
        (cx - halo_r, cy - halo_r, cx + halo_r, cy + halo_r),
        start=200,
        end=490,
        fill=primary + (235,),
        width=int(2.6 * SS),
    )
    dot_angle = 200

    dot_x = cx + halo_r * math.cos(math.radians(dot_angle))
    dot_y = cy + halo_r * math.sin(math.radians(dot_angle))
    draw.ellipse(
        (dot_x - 3.4 * SS, dot_y - 3.4 * SS, dot_x + 3.4 * SS, dot_y + 3.4 * SS),
        fill=primary + (235,),
    )

    # 昵称
    nick_font = font(int(26 * SS), bold=True)
    nick_text = data.nickname or "群友"
    max_nick = 360 * SS
    while _text_width(draw, nick_text, nick_font) > max_nick and len(nick_text) > 1:
        nick_text = nick_text[:-1]
    if nick_text != data.nickname:
        nick_text += "…"
    _draw_center(draw, cx, 288 * SS, nick_text, nick_font, text_color + (255,))

    # 文案（诗词 / 一言 / 自定义）
    if data.quote:
        quote_font = font(int(19 * SS))
        lines = _wrap(draw, data.quote, quote_font, 560 * SS)
        y = 330 * SS
        for line in lines[:2]:
            _draw_center(draw, cx, y, line, quote_font, sub_color + (255,))
            y += 28 * SS

    # 三格统计
    pill_w, pill_h, gap = 196 * SS, 100 * SS, 16 * SS
    start_x = (W * SS - (pill_w * 3 + gap * 2)) // 2
    pill_y = 384 * SS
    stats = [
        (data.label_sign, str(data.total)),
        (data.label_rank, str(data.rank) if data.rank else "-"),
        (data.label_active, str(data.active)),
    ]
    label_font = font(int(17 * SS))
    value_font = font(int(36 * SS), bold=True)
    for i, (label, value) in enumerate(stats):
        x0 = start_x + i * (pill_w + gap)
        draw.rounded_rectangle(
            (x0, pill_y, x0 + pill_w, pill_y + pill_h),
            radius=int(14 * SS),
            fill=pill_bg + (255,),
            outline=primary + (70 if not night else 90,),
            width=SS,
        )
        draw.text(
            (
                x0 + (pill_w - _text_width(draw, label, label_font)) / 2,
                pill_y + 16 * SS,
            ),
            label,
            font=label_font,
            fill=pill_label + (255,),
        )
        # 数值过宽时逐级缩小，避免压到格子边
        value_font_cur = value_font
        size = 36
        while _text_width(draw, value, value_font_cur) > pill_w - 30 * SS and size > 18:
            size -= 2
            value_font_cur = font(int(size * SS), bold=True)
        draw.text(
            (
                x0 + (pill_w - _text_width(draw, value, value_font_cur)) / 2,
                pill_y + 44 * SS + (36 - size) * SS * 0.5,
            ),
            value,
            font=value_font_cur,
            fill=pill_value + (255,),
        )

    # 底部文案
    if data.footer:
        footer_font = font(int(16 * SS))
        _draw_center(draw, cx, 512 * SS, data.footer, footer_font, sub_color + (255,))

    card = canvas.resize((W, H), Image.Resampling.LANCZOS)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    card.save(out_path, "PNG")
    return out_path


async def fetch_avatar(user_id: str, timeout: float = 6.0) -> bytes | None:
    """拉取 QQ 头像，失败返回 None（渲染时用首字占位）"""
    if not user_id or not str(user_id).isdigit():
        return None
    urls = [
        f"https://q.qlogo.cn/headimg_dl?dst_uin={user_id}&spec=640&img_type=jpg",
        f"https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640",
    ]
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://qzone.qq.com/"}
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout)
        ) as session:
            for url in urls:
                try:
                    async with session.get(url, headers=headers) as resp:
                        if resp.status == 200:
                            content = await resp.read()
                            if content and len(content) > 512:
                                return content
                except Exception:
                    continue
    except Exception:
        return None
    return None


async def render_card(data: CardData, out_path: Path) -> Path:
    """渲染卡片到指定路径（阻塞绘制放到线程池）"""
    return await asyncio.to_thread(_render_sync, data, Path(out_path))
