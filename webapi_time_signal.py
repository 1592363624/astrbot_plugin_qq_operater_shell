"""报时管理页 Web API

供 pages/console/modules/time-signal.js 调用：
- 概览：总开关、目标群、文案、规则列表与下次触发时间
- 规则：新增 / 启用停用 / 删除
- 参数：目标群与文案保存
"""

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from .qq_operater_service import QQOperaterService, apply_settings_payload
from .time_signal_service import MAX_GROUPS, TimeSignalService

# 本地常量，禁止 from .main import（会循环导入）
PLUGIN_NAME = "astrbot_plugin_qq_operater_shell"

# 注册时捕获的插件实例：请求对象没有 context 属性，用模块级引用传给无参 handler
_PLUGIN = None


def register(plugin):
    """注册报时管理页的 Web API"""
    global _PLUGIN
    _PLUGIN = plugin
    base = f"/{PLUGIN_NAME}/time_signal"
    plugin.context.register_web_api(
        f"{base}/summary", _summary, ["GET"], "报时概览"
    )
    plugin.context.register_web_api(
        f"{base}/rule/add", _add_rule, ["POST"], "新增报时规则"
    )
    plugin.context.register_web_api(
        f"{base}/rule/toggle", _toggle_rule, ["POST"], "启用或停用报时规则"
    )
    plugin.context.register_web_api(
        f"{base}/rule/delete", _delete_rule, ["POST"], "删除报时规则"
    )
    plugin.context.register_web_api(
        f"{base}/settings", _save_settings, ["POST"], "保存报时设置"
    )


async def _summary():
    try:
        return json_response(TimeSignalService.summary(_PLUGIN))
    except Exception as e:
        logger.error(f"报时：读取概览失败: {e}")
        return error_response("读取报时设置失败", status_code=500)


async def _add_rule():
    try:
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是对象", status_code=400)
        rule, error = TimeSignalService.add_rule(
            _PLUGIN,
            str(payload.get("type", "")).strip().lower(),
            payload.get("time", ""),
            payload.get("every"),
        )
        if error:
            return error_response(error, status_code=400)
        return json_response(
            {
                "message": f"已添加规则：{TimeSignalService.rule_text(rule)}",
                "rule": rule,
                "rules": TimeSignalService.rules_view(_PLUGIN),
            }
        )
    except Exception as e:
        logger.error(f"报时：新增规则失败: {e}")
        return error_response("新增规则失败", status_code=500)


async def _toggle_rule():
    try:
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是对象", status_code=400)
        rule_id = str(payload.get("id", "")).strip()
        if not rule_id:
            return error_response("缺少规则 id", status_code=400)
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            return error_response("enabled 必须是布尔值", status_code=400)

        rule, error = TimeSignalService.set_enabled(_PLUGIN, rule_id, enabled)
        if error:
            return error_response(error, status_code=404)
        state = "启用" if rule["enabled"] else "停用"
        return json_response(
            {
                "message": f"已{state}规则：{TimeSignalService.rule_text(rule)}",
                "rule": rule,
                "rules": TimeSignalService.rules_view(_PLUGIN),
            }
        )
    except Exception as e:
        logger.error(f"报时：更新规则状态失败: {e}")
        return error_response("更新规则状态失败", status_code=500)


async def _delete_rule():
    try:
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求体必须是对象", status_code=400)
        rule_id = str(payload.get("id", "")).strip()
        if not rule_id:
            return error_response("缺少规则 id", status_code=400)

        rule, error = TimeSignalService.delete_rule(_PLUGIN, rule_id)
        if error:
            return error_response(error, status_code=404)
        return json_response(
            {
                "message": f"已删除规则：{TimeSignalService.rule_text(rule)}",
                "rules": TimeSignalService.rules_view(_PLUGIN),
            }
        )
    except Exception as e:
        logger.error(f"报时：删除规则失败: {e}")
        return error_response("删除规则失败", status_code=500)


async def _save_settings():
    try:
        payload = await request.json(default={})
        if not isinstance(payload, dict) or not payload:
            return error_response("请求体不能为空", status_code=400)

        updated, error = apply_settings_payload(
            _PLUGIN,
            payload,
            text_fields={"time_signal_template": 500},
            bool_fields={"time_signal_enabled"},
            list_fields={"time_signal_groups": (True, MAX_GROUPS)},
        )
        if error:
            return error_response(error, status_code=400)
        if not updated:
            return error_response("没有可更新的字段", status_code=400)

        QQOperaterService._save_config(_PLUGIN)
        logger.info(f"报时：设置已更新（{', '.join(updated)}）")
        return json_response(
            {"updated": updated, "settings": TimeSignalService.settings(_PLUGIN)}
        )
    except Exception as e:
        logger.error(f"报时：保存设置失败: {e}")
        return error_response("保存设置失败", status_code=500)
