"""禁言管理页 Web API

机器人屏蔽指定群/用户的消息（软禁言），并可选调用 NapCat 检测真实禁言状态。
"""

import time

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from .qq_operater_service import (
    QQOperaterService,
    apply_settings_payload,
    get_conf,
    set_conf,
)

# 本地常量，禁止 from .main import（会循环导入）
PLUGIN_NAME = "astrbot_plugin_qq_operater_shell"

_PLUGIN = None


def register(plugin):
    """注册禁言管理页的 Web API"""
    global _PLUGIN
    _PLUGIN = plugin
    base = f"/{PLUGIN_NAME}/mute"
    plugin.context.register_web_api(f"{base}/summary", _summary, ["GET"], "禁言概览")
    plugin.context.register_web_api(
        f"{base}/group", _add_group, ["POST"], "设置群禁言"
    )
    plugin.context.register_web_api(
        f"{base}/user", _add_user, ["POST"], "设置用户禁言"
    )
    plugin.context.register_web_api(
        f"{base}/remove", _remove, ["POST"], "解除禁言"
    )
    plugin.context.register_web_api(
        f"{base}/settings", _settings, ["POST"], "保存禁言设置"
    )
    plugin.context.register_web_api(
        f"{base}/group-info", _group_info, ["POST"], "查询真实禁言状态"
    )


# ==================== 通用辅助 ====================


def _norm_id(value):
    """把群号/QQ号规范化为纯数字字符串，非法返回空串"""
    text = str(value).strip() if value is not None else ""
    return text if text.isdigit() else ""


def _norm_seconds(value):
    """把时长规范化为 1~86400 的整数，非法返回 None"""
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return None
    if seconds < 1 or seconds > 86400:
        return None
    return seconds


def _safe_list(value):
    return value if isinstance(value, list) else []


def _api_id(text):
    """NapCat 调用使用的 ID：能转 int 就转，否则原样返回"""
    try:
        return int(text)
    except (TypeError, ValueError):
        return text


def _clean_groups(raw, now):
    """规范化群禁言列表并剔除过期/非法项，返回 (新列表, 是否有改动)"""
    cleaned = []
    for item in _safe_list(raw):
        if not isinstance(item, dict):
            continue
        group_id = str(item.get("group_id", "")).strip()
        try:
            end_time = float(item.get("end_time", 0))
        except (TypeError, ValueError):
            continue
        if not group_id or end_time <= now:
            continue
        cleaned.append({"group_id": group_id, "end_time": end_time})
    return cleaned, cleaned != raw


def _clean_users(raw, now):
    """规范化用户禁言列表并剔除过期/非法项，返回 (新列表, 是否有改动)"""
    cleaned = []
    for item in _safe_list(raw):
        if not isinstance(item, dict):
            continue
        group_id = str(item.get("group_id", "")).strip()
        user_id = str(item.get("user_id", "")).strip()
        try:
            end_time = float(item.get("end_time", 0))
        except (TypeError, ValueError):
            continue
        if not group_id or not user_id or end_time <= now:
            continue
        cleaned.append(
            {"group_id": group_id, "user_id": user_id, "end_time": end_time}
        )
    return cleaned, cleaned != raw


async def _group_names(plugin):
    """获取 群号 -> 群名 映射；失败一律返回空字典，不影响主流程"""
    try:
        client = await QQOperaterService.get_client(plugin, None)
    except Exception as e:  # pragma: no cover - 防御性
        logger.warning(f"获取客户端失败，禁言列表将不显示群名: {e}")
        return {}
    if not client:
        return {}
    try:
        group_list = await client.api.call_action("get_group_list", no_cache=False)
        if isinstance(group_list, dict) and "data" in group_list:
            group_list = group_list["data"]
        if not isinstance(group_list, list):
            return {}
        names = {}
        for group in group_list:
            if not isinstance(group, dict):
                continue
            gid = str(group.get("group_id", "")).strip()
            if gid:
                names[gid] = str(group.get("group_name", "") or "")
        return names
    except Exception as e:
        logger.warning(f"获取群列表失败，禁言列表将不显示群名: {e}")
        return {}


def _save(plugin):
    QQOperaterService._save_config(plugin)


# ==================== 接口实现 ====================


async def _summary():
    """禁言概览：读取时顺带清理过期项"""
    plugin = _PLUGIN
    now = time.time()

    groups_raw = get_conf(plugin, "mute_groups", [])
    users_raw = get_conf(plugin, "mute_users", [])
    groups, g_changed = _clean_groups(groups_raw, now)
    users, u_changed = _clean_users(users_raw, now)
    if g_changed:
        set_conf(plugin, "mute_groups", groups)
    if u_changed:
        set_conf(plugin, "mute_users", users)
    if g_changed or u_changed:
        _save(plugin)

    names = await _group_names(plugin)

    group_items = [
        {
            "group_id": g["group_id"],
            "group_name": names.get(g["group_id"], ""),
            "end_time": g["end_time"],
            "remaining": max(0, int(g["end_time"] - now)),
        }
        for g in groups
    ]
    user_items = [
        {
            "group_id": u["group_id"],
            "group_name": names.get(u["group_id"], ""),
            "user_id": u["user_id"],
            "end_time": u["end_time"],
            "remaining": max(0, int(u["end_time"] - now)),
        }
        for u in users
    ]

    return json_response(
        {
            "now": now,
            "groups": group_items,
            "users": user_items,
            "real_check": bool(get_conf(plugin, "enable_real_mute_check", False)),
        }
    )


async def _add_group():
    """设置（或覆盖）群禁言"""
    plugin = _PLUGIN
    payload = await request.json(default={})
    if not isinstance(payload, dict):
        return error_response("请求体格式错误", status_code=400)
    group_id = _norm_id(payload.get("group_id"))
    seconds = _norm_seconds(payload.get("seconds"))
    if not group_id:
        return error_response("group_id 必须是数字", status_code=400)
    if seconds is None:
        return error_response("seconds 必须是 1~86400 的整数", status_code=400)

    now = time.time()
    end_time = now + seconds
    groups, _ = _clean_groups(get_conf(plugin, "mute_groups", []), now)
    existing = next((m for m in groups if m["group_id"] == group_id), None)
    if existing:
        existing["end_time"] = end_time
    else:
        groups.append({"group_id": group_id, "end_time": end_time})
    set_conf(plugin, "mute_groups", groups)
    _save(plugin)

    return json_response(
        {
            "message": f"已设置群 {group_id} 禁言 {seconds} 秒",
            "item": {
                "group_id": group_id,
                "end_time": end_time,
                "remaining": seconds,
            },
        }
    )


async def _add_user():
    """设置（或覆盖）用户禁言"""
    plugin = _PLUGIN
    payload = await request.json(default={})
    if not isinstance(payload, dict):
        return error_response("请求体格式错误", status_code=400)
    group_id = _norm_id(payload.get("group_id"))
    user_id = _norm_id(payload.get("user_id"))
    seconds = _norm_seconds(payload.get("seconds"))
    if not group_id:
        return error_response("group_id 必须是数字", status_code=400)
    if not user_id:
        return error_response("user_id 必须是数字", status_code=400)
    if seconds is None:
        return error_response("seconds 必须是 1~86400 的整数", status_code=400)

    now = time.time()
    end_time = now + seconds
    users, _ = _clean_users(get_conf(plugin, "mute_users", []), now)
    existing = next(
        (
            m
            for m in users
            if m["group_id"] == group_id and m["user_id"] == user_id
        ),
        None,
    )
    if existing:
        existing["end_time"] = end_time
    else:
        users.append(
            {"group_id": group_id, "user_id": user_id, "end_time": end_time}
        )
    set_conf(plugin, "mute_users", users)
    _save(plugin)

    return json_response(
        {
            "message": f"已设置群 {group_id} 用户 {user_id} 禁言 {seconds} 秒",
            "item": {
                "group_id": group_id,
                "user_id": user_id,
                "end_time": end_time,
                "remaining": seconds,
            },
        }
    )


async def _remove():
    """解除禁言：带 user_id 解除该用户，否则解除整群"""
    plugin = _PLUGIN
    payload = await request.json(default={})
    if not isinstance(payload, dict):
        return error_response("请求体格式错误", status_code=400)
    group_id = _norm_id(payload.get("group_id"))
    if not group_id:
        return error_response("group_id 必须是数字", status_code=400)

    raw_user_id = payload.get("user_id")
    user_id = _norm_id(raw_user_id) if raw_user_id not in (None, "") else ""

    if raw_user_id not in (None, "") and not user_id:
        return error_response("user_id 必须是数字", status_code=400)

    now = time.time()
    if user_id:
        users, _ = _clean_users(get_conf(plugin, "mute_users", []), now)
        kept = [
            m
            for m in users
            if not (m["group_id"] == group_id and m["user_id"] == user_id)
        ]
        if len(kept) == len(users):
            return error_response("未找到对应禁言记录", status_code=404)
        set_conf(plugin, "mute_users", kept)
        _save(plugin)
        return json_response({"message": f"已解除群 {group_id} 用户 {user_id} 的禁言"})

    groups, _ = _clean_groups(get_conf(plugin, "mute_groups", []), now)
    kept = [m for m in groups if m["group_id"] != group_id]
    if len(kept) == len(groups):
        return error_response("未找到对应禁言记录", status_code=404)
    set_conf(plugin, "mute_groups", kept)
    _save(plugin)
    return json_response({"message": f"已解除群 {group_id} 的禁言"})


async def _settings():
    """保存禁言设置（真实禁言检测开关）"""
    plugin = _PLUGIN
    payload = await request.json(default={})
    if not isinstance(payload, dict) or not payload:
        return error_response("请求体不能为空", status_code=400)

    if "enable_real_mute_check" in payload and not isinstance(
        payload["enable_real_mute_check"], bool
    ):
        return error_response("enable_real_mute_check 必须是布尔值", status_code=400)

    updated, error = apply_settings_payload(
        plugin, payload, bool_fields={"enable_real_mute_check"}
    )
    if error:
        return error_response(error, status_code=400)
    if updated:
        _save(plugin)

    return json_response(
        {"settings": {"real_check": bool(get_conf(plugin, "enable_real_mute_check", False))}}
    )


async def _group_info():
    """查询指定群在 NapCat 侧的真实禁言状态（可选增强）"""
    plugin = _PLUGIN
    payload = await request.json(default={})
    if not isinstance(payload, dict):
        return error_response("请求体格式错误", status_code=400)
    group_id = _norm_id(payload.get("group_id"))
    if not group_id:
        return error_response("group_id 必须是数字", status_code=400)

    try:
        client = await QQOperaterService.get_client(plugin, None)
    except Exception as e:
        logger.warning(f"获取客户端失败: {e}")
        return json_response({"available": False, "error": "获取客户端失败"})
    if not client:
        return json_response({"available": False, "error": "当前没有可用的 QQ 客户端"})

    api_group_id = _api_id(group_id)
    now = time.time()
    try:
        info = await client.api.call_action(
            "get_group_info", group_id=api_group_id, no_cache=True
        )
        data = info.get("data", info) if isinstance(info, dict) else {}
        all_shut = data.get("group_all_shut") == -1

        bot_id = None
        try:
            login_info = await client.api.call_action("get_login_info")
            if isinstance(login_info, dict):
                if login_info.get("status") == "ok" and "data" in login_info:
                    login_info = login_info["data"]
                raw_bot = login_info.get("user_id") or login_info.get("uin")
                if raw_bot is not None:
                    bot_id = _api_id(str(raw_bot))
        except Exception as e:
            logger.warning(f"获取机器人 ID 失败: {e}")

        bot_muted = False
        bot_mute_end = 0.0
        if bot_id is not None:
            try:
                member = await client.api.call_action(
                    "get_group_member_info",
                    group_id=api_group_id,
                    user_id=bot_id,
                    no_cache=True,
                )
                mdata = member.get("data", member) if isinstance(member, dict) else {}
                shut_ts = mdata.get("shut_up_timestamp", 0) or 0
                try:
                    shut_ts = float(shut_ts)
                except (TypeError, ValueError):
                    shut_ts = 0.0
                if shut_ts > now:
                    bot_muted = True
                    bot_mute_end = shut_ts
            except Exception as e:
                logger.warning(f"获取机器人成员信息失败: {e}")

        return json_response(
            {
                "available": True,
                "group_id": group_id,
                "all_shut": all_shut,
                "bot_muted": bot_muted,
                "bot_mute_end_time": bot_mute_end,
                "bot_remaining": max(0, int(bot_mute_end - now)) if bot_muted else 0,
            }
        )
    except Exception as e:
        logger.warning(f"查询群 {group_id} 真实禁言状态失败: {e}")
        return json_response({"available": False, "error": "查询真实禁言状态失败"})
