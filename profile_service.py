"""
资料卡服务模块

群成员名片卡：
- 数据取自 NapCat 的 get_group_member_info / get_group_honor_info，内存缓存降低接口压力
- 指令支持「资料卡」「资料卡 @某人」「资料卡 QQ号」
- 管理中心可浏览群成员、实时预览卡片、调整展示参数

渲染交给 profile_card；配置读写统一走 get_conf/set_conf。
"""

from __future__ import annotations

import base64
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncGenerator

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .profile_card import HONORS, ProfileData, fetch_avatar, render_card
from .qq_operater_service import get_conf

PLUGIN_DIR_NAME = "astrbot_plugin_qq_operater_shell"

DEFAULTS: dict[str, Any] = {
    "profile_enabled": True,
    "profile_cmd_names": ["资料卡", "我的资料卡"],
    "profile_groups": [],
    "profile_allow_other": True,
    "profile_bg_mode": "auto",
    "profile_show_honor": True,
    "profile_show_level_icons": True,
    "profile_footer": "",
    "profile_cache_ttl": 300,
    "profile_cooldown": 5,
}

HONOR_KEYS = ("talkative", "legend", "performer", "strong_newbie", "emotion")

# 进程内缓存：(键 -> (写入时间, 数据))
_MEMBER_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_MEMBERS_CACHE: dict[str, tuple[float, list[dict]]] = {}
_HONOR_CACHE: dict[str, tuple[float, dict]] = {}
_GROUP_CACHE: dict[str, Any] = {"at": 0.0, "items": [], "error": ""}
_COOLDOWN: dict[str, float] = {}
_GC_AT = 0.0
_MAX_ENTRIES = 500


def _cached(store: dict, key, ttl: float):
    """取缓存（ttl 秒内有效），过期返回 None"""
    item = store.get(key)
    if not item:
        return None
    if ttl <= 0 or time.time() - item[0] > ttl:
        store.pop(key, None)
        return None
    return item[1]


def _store(store: dict, key, value) -> None:
    if len(store) > _MAX_ENTRIES:
        store.clear()
    store[key] = (time.time(), value)


def _unwrap(ret):
    """兼容 {"status": "ok", "data": ...} 与直接返回两种格式"""
    if isinstance(ret, dict) and "data" in ret and isinstance(ret["data"], (dict, list)):
        return ret["data"]
    return ret


def _date_text(timestamp) -> str:
    """时间戳 -> 2020-1-6（不补零，和 QQ 客户端一致）"""
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return "-"
    if ts <= 0:
        return "-"
    try:
        dt = datetime.fromtimestamp(ts)
    except (ValueError, OSError):
        return "-"
    return f"{dt.year}-{dt.month}-{dt.day}"


def _join_days(timestamp) -> int:
    try:
        ts = int(timestamp)
        if ts <= 0:
            return 0
        return max(0, (datetime.now() - datetime.fromtimestamp(ts)).days)
    except (TypeError, ValueError, OSError):
        return 0


class ProfileService:
    """资料卡：取数 + 渲染 + 指令 + 管理接口"""

    CARD_SUBDIR = "profile_cards"
    GROUP_TTL = 300
    MEMBERS_TTL = 300
    HONOR_TTL = 600

    # ==================== 配置 ====================

    @staticmethod
    def settings(plugin) -> dict:
        def raw(key):
            return get_conf(plugin, key, DEFAULTS[key])

        names = raw("profile_cmd_names")
        if isinstance(names, str):
            names = re.split(r"[,，\s]+", names)
        if not isinstance(names, list):
            names = DEFAULTS["profile_cmd_names"]
        clean_names = [str(n).strip() for n in names if str(n).strip()]

        groups = raw("profile_groups")
        if isinstance(groups, str):
            groups = re.split(r"[,，\s]+", groups)
        if not isinstance(groups, list):
            groups = []
        clean_groups = [str(g).strip() for g in groups if str(g).strip().isdigit()]

        def as_int(key, lo, hi):
            try:
                value = int(raw(key))
            except (TypeError, ValueError):
                value = int(DEFAULTS[key])
            return max(lo, min(hi, value))

        bg_mode = str(raw("profile_bg_mode") or "auto").lower()
        if bg_mode not in ("auto", "day", "night"):
            bg_mode = "auto"

        return {
            "enabled": bool(raw("profile_enabled")),
            "cmd_names": clean_names or list(DEFAULTS["profile_cmd_names"]),
            "groups": clean_groups,
            "allow_other": bool(raw("profile_allow_other")),
            "bg_mode": bg_mode,
            "show_honor": bool(raw("profile_show_honor")),
            "show_level_icons": bool(raw("profile_show_level_icons")),
            "footer": str(raw("profile_footer") or ""),
            "cache_ttl": as_int("profile_cache_ttl", 0, 3600),
            "cooldown": as_int("profile_cooldown", 0, 600),
        }

    @staticmethod
    def is_night(bg_mode: str) -> bool:
        """昼夜判定规则与群签到一致：19:00-07:00 视为夜晚"""
        if bg_mode == "day":
            return False
        if bg_mode == "night":
            return True
        hour = datetime.now().hour
        return hour >= 19 or hour < 7

    # ==================== 取数 ====================

    @staticmethod
    async def _client(plugin, event=None):
        from .qq_operater_service import QQOperaterService

        return await QQOperaterService.get_client(plugin, event)

    @staticmethod
    async def _call(client, action: str, **params):
        try:
            return _unwrap(await client.api.call_action(action, **params))
        except Exception as e:
            logger.debug(f"资料卡：调用 {action} 失败: {e}")
            return None

    @staticmethod
    def _normalize_member(raw: dict, group_id: str) -> dict:
        user_id = str(raw.get("user_id") or "")
        level_raw = raw.get("level")
        try:
            level = int(str(level_raw).strip() or 0)
        except (TypeError, ValueError):
            level = 0
        role = str(raw.get("role") or "")
        role_text = {"owner": "群主", "admin": "管理员"}.get(role, "成员")
        sex = raw.get("sex") if raw.get("sex") in ("male", "female") else "unknown"
        nickname = str(raw.get("nickname") or "").strip() or user_id
        card = str(raw.get("card") or "").strip()
        join_time = raw.get("join_time") or 0
        return {
            "user_id": user_id,
            "group_id": str(group_id),
            "nickname": nickname,
            "card": card,
            "name": card or nickname,
            "sex": sex,
            "level": level,
            "level_text": f"LV.{level}",
            "title": str(raw.get("title") or "").strip() or role_text,
            "role": role,
            "role_text": role_text,
            "join_time": join_time,
            "join_text": _date_text(join_time),
            "join_days": _join_days(join_time),
            "last_text": _date_text(raw.get("last_sent_time")),
        }

    @staticmethod
    async def member_info(plugin, group_id: str, user_id: str, ttl: int | None = None) -> dict | None:
        """取单个群成员信息；ttl 为 None 时强制刷新"""
        key = (str(group_id), str(user_id))
        if ttl is not None:
            hit = _cached(_MEMBER_CACHE, key, ttl)
            if hit:
                return hit
        client = await ProfileService._client(plugin)
        if client is None:
            return None
        raw = await ProfileService._call(
            client,
            "get_group_member_info",
            group_id=int(group_id),
            user_id=int(user_id),
            no_cache=ttl is None,
        )
        if not isinstance(raw, dict) or str(raw.get("user_id") or "") != str(user_id):
            return None
        data = ProfileService._normalize_member(raw, group_id)
        if ttl is not None:
            _store(_MEMBER_CACHE, key, data)
        return data

    @staticmethod
    async def group_list(plugin) -> list[dict]:
        """机器人所在的群列表（缓存 5 分钟）"""
        now = time.time()
        items = _GROUP_CACHE.get("items") or []
        if items and now - float(_GROUP_CACHE.get("at") or 0) < ProfileService.GROUP_TTL:
            return items
        client = await ProfileService._client(plugin)
        if client is None:
            _GROUP_CACHE["error"] = "未找到 QQ 平台实例"
            return items
        ret = await ProfileService._call(client, "get_group_list")
        if not isinstance(ret, list):
            _GROUP_CACHE["error"] = "获取群列表失败，可直接手填群号"
            return items
        parsed = []
        for item in ret:
            if not isinstance(item, dict):
                continue
            gid = str(item.get("group_id") or "")
            if not gid:
                continue
            parsed.append(
                {
                    "group_id": gid,
                    "group_name": str(item.get("group_name") or ""),
                    "member_count": int(item.get("member_count") or 0),
                }
            )
        parsed.sort(key=lambda g: g["group_id"])
        _GROUP_CACHE.update({"at": now, "items": parsed, "error": ""})
        return parsed

    @staticmethod
    async def group_name(plugin, group_id: str) -> str:
        for item in await ProfileService.group_list(plugin):
            if item["group_id"] == str(group_id):
                return item["group_name"]
        return ""

    @staticmethod
    async def group_members(plugin, group_id: str, ttl: int | None = None) -> list[dict]:
        """群成员列表（管理中心用，默认缓存 5 分钟）"""
        gid = str(group_id)
        if ttl is not None:
            hit = _cached(_MEMBERS_CACHE, gid, ttl)
            if hit is not None:
                return hit
        client = await ProfileService._client(plugin)
        if client is None:
            return []
        ret = await ProfileService._call(client, "get_group_member_list", group_id=int(gid))
        if not isinstance(ret, list):
            return []
        members = [
            ProfileService._normalize_member(item, gid)
            for item in ret
            if isinstance(item, dict) and item.get("user_id")
        ]
        members.sort(key=lambda m: (-m["level"], m["user_id"]))
        members = members[:1000]
        if ttl is not None:
            _store(_MEMBERS_CACHE, gid, members)
        return members

    @staticmethod
    async def honors(plugin, group_id: str) -> dict[str, list[str]]:
        """群荣誉徽章：user_id -> [荣誉键]；失败返回空表"""
        gid = str(group_id)
        hit = _cached(_HONOR_CACHE, gid, ProfileService.HONOR_TTL)
        if hit is not None:
            return hit
        client = await ProfileService._client(plugin)
        if client is None:
            return {}
        ret = await ProfileService._call(client, "get_group_honor_info", group_id=int(gid), type="all")
        if not isinstance(ret, dict):
            return {}
        mapping: dict[str, set[str]] = {}
        current = ret.get("current_talkative")
        if isinstance(current, dict) and current.get("user_id"):
            mapping.setdefault(str(current["user_id"]), set()).add("talkative")
        for key in HONOR_KEYS:
            for item in ret.get(f"{key}_list") or []:
                if isinstance(item, dict) and item.get("user_id"):
                    mapping.setdefault(str(item["user_id"]), set()).add(key)
        ordered = {
            uid: [k for k in HONOR_KEYS if k in keys] for uid, keys in mapping.items()
        }
        _store(_HONOR_CACHE, gid, ordered)
        return ordered

    # ==================== 渲染 ====================

    @staticmethod
    def card_path(group_id: str, user_id: str, suffix: str = "") -> Path:
        name = f"{group_id}_{user_id}{suffix}.png"
        return (
            Path(get_astrbot_plugin_data_path())
            / PLUGIN_DIR_NAME
            / ProfileService.CARD_SUBDIR
            / name
        )

    @staticmethod
    def render_template(template: str, values: dict) -> str:
        def replace(match):
            key = match.group(1)
            return str(values[key]) if key in values else match.group(0)

        return re.sub(r"\{(\w+)\}", replace, template or "").strip()

    @staticmethod
    async def build_data(plugin, member: dict, theme: str | None = None) -> ProfileData:
        settings = ProfileService.settings(plugin)
        group_id = member["group_id"]
        user_id = member["user_id"]
        night = (
            theme == "night"
            if theme in ("day", "night")
            else ProfileService.is_night(settings["bg_mode"])
        )
        honor_map = await ProfileService.honors(plugin, group_id) if settings["show_honor"] else {}
        honors = honor_map.get(user_id, [])
        footer = ProfileService.render_template(
            settings["footer"],
            {
                "group": member.get("group_name") or group_id,
                "card": member.get("card") or member.get("nickname", ""),
                "nickname": member.get("nickname", ""),
                "level": member.get("level", 0),
                "title": member.get("title", ""),
                "join": member.get("join_text", ""),
                "last": member.get("last_text", ""),
                "days": member.get("join_days", 0),
                "date": datetime.now().strftime("%Y-%m-%d"),
            },
        )
        return ProfileData(
            nickname=member.get("nickname") or user_id,
            card_name=member.get("card") or "",
            group_name=member.get("group_name") or "",
            sex=member.get("sex", "unknown"),
            level=int(member.get("level") or 0) if settings["show_level_icons"] else 0,
            level_text=member.get("level_text") or "LV.0",
            title=member.get("title") or member.get("role_text", "成员"),
            join_text=member.get("join_text", "-"),
            last_text=member.get("last_text", "-"),
            honors=honors,
            footer=footer,
            night=night,
            avatar=await fetch_avatar(user_id),
        )

    @staticmethod
    async def render(
        plugin,
        group_id: str,
        user_id: str,
        theme: str | None = None,
        member: dict | None = None,
    ) -> tuple[Path, ProfileData] | None:
        if member is None:
            settings = ProfileService.settings(plugin)
            member = await ProfileService.member_info(
                plugin, group_id, user_id, ttl=settings["cache_ttl"] or None
            )
        if not member:
            return None
        if not member.get("group_name"):
            member["group_name"] = await ProfileService.group_name(plugin, group_id)
        data = await ProfileService.build_data(plugin, member, theme)
        suffix = f"_{theme}" if theme in ("day", "night") else ""
        path = ProfileService.card_path(group_id, user_id, suffix)
        await render_card(data, path)
        ProfileService._gc_cards(path.parent)
        return path, data

    @staticmethod
    def _gc_cards(directory: Path) -> None:
        """清理 7 天前的旧卡片，每小时最多执行一次"""
        global _GC_AT
        now = time.time()
        if now - _GC_AT < 3600:
            return
        _GC_AT = now
        try:
            cutoff = now - 7 * 86400
            for path in directory.glob("*.png"):
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
        except OSError as e:
            logger.debug(f"资料卡：清理旧卡片失败: {e}")

    # ==================== 指令 ====================

    @staticmethod
    def parse_message(event: AstrMessageEvent) -> tuple[str, str]:
        """返回（去掉 @ 与指令前缀的纯文本, 被 @ 的 QQ 号）"""
        from astrbot.core.message.components import At, Plain

        at_id = ""
        plains: list[str] = []
        for component in event.get_messages():
            if isinstance(component, At):
                if not at_id and str(component.qq) not in ("all", ""):
                    at_id = str(component.qq)
            elif isinstance(component, Plain):
                plains.append(component.text)
        text = "".join(plains).strip()
        text = re.sub(r"^@\S+\s*", "", text)
        text = text.lstrip("/／").strip()
        text = text.strip(" ！!。.~～,，")
        return text, at_id

    @staticmethod
    def split_command(text: str, names: list[str]) -> tuple[str, str]:
        """匹配触发词，返回（命中的触发词, 后面的 QQ 号参数）"""
        for name in names:
            if text == name:
                return name, ""
            if text.startswith(name):
                rest = text[len(name):].strip(" 　,，:：、")
                if not rest:
                    return name, ""
                if rest.isdigit():
                    return name, rest
        return "", ""

    @staticmethod
    async def handle(plugin, event: AstrMessageEvent) -> AsyncGenerator:
        settings = ProfileService.settings(plugin)
        if not settings["enabled"]:
            return

        text, at_id = ProfileService.parse_message(event)
        if not text:
            return
        command, arg = ProfileService.split_command(text, settings["cmd_names"])
        if not command:
            return

        group_id = str(event.get_group_id() or "")
        user_id = str(event.get_sender_id() or "")
        if not group_id:
            yield event.plain_result("资料卡要在群里看哦～")
            return
        if settings["groups"] and group_id not in settings["groups"]:
            return
        if not user_id:
            return

        target = at_id or arg or user_id
        if target != user_id and not settings["allow_other"]:
            yield event.plain_result("当前没有开启查看他人资料卡～")
            return

        if settings["cooldown"] > 0:
            key = f"{group_id}:{user_id}"
            now = time.time()
            last = _COOLDOWN.get(key, 0.0)
            if now - last < settings["cooldown"]:
                return
            if len(_COOLDOWN) > _MAX_ENTRIES:
                _COOLDOWN.clear()
            _COOLDOWN[key] = now

        try:
            result = await ProfileService.render(plugin, group_id, target)
        except Exception as e:
            logger.error(f"资料卡：渲染失败 {group_id}/{target}: {e}")
            yield event.plain_result("资料卡生成失败了，请稍后再试～")
            return

        if result is None:
            who = "你" if target == user_id else f"@{target}"
            yield event.plain_result(f"查不到 {who} 的群成员信息（可能不在本群，或接口不支持）")
            return

        path, _data = result
        yield event.image_result(str(path))

    # ==================== 管理中心接口 ====================

    @staticmethod
    async def web_summary(plugin) -> dict:
        groups = await ProfileService.group_list(plugin)
        return {
            "settings": ProfileService.settings(plugin),
            "groups": groups,
            "error": _GROUP_CACHE.get("error", ""),
            "honors": [
                {"key": key, "label": spec[2]} for key, spec in HONORS.items()
            ],
        }

    @staticmethod
    async def web_members(plugin, group_id: str, force: bool = False) -> dict:
        members = await ProfileService.group_members(
            plugin, group_id, ttl=None if force else ProfileService.MEMBERS_TTL
        )
        return {
            "group_id": group_id,
            "group_name": await ProfileService.group_name(plugin, group_id),
            "members": members,
            "count": len(members),
        }

    @staticmethod
    async def web_preview(plugin, group_id: str, user_id: str, theme: str = "") -> dict:
        member = await ProfileService.member_info(plugin, group_id, user_id, ttl=None)
        if not member:
            return {"error": f"查不到群 {group_id} 的成员 {user_id}"}
        result = await ProfileService.render(
            plugin, group_id, user_id, theme if theme in ("day", "night") else None, member=member
        )
        if result is None:
            return {"error": "渲染失败"}
        path, data = result
        return {
            "image": "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode(),
            "fields": {
                "name": data.card_name or data.nickname,
                "nickname": data.nickname,
                "group": data.group_name,
                "level": data.level_text,
                "title": data.title,
                "join": data.join_text,
                "last": data.last_text,
                "honors": [HONORS[h][2] for h in data.honors if h in HONORS],
                "night": data.night,
                "sex": data.sex,
            },
        }
