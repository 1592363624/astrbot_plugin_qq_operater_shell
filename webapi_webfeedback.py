"""网页反馈 管理页 Web API

提供管理中心「网页反馈」面板所需接口：
- 概览：当前参数（授权码脱敏）、反馈链接、邮件可用状态
- 保存参数：白名单写入，授权码留空表示不修改
- 重置访问令牌 / 发送测试邮件

注意：AstrBot 的插件 Web API 只把路径参数传给 handler，不注入插件实例，
因此 handler 一律在 register(plugin) 内以闭包形式绑定当前插件实例。
"""

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from .feedback_mail import FeedbackMailService
from .feedback_web import FeedbackWebService
from .qq_operater_service import (
    QQOperaterService,
    apply_settings_payload,
    get_conf,
    set_conf,
)

# 本地常量，禁止 from .main import（会循环导入）
PLUGIN_NAME = "astrbot_plugin_qq_operater_shell"
PREFIX = "webfeedback"

# 勾选项
BOOL_FIELDS = {
    "web_enabled",
    "web_require_token",
    "web_notify_admins",
    "mail_enabled",
    "smtp_ssl",
}

# 整数项：键 -> (下限, 上限)
INT_FIELDS = {
    "web_max_images": (1, 9),
    "web_max_image_mb": (1, 50),
    "smtp_port": (1, 65535),
}

# 文本项：键 -> 最大长度
TEXT_FIELDS = {
    "web_base_url": 300,
    "smtp_host": 120,
    "smtp_user": 120,
    "smtp_sender_name": 60,
}

# 授权码单独处理：不回显，空值表示保持原样
PASSWORD_KEY = "smtp_password"
PASSWORD_MAX = 200


# ==================== 配置读取 ====================


def _to_int(value, default):
    """宽松转整数，失败返回默认值"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _password_set(plugin):
    """是否已配置 SMTP 授权码"""
    return bool(str(get_conf(plugin, PASSWORD_KEY, "") or "").strip())


def _current_settings(plugin):
    """读取当前配置（授权码只给空串，是否配置由 password_set 表达）"""
    return {
        "web_enabled": bool(get_conf(plugin, "web_enabled", True)),
        "web_base_url": str(get_conf(plugin, "web_base_url", "") or ""),
        "web_require_token": bool(get_conf(plugin, "web_require_token", True)),
        "web_max_images": FeedbackWebService._max_images(plugin),
        "web_max_image_mb": FeedbackWebService._max_image_mb(plugin),
        "web_notify_admins": bool(get_conf(plugin, "web_notify_admins", True)),
        "mail_enabled": bool(get_conf(plugin, "mail_enabled", False)),
        "smtp_host": str(get_conf(plugin, "smtp_host", "smtp.qq.com") or ""),
        "smtp_port": _to_int(get_conf(plugin, "smtp_port", 465), 465),
        "smtp_ssl": bool(get_conf(plugin, "smtp_ssl", True)),
        "smtp_user": str(get_conf(plugin, "smtp_user", "") or ""),
        PASSWORD_KEY: "",
        "smtp_sender_name": str(get_conf(plugin, "smtp_sender_name", "问题反馈") or ""),
    }


async def _build_link(plugin):
    """生成反馈链接，统一返回 (链接, 提示) 两个字符串"""
    try:
        result = await FeedbackWebService.build_link(plugin)
    except Exception as e:
        logger.error(f"网页反馈：生成反馈链接失败: {e}")
        return "", "生成反馈链接失败，请检查插件配置后重试"
    if isinstance(result, tuple):
        link = str(result[0] or "") if result else ""
        hint = str(result[1] or "") if len(result) > 1 else ""
        return link, hint
    return str(result or ""), ""


async def _summary_payload(plugin):
    """组装概览响应体（GET 与保存后回显共用）"""
    link, hint = await _build_link(plugin)
    return {
        "settings": _current_settings(plugin),
        "password_set": _password_set(plugin),
        "mail_ready": FeedbackMailService.is_ready(plugin),
        "link": link,
        "registered": bool(getattr(plugin, "feedback_web_ready", False)),
        "hint": hint,
    }


# ==================== 路由注册 ====================


def register(plugin):
    """注册网页反馈管理页的后端路由"""
    base = f"/{PLUGIN_NAME}/{PREFIX}"

    async def summary():
        """概览：配置 + 反馈链接 + 服务状态"""
        try:
            return json_response(await _summary_payload(plugin))
        except Exception as e:
            logger.error(f"网页反馈：读取配置概览失败: {e}")
            return error_response("读取网页反馈配置失败", status_code=500)

    async def settings():
        """保存配置（白名单字段，授权码为空表示不修改）"""
        payload = await request.json(default={})
        if not isinstance(payload, dict) or not payload:
            return error_response("请求体不能为空", status_code=400)

        # 授权码先摘出来单独处理，不参与通用校验与回写
        password_value = payload.pop(PASSWORD_KEY, None)

        updated, error = apply_settings_payload(
            plugin,
            payload,
            int_fields=INT_FIELDS,
            text_fields=TEXT_FIELDS,
            bool_fields=BOOL_FIELDS,
        )
        if error:
            return error_response(error, status_code=400)

        password_changed = False
        if password_value is not None:
            if not isinstance(password_value, str):
                return error_response("授权码必须是字符串", status_code=400)
            # 空字符串（或全空白）表示保持原授权码不变
            if password_value.strip():
                if len(password_value) > PASSWORD_MAX:
                    return error_response(
                        f"授权码长度不能超过 {PASSWORD_MAX} 个字符", status_code=400
                    )
                set_conf(plugin, PASSWORD_KEY, password_value.strip())
                password_changed = True
                updated.append(PASSWORD_KEY)

        if not updated:
            return error_response("没有可更新的字段", status_code=400)

        QQOperaterService._save_config(plugin)
        logger.info(
            "网页反馈：管理页更新配置 "
            + ", ".join(updated)
            + ("（含授权码）" if password_changed else "")
        )

        try:
            summary_data = await _summary_payload(plugin)
        except Exception as e:
            logger.error(f"网页反馈：保存后读取配置失败: {e}")
            summary_data = None
        return json_response({"updated": updated, "summary": summary_data})

    async def reset_token():
        """重置访问令牌，旧链接立即失效"""
        try:
            await FeedbackWebService.reset_token(plugin)
        except Exception as e:
            logger.error(f"网页反馈：重置访问令牌失败: {e}")
            return error_response("重置访问令牌失败，请稍后重试", status_code=500)

        link, hint = await _build_link(plugin)
        logger.info("网页反馈：管理页重置访问令牌")
        return json_response({"link": link, "hint": hint, "message": "旧链接已失效"})

    async def test_mail():
        """发送测试邮件，验证 SMTP 配置"""
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式错误", status_code=400)

        to_addr = payload.get("to")
        if not isinstance(to_addr, str) or not to_addr.strip():
            return error_response("请填写收件邮箱", status_code=400)

        try:
            ok, message = await FeedbackMailService.send_test(plugin, to_addr.strip())
        except Exception as e:
            logger.error(f"网页反馈：发送测试邮件失败: {e}")
            return error_response("发送测试邮件失败，请检查 SMTP 配置", status_code=500)

        if not ok:
            return error_response(message, status_code=400)
        return json_response({"message": message})

    plugin.context.register_web_api(
        f"{base}/summary", summary, ["GET"], "网页反馈配置概览"
    )
    plugin.context.register_web_api(
        f"{base}/settings", settings, ["POST"], "保存网页反馈配置"
    )
    plugin.context.register_web_api(
        f"{base}/reset-token", reset_token, ["POST"], "重置反馈链接令牌"
    )
    plugin.context.register_web_api(
        f"{base}/test-mail", test_mail, ["POST"], "发送测试邮件"
    )
