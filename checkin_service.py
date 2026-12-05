"""
签到服务模块

全局共享的彩虹签到（所有群共用一份数据）：
- 每日限签一次，记录名次、积分、连签天数与本月活跃
- 积分随机区间 + 前 N 名额外奖励
- 卡片渲染交给 checkin_card，文案支持诗词/一言/本地词库
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, AsyncGenerator

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .checkin_card import PALETTE, CardData, fetch_avatar, render_card
from .qq_operater_service import get_conf

PLUGIN_DIR_NAME = "astrbot_plugin_qq_operater_shell"

# 内置诗词库（公版古诗/名句，避免网络依赖）
POETRY_LINES = [
    "海压竹枝低复举，风吹山角晦还明。",
    "星光不问赶路人，时光不负有心人。",
    "云想衣裳花想容，春风拂槛露华浓。",
    "长风破浪会有时，直挂云帆济沧海。",
    "沉舟侧畔千帆过，病树前头万木春。",
    "莫愁前路无知己，天下谁人不识君。",
    "会当凌绝顶，一览众山小。",
    "不畏浮云遮望眼，自缘身在最高层。",
    "纸上得来终觉浅，绝知此事要躬行。",
    "山重水复疑无路，柳暗花明又一村。",
    "谁道人生无再少？门前流水尚能西。",
    "竹杖芒鞋轻胜马，谁怕？一蓑烟雨任平生。",
    "大鹏一日同风起，扶摇直上九万里。",
    "千淘万漉虽辛苦，吹尽狂沙始到金。",
    "不经一番寒彻骨，怎得梅花扑鼻香。",
    "路漫漫其修远兮，吾将上下而求索。",
    "他年我若为青帝，报与桃花一处开。",
    "春风得意马蹄疾，一日看尽长安花。",
    "人间有味是清欢。",
    "一蓑烟雨任平生。",
    "落霞与孤鹜齐飞，秋水共长天一色。",
    "疏影横斜水清浅，暗香浮动月黄昏。",
    "昨夜西风凋碧树，独上高楼，望尽天涯路。",
    "衣带渐宽终不悔，为伊消得人憔悴。",
    "众里寻他千百度，蓦然回首，那人却在灯火阑珊处。",
    "青山遮不住，毕竟东流去。",
    "问渠那得清如许？为有源头活水来。",
    "老骥伏枥，志在千里。",
    "海内存知己，天涯若比邻。",
    "天生我材必有用，千金散尽还复来。",
    "人生得意须尽欢，莫使金樽空对月。",
    "欲穷千里目，更上一层楼。",
    "读书不觉已春深，一寸光阴一寸金。",
    "少年易老学难成，一寸光阴不可轻。",
    "莫等闲，白了少年头，空悲切。",
    "江山代有才人出，各领风骚数百年。",
]

DEFAULTS: dict[str, Any] = {
    "checkin_enabled": True,
    "checkin_cmd_names": ["签到", "打卡"],
    "checkin_groups": [],
    "checkin_points_min": 10,
    "checkin_points_max": 20,
    "checkin_bonus_top": 10,
    "checkin_bonus_min": 5,
    "checkin_bonus_max": 10,
    "checkin_re_mute": 0,
    "checkin_label_sign": "签到",
    "checkin_label_rank": "排名",
    "checkin_label_active": "活跃",
    "checkin_quote_source": "poetry",
    "checkin_quote_file": "",
    "checkin_footer": "已连续签到 {streak} 天 · 积分 +{gain}（累计 {points}）",
    "checkin_color_mode": "daily",
    "checkin_color_fixed": 1,
    "checkin_bg_mode": "auto",
    "checkin_show_avatar": True,
    "checkin_rank_size": 10,
}

RANK_COMMANDS = ("签到排行", "签到排名", "打卡排行", "打卡排名")

# 全局签到锁，避免并发签到时的读改写丢数据
_SIGN_LOCK = asyncio.Lock()
_GC_AT: float = 0.0


class CheckinService:
    """群签到：存储 + 业务逻辑"""

    DATA_KEY = "checkin_v1_global"  # 旧版 AstrBot KV 键，仅用于首次迁移
    DATA_FILE = "checkin_data.json"  # 本地持久化文件（唯一真相源）
    STORE_VERSION = 1
    MAX_DAYS = 120  # 每日名次保留天数
    CARD_SUBDIR = "checkin_cards"

    # ==================== 配置 ====================

    @staticmethod
    def settings(plugin) -> dict:
        """读取并归一化签到配置"""

        def raw(key):
            return get_conf(plugin, key, DEFAULTS[key])

        def as_int(key, lo, hi):
            try:
                value = int(raw(key))
            except (TypeError, ValueError):
                value = int(DEFAULTS[key])
            return max(lo, min(hi, value))

        names = raw("checkin_cmd_names")
        if isinstance(names, str):
            names = re.split(r"[,，\s]+", names)
        if not isinstance(names, list):
            names = DEFAULTS["checkin_cmd_names"]
        clean_names = [str(n).strip() for n in names if str(n).strip()]

        groups = raw("checkin_groups")
        if isinstance(groups, str):
            groups = re.split(r"[,，\s]+", groups)
        if not isinstance(groups, list):
            groups = []
        clean_groups = [str(g).strip() for g in groups if str(g).strip().isdigit()]

        points_min = as_int("checkin_points_min", 0, 100000)
        points_max = max(points_min, as_int("checkin_points_max", 0, 100000))
        bonus_min = as_int("checkin_bonus_min", 0, 100000)
        bonus_max = max(bonus_min, as_int("checkin_bonus_max", 0, 100000))

        quote_source = str(raw("checkin_quote_source") or "poetry").lower()
        if quote_source not in ("poetry", "hitokoto", "file", "off"):
            quote_source = "poetry"

        color_mode = str(raw("checkin_color_mode") or "daily").lower()
        if color_mode not in ("daily", "user", "fixed"):
            color_mode = "daily"

        bg_mode = str(raw("checkin_bg_mode") or "auto").lower()
        if bg_mode not in ("auto", "day", "night"):
            bg_mode = "auto"

        return {
            "enabled": bool(raw("checkin_enabled")),
            "cmd_names": clean_names or list(DEFAULTS["checkin_cmd_names"]),
            "groups": clean_groups,
            "points_min": points_min,
            "points_max": points_max,
            "bonus_top": as_int("checkin_bonus_top", 0, 1000),
            "bonus_min": bonus_min,
            "bonus_max": bonus_max,
            "re_mute": as_int("checkin_re_mute", 0, 86400),
            "label_sign": str(raw("checkin_label_sign") or "签到").strip()[:6],
            "label_rank": str(raw("checkin_label_rank") or "排名").strip()[:6],
            "label_active": str(raw("checkin_label_active") or "活跃").strip()[:6],
            "quote_source": quote_source,
            "quote_file": str(raw("checkin_quote_file") or "").strip(),
            "footer": str(raw("checkin_footer") or ""),
            "color_mode": color_mode,
            "color_fixed": as_int("checkin_color_fixed", 1, 16),
            "bg_mode": bg_mode,
            "show_avatar": bool(raw("checkin_show_avatar")),
            "rank_size": as_int("checkin_rank_size", 3, 30),
        }

    # ==================== 存储 ====================

    @staticmethod
    def _empty_data() -> dict:
        return {
            "version": CheckinService.STORE_VERSION,
            "users": {},
            "days": {},
            "updated_at": "",
        }

    @staticmethod
    def store_paths() -> list[Path]:
        """签到数据候选路径：插件数据目录优先，失败时回退到插件自带 data 目录"""
        primary = (
            Path(get_astrbot_plugin_data_path())
            / PLUGIN_DIR_NAME
            / CheckinService.DATA_FILE
        )
        fallback = Path(__file__).resolve().parent / "data" / CheckinService.DATA_FILE
        return [primary, fallback]

    @staticmethod
    def store_path() -> Path:
        """主存储路径（兼容旧调用）"""
        return CheckinService.store_paths()[0]

    @staticmethod
    def _normalize(data: dict) -> dict:
        """补齐结构并兼容早期格式，保证后续逻辑拿到的字段一定存在"""
        if not isinstance(data.get("users"), dict):
            data["users"] = {}
        if not isinstance(data.get("days"), dict):
            data["days"] = {}
        for day, value in list(data["days"].items()):
            if isinstance(value, list):
                # 更早期把当天名次存成列表
                data["days"][day] = {str(uid): "" for uid in value}
            elif isinstance(value, dict):
                # 迁移合并后按签到时间重排，保证名次顺序正确
                data["days"][day] = dict(
                    sorted(value.items(), key=lambda kv: str(kv[1] or ""))
                )
            else:
                data["days"][day] = {}
        if not isinstance(data.get("updated_at"), str):
            data["updated_at"] = ""
        data["version"] = CheckinService.STORE_VERSION
        return data

    @staticmethod
    def _read_store() -> dict | None:
        """读取本地 JSON：多个候选位置取 updated_at 最新的一份"""
        best: dict | None = None
        best_ts = ""
        for path in CheckinService.store_paths():
            if not path.is_file():
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                logger.error(f"群签到：读取 {path} 失败，已跳过: {e}")
                continue
            if not isinstance(raw, dict):
                logger.error(f"群签到：{path} 内容不是对象，已忽略")
                continue
            ts = str(raw.get("updated_at") or "")
            if best is None or ts > best_ts:
                best, best_ts = raw, ts
        return best

    @staticmethod
    def _write_store(data: dict) -> None:
        """原子写入所有候选位置；主路径失败时自动回退，避免单点写失败丢数据"""
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        last_error: Exception | None = None
        written: list[Path] = []
        for path in CheckinService.store_paths():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, path)
                written.append(path)
            except OSError as e:
                last_error = e
                logger.warning(f"群签到：写入 {path} 失败，尝试备用路径: {e}")
        if not written:
            raise last_error or OSError("没有可用的签到数据写入路径")

    @staticmethod
    async def _read_kv(plugin, key: str) -> Any:
        """读取旧版 KV，异常只记日志（迁移不能影响正常签到）"""
        try:
            return await plugin.get_kv_data(key, None)
        except Exception as e:
            logger.warning(f"群签到：读取旧 KV {key} 失败: {e}")
            return None

    @staticmethod
    def _merge_group(target: dict, group: dict) -> None:
        """把旧版单个群的数据并入全局结构"""
        users = group.get("users")
        if isinstance(users, dict):
            for uid, rec in users.items():
                if not isinstance(rec, dict):
                    continue
                uid = str(uid)
                current = target["users"].get(uid)
                if not isinstance(current, dict):
                    target["users"][uid] = {
                        "name": rec.get("name") or uid,
                        "total": int(rec.get("total", 0)),
                        "points": int(rec.get("points", 0)),
                        "streak": int(rec.get("streak", 0)),
                        "max_streak": int(rec.get("max_streak", 0)),
                        "month": str(rec.get("month", "")),
                        "month_days": int(rec.get("month_days", 0)),
                        "last": str(rec.get("last", "")),
                        "first": str(rec.get("first", "")),
                    }
                    continue
                current["total"] = int(current.get("total", 0)) + int(
                    rec.get("total", 0)
                )
                current["points"] = int(current.get("points", 0)) + int(
                    rec.get("points", 0)
                )
                current["month_days"] = int(current.get("month_days", 0)) + int(
                    rec.get("month_days", 0)
                )
                current["streak"] = max(
                    int(current.get("streak", 0)), int(rec.get("streak", 0))
                )
                current["max_streak"] = max(
                    int(current.get("max_streak", 0)), int(rec.get("max_streak", 0))
                )
                if str(rec.get("last", "")) > str(current.get("last", "")):
                    current["last"] = str(rec.get("last", ""))
                if not current.get("name") and rec.get("name"):
                    current["name"] = rec.get("name")

        days = group.get("days")
        if isinstance(days, dict):
            for day, value in days.items():
                bucket = target["days"].setdefault(str(day), {})
                if isinstance(value, dict):
                    for uid, ts in value.items():
                        bucket.setdefault(str(uid), ts)
                elif isinstance(value, list):
                    for uid in value:
                        bucket.setdefault(str(uid), "")

    @staticmethod
    async def _migrate_from_kv(plugin) -> dict | None:
        """首次使用文件存储时，把 AstrBot KV 里的历史数据搬过来

        顺序：新版全局 KV → 旧版按群 KV（checkin_v1_index + checkin_v1_group_*）
        都没有数据时返回 None，避免无意义地创建空文件。
        """
        data = await CheckinService._read_kv(plugin, CheckinService.DATA_KEY)
        if isinstance(data, dict) and isinstance(data.get("users"), dict):
            logger.info("群签到：已从 AstrBot KV 迁移全局签到数据到本地文件")
            return data

        index = await CheckinService._read_kv(plugin, "checkin_v1_index")
        if not isinstance(index, list):
            return None

        merged = CheckinService._empty_data()
        found = False
        for item in index:
            if not isinstance(item, dict):
                continue
            group_id = str(item.get("group_id") or "")
            if not group_id:
                continue
            group = await CheckinService._read_kv(
                plugin, f"checkin_v1_group_{group_id}"
            )
            if not isinstance(group, dict):
                continue
            found = True
            CheckinService._merge_group(merged, group)
        if not found:
            return None
        logger.info("群签到：已把旧版按群签到数据合并为全局数据")
        return merged

    @staticmethod
    async def load_data(plugin) -> dict:
        """读取全局签到数据：本地文件优先，缺失时从 KV 迁移一次"""
        try:
            data = await asyncio.to_thread(CheckinService._read_store)
        except Exception as e:
            logger.error(f"群签到：读取本地数据失败: {e}")
            data = None

        if data is None:
            data = await CheckinService._migrate_from_kv(plugin)
            if data is not None:
                try:
                    await asyncio.to_thread(
                        CheckinService._write_store,
                        CheckinService._normalize(data),
                    )
                except Exception as e:
                    logger.error(f"群签到：迁移数据写入本地文件失败: {e}")

        if not isinstance(data, dict):
            return CheckinService._empty_data()
        return CheckinService._normalize(data)

    @staticmethod
    async def save_data(plugin, data: dict) -> bool:
        """写入本地文件，返回是否成功（失败只记日志，不阻断签到回复）"""
        try:
            await asyncio.to_thread(
                CheckinService._write_store, CheckinService._normalize(data)
            )
            return True
        except Exception as e:
            logger.error(
                f"群签到：写入 {CheckinService.store_path()} 失败，"
                f"本次签到未能落盘: {e}"
            )
            return False

    # ==================== 展示辅助 ====================

    @staticmethod
    def is_night(bg_mode: str) -> bool:
        if bg_mode == "day":
            return False
        if bg_mode == "night":
            return True
        hour = datetime.now().hour
        return hour >= 19 or hour < 7

    @staticmethod
    def color_index(settings: dict, user_id: str) -> int:
        mode = settings["color_mode"]
        if mode == "fixed":
            return settings["color_fixed"]
        if mode == "user":
            digits = re.sub(r"\D", "", str(user_id)) or "0"
            return int(digits) % 16 + 1
        return date.today().toordinal() % 16 + 1

    @staticmethod
    async def quote(settings: dict) -> str:
        source = settings["quote_source"]
        if source == "off":
            return ""
        if source == "hitokoto":
            text = await CheckinService._hitokoto()
            if text:
                return text
            return random.choice(POETRY_LINES)
        if source == "file":
            lines = CheckinService._read_quote_file(settings["quote_file"])
            if lines:
                return random.choice(lines)
            return random.choice(POETRY_LINES)
        return random.choice(POETRY_LINES)

    @staticmethod
    async def _hitokoto() -> str:
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)
            ) as session:
                async with session.get(
                    "https://v1.hitokoto.cn/?encode=text&max_length=40"
                ) as resp:
                    if resp.status != 200:
                        return ""
                    text = (await resp.text()).strip()
                    return text[:60]
        except Exception as e:
            logger.debug(f"群签到：获取一言失败，改用内置诗词: {e}")
            return ""

    @staticmethod
    def _read_quote_file(path_text: str) -> list[str]:
        """读取自定义词库：每行一条，忽略空行与 # 注释"""
        if not path_text:
            return []
        try:
            path = Path(path_text).expanduser()
            if not path.is_file():
                return []
            lines = [
                line.strip()
                for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
            ]
            return [line for line in lines if line and not line.startswith("#")]
        except OSError as e:
            logger.warning(f"群签到：读取词库 {path_text} 失败: {e}")
            return []

    @staticmethod
    def render_template(template: str, values: dict) -> str:
        """按 {变量} 渲染文案，未知变量保留原样"""

        def replace(match):
            key = match.group(1)
            return str(values[key]) if key in values else match.group(0)

        return re.sub(r"\{(\w+)\}", replace, template or "").strip()

    # ==================== 签到核心 ====================

    @staticmethod
    async def sign(
        plugin,
        group_id: str,
        user_id: str,
        nickname: str,
        group_name: str = "",
    ) -> dict:
        """执行签到（所有群共用一份数据），返回结果字典（repeat=True 表示今天已签过）"""
        settings = CheckinService.settings(plugin)
        group_id, user_id = str(group_id), str(user_id)

        async with _SIGN_LOCK:
            data = await CheckinService.load_data(plugin)
            today_date = date.today()
            today = today_date.isoformat()
            order: dict = data["days"].setdefault(today, {})
            users: dict = data["users"]
            record = users.get(user_id)
            if not isinstance(record, dict):
                record = users[user_id] = {
                    "name": nickname or user_id,
                    "total": 0,
                    "points": 0,
                    "streak": 0,
                    "max_streak": 0,
                    "month": "",
                    "month_days": 0,
                    "last": "",
                    "first": today,
                }
            if nickname:
                record["name"] = nickname
            record["last_group"] = group_id
            if group_name:
                record["group_name"] = group_name

            if user_id in order:
                return {
                    "repeat": True,
                    "rank": list(order.keys()).index(user_id) + 1,
                    "today_count": len(order),
                    "user": record,
                }

            order[user_id] = datetime.now().isoformat(timespec="seconds")
            rank = len(order)

            gain = random.randint(settings["points_min"], settings["points_max"])
            bonus = 0
            if settings["bonus_top"] > 0 and rank <= settings["bonus_top"]:
                bonus = random.randint(settings["bonus_min"], settings["bonus_max"])

            yesterday = (today_date - timedelta(days=1)).isoformat()
            if record.get("last") == yesterday:
                record["streak"] = int(record.get("streak", 0)) + 1
            else:
                record["streak"] = 1
            record["max_streak"] = max(
                int(record.get("max_streak", 0)), record["streak"]
            )
            record["last"] = today
            record["total"] = int(record.get("total", 0)) + 1

            month = today[:7]
            if record.get("month") == month:
                record["month_days"] = int(record.get("month_days", 0)) + 1
            else:
                record["month"] = month
                record["month_days"] = 1

            record["points"] = int(record.get("points", 0)) + gain + bonus

            data["updated_at"] = datetime.now().isoformat(timespec="seconds")
            CheckinService._prune_days(data)

            saved = await CheckinService.save_data(plugin, data)

            return {
                "repeat": False,
                "rank": rank,
                "gain": gain,
                "bonus": bonus,
                "today_count": len(order),
                "user": record,
                "saved": saved,
            }

    @staticmethod
    def _prune_days(data: dict) -> None:
        days = data.get("days")
        if not isinstance(days, dict) or len(days) <= CheckinService.MAX_DAYS:
            return
        keep = sorted(days.keys())[-CheckinService.MAX_DAYS :]
        data["days"] = {k: days[k] for k in keep}

    # ==================== 卡片 ====================

    @staticmethod
    def card_path(user_id: str, suffix: str = "") -> Path:
        name = f"global_{user_id}{suffix}.png"
        return (
            Path(get_astrbot_plugin_data_path())
            / PLUGIN_DIR_NAME
            / CheckinService.CARD_SUBDIR
            / name
        )

    @staticmethod
    async def build_card(
        plugin,
        user_id: str,
        record: dict,
        rank: int,
        gain: int = 0,
        bonus: int = 0,
        theme: str | None = None,
    ) -> tuple[Path, CardData]:
        """组装卡片数据并渲染，返回（图片路径, 卡片数据）"""
        settings = CheckinService.settings(plugin)
        now = datetime.now()
        night = (
            theme == "night"
            if theme in ("day", "night")
            else CheckinService.is_night(settings["bg_mode"])
        )
        quote = await CheckinService.quote(settings)
        footer = CheckinService.render_template(
            settings["footer"],
            {
                "nickname": record.get("name", ""),
                "total": record.get("total", 0),
                "rank": rank,
                "points": record.get("points", 0),
                "streak": record.get("streak", 0),
                "active": record.get("month_days", 0),
                "gain": gain + bonus,
                "date": now.strftime("%Y-%m-%d"),
                "group": record.get("last_group", ""),
            },
        )
        avatar = None
        if settings["show_avatar"]:
            avatar = await fetch_avatar(user_id)

        data = CardData(
            nickname=str(record.get("name") or user_id),
            date_text=f"{now.year}年{now.month}月{now.day}日",
            weekday_text="星期" + "一二三四五六日"[now.weekday()],
            total=int(record.get("total", 0)),
            rank=rank,
            active=int(record.get("month_days", 0)),
            streak=int(record.get("streak", 0)),
            points=int(record.get("points", 0)),
            quote=quote,
            footer=footer,
            label_sign=settings["label_sign"],
            label_rank=settings["label_rank"],
            label_active=settings["label_active"],
            color_index=CheckinService.color_index(settings, user_id),
            night=night,
            watermark=str(now.day),
            avatar=avatar,
        )
        suffix = f"_{theme}" if theme in ("day", "night") else ""
        path = CheckinService.card_path(user_id, suffix)
        await render_card(data, path)
        CheckinService._gc_cards(path.parent)
        return path, data

    @staticmethod
    def _gc_cards(directory: Path) -> None:
        """清理 7 天前的旧卡片，每小时最多执行一次"""
        global _GC_AT
        now = datetime.now().timestamp()
        if now - _GC_AT < 3600:
            return
        _GC_AT = now
        try:
            cutoff = now - 7 * 86400
            for path in directory.glob("*.png"):
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
        except OSError as e:
            logger.debug(f"群签到：清理旧卡片失败: {e}")

    # ==================== 指令处理 ====================

    @staticmethod
    def extract_text(event: AstrMessageEvent) -> str:
        """取出纯文本内容，去掉 @ 前缀与指令前缀"""
        from astrbot.core.message.components import Plain

        parts = [c.text for c in event.get_messages() if isinstance(c, Plain)]
        text = "".join(parts).strip()
        text = re.sub(r"^@\S+\s*", "", text)
        text = text.lstrip("/／").strip()
        return text.strip(" ！!。.~～")

    @staticmethod
    def matches(text: str, names: list[str]) -> bool:
        return bool(text) and text in names

    @staticmethod
    async def handle_sign(plugin, event: AstrMessageEvent) -> AsyncGenerator:
        settings = CheckinService.settings(plugin)
        if not settings["enabled"]:
            return
        text = CheckinService.extract_text(event)
        if not CheckinService.matches(text, settings["cmd_names"]):
            return

        group_id = str(event.get_group_id() or "")
        user_id = str(event.get_sender_id() or "")
        if not group_id:
            yield event.plain_result("签到要在群里进行哦～")
            return
        if settings["groups"] and group_id not in settings["groups"]:
            return
        if not user_id:
            return

        group = getattr(event.message_obj, "group", None)
        group_name = str(getattr(group, "group_name", "") or "")
        nickname = event.get_sender_name() or user_id

        result = await CheckinService.sign(
            plugin, group_id, user_id, nickname, group_name
        )

        if result.get("repeat"):
            record = result["user"]
            text_msg = (
                f"今天已经签过啦～你是第 {result['rank']} 位，"
                f"累计 {record.get('total', 0)} 天，明天再来吧！"
            )
            if settings["re_mute"] > 0:
                muted = await CheckinService.mute_user(
                    plugin, event, group_id, user_id, settings["re_mute"]
                )
                if muted:
                    text_msg += f"\n（重复签到已被禁言 {settings['re_mute']} 秒）"
            yield event.plain_result(text_msg)
            return

        record = result["user"]
        path, _ = await CheckinService.build_card(
            plugin,
            user_id,
            record,
            result["rank"],
            result.get("gain", 0),
            result.get("bonus", 0),
        )
        yield event.image_result(str(path))
        if not result.get("saved", True):
            yield event.plain_result(
                "（签到数据写入失败，本次记录可能不会保留，请联系管理员查看日志）"
            )

    @staticmethod
    async def mute_user(
        plugin, event: AstrMessageEvent, group_id: str, user_id: str, seconds: int
    ) -> bool:
        """重复签到禁言（尽力而为，失败只记日志）"""
        try:
            client = await CheckinService._client(plugin, event)
            if not client:
                return False
            await client.api.call_action(
                "set_group_ban",
                group_id=int(group_id),
                user_id=int(user_id),
                duration=int(seconds),
            )
            return True
        except Exception as e:
            logger.warning(f"群签到：重复签到禁言失败: {e}")
            return False

    @staticmethod
    async def _client(plugin, event) -> Any:
        from .qq_operater_service import QQOperaterService

        return await QQOperaterService.get_client(plugin, event)

    @staticmethod
    async def handle_rank(plugin, event: AstrMessageEvent) -> AsyncGenerator:
        settings = CheckinService.settings(plugin)
        if not settings["enabled"]:
            return
        text = CheckinService.extract_text(event)
        if not CheckinService.matches(text, list(RANK_COMMANDS)):
            return
        group_id = str(event.get_group_id() or "")
        if not group_id:
            yield event.plain_result("签到排行要在群里看哦～")
            return
        if settings["groups"] and group_id not in settings["groups"]:
            return

        data = await CheckinService.load_data(plugin)
        users = data.get("users", {})
        if not users:
            yield event.plain_result("还没有人签到，快来抢第一位吧！")
            return

        order = sorted(
            users.items(),
            key=lambda kv: (
                -int(kv[1].get("total", 0)),
                -int(kv[1].get("points", 0)),
            ),
        )
        today_order = list((data.get("days", {}).get(date.today().isoformat()) or {}).keys())
        lines = [
            f"📅 全群签到榜（共 {len(users)} 人 · 今日 {len(today_order)} 人）"
        ]
        for i, (uid, rec) in enumerate(order[: settings["rank_size"]], start=1):
            lines.append(
                f"{i}. {rec.get('name', uid)} — {rec.get('total', 0)} 天 · "
                f"连签 {rec.get('streak', 0)} · 积分 {rec.get('points', 0)}"
            )

        user_id = str(event.get_sender_id() or "")
        me = users.get(user_id)
        if me:
            my_rank = next(
                (i for i, (uid, _) in enumerate(order, start=1) if uid == user_id), None
            )
            today_rank = (
                today_order.index(user_id) + 1 if user_id in today_order else None
            )
            lines.append(
                f"\n我的：累计第 {my_rank} 名 · 今日"
                + (f"第 {today_rank} 位" if today_rank else "未签到")
            )
        yield event.plain_result("\n".join(lines))

    # ==================== 诊断 ====================

    @staticmethod
    async def debug_info(plugin, user_id: str) -> dict:
        """供「签到诊断」指令排查：存储路径、数据规模与当前用户记录"""
        data = await CheckinService.load_data(plugin)
        paths = []
        for path in CheckinService.store_paths():
            paths.append(
                {
                    "path": str(path),
                    "exists": path.is_file(),
                    "size": path.stat().st_size if path.is_file() else 0,
                }
            )
        rec = (data.get("users") or {}).get(str(user_id)) or {}
        return {
            "paths": paths,
            "updated_at": data.get("updated_at", ""),
            "users": len(data.get("users") or {}),
            "days": len(data.get("days") or {}),
            "today": date.today().isoformat(),
            "record": {
                "total": rec.get("total", 0),
                "streak": rec.get("streak", 0),
                "last": rec.get("last", ""),
                "month": rec.get("month", ""),
                "month_days": rec.get("month_days", 0),
                "points": rec.get("points", 0),
            },
        }

    @staticmethod
    async def handle_debug(plugin, event: AstrMessageEvent) -> AsyncGenerator:
        """签到诊断：输出数据文件与当前用户的原始计数"""
        settings = CheckinService.settings(plugin)
        if not settings["enabled"]:
            return
        text = CheckinService.extract_text(event)
        if text not in ("签到诊断", "签到检查"):
            return
        group_id = str(event.get_group_id() or "")
        if not group_id:
            yield event.plain_result("签到诊断要在群里进行哦～")
            return
        if settings["groups"] and group_id not in settings["groups"]:
            return
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            return

        info = await CheckinService.debug_info(plugin, user_id)
        lines = ["签到诊断："]
        for item in info["paths"]:
            lines.append(
                f"- {item['path']} 存在={item['exists']} 大小={item['size']}"
            )
        lines.append(f"- 文件时间：{info['updated_at'] or '无'}")
        lines.append(
            f"- 今日：{info['today']} · 成员 {info['users']} · 天数 {info['days']}"
        )
        r = info["record"]
        lines.append(
            f"- 我的：累计 {r['total']} · 连签 {r['streak']} · "
            f"最近 {r['last'] or '无'} · 本月 {r['month_days']} · 积分 {r['points']}"
        )
        yield event.plain_result("\n".join(lines))

    # ==================== 管理中心数据 ====================

    @staticmethod
    async def web_summary(plugin) -> dict:
        """全局签到概览"""
        data = await CheckinService.load_data(plugin)
        users = data.get("users", {})
        today = date.today().isoformat()
        today_map = data.get("days", {}).get(today) or {}
        return {
            "date": today,
            "today_count": len(today_map),
            "user_count": len(users),
            "sign_total": sum(int(u.get("total", 0)) for u in users.values()),
            "updated_at": data.get("updated_at", ""),
            "settings": CheckinService.settings(plugin),
            "palette": [
                {"index": i + 1, "name": n, "color": c}
                for i, (n, c) in enumerate(PALETTE)
            ],
        }

    @staticmethod
    async def web_users(plugin, sort: str = "total", limit: int = 50) -> dict:
        """全局详情：今日名次 + 成员榜"""
        data = await CheckinService.load_data(plugin)
        users = data.get("users", {})
        today = date.today().isoformat()
        today_map = data.get("days", {}).get(today) or {}
        today_items = [
            {
                "rank": i + 1,
                "user_id": uid,
                "name": (users.get(uid) or {}).get("name", uid),
                "group": (users.get(uid) or {}).get("last_group", ""),
                "time": ts,
            }
            for i, (uid, ts) in enumerate(today_map.items())
        ]

        key = {
            "total": lambda r: (-int(r.get("total", 0)), -int(r.get("points", 0))),
            "points": lambda r: (-int(r.get("points", 0)), -int(r.get("total", 0))),
            "streak": lambda r: (-int(r.get("streak", 0)), -int(r.get("total", 0))),
            "month": lambda r: (-int(r.get("month_days", 0)), -int(r.get("total", 0))),
        }.get(sort, lambda r: (-int(r.get("total", 0)), 0))

        members = [
            {
                "user_id": uid,
                "name": rec.get("name", uid),
                "total": int(rec.get("total", 0)),
                "points": int(rec.get("points", 0)),
                "streak": int(rec.get("streak", 0)),
                "max_streak": int(rec.get("max_streak", 0)),
                "month_days": int(rec.get("month_days", 0)),
                "last": rec.get("last", ""),
                "last_group": rec.get("last_group", ""),
                "today": uid in today_map,
            }
            for uid, rec in users.items()
        ]
        members.sort(key=key)

        return {
            "date": today,
            "today": today_items,
            "members": members[: max(1, min(500, limit))],
            "user_count": len(users),
            "sign_total": sum(int(u.get("total", 0)) for u in users.values()),
            "updated_at": data.get("updated_at", ""),
        }

    @staticmethod
    async def web_preview(plugin, user_id: str, theme: str = "") -> dict:
        """把卡片渲染成 base64，供管理中心预览"""
        data = await CheckinService.load_data(plugin)
        users = data.get("users", {})
        record = users.get(user_id)
        if not isinstance(record, dict):
            return {"error": f"没有成员 {user_id} 的签到记录"}
        today_map = data.get("days", {}).get(date.today().isoformat()) or {}
        rank = (
            list(today_map.keys()).index(user_id) + 1
            if user_id in today_map
            else max(1, len(today_map) + 1)
        )
        path, card = await CheckinService.build_card(
            plugin,
            user_id,
            record,
            rank,
            theme=theme if theme in ("day", "night") else None,
        )
        return {
            "image": "data:image/png;base64,"
            + base64.b64encode(path.read_bytes()).decode(),
            "nickname": card.nickname,
            "rank": rank,
            "night": card.night,
            "color_index": card.color_index,
        }
