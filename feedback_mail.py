"""邮件通知服务

网页反馈被标记完成时，把处理结果通过 SMTP 发到报告人留下的邮箱。

QQ 邮箱需要在「设置 → 账户 → POP3/IMAP/SMTP 服务」中开启 SMTP 服务，
登录用的密码是页面生成的**授权码**，不是 QQ 登录密码。
"""

import asyncio
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from astrbot.api import logger

from .qq_operater_service import get_conf


class FeedbackMailService:
    """SMTP 发信封装（不引入第三方依赖，仅用标准库）"""

    # 收紧的地址校验：同时挡住换行注入（邮件头注入）
    EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
    TIMEOUT = 20
    MAX_ADDR_LEN = 120

    # ==================== 配置校验 ====================

    @staticmethod
    def normalize(address):
        """校验并规范化邮箱地址，非法返回空字符串"""
        addr = str(address or "").strip()
        if not addr or len(addr) > FeedbackMailService.MAX_ADDR_LEN:
            return ""
        if "\n" in addr or "\r" in addr or " " in addr:
            return ""
        return addr if FeedbackMailService.EMAIL_RE.match(addr) else ""

    @staticmethod
    def _settings(plugin):
        """读取 SMTP 配置，返回 dict"""
        try:
            port = int(get_conf(plugin, "smtp_port", 465) or 465)
        except (TypeError, ValueError):
            port = 465
        sender_name = str(
            get_conf(plugin, "smtp_sender_name", "问题反馈") or ""
        ).strip()
        return {
            "host": str(get_conf(plugin, "smtp_host", "smtp.qq.com") or "").strip(),
            "port": port,
            "use_ssl": bool(get_conf(plugin, "smtp_ssl", True)),
            "user": FeedbackMailService.normalize(get_conf(plugin, "smtp_user", "")),
            "password": str(get_conf(plugin, "smtp_password", "") or "").strip(),
            "sender_name": sender_name or "问题反馈",
        }

    @staticmethod
    def is_ready(plugin):
        """邮件通知是否可用：开关打开，且发件邮箱与授权码都已填写"""
        if not bool(get_conf(plugin, "mail_enabled", False)):
            return False
        conf = FeedbackMailService._settings(plugin)
        return bool(conf["host"] and conf["user"] and conf["password"])

    # ==================== 发送 ====================

    @staticmethod
    def _send_sync(conf, to_addr, subject, body):
        """阻塞发送，由 to_thread 调用"""
        msg = EmailMessage()
        msg["From"] = formataddr((conf["sender_name"], conf["user"]))
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg.set_content(body)

        context = ssl.create_default_context()
        if conf["use_ssl"]:
            server = smtplib.SMTP_SSL(
                conf["host"],
                conf["port"],
                timeout=FeedbackMailService.TIMEOUT,
                context=context,
            )
        else:
            server = smtplib.SMTP(
                conf["host"], conf["port"], timeout=FeedbackMailService.TIMEOUT
            )
        try:
            if not conf["use_ssl"]:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
            server.login(conf["user"], conf["password"])
            server.send_message(msg)
        finally:
            try:
                server.quit()
            except Exception:
                pass

    @staticmethod
    async def send(plugin, to_addr, subject, body):
        """发送邮件

        Returns:
            tuple: (是否成功, 失败原因)
        """
        if not FeedbackMailService.is_ready(plugin):
            return False, "邮件通知未启用或发件账号未配置"

        to = FeedbackMailService.normalize(to_addr)
        if not to:
            return False, "收件邮箱格式不正确"

        conf = FeedbackMailService._settings(plugin)
        try:
            await asyncio.to_thread(
                FeedbackMailService._send_sync, conf, to, subject, body
            )
        except smtplib.SMTPAuthenticationError:
            logger.warning("邮件通知：SMTP 登录失败，请检查发件邮箱与授权码")
            return False, "SMTP 登录失败，请检查发件邮箱与授权码"
        except smtplib.SMTPServerDisconnected:
            return False, "SMTP 连接被断开，请检查端口与加密方式是否匹配"
        except ssl.SSLError as e:
            logger.warning(f"邮件通知：TLS 握手失败: {e}")
            return False, "TLS 握手失败，请检查端口是否与加密方式匹配"
        except (smtplib.SMTPException, OSError) as e:
            logger.warning(f"邮件通知：发送到 {to} 失败: {e}")
            return False, f"发送失败：{e}"
        except Exception as e:
            logger.error(f"邮件通知：未知错误: {e}")
            return False, f"发送失败：{e}"

        logger.info(f"邮件通知：已发送到 {to}")
        return True, ""

    # ==================== 测试 ====================

    @staticmethod
    async def send_test(plugin, to_addr):
        """自检：发一封测试邮件，用于配置后验证

        Returns:
            tuple: (是否成功, 提示信息)
        """
        ok, err = await FeedbackMailService.send(
            plugin,
            to_addr,
            "【测试】反馈通知邮件配置正常",
            "\n".join(
                [
                    "这是一封来自 AstrBot 反馈插件的测试邮件。",
                    "",
                    "收到这封邮件说明 SMTP 配置可用，网页反馈处理完成后",
                    "会自动给留下邮箱的报告人发送处理结果。",
                ]
            ),
        )
        if not ok:
            return False, f"❌ 测试邮件发送失败：{err}"
        return True, f"✅ 测试邮件已发送到 {to_addr}，请查收（可能进垃圾箱）"
