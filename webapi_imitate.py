"""模仿功能 管理页 Web API

提供管理中心的「模仿」面板所需接口：
- 概览：运行状态、当前目标、上次同步缓存、群列表、相关参数
- 启动 / 停止：直接操作 plugin.imitate_task，停止时可恢复原始形象
- 参数保存：检查间隔、原始头像、原始群名片
- 记录当前形象：把机器人当前头像与群名片写入「原始形象」
"""

import asyncio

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
PREFIX = "imitate"

# 检查间隔（分钟）
INT_FIELDS = {"imitate_interval": (1, 1440)}
# 文本字段：键 -> 最大长度
TEXT_FIELDS = {"original_avatar": 500, "original_card": 60}

# 取消旧任务时的等待上限（秒），避免协议端卡住时接口长时间不返回
CANCEL_TIMEOUT = 5
# 机器人头像地址模板（与模仿监控保持一致的头像源）
AVATAR_TEMPLATE = "https://q1.qlogo.cn/g?b=qq&nk={uin}&s=640"

# 注册时捕获的插件实例：本版 AstrBot 的 request 对象没有 context 属性，
# 用模块级引用把实例传给无参 handler（插件只有一个实例）。
_PLUGIN = None


class MockEvent:
    """模拟事件对象，仅用于在 Web API 中调用服务方法"""

    def get_author_id(self):
        return None

    def get_platform_name(self):
        return "aiocqhttp"


def register(plugin):
    """注册模仿管理页的后端路由"""
    global _PLUGIN
    _PLUGIN = plugin
    base = f"/{PLUGIN_NAME}/{PREFIX}"
    plugin.context.register_web_api(
        f"{base}/summary", _summary, ["GET"], "模仿功能概览"
    )
    plugin.context.register_web_api(
        f"{base}/start", _start, ["POST"], "开始模仿"
    )
    plugin.context.register_web_api(
        f"{base}/stop", _stop, ["POST"], "停止模仿"
    )
    plugin.context.register_web_api(
        f"{base}/settings", _settings, ["POST"], "保存模仿参数"
    )
    plugin.context.register_web_api(
        f"{base}/capture-current", _capture_current, ["POST"], "记录当前机器人形象"
    )


# ==================== 工具函数 ====================


def _to_positive_int(value):
    """把整数或纯数字字符串转为正整数，非法值返回 None"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            number = int(text)
            return number if number > 0 else None
    return None


def _to_int(value, default):
    """宽松转整数，失败返回默认值"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _running(plugin):
    """模仿任务是否在运行"""
    task = getattr(plugin, "imitate_task", None)
    target = getattr(plugin, "imitate_target", None)
    if not task or not target:
        return False
    try:
        return not task.done()
    except Exception:
        return False


def _settings_payload(plugin):
    """组装概览与参数接口共用的 config 结构"""
    raw_target = get_conf(plugin, "imitate", "")
    if not isinstance(raw_target, str):
        raw_target = ""
    return {
        "imitate": raw_target,
        "imitate_interval": _to_int(
            get_conf(plugin, "imitate_interval", 10), 10
        ),
        "original_avatar": str(get_conf(plugin, "original_avatar", "") or ""),
        "original_card": str(get_conf(plugin, "original_card", "") or ""),
    }


def _target_payload(plugin):
    """当前模仿目标（不存在时返回 None）"""
    target = getattr(plugin, "imitate_target", None)
    if not isinstance(target, dict):
        return None
    group_id = _to_positive_int(target.get("group_id"))
    user_id = _to_positive_int(target.get("user_id"))
    if not group_id or not user_id:
        return None
    return {"group_id": group_id, "user_id": user_id}


def _cache_payload(plugin):
    """上次同步的缓存（不存在时返回 None）"""
    cache = getattr(plugin, "imitate_cache", None)
    if not isinstance(cache, dict):
        return None
    return {
        "nickname": str(cache.get("nickname") or ""),
        "card": str(cache.get("card") or ""),
        "avatar_url": str(cache.get("avatar_url") or ""),
        "avatar_hash": str(cache.get("avatar_hash") or ""),
    }


async def _group_items(plugin):
    """机器人所在群列表

    Returns:
        tuple: (groups, error) groups 为 [{group_id: int, group_name: str}]，
        获取失败时返回空列表与原因，不抛异常。
    """
    try:
        client = await QQOperaterService.get_client(plugin, None)
    except Exception as e:
        logger.error(f"模仿：获取 QQ 客户端失败: {e}")
        return [], "获取 QQ 客户端失败"
    if not client:
        return [], "未找到 QQ 平台实例"

    try:
        ret = await client.api.call_action("get_group_list", no_cache=False)
    except Exception as e:
        logger.warning(f"模仿：获取群列表失败: {e}")
        return [], f"获取群列表失败：{e}"

    if isinstance(ret, dict) and "data" in ret:
        ret = ret["data"]
    if not isinstance(ret, list):
        return [], "获取群列表失败：协议端返回格式异常"

    groups = []
    seen = set()
    for item in ret:
        if not isinstance(item, dict):
            continue
        gid = _to_positive_int(item.get("group_id"))
        if not gid or gid in seen:
            continue
        seen.add(gid)
        groups.append(
            {
                "group_id": gid,
                "group_name": str(item.get("group_name") or ""),
            }
        )
    groups.sort(key=lambda g: g["group_id"])
    return groups, ""


async def _cancel_task(plugin):
    """取消当前模仿任务并等待其退出（不还原形象）"""
    task = getattr(plugin, "imitate_task", None)
    if not task:
        return
    try:
        if task.done():
            return
    except Exception:
        return
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=CANCEL_TIMEOUT)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass
    except Exception as e:
        logger.warning(f"模仿：取消旧任务时出现异常: {e}")


async def _restore_original(plugin, group_id):
    """尽力恢复原始头像与群名片

    Returns:
        dict: {"avatar": bool, "card": bool} 表示是否已发起恢复
    """
    result = {"avatar": False, "card": False}
    try:
        client = await QQOperaterService.get_client(plugin, None)
    except Exception as e:
        logger.error(f"模仿：恢复形象时获取客户端失败: {e}")
        return result
    if not client:
        logger.warning("模仿：未找到 QQ 平台实例，跳过恢复原始形象")
        return result

    avatar = str(get_conf(plugin, "original_avatar", "") or "").strip()
    if avatar:
        try:
            await QQOperaterService._update_bot_avatar(client, avatar)
            result["avatar"] = True
        except Exception as e:
            logger.error(f"模仿：恢复原始头像失败: {e}")

    card = str(get_conf(plugin, "original_card", "") or "").strip()
    if card and group_id:
        try:
            bot_id = await QQOperaterService._get_bot_id(client, MockEvent())
            if bot_id:
                await QQOperaterService._update_bot_card(
                    client, group_id, bot_id, card
                )
                result["card"] = True
            else:
                logger.warning("模仿：无法获取机器人 QQ 号，跳过恢复原始群名片")
        except Exception as e:
            logger.error(f"模仿：恢复原始群名片失败: {e}")
    elif card:
        logger.warning("模仿：未记录目标群号，跳过恢复原始群名片")

    return result


# ==================== 接口实现 ====================


async def _summary():
    """概览：运行状态、目标、缓存、群列表、参数"""
    plugin = _PLUGIN
    try:
        groups, groups_error = await _group_items(plugin)
        return json_response(
            {
                "running": _running(plugin),
                "target": _target_payload(plugin),
                "cache": _cache_payload(plugin),
                "config": _settings_payload(plugin),
                "groups": groups,
                "groups_error": groups_error,
            }
        )
    except Exception as e:
        logger.error(f"模仿：读取概览失败: {e}")
        return error_response("读取模仿状态失败", status_code=500)


async def _start():
    """开始模仿：校验群与 QQ 号后重建监控任务"""
    plugin = _PLUGIN
    try:
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式错误", status_code=400)

        group_id = _to_positive_int(payload.get("group_id"))
        if not group_id:
            return error_response("群号必须是正整数", status_code=400)
        user_id = _to_positive_int(payload.get("user_id"))
        if not user_id:
            return error_response("QQ 号必须是正整数", status_code=400)

        groups, groups_error = await _group_items(plugin)
        if groups_error:
            return error_response(
                f"获取群列表失败，无法校验群号：{groups_error}", status_code=400
            )
        if not any(g["group_id"] == group_id for g in groups):
            return error_response(
                f"群 {group_id} 不在机器人所在群列表", status_code=400
            )

        # 替换目标：先停掉旧任务，但不还原原始形象
        await _cancel_task(plugin)

        set_conf(plugin, "imitate", f"{group_id},{user_id}")
        QQOperaterService._save_config(plugin)

        plugin.imitate_target = {"group_id": group_id, "user_id": user_id}
        plugin.imitate_cache = None
        plugin.imitate_task = asyncio.create_task(
            QQOperaterService._imitate_monitor(plugin, MockEvent())
        )

        logger.info(f"模仿：管理页启动模仿，目标 群{group_id} 用户{user_id}")
        return json_response(
            {
                "message": f"已开始模仿用户 {user_id}",
                "target": {"group_id": group_id, "user_id": user_id},
            }
        )
    except Exception as e:
        logger.error(f"模仿：启动失败: {e}")
        return error_response("启动模仿失败，请查看日志", status_code=500)


async def _stop():
    """停止模仿，可选恢复原始头像与群名片"""
    plugin = _PLUGIN
    try:
        payload = await request.json(default={})
        restore = True
        if isinstance(payload, dict) and "restore" in payload:
            restore_value = payload["restore"]
            if not isinstance(restore_value, bool):
                return error_response("restore 必须是布尔值", status_code=400)
            restore = restore_value

        target = getattr(plugin, "imitate_target", None)
        group_id = None
        if isinstance(target, dict):
            group_id = _to_positive_int(target.get("group_id"))

        await _cancel_task(plugin)

        plugin.imitate_task = None
        plugin.imitate_target = None
        plugin.imitate_cache = None
        set_conf(plugin, "imitate", "")
        QQOperaterService._save_config(plugin)

        restored = {"avatar": False, "card": False}
        if restore:
            restored = await _restore_original(plugin, group_id)

        done_parts = []
        if restored["avatar"]:
            done_parts.append("头像")
        if restored["card"]:
            done_parts.append("群名片")
        if not restore:
            message = "已停止模仿"
        elif done_parts:
            message = f"已停止模仿，已恢复{'、'.join(done_parts)}"
        else:
            message = "已停止模仿，未恢复原始形象（未配置或恢复失败）"

        logger.info(f"模仿：管理页停止模仿，恢复情况 {restored}")
        return json_response({"message": message, "restored": restored})
    except Exception as e:
        logger.error(f"模仿：停止失败: {e}")
        return error_response("停止模仿失败，请查看日志", status_code=500)


async def _settings():
    """保存检查间隔与原始形象参数"""
    plugin = _PLUGIN
    try:
        payload = await request.json(default={})
        if not isinstance(payload, dict) or not payload:
            return error_response("请求体不能为空", status_code=400)

        updated, error = apply_settings_payload(
            plugin,
            payload,
            int_fields=INT_FIELDS,
            text_fields=TEXT_FIELDS,
        )
        if error:
            return error_response(error, status_code=400)
        if not updated:
            return error_response("没有可更新的字段", status_code=400)

        QQOperaterService._save_config(plugin)
        logger.info(f"模仿：管理页更新参数 {', '.join(updated)}")
        return json_response(
            {"updated": updated, "settings": _settings_payload(plugin)}
        )
    except Exception as e:
        logger.error(f"模仿：保存参数失败: {e}")
        return error_response("保存模仿参数失败，请查看日志", status_code=500)


async def _capture_current():
    """把机器人当前头像（及当前群名片）记录为原始形象"""
    plugin = _PLUGIN
    try:
        payload = await request.json(default={})
        if payload is not None and not isinstance(payload, dict):
            return error_response("请求格式错误", status_code=400)

        try:
            client = await QQOperaterService.get_client(plugin, None)
        except Exception as e:
            logger.error(f"模仿：获取 QQ 客户端失败: {e}")
            return error_response("获取 QQ 客户端失败", status_code=400)
        if not client:
            return error_response("未找到 QQ 平台实例，无法读取当前形象", status_code=400)

        bot_id = await QQOperaterService._get_login_bot_id(client)
        if not bot_id:
            return error_response("无法获取机器人 QQ 号，无法读取当前形象", status_code=400)

        avatar_url = AVATAR_TEMPLATE.format(uin=bot_id)
        set_conf(plugin, "original_avatar", avatar_url)

        card = ""
        group_id = None
        target = getattr(plugin, "imitate_target", None)
        if isinstance(target, dict):
            group_id = _to_positive_int(target.get("group_id"))
        if group_id:
            member_user_id = int(bot_id) if bot_id.isdigit() else bot_id
            try:
                ret = await client.api.call_action(
                    "get_group_member_info",
                    group_id=group_id,
                    user_id=member_user_id,
                    no_cache=True,
                )
                if (
                    isinstance(ret, dict)
                    and ret.get("status") == "ok"
                    and "data" in ret
                ):
                    ret = ret["data"]
                if isinstance(ret, dict):
                    card = str(ret.get("card") or "").strip()
            except Exception as e:
                logger.warning(f"模仿：读取机器人群名片失败: {e}")

        if card:
            set_conf(plugin, "original_card", card)
            message = "已把当前头像与群名片记为原始形象"
        elif group_id:
            message = "已记录当前头像；机器人在该群没有群名片，原群名片保持不变"
        else:
            message = "已记录当前头像；当前未在模仿，未读取群名片"

        QQOperaterService._save_config(plugin)
        logger.info(f"模仿：记录当前机器人形象，群 {group_id or '-'}")
        return json_response(
            {
                "original_avatar": str(get_conf(plugin, "original_avatar", "") or ""),
                "original_card": str(get_conf(plugin, "original_card", "") or ""),
                "message": message,
            }
        )
    except Exception as e:
        logger.error(f"模仿：记录当前形象失败: {e}")
        return error_response("记录当前形象失败，请查看日志", status_code=500)
