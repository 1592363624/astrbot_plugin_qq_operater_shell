"""基础设置管理页 Web API

供 pages/console/modules/settings.js 调用：全局消息发送间隔 + 反馈待办行为参数。
"""

import math
import os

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

# 发送间隔范围与 qq_operater_service.handle_broadcast_message 的夹取范围一致
INTERVAL_MIN = 0.1
INTERVAL_MAX = 60.0
# 上下文条数范围与 feedback_todo 抓取上下文时的夹取范围一致
CONTEXT_MIN = 1
CONTEXT_MAX = 50
OWNER_QQ_LIMIT = 20

TODO_BOOL_FIELDS = ("todo_use_llm", "todo_reply_feedback", "todo_auto_delete_done")

_version_cache = None


def _plugin_version():
    """从 metadata.yaml 读取插件版本，失败返回空串"""
    global _version_cache
    if _version_cache is not None:
        return _version_cache
    version = ""
    try:
        path = os.path.join(os.path.dirname(__file__), "metadata.yaml")
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                key, _, value = line.partition(":")
                if key.strip() == "version":
                    version = value.strip().strip("\"'")
                    break
    except Exception as e:
        logger.warning(f"读取插件版本失败: {e}")
    _version_cache = version
    return version


def _read_interval(plugin):
    """读取发送间隔（float，夹取到合法范围）"""
    try:
        value = float(get_conf(plugin, "send_interval", 1))
    except (TypeError, ValueError):
        value = 1.0
    if not math.isfinite(value):
        value = 1.0
    return max(INTERVAL_MIN, min(value, INTERVAL_MAX))


def _read_owner_qqs(plugin):
    """读取允许添加待办的 QQ 列表"""
    raw = get_conf(plugin, "todo_owner_qqs", [])
    if isinstance(raw, str):
        raw = raw.replace("，", ",").split(",")
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _read_context_size(plugin):
    """读取上下文抓取条数（int，夹取到合法范围）"""
    try:
        value = int(get_conf(plugin, "todo_context_size", 10))
    except (TypeError, ValueError):
        value = 10
    return max(CONTEXT_MIN, min(value, CONTEXT_MAX))


def _feedback_settings(plugin):
    return {
        "todo_owner_qqs": _read_owner_qqs(plugin),
        "todo_context_size": _read_context_size(plugin),
        "todo_use_llm": bool(get_conf(plugin, "todo_use_llm", True)),
        "todo_reply_feedback": bool(get_conf(plugin, "todo_reply_feedback", True)),
        "todo_auto_delete_done": bool(
            get_conf(plugin, "todo_auto_delete_done", False)
        ),
    }


def _summary_payload(plugin):
    return {
        "general": {"send_interval": _read_interval(plugin)},
        "feedback_todo": _feedback_settings(plugin),
        "readonly": {
            "plugin_version": _plugin_version(),
            "note": "send_interval 同时影响群发、批量踢人、签到通知的发送节奏",
        },
    }


def _parse_bool(value):
    """把请求里的布尔值规范化为 bool；无法识别返回 None"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
    return None


def register(plugin):
    """注册基础设置相关的 Web API"""
    base = f"/{PLUGIN_NAME}/settings"

    async def _summary():
        try:
            return json_response(_summary_payload(plugin))
        except Exception as e:
            logger.error(f"读取基础设置失败: {e}")
            return error_response("读取设置失败", status_code=500)

    async def _save_general():
        try:
            payload = await request.json(default={})
            if not isinstance(payload, dict) or "send_interval" not in payload:
                return error_response("缺少 send_interval", status_code=400)

            raw = payload["send_interval"]
            if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                return error_response("send_interval 必须是数字", status_code=400)
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return error_response("send_interval 必须是数字", status_code=400)
            if not math.isfinite(value) or not (
                INTERVAL_MIN <= value <= INTERVAL_MAX
            ):
                return error_response(
                    f"send_interval 必须在 {INTERVAL_MIN}~{INTERVAL_MAX} 秒之间",
                    status_code=400,
                )

            set_conf(plugin, "send_interval", value)
            QQOperaterService._save_config(plugin)
            logger.info(f"基础设置：发送间隔已更新为 {value} 秒")
            return json_response({"settings": {"send_interval": value}})
        except Exception as e:
            logger.error(f"保存发送间隔失败: {e}")
            return error_response("保存失败", status_code=500)

    async def _save_feedback_todo():
        try:
            payload = await request.json(default={})
            if not isinstance(payload, dict) or not payload:
                return error_response("请求体不能为空", status_code=400)

            fields = {
                key: payload[key]
                for key in (
                    "todo_owner_qqs",
                    "todo_context_size",
                    *TODO_BOOL_FIELDS,
                )
                if key in payload
            }
            if not fields:
                return error_response("没有可更新的字段", status_code=400)

            for key in ("todo_use_llm", "todo_reply_feedback", "todo_auto_delete_done"):
                if key not in fields:
                    continue
                flag = _parse_bool(fields[key])
                if flag is None:
                    return error_response(f"{key} 必须是布尔值", status_code=400)
                fields[key] = flag

            if "todo_context_size" in fields:
                raw = fields["todo_context_size"]
                if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                    return error_response("todo_context_size 必须是整数", status_code=400)
                try:
                    size = int(raw)
                except (TypeError, ValueError):
                    return error_response("todo_context_size 必须是整数", status_code=400)
                if not CONTEXT_MIN <= size <= CONTEXT_MAX:
                    return error_response(
                        f"todo_context_size 必须在 {CONTEXT_MIN}~{CONTEXT_MAX} 之间",
                        status_code=400,
                    )
                fields["todo_context_size"] = size

            if "todo_owner_qqs" in fields and not isinstance(
                fields["todo_owner_qqs"], (list, str)
            ):
                return error_response("todo_owner_qqs 必须是数组", status_code=400)

            updated, error = apply_settings_payload(
                plugin,
                fields,
                int_fields={"todo_context_size": (CONTEXT_MIN, CONTEXT_MAX)},
                bool_fields=set(TODO_BOOL_FIELDS),
                list_fields={"todo_owner_qqs": (True, OWNER_QQ_LIMIT)},
            )
            if error:
                return error_response(error, status_code=400)

            QQOperaterService._save_config(plugin)
            logger.info(f"基础设置：反馈待办参数已更新（{', '.join(updated)}）")
            return json_response(
                {"updated": updated, "settings": _feedback_settings(plugin)}
            )
        except Exception as e:
            logger.error(f"保存反馈待办设置失败: {e}")
            return error_response("保存失败", status_code=500)

    plugin.context.register_web_api(
        f"{base}/summary", _summary, ["GET"], "基础设置概览"
    )
    plugin.context.register_web_api(
        f"{base}/general", _save_general, ["POST"], "保存发送间隔"
    )
    plugin.context.register_web_api(
        f"{base}/feedback-todo", _save_feedback_todo, ["POST"], "保存反馈待办设置"
    )
