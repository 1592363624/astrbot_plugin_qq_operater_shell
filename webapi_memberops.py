"""工具箱管理页 Web API

提供潜水成员查询、批量踢人、群发消息三项能力，供
pages/console/modules/toolbox.js 调用。所有外部 NapCat 调用都做了异常兜底。
"""

import asyncio

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from .qq_operater_service import QQOperaterService, get_conf

# 本地常量，禁止 from .main import（会循环导入）
PLUGIN_NAME = "astrbot_plugin_qq_operater_shell"

MAX_KICK_COUNT = 50
MAX_SILENT_DAYS = 3650
MAX_MESSAGE_LEN = 2000

# 单个群发/踢人批次的上限，防止前端误传超大数组拖垮任务
MAX_BATCH = MAX_KICK_COUNT


def _to_int(value):
    """尽量把任意输入转为 int，失败返回 None（bool 不算数字）"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text and text.lstrip("-").isdigit():
            try:
                return int(text)
            except ValueError:
                return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _query_int(key, default):
    """读取 query 中的整数参数，非法值回退到默认值"""
    raw = request.query.get(key)
    parsed = _to_int(raw)
    return default if parsed is None else parsed


def _send_interval(plugin):
    """消息发送 / 操作间隔，复用 send_interval 配置并夹取到 0.1~60 秒"""
    try:
        value = float(get_conf(plugin, "send_interval", 1))
    except (TypeError, ValueError):
        value = 1.0
    return max(0.1, min(value, 60.0))


def _normalize_groups(ret):
    """把 get_group_list 的各种返回形态统一为 [{'group_id','group_name'}]"""
    if isinstance(ret, dict) and "data" in ret:
        ret = ret["data"]
    if not isinstance(ret, list):
        return None
    groups = []
    for item in ret:
        if not isinstance(item, dict):
            continue
        group_id = _to_int(item.get("group_id"))
        if group_id is None:
            continue
        groups.append(
            {
                "group_id": group_id,
                "group_name": str(item.get("group_name") or ""),
            }
        )
    return groups


def _parse_user_ids(raw):
    """校验并去重 user_ids，返回 (ids, error)"""
    if not isinstance(raw, list) or not raw:
        return None, "user_ids 必须是非空整数数组"
    ids = []
    seen = set()
    for item in raw:
        uid = _to_int(item)
        if uid is None or uid <= 0:
            return None, "user_ids 必须全部为正整数"
        if uid in seen:
            continue
        seen.add(uid)
        ids.append(uid)
    if len(ids) > MAX_BATCH:
        return None, f"单次最多操作 {MAX_BATCH} 人"
    return ids, None


def register(plugin):
    """注册工具箱相关接口"""
    base = f"/{PLUGIN_NAME}/memberops"

    plugin.context.register_web_api(
        f"{base}/groups", _make_groups_handler(plugin), ["GET"], "工具箱群列表"
    )
    plugin.context.register_web_api(
        f"{base}/silent", _make_silent_handler(plugin), ["GET"], "潜水成员名单"
    )
    plugin.context.register_web_api(
        f"{base}/kick", _make_kick_handler(plugin), ["POST"], "批量踢出成员"
    )
    plugin.context.register_web_api(
        f"{base}/broadcast", _make_broadcast_handler(plugin), ["POST"], "群发消息"
    )


# ==================== GET /memberops/groups ====================


def _make_groups_handler(plugin):
    async def groups_handler():
        client = await QQOperaterService.get_client(plugin, None)
        if not client:
            return error_response("当前平台不支持", status_code=503)
        try:
            ret = await client.api.call_action("get_group_list", no_cache=False)
        except Exception as e:
            logger.error(f"工具箱：获取群列表失败: {e}")
            return error_response(f"获取群列表失败：{e}", status_code=500)
        groups = _normalize_groups(ret)
        if groups is None:
            return error_response("获取群列表失败：协议端返回格式异常", status_code=500)
        return json_response({"groups": groups, "error": ""})

    return groups_handler


# ==================== GET /memberops/silent ====================


def _make_silent_handler(plugin):
    async def silent_handler():
        group_raw = str(request.query.get("group_id") or "").strip()
        group_id = _to_int(group_raw)
        if group_id is None or group_id <= 0:
            return error_response("group_id 必须是数字", status_code=400)

        limit = _query_int("limit", 20)
        limit = max(1, min(limit, QQOperaterService.MAX_KICK_COUNT))

        silent_days = _query_int("silent_days", 0)
        silent_days = max(0, min(silent_days, MAX_SILENT_DAYS))

        client = await QQOperaterService.get_client(plugin, None)
        if not client:
            return error_response("当前平台不支持", status_code=503)

        members, error = await QQOperaterService._get_silent_members(
            client, group_id, limit, silent_days
        )
        if error:
            return error_response(error, status_code=502)

        members = members or []
        return json_response(
            {
                "members": members,
                "limit": limit,
                "silent_days": silent_days,
                "group_id": group_id,
                "total": len(members),
            }
        )

    return silent_handler


# ==================== POST /memberops/kick ====================


def _make_kick_handler(plugin):
    async def kick_handler():
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是对象", status_code=400)
        if payload.get("confirm") is not True:
            return error_response("缺少确认标记", status_code=400)

        group_id = _to_int(payload.get("group_id"))
        if group_id is None or group_id <= 0:
            return error_response("group_id 必须是数字", status_code=400)

        user_ids, error = _parse_user_ids(payload.get("user_ids"))
        if error:
            return error_response(error, status_code=400)

        client = await QQOperaterService.get_client(plugin, None)
        if not client:
            return error_response("当前平台不支持", status_code=503)

        interval = _send_interval(plugin)
        kicked = []
        failed = []
        for index, uid in enumerate(user_ids):
            try:
                await client.api.call_action(
                    "set_group_kick",
                    group_id=group_id,
                    user_id=uid,
                    # 不拒绝重新加群，误伤时成员可自行申请回来
                    reject_add_request=False,
                )
                kicked.append(uid)
            except Exception as e:
                logger.warning(f"工具箱：踢出成员 {uid} 失败: {e}")
                failed.append({"user_id": uid, "error": str(e)})
            if index < len(user_ids) - 1:
                await asyncio.sleep(interval)

        return json_response(
            {
                "kicked": kicked,
                "failed": failed,
                "message": f"成功 {len(kicked)} 人，失败 {len(failed)} 人",
            }
        )

    return kick_handler


# ==================== POST /memberops/broadcast ====================


def _parse_group_ids(raw):
    """校验群号数组（空数组表示全部群由调用方处理），返回 (ids, error)"""
    ids = []
    seen = set()
    for item in raw:
        gid = _to_int(item)
        if gid is None or gid <= 0:
            return None, "groups 必须全部为正整数群号"
        if gid in seen:
            continue
        seen.add(gid)
        ids.append(gid)
    return ids, None


def _make_broadcast_handler(plugin):
    async def broadcast_handler():
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是对象", status_code=400)

        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            return error_response("消息内容不能为空", status_code=400)
        message = message.strip()
        if len(message) > MAX_MESSAGE_LEN:
            return error_response(
                f"消息内容不能超过 {MAX_MESSAGE_LEN} 字", status_code=400
            )

        raw_groups = payload.get("groups")
        if raw_groups is None:
            raw_groups = []
        if not isinstance(raw_groups, list):
            return error_response("groups 必须是数组", status_code=400)

        group_ids, error = _parse_group_ids(raw_groups)
        if error:
            return error_response(error, status_code=400)

        client = await QQOperaterService.get_client(plugin, None)
        if not client:
            return error_response("当前平台不支持", status_code=503)

        # 空数组表示全部群
        if not group_ids:
            try:
                ret = await client.api.call_action("get_group_list", no_cache=False)
            except Exception as e:
                logger.error(f"工具箱：群发前获取群列表失败: {e}")
                return error_response(f"获取群列表失败：{e}", status_code=500)
            groups = _normalize_groups(ret)
            if groups is None:
                return error_response("获取群列表失败：协议端返回格式异常", status_code=500)
            group_ids = [g["group_id"] for g in groups]
            if not group_ids:
                return error_response("没有可发送的群", status_code=400)

        interval = _send_interval(plugin)
        ok = []
        failed = []
        for index, gid in enumerate(group_ids):
            try:
                await client.api.call_action(
                    "send_group_msg",
                    group_id=gid,
                    message=[{"type": "text", "data": {"text": message}}],
                )
                ok.append(gid)
            except Exception as e:
                logger.warning(f"工具箱：群发到群 {gid} 失败: {e}")
                failed.append({"group_id": gid, "error": str(e)})
            if index < len(group_ids) - 1:
                await asyncio.sleep(interval)

        return json_response(
            {
                "ok": ok,
                "failed": failed,
                "message": f"成功 {len(ok)} 个群，失败 {len(failed)} 个群",
            }
        )

    return broadcast_handler
