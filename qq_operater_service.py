"""
QQ操作服务模块

包含QQ操作插件的核心逻辑处理，包括：
- 工具方法（时间格式化、性别格式化）
- 客户端获取方法
- 命令处理逻辑（获取群列表、获取群成员信息）
- 模仿功能（模仿指定用户的头像和群名片）
- 潜水成员清理（按最先进群且最久未发言排序，预览与批量清退）
"""

import asyncio
import hashlib
import re
import time
from datetime import datetime

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.utils.session_waiter import (
    SessionController,
    session_waiter,
)


# 配置按功能分板块（object 嵌套）存放：板块键 -> 该板块包含的扁平配置键。
# 代码读写配置一律通过 get_conf/set_conf，避免各处硬编码嵌套路径。
CONFIG_SECTIONS = {
    "general": ["send_interval"],
    "imitate": ["imitate", "imitate_interval", "original_avatar", "original_card"],
    "mute": ["mute_groups", "mute_users", "enable_real_mute_check"],
    "feedback_todo": [
        "todo_owner_qqs",
        "todo_context_size",
        "todo_use_llm",
        "todo_reply_feedback",
        "todo_auto_delete_done",
    ],
    "feedback_web": [
        "web_enabled",
        "web_base_url",
        "web_require_token",
        "web_max_images",
        "web_max_image_mb",
        "web_notify_admins",
        "mail_enabled",
        "smtp_host",
        "smtp_port",
        "smtp_ssl",
        "smtp_user",
        "smtp_password",
        "smtp_sender_name",
    ],
    "checkin": [
        "checkin_enabled",
        "checkin_cmd_names",
        "checkin_groups",
        "checkin_points_min",
        "checkin_points_max",
        "checkin_bonus_top",
        "checkin_bonus_min",
        "checkin_bonus_max",
        "checkin_re_mute",
        "checkin_label_sign",
        "checkin_label_rank",
        "checkin_label_active",
        "checkin_quote_source",
        "checkin_quote_file",
        "checkin_footer",
        "checkin_color_mode",
        "checkin_color_fixed",
        "checkin_bg_mode",
        "checkin_show_avatar",
        "checkin_rank_size",
    ],
    "time_signal": [
        "time_signal_enabled",
        "time_signal_groups",
        "time_signal_template",
        "time_signal_rules",
    ],
    "profile": [
        "profile_enabled",
        "profile_cmd_names",
        "profile_groups",
        "profile_allow_other",
        "profile_bg_mode",
        "profile_show_honor",
        "profile_show_level_icons",
        "profile_footer",
        "profile_cache_ttl",
        "profile_cooldown",
    ],
}

FLAT_KEY_TO_SECTION = {
    key: section for section, keys in CONFIG_SECTIONS.items() for key in keys
}


def get_conf(plugin, key, default=None):
    """按板块映射读取插件配置项"""
    section = FLAT_KEY_TO_SECTION.get(key)
    if section:
        data = plugin.config.get(section)
        if isinstance(data, dict) and key in data:
            return data[key]
        return default
    return plugin.config.get(key, default)


def set_conf(plugin, key, value):
    """按板块映射写入插件配置项（写入后需自行保存配置）"""
    section = FLAT_KEY_TO_SECTION.get(key)
    if section:
        plugin.config.setdefault(section, {})[key] = value
    else:
        plugin.config[key] = value


def apply_settings_payload(
    plugin,
    payload: dict,
    *,
    int_fields: dict | None = None,
    text_fields: dict | None = None,
    enum_fields: dict | None = None,
    bool_fields=None,
    list_fields: dict | None = None,
) -> tuple[list[str], str | None]:
    """按白名单把管理页提交的参数写入配置

    Args:
        int_fields: {键: (下限, 上限)}
        text_fields: {键: 最大长度}
        enum_fields: {键: 允许取值集合}
        bool_fields: 布尔键集合
        list_fields: {键: (是否只保留纯数字, 最多保留条数)}

    Returns:
        (已更新的键列表, 错误信息)；错误信息非空表示整次提交被拒绝
    """
    int_fields = int_fields or {}
    text_fields = text_fields or {}
    enum_fields = enum_fields or {}
    bool_fields = set(bool_fields or ())
    list_fields = list_fields or {}

    updated: list[str] = []
    for key, value in payload.items():
        if key in int_fields:
            try:
                number = int(value)
            except (TypeError, ValueError):
                return updated, f"{key} 必须是整数"
            low, high = int_fields[key]
            set_conf(plugin, key, max(low, min(high, number)))
        elif key in text_fields:
            if not isinstance(value, str):
                return updated, f"{key} 必须是字符串"
            set_conf(plugin, key, value.strip()[: text_fields[key]])
        elif key in enum_fields:
            if value not in enum_fields[key]:
                return updated, f"{key} 取值不合法"
            set_conf(plugin, key, value)
        elif key in bool_fields:
            set_conf(plugin, key, bool(value))
        elif key in list_fields:
            if isinstance(value, str):
                value = [v.strip() for v in value.replace("，", ",").split(",")]
            if not isinstance(value, list):
                return updated, f"{key} 必须是字符串数组"
            digits_only, limit = list_fields[key]
            items = [str(v).strip() for v in value if str(v).strip()]
            if digits_only:
                items = [v for v in items if v.isdigit()]
            set_conf(plugin, key, items[:limit])
        else:
            continue
        updated.append(key)
    return updated, None


def migrate_flat_config(plugin_name):
    """把旧版扁平配置键迁移为分板块结构

    插件模块的导入先于 AstrBotConfig 按新 schema 构建配置，因此在导入期
    直接改写配置文件即可保住旧值；否则旧扁平键会被配置完整性检查当作
    多余键删除。找不到配置文件（首次安装）时静默跳过。
    """
    import json
    import os

    from astrbot.core.utils.astrbot_path import get_astrbot_data_path

    path = os.path.join(
        get_astrbot_data_path(), "config", f"{plugin_name}_config.json"
    )
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8-sig") as f:
            conf = json.load(f)
        if not isinstance(conf, dict):
            return
        changed = False
        for key, section in FLAT_KEY_TO_SECTION.items():
            if key not in conf:
                continue
            # 板块键与配置键同名（如 imitate）时，顶层的 dict 是板块数据而非旧扁平值
            if key in CONFIG_SECTIONS and isinstance(conf[key], dict):
                continue
            value = conf.pop(key)
            section_data = conf.setdefault(section, {})
            if key not in section_data:
                section_data[key] = value
            changed = True
        if changed:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(conf, f, ensure_ascii=False, indent=4)
            logger.info(f"已将插件 {plugin_name} 的旧版扁平配置迁移为分板块结构")
    except Exception as e:
        logger.warning(
            f"迁移插件 {plugin_name} 旧版配置失败（相关项将使用默认值）: {e}"
        )



class QQOperaterService:
    """QQ操作服务类，处理插件的核心逻辑"""

    @staticmethod
    def _save_config(plugin):
        """保存插件配置；失败时只记录日志，不影响指令结果。"""
        try:
            plugin.config.save_config()
        except Exception as e:
            logger.error(f"保存插件配置失败: {e}")

    @staticmethod
    def format_timestamp(timestamp):
        """格式化时间戳为可读日期时间字符串

        Args:
            timestamp: 时间戳（秒级）

        Returns:
            str: 格式化后的日期时间字符串，如"2023-01-01 12:00:00"，失败则返回"未知"
        """
        if not timestamp or not isinstance(timestamp, (int, float)):
            return "未知"
        try:
            return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OSError):
            return "未知"

    @staticmethod
    def format_gender(gender):
        """格式化性别显示，返回带图标的性别字符串

        Args:
            gender: 性别字符串

        Returns:
            str: 带图标的性别字符串，如"👨 男"、"👩 女"、"❓ 未知"
        """
        if not gender or gender == "unknown":
            return "❓ 未知"
        elif gender == "male":
            return "👨 男"
        elif gender == "female":
            return "👩 女"
        return f"❓ {gender}"

    @staticmethod
    async def get_client(plugin, event: AstrMessageEvent = None):
        """获取QQ客户端实例

        Args:
            plugin: 插件实例
            event: 消息事件对象

        Returns:
            客户端实例或None
        """
        # 如果有事件且不是MockEvent，优先从事件获取（适用于事件响应中）
        if event:
            try:
                if event.get_platform_name() == "aiocqhttp":
                    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
                        AiocqhttpMessageEvent,
                    )

                    # 只有真正的AiocqhttpMessageEvent才使用event.bot
                    if isinstance(event, AiocqhttpMessageEvent):
                        return event.bot
            except AttributeError:
                # 如果是MockEvent或缺少方法，跳过从event获取
                pass

        # 否则动态获取平台实例并返回client
        for platform in plugin.context.platform_manager.platform_insts:
            platform_name = platform.meta().name
            if platform_name in ["aiocqhttp", "qq_official"]:
                # 如果是aiocqhttp平台，直接获取client，不进行类型检查
                if platform_name == "aiocqhttp":
                    return platform.get_client()
        return None

    @staticmethod
    async def handle_get_group_list(plugin, event: AstrMessageEvent):
        """处理获取群列表命令的逻辑

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        if client := await QQOperaterService.get_client(plugin, event):
            # 调用get_group_list API，默认no_cache为false
            ret = await client.api.call_action("get_group_list", no_cache=False)
            # 格式化输出结果
            if isinstance(ret, list):
                # 直接返回群列表数组的情况
                groups = ret
                result = f"共获取到 {len(groups)} 个群：\n"
                for group in groups:
                    result += f"群号：{group.get('group_id')}，群名：{group.get('group_name')}\n"
                yield event.make_result().message(result)
            elif isinstance(ret, dict) and "data" in ret:
                # 兼容返回字典且包含data字段的情况
                groups = ret["data"]
                result = f"共获取到 {len(groups)} 个群：\n"
                for group in groups:
                    result += f"群号：{group.get('group_id')}，群名：{group.get('group_name')}\n"
                yield event.make_result().message(result)
            else:
                yield event.make_result().message(f"获取群列表结果：{ret}")
        else:
            yield event.make_result().message("当前平台不支持此命令")

    @staticmethod
    async def handle_get_group_member_info(plugin, event: AstrMessageEvent):
        """处理获取群成员信息命令的逻辑

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        if client := await QQOperaterService.get_client(plugin, event):
            # 解析命令参数，获取group_id和user_id
            cmd_params = event.message_str.split()
            if len(cmd_params) < 3:
                yield event.make_result().message(
                    "参数不足，请使用：/获取群成员信息 <群号> <用户ID>"
                )
                return

            try:
                group_id = int(cmd_params[1])
                user_id = int(cmd_params[2])
                # 可选参数no_cache，默认为false
                no_cache = False
                if len(cmd_params) > 3 and cmd_params[3].lower() in [
                    "true",
                    "1",
                    "yes",
                ]:
                    no_cache = True

                # 调用get_group_member_info API
                ret = await client.api.call_action(
                    "get_group_member_info",
                    group_id=group_id,
                    user_id=user_id,
                    no_cache=no_cache,
                )

                # 格式化输出结果
                if isinstance(ret, dict):
                    if ret.get("status") == "ok" and "data" in ret:
                        # 处理包含status和data字段的格式
                        member_info = ret["data"]
                    else:
                        # 检查是否直接返回成员信息字典（兼容不同API返回格式）
                        member_info = ret

                    # 验证是否是有效的成员信息（包含group_id和user_id）
                    if "group_id" in member_info and "user_id" in member_info:
                        result = "群成员信息：\n"
                        result += f"🏢 群号：{member_info.get('group_id')}\n"
                        result += f"🆔 用户ID：{member_info.get('user_id')}\n"
                        result += f"📛 昵称：{member_info.get('nickname')}\n"
                        result += f"💳 群名片：{member_info.get('card') or '无'}\n"
                        result += f"👤 性别：{QQOperaterService.format_gender(member_info.get('sex'))}\n"
                        result += f"📅 年龄：{member_info.get('age') or '未知'}\n"
                        result += f"📍 地区：{member_info.get('area') or '未知'}\n"
                        result += f"📌 加入时间：{QQOperaterService.format_timestamp(member_info.get('join_time'))}\n"
                        result += f"💬 最后发言时间：{QQOperaterService.format_timestamp(member_info.get('last_sent_time'))}\n"
                        result += f"👑 身份：{'群主' if member_info.get('role') == 'owner' else '管理员' if member_info.get('role') == 'admin' else '成员'}\n"
                        result += f"🏅 专属头衔：{member_info.get('title') or '无'}\n"
                        yield event.make_result().message(result)
                    else:
                        # 如果不是有效的成员信息，返回失败信息
                        yield event.make_result().message(
                            f"获取群成员信息失败：{ret.get('message', '未知错误')}"
                        )
                else:
                    yield event.make_result().message(f"获取群成员信息结果：{ret}")
            except ValueError:
                yield event.make_result().message(
                    "参数错误，请输入正确的数字类型群号和用户ID"
                )
        else:
            yield event.make_result().message("当前平台不支持此命令")

    @staticmethod
    async def _stop_current_imitate(plugin):
        """停止当前模仿任务

        Args:
            plugin: 插件实例
        """
        if plugin.imitate_task:
            plugin.imitate_task.cancel()
            try:
                await plugin.imitate_task
            except asyncio.CancelledError:
                pass
            plugin.imitate_task = None
            plugin.imitate_target = None

        plugin.imitate_cache = None
        set_conf(plugin, "imitate", "")
        QQOperaterService._save_config(plugin)

    @staticmethod
    async def _start_imitate_target(plugin, event, group_id, user_id):
        """开始模仿新目标

        Args:
            plugin: 插件实例
            event: 消息事件对象
            group_id: 群号
            user_id: 用户ID
        """
        # 保存目标信息到配置，格式：群号,QQ号
        set_conf(plugin, "imitate", f"{group_id},{user_id}")
        QQOperaterService._save_config(plugin)

        # 存储目标信息
        plugin.imitate_target = {"group_id": group_id, "user_id": user_id}

        # 创建模仿任务
        plugin.imitate_task = asyncio.create_task(
            QQOperaterService._imitate_monitor(plugin, event)
        )

    @staticmethod
    async def _replace_imitate_target(plugin, event, group_id, user_id):
        """替换模仿目标

        Args:
            plugin: 插件实例
            event: 消息事件对象
            group_id: 群号
            user_id: 用户ID
        """
        # 停止当前模仿任务
        await QQOperaterService._stop_current_imitate(plugin)

        # 开始模仿新目标
        await QQOperaterService._start_imitate_target(plugin, event, group_id, user_id)

        # 发送替换成功消息
        await event.send(
            event.make_result().message(
                f"已成功替换模仿目标，开始模仿用户 {user_id}，每 {get_conf(plugin, 'imitate_interval', 10)} 分钟更新一次"
            )
        )

    @staticmethod
    async def handle_imitate_user(plugin, event: AstrMessageEvent):
        """处理模仿用户命令的逻辑

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        # 检查配置中是否指定了模仿目标或已在模仿其他用户
        has_existing_target = False
        existing_target_info = ""

        config_imitate_target = get_conf(plugin, "imitate", "")
        if config_imitate_target:
            has_existing_target = True
            existing_target_info = config_imitate_target
        elif plugin.imitate_task and plugin.imitate_target:
            has_existing_target = True
            existing_target_info = f"{plugin.imitate_target['group_id']},{plugin.imitate_target['user_id']}"

        # 解析新的目标用户ID
        # 从消息中提取@mention的用户ID
        new_target_user_id = None

        # 尝试从消息链中提取@mention
        from astrbot.core.message.components import At

        for component in event.get_messages():
            if isinstance(component, At) and component.qq != "all":
                new_target_user_id = component.qq
                break

        # 如果没有@mention，尝试从命令参数中提取
        if not new_target_user_id:
            cmd_params = event.message_str.split()
            if len(cmd_params) >= 2:
                # 尝试解析参数为用户ID
                try:
                    new_target_user_id = int(cmd_params[1])
                except ValueError:
                    pass

        if not new_target_user_id:
            yield event.make_result().message("请@需要模仿的用户，或在命令后跟上用户ID")
            return

        # 获取群ID
        group_id = event.get_group_id()
        if not group_id:
            yield event.make_result().message("请在群聊中使用此命令")
            return

        # 如果已有模仿目标，询问用户是否替换
        if has_existing_target:
            try:
                yield event.make_result().message(
                    f"当前已存在模仿目标用户 {existing_target_info}，是否替换为新目标？(是/否)"
                )

                # 定义会话处理函数
                @session_waiter(timeout=60, record_history_chains=False)
                async def imitate_confirm_waiter(
                    controller: SessionController, confirm_event: AstrMessageEvent
                ):
                    # 检查用户回复
                    user_reply = confirm_event.message_str.strip()

                    if user_reply in ["是", "是的", "Y", "y", "YES", "yes"]:
                        # 用户确认替换，执行替换逻辑
                        await QQOperaterService._replace_imitate_target(
                            plugin, confirm_event, group_id, new_target_user_id
                        )
                        controller.stop()
                    elif user_reply in ["否", "不是", "N", "n", "NO", "no"]:
                        # 用户取消替换
                        await confirm_event.send(
                            confirm_event.make_result().message("已取消替换模仿目标")
                        )
                        controller.stop()
                    else:
                        # 用户回复无效，提示重新输入
                        await confirm_event.send(
                            confirm_event.make_result().message("请回复'是'或'否'")
                        )
                        controller.keep(timeout=60, reset_timeout=True)

                try:
                    await imitate_confirm_waiter(event)
                except TimeoutError:
                    yield event.make_result().message("会话超时，已取消替换")
                except Exception as e:
                    yield event.make_result().message(f"会话处理错误：{str(e)}")
            except Exception as e:
                yield event.make_result().message(f"处理模仿命令失败：{str(e)}")
        else:
            # 没有现有模仿目标，直接开始模仿
            await QQOperaterService._start_imitate_target(
                plugin, event, group_id, new_target_user_id
            )
            yield event.make_result().message(
                f"开始模仿用户 {new_target_user_id}，每 {get_conf(plugin, 'imitate_interval', 10)} 分钟更新一次"
            )

    @staticmethod
    async def handle_stop_imitate(plugin, event: AstrMessageEvent):
        """处理停止模仿命令的逻辑

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        # 获取客户端
        client = await QQOperaterService.get_client(plugin, event)
        if not client:
            yield event.make_result().message("无法获取客户端")
            return

        # 在停止模仿之前，先保存模仿目标的群号（用于恢复群名片）
        imitate_group_id = None
        if plugin.imitate_target:
            imitate_group_id = plugin.imitate_target.get("group_id")

        # 调用辅助函数停止当前模仿任务
        await QQOperaterService._stop_current_imitate(plugin)

        # 恢复原始头像和群名片
        restore_results = []

        # 恢复原始头像
        original_avatar = get_conf(plugin, "original_avatar", "")
        if original_avatar:
            try:
                await QQOperaterService._update_bot_avatar(client, original_avatar)
                restore_results.append("头像")
            except Exception as e:
                logger.error(f"恢复原始头像失败: {e}")

        # 恢复原始群名片
        original_card = get_conf(plugin, "original_card", "")
        if original_card and imitate_group_id:
            try:
                bot_id = await QQOperaterService._get_bot_id(client, event)
                if bot_id:
                    await QQOperaterService._update_bot_card(
                        client, imitate_group_id, bot_id, original_card
                    )
                    restore_results.append("群名片")
                else:
                    logger.warning("无法获取机器人ID，无法恢复群名片")
            except Exception as e:
                logger.error(f"恢复原始群名片失败: {e}")
        elif original_card and not imitate_group_id:
            logger.warning("未配置原始群名片或无法获取群号，无法恢复群名片")

        if restore_results:
            yield event.make_result().message(
                f"已停止模仿，并恢复了{'、'.join(restore_results)}"
            )
        else:
            yield event.make_result().message(
                "已停止模仿，但未配置原始头像或群名片，无法恢复"
            )

    @staticmethod
    async def handle_update_avatar(plugin, event: AstrMessageEvent):
        """处理更新头像命令的逻辑

        使用示例：
        /更新头像
        （然后发送头像图片）

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """

        # 定义会话处理函数
        async def update_avatar_waiter(
            controller: SessionController, confirm_event: AstrMessageEvent
        ):
            # 添加日志，记录收到的消息
            logger.info(f"收到更新头像的回复消息: {confirm_event.message_str}")
            logger.info(f"消息组件数量: {len(confirm_event.get_messages())}")

            # 检查用户回复是否包含图片
            from astrbot.core.message.components import Image

            image_component = None
            for component in confirm_event.get_messages():
                logger.info(f"消息组件类型: {type(component).__name__}")
                if isinstance(component, Image):
                    image_component = component
                    logger.info(f"找到图片组件: {component.__dict__}")
                    break

            if image_component:
                # 获取客户端
                client = await QQOperaterService.get_client(plugin, confirm_event)
                if not client:
                    await confirm_event.send(
                        confirm_event.make_result().message("当前平台不支持此命令")
                    )
                    controller.stop()
                    return

                try:
                    # 获取图片属性
                    image_file = getattr(image_component, "file", None)
                    image_url = getattr(image_component, "url", None)
                    logger.info(f"图片file属性: {image_file}")
                    logger.info(f"图片url属性: {image_url}")

                    # 清理URL，移除所有反引号和空格
                    if isinstance(image_url, str):
                        # 移除所有反引号
                        image_url = image_url.replace("`", "")
                        # 移除前后空格
                        image_url = image_url.strip()
                        logger.info(f"清理后的图片url属性: {image_url}")

                    # 调用set_qq_avatar API，尝试不同的图片属性
                    success = False
                    error_msg = ""

                    # 尝试1: 使用清理后的url属性（优先）
                    try:
                        if image_url:
                            logger.info(f"尝试使用url属性更新头像: {image_url}")
                            result = await client.api.call_action(
                                "set_qq_avatar", file=image_url
                            )
                            await confirm_event.send(
                                confirm_event.make_result().message(
                                    f"更新头像成功，API返回: {result}"
                                )
                            )
                            success = True
                            controller.stop()  # 成功后停止会话
                            return
                    except Exception as e:
                        error_msg = f"url方式失败: {str(e)}"
                        logger.error(error_msg)

                    # 尝试2: 使用file属性
                    if not success and image_file:
                        try:
                            logger.info(f"尝试使用file属性更新头像: {image_file}")
                            result = await client.api.call_action(
                                "set_qq_avatar", file=image_file
                            )
                            await confirm_event.send(
                                confirm_event.make_result().message(
                                    f"更新头像成功，API返回: {result}"
                                )
                            )
                            success = True
                            controller.stop()  # 成功后停止会话
                            return
                        except Exception as e:
                            error_msg += f", file方式失败: {str(e)}"
                            logger.error(f"file方式失败: {str(e)}")

                    # 尝试3: 从原始消息提取CQ码
                    if not success:
                        try:
                            # 从原始消息中提取图片URL
                            raw_message = getattr(confirm_event, "raw_message", None)
                            if raw_message:
                                logger.info(f"尝试从原始消息提取CQ码: {raw_message}")
                                # 匹配CQ码中的图片URL
                                cq_code_match = re.search(
                                    r"\[CQ:image,.*?url=(https?://.*?)\]",
                                    str(raw_message),
                                )
                                if cq_code_match:
                                    image_url = cq_code_match.group(1)
                                    logger.info(f"提取到CQ码中的URL: {image_url}")
                                    result = await client.api.call_action(
                                        "set_qq_avatar", file=image_url
                                    )
                                    await confirm_event.send(
                                        confirm_event.make_result().message(
                                            f"更新头像成功，API返回: {result}"
                                        )
                                    )
                                    success = True
                                    controller.stop()  # 成功后停止会话
                                    return
                        except Exception as e:
                            error_msg += f", CQ码提取失败: {str(e)}"
                            logger.error(f"CQ码提取失败: {str(e)}")

                    # 如果所有尝试都失败
                    if not success:
                        await confirm_event.send(
                            confirm_event.make_result().message(
                                "更新头像失败，请尝试使用URL方式：/更新头像URL <头像URL>"
                            )
                        )
                        controller.stop()  # 失败后也停止会话，避免无限等待
                        return
                except Exception as e:
                    # 捕获所有异常，确保给用户回复
                    logger.error(f"更新头像过程中出现异常: {str(e)}")
                    await confirm_event.send(
                        confirm_event.make_result().message(
                            f"更新头像失败，错误：{str(e)}"
                        )
                    )
                    controller.stop()  # 异常后停止会话
                    return
            else:
                # 用户没有发送图片，提示重新发送
                await confirm_event.send(
                    confirm_event.make_result().message("未检测到图片，请发送头像图片")
                )
                controller.keep(timeout=60, reset_timeout=True)

        # 发送初始提示消息
        yield event.make_result().message("请发送头像图片")

        # 注册会话控制器
        try:
            # 具体的会话控制器使用方法
            @session_waiter(
                timeout=60, record_history_chains=False
            )  # 注册一个会话控制器，设置超时时间为 60 秒，不记录历史消息链
            async def waiter(
                controller: SessionController, confirm_event: AstrMessageEvent
            ):
                await update_avatar_waiter(controller, confirm_event)

            await waiter(event)
        except TimeoutError:
            yield event.make_result().message("会话超时，已取消更新头像")
        except Exception as e:
            logger.error(f"会话处理错误：{str(e)}")
            yield event.make_result().message(f"会话处理错误：{str(e)}")

    @staticmethod
    async def handle_update_avatar_url(plugin, event: AstrMessageEvent):
        """处理通过URL更新头像命令的逻辑

        使用示例：
        /更新头像URL http://example.com/avatar.jpg

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        # 解析命令参数，获取头像URL
        cmd_params = event.message_str.split()
        if len(cmd_params) < 2:
            yield event.make_result().message(
                "参数不足，请使用：/更新头像URL <头像URL>"
            )
            return

        # 提取并清理URL，移除可能的反引号和空格
        avatar_url = cmd_params[1]
        if len(cmd_params) > 2:
            # 如果URL中包含空格，重新拼接
            avatar_url = " ".join(cmd_params[1:])

        # 清理URL
        avatar_url = avatar_url.strip().strip("`")
        logger.info(f"收到更新头像URL命令，清理后的URL: {avatar_url}")

        # 验证URL格式
        if not (avatar_url.startswith("http://") or avatar_url.startswith("https://")):
            yield event.make_result().message(
                "URL格式不正确，请输入完整的HTTP或HTTPS URL"
            )
            return

        # 获取客户端
        client = await QQOperaterService.get_client(plugin, event)
        if client:
            try:
                # 调用set_qq_avatar API
                result = await client.api.call_action("set_qq_avatar", file=avatar_url)
                yield event.make_result().message(f"更新头像成功，API返回: {result}")
            except Exception as e:
                logger.error(f"更新头像失败: {str(e)}")
                yield event.make_result().message(f"更新头像失败: {str(e)}")
        else:
            yield event.make_result().message("当前平台不支持此命令")

    @staticmethod
    async def handle_update_nickname(plugin, event: AstrMessageEvent):
        """处理更新昵称命令的逻辑

        使用示例：
        /更新昵称 新昵称

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        # 解析命令参数，获取新昵称
        cmd_params = event.message_str.split(maxsplit=1)
        if len(cmd_params) < 2:
            yield event.make_result().message("参数不足，请使用：/更新昵称 <新昵称>")
            return

        new_nickname = cmd_params[1].strip()
        logger.info(f"收到更新昵称命令，新昵称: {new_nickname}")

        # 验证昵称长度
        if not new_nickname:
            yield event.make_result().message("昵称不能为空")
            return

        # 获取客户端
        client = await QQOperaterService.get_client(plugin, event)
        if client:
            try:
                # 调用set_qq_profile API更新昵称
                result = await client.api.call_action(
                    "set_qq_profile", nickname=new_nickname
                )
                yield event.make_result().message(f"更新昵称成功，API返回: {result}")
            except Exception as e:
                logger.error(f"更新昵称失败: {str(e)}")
                yield event.make_result().message(f"更新昵称失败: {str(e)}")
        else:
            yield event.make_result().message("当前平台不支持此命令")

    @staticmethod
    async def _fetch_target_info(client, group_id, user_id):
        """获取目标用户信息

        Args:
            client: QQ客户端实例
            group_id: 群号
            user_id: 用户ID

        Returns:
            tuple: (target_nickname, target_card_name, avatar_url) 或 (None, None, None) if failed
        """
        try:
            member_info = await client.api.call_action(
                "get_group_member_info",
                group_id=group_id,
                user_id=user_id,
                no_cache=True,
            )

            # 处理API返回格式
            if isinstance(member_info, dict):
                if member_info.get("status") == "ok" and "data" in member_info:
                    member_info = member_info["data"]

            # 获取目标用户的详细信息
            target_nickname = member_info.get("nickname", "未知")
            target_card_name = member_info.get("card") or target_nickname

            # 生成目标用户头像URL
            avatar_url = f"https://thirdqq.qlogo.cn/g?b=sdk&s=640&nk={user_id}"

            return target_nickname, target_card_name, avatar_url
        except Exception as e:
            logger.error(f"获取目标用户信息失败: {e}")
            return None, None, None

    @staticmethod
    async def _download_avatar(session, avatar_url):
        """下载头像并计算哈希值

        Args:
            session: aiohttp.ClientSession实例
            avatar_url: 头像URL

        Returns:
            str: 头像哈希值，下载失败返回None
        """
        try:
            # 使用传入的session下载头像图片
            async with session.get(avatar_url) as resp:
                if resp.status == 200:
                    # 读取图片内容
                    image_data = await resp.read()
                    # 计算图片哈希值
                    current_avatar_hash = hashlib.md5(image_data).hexdigest()
                    logger.info(
                        f"模仿监控：获取到目标用户头像，MD5哈希值: {current_avatar_hash}"
                    )
                    return current_avatar_hash
                else:
                    logger.error(f"模仿监控：下载头像失败，HTTP状态码: {resp.status}")
                    return None
        except Exception as e:
            logger.error(f"模仿监控：下载头像或计算哈希值失败: {e}")
            return None

    @staticmethod
    def _check_need_update(
        plugin, target_nickname, target_card_name, current_avatar_hash
    ):
        """检查是否需要更新机器人信息

        Args:
            plugin: 插件实例
            target_nickname: 目标用户昵称
            target_card_name: 目标用户群名片
            current_avatar_hash: 当前头像哈希值

        Returns:
            bool: 是否需要更新
        """
        # 检查缓存，判断是否需要更新
        if plugin.imitate_cache and current_avatar_hash:
            # 检查昵称、群名片和头像哈希值
            if (
                plugin.imitate_cache["nickname"] == target_nickname
                and plugin.imitate_cache["card"] == target_card_name
                and plugin.imitate_cache["avatar_hash"] == current_avatar_hash
            ):
                return False
        return True

    @staticmethod
    async def _update_bot_avatar(client, avatar_url):
        """更新机器人头像

        Args:
            client: QQ客户端实例
            avatar_url: 头像URL
        """
        logger.info("模仿监控：开始更新机器人头像")
        try:
            avatar_result = await client.api.call_action(
                "set_qq_avatar", file=avatar_url
            )
            logger.info(f"模仿监控：更新头像成功，API返回: {avatar_result}")
        except Exception as e:
            logger.error(f"模仿监控：更新头像失败: {e}")

    @staticmethod
    async def _get_bot_id(client, event):
        """获取机器人ID

        Args:
            client: QQ客户端实例
            event: 消息事件对象

        Returns:
            str/int: 机器人ID，获取失败返回None
        """
        # 尝试从事件获取
        bot_id = getattr(event, "get_author_id", lambda: None)()
        if bot_id:
            logger.info(f"模仿监控：从事件获取到机器人ID: {bot_id}")
            return bot_id

        # 如果无法从event获取，尝试从客户端获取
        logger.warning("模仿监控：无法从事件获取机器人ID，尝试从客户端获取")
        try:
            login_info = await client.api.call_action("get_login_info")
            if isinstance(login_info, dict):
                if login_info.get("status") == "ok" and "data" in login_info:
                    login_info = login_info["data"]
                bot_id = login_info.get("user_id") or login_info.get("uin")
                if bot_id:
                    logger.info(f"模仿监控：从客户端获取到机器人ID: {bot_id}")
                    return bot_id
        except Exception as e:
            logger.error(f"模仿监控：获取机器人ID失败: {e}")

        logger.error("模仿监控：无法获取机器人ID")
        return None

    @staticmethod
    async def _update_bot_card(client, group_id, bot_id, target_card_name):
        """更新机器人群名片

        Args:
            client: QQ客户端实例
            group_id: 群号
            bot_id: 机器人ID
            target_card_name: 目标群名片
        """
        logger.info(f"模仿监控：开始更新机器人群名片为: {target_card_name}")
        try:
            card_result = await client.api.call_action(
                "set_group_card",
                group_id=group_id,
                user_id=bot_id,
                card=target_card_name,
            )
            logger.info(f"模仿监控：更新群名片成功，API返回: {card_result}")
        except Exception as e:
            logger.error(f"模仿监控：更新群名片失败: {e}")

    @staticmethod
    async def _imitate_monitor(plugin, event: AstrMessageEvent):
        """模仿监控任务，周期性检测目标用户信息并更新

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        try:
            client = await QQOperaterService.get_client(plugin, event)
            if not client:
                return

            # 在循环外创建共享的ClientSession，避免每次循环都创建新session
            async with aiohttp.ClientSession() as session:
                while True:
                    # 检查目标信息是否存在
                    if not plugin.imitate_target:
                        break

                    group_id = plugin.imitate_target["group_id"]
                    user_id = plugin.imitate_target["user_id"]

                    logger.info(
                        f"模仿监控：开始处理目标用户 - 群: {group_id}, 用户ID: {user_id}"
                    )

                    # 获取目标用户信息
                    (
                        target_nickname,
                        target_card_name,
                        avatar_url,
                    ) = await QQOperaterService._fetch_target_info(
                        client, group_id, user_id
                    )

                    if not target_card_name:
                        logger.warning(
                            f"模仿监控：目标用户 {user_id} 没有昵称或群名片，跳过此次更新"
                        )
                        await asyncio.sleep(
                            get_conf(plugin, "imitate_interval", 10) * 60
                        )
                        continue

                    logger.info(
                        f"模仿监控：获取到目标用户信息 - 昵称: {target_nickname}, 群名片: {target_card_name}"
                    )
                    logger.info(f"模仿监控：生成目标用户头像URL: {avatar_url}")

                    # 下载头像并计算哈希值，传递共享的session
                    current_avatar_hash = await QQOperaterService._download_avatar(
                        session, avatar_url
                    )

                    # 如果头像下载失败，跳过本次循环，避免后续逻辑混乱
                    if current_avatar_hash is None:
                        logger.warning(
                            f"模仿监控：目标用户 {user_id} 头像下载失败，跳过此次更新"
                        )
                        await asyncio.sleep(
                            get_conf(plugin, "imitate_interval", 10) * 60
                        )
                        continue

                    # 检查是否需要更新
                    need_update = QQOperaterService._check_need_update(
                        plugin, target_nickname, target_card_name, current_avatar_hash
                    )

                    if not need_update:
                        logger.info(
                            f"模仿监控：目标用户 {user_id} 昵称、群名片和头像均无变化，跳过更新"
                        )
                        await asyncio.sleep(
                            get_conf(plugin, "imitate_interval", 10) * 60
                        )
                        continue

                    logger.info(f"模仿监控：目标用户 {user_id} 信息有变化，开始更新")

                    # 更新机器人头像
                    await QQOperaterService._update_bot_avatar(client, avatar_url)

                    # 获取机器人ID并更新群名片
                    bot_id = await QQOperaterService._get_bot_id(client, event)
                    if bot_id:
                        await QQOperaterService._update_bot_card(
                            client, group_id, bot_id, target_card_name
                        )

                    # 更新缓存，记录此次模仿的信息
                    plugin.imitate_cache = {
                        "avatar_url": avatar_url,
                        "avatar_hash": current_avatar_hash,
                        "nickname": target_nickname,
                        "card": target_card_name,
                    }
                    logger.info("模仿监控：更新缓存成功，下次将对比当前信息")

                    # 等待指定时间间隔
                    await asyncio.sleep(get_conf(plugin, "imitate_interval", 10) * 60)

        except asyncio.CancelledError:
            # 任务被取消，正常退出
            pass
        except Exception as e:
            logger.error(f"模仿监控任务异常: {e}")
            # 清理任务状态
            plugin.imitate_task = None
            plugin.imitate_target = None

    @staticmethod
    async def handle_broadcast_message(plugin, event: AstrMessageEvent):
        """处理群发消息命令的逻辑

        使用示例：
        /群发消息 你好，这是测试消息
        /群发消息 你好 123456 789012
        /群发消息 图文消息（含图片） 123456

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        from astrbot.core.message.components import Image, Plain

        # 消息发送间隔，限制在配置声明的 0.1~60 秒范围内
        try:
            send_interval = float(get_conf(plugin, "send_interval", 1))
        except (TypeError, ValueError):
            send_interval = 1.0
        send_interval = max(0.1, min(send_interval, 60.0))

        # 获取客户端
        client = await QQOperaterService.get_client(plugin, event)
        if not client:
            yield event.make_result().message("当前平台不支持此命令")
            return

        # 遍历消息组件链，提取命令后的消息内容（保留图片等富媒体组件）
        # 并解析末尾的群号参数
        message_chain = []
        target_groups = []
        command_found = False  # 标记是否已定位并剥离命令关键字

        for component in event.get_messages():
            if isinstance(component, Plain):
                text = component.text
                if not command_found:
                    # 唤醒前缀（如"."、"/"）只在 message_str 中被剥离，消息链的文本组件仍保留前缀，
                    # 因此不能假设文本以"群发消息"开头，需定位命令关键字并丢弃其之前及本身的内容
                    cmd_idx = text.find("群发消息")
                    if cmd_idx == -1:
                        continue
                    command_found = True
                    text = text[cmd_idx + len("群发消息") :]
                text = text.strip()
                if not text:
                    continue

                parts = text.split()
                if len(parts) == 1 and parts[0].isdigit() and message_chain:
                    # 独立的纯数字文本段且前面已有消息内容，视为群号
                    target_groups.append(int(parts[0]))
                else:
                    # 末尾连续的纯数字作为群号列表，其余作为消息内容
                    group_nums = []
                    while len(parts) > 1 and parts[-1].isdigit():
                        group_nums.insert(0, int(parts.pop()))
                    text = " ".join(parts)
                    if text:
                        message_chain.append({"type": "text", "data": {"text": text}})
                    target_groups.extend(group_nums)

            elif isinstance(component, Image):
                # 保留图片组件，使用url属性（aiocqhttp send_group_msg 支持url格式）
                image_url = component.url or component.file
                if image_url:
                    message_chain.append({"type": "image", "data": {"file": image_url}})

        if not message_chain:
            yield event.make_result().message(
                "参数不足，请使用：/群发消息 <消息内容> [群号1] [群号2] ..."
            )
            return

        try:
            if target_groups:
                # 发送到指定群
                success_count = 0
                fail_count = 0
                fail_groups = []

                for index, group_id in enumerate(target_groups):
                    try:
                        await client.api.call_action(
                            "send_group_msg", group_id=group_id, message=message_chain
                        )
                        success_count += 1
                    except Exception as e:
                        fail_count += 1
                        fail_groups.append(str(group_id))
                        logger.error(f"群发消息到群 {group_id} 失败: {e}")
                    if index < len(target_groups) - 1:
                        await asyncio.sleep(send_interval)

                result_msg = f"群发消息完成：成功 {success_count} 个群"
                if fail_count > 0:
                    result_msg += (
                        f"，失败 {fail_count} 个群（群号：{', '.join(fail_groups)}）"
                    )
                yield event.make_result().message(result_msg)
            else:
                # 发送到所有群
                groups = await client.api.call_action("get_group_list", no_cache=False)
                if isinstance(groups, dict) and "data" in groups:
                    groups = groups["data"]

                if not groups:
                    yield event.make_result().message("获取群列表失败或没有群")
                    return

                success_count = 0
                fail_count = 0

                for index, group in enumerate(groups):
                    group_id = group.get("group_id")
                    if group_id:
                        try:
                            await client.api.call_action(
                                "send_group_msg",
                                group_id=group_id,
                                message=message_chain,
                            )
                            success_count += 1
                        except Exception as e:
                            fail_count += 1
                            logger.error(f"群发消息到群 {group_id} 失败: {e}")
                    if index < len(groups) - 1:
                        await asyncio.sleep(send_interval)

                yield event.make_result().message(
                    f"群发消息完成：成功 {success_count} 个群，失败 {fail_count} 个群"
                )
        except Exception as e:
            logger.error(f"群发消息异常: {e}")
            yield event.make_result().message(f"群发消息失败: {str(e)}")

    @staticmethod
    async def handle_group_mute(plugin, event: AstrMessageEvent):
        """处理群禁言命令的逻辑

        使用示例：
        /闭嘴 60
        机器人在当前群禁言60秒

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        cmd_params = event.message_str.split()
        if len(cmd_params) < 2:
            yield event.make_result().message("参数不足，请使用：/闭嘴 <秒数>")
            return

        try:
            duration = int(cmd_params[1])
            if duration <= 0:
                yield event.make_result().message("禁言时间必须大于0秒")
                return
        except ValueError:
            yield event.make_result().message("参数错误，请输入正确的秒数")
            return

        group_id = event.get_group_id()
        if not group_id:
            yield event.make_result().message("请在群聊中使用此命令")
            return

        import time

        end_time = time.time() + duration

        # 检查是否已在禁言中
        mute_groups = get_conf(plugin, "mute_groups", [])
        existing = next((m for m in mute_groups if m["group_id"] == group_id), None)

        if existing:
            existing["end_time"] = end_time
            logger.info(f"更新群禁言：群{group_id}，新时长{duration}秒")
        else:
            mute_groups.append({"group_id": group_id, "end_time": end_time})
            logger.info(f"添加群禁言：群{group_id}，时长{duration}秒")

        set_conf(plugin, "mute_groups", mute_groups)
        QQOperaterService._save_config(plugin)
        yield event.make_result().message(f"已在本群禁言{duration}秒")

    @staticmethod
    async def handle_user_mute(plugin, event: AstrMessageEvent):
        """处理用户禁言命令的逻辑

        使用示例：
        /不回复 @用户 60
        机器人在60秒内不回复该用户

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        cmd_params = event.message_str.split()

        # 从消息中提取@用户
        target_user_id = None
        from astrbot.core.message.components import At

        for component in event.get_messages():
            if isinstance(component, At) and component.qq != "all":
                target_user_id = component.qq
                break

        # 如果没有@，尝试从参数提取
        if not target_user_id:
            yield event.make_result().message("请@需要禁言的用户")
            return

        # 提取时间参数（最后一个参数）
        if len(cmd_params) < 2:
            yield event.make_result().message("参数不足，请使用：/不回复 @用户 <秒数>")
            return

        try:
            duration = int(cmd_params[-1])
            if duration <= 0:
                yield event.make_result().message("禁言时间必须大于0秒")
                return
        except ValueError:
            yield event.make_result().message("参数错误，请输入正确的秒数")
            return

        group_id = event.get_group_id()
        if not group_id:
            yield event.make_result().message("请在群聊中使用此命令")
            return

        import time

        end_time = time.time() + duration

        # 检查是否已在禁言中
        mute_users = get_conf(plugin, "mute_users", [])
        existing = next(
            (
                m
                for m in mute_users
                if m["group_id"] == group_id and m["user_id"] == target_user_id
            ),
            None,
        )

        if existing:
            existing["end_time"] = end_time
            logger.info(
                f"更新用户禁言：群{group_id}用户{target_user_id}，新时长{duration}秒"
            )
        else:
            mute_users.append(
                {
                    "group_id": group_id,
                    "user_id": target_user_id,
                    "end_time": end_time,
                }
            )
            logger.info(
                f"添加用户禁言：群{group_id}用户{target_user_id}，时长{duration}秒"
            )

        set_conf(plugin, "mute_users", mute_users)
        QQOperaterService._save_config(plugin)
        yield event.make_result().message(f"已禁言用户 {target_user_id} {duration}秒")

    @staticmethod
    async def handle_unmute(plugin, event: AstrMessageEvent):
        """处理恢复禁言命令的逻辑

        使用示例：
        /恢复
        恢复当前群的禁言状态

        /恢复 @用户
        恢复指定用户的禁言状态

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        group_id = event.get_group_id()
        if not group_id:
            yield event.make_result().message("请在群聊中使用此命令")
            return

        # 检查是否有@用户
        from astrbot.core.message.components import At

        target_user_id = None
        for component in event.get_messages():
            if isinstance(component, At) and component.qq != "all":
                target_user_id = component.qq
                break

        if target_user_id:
            # 恢复指定用户
            mute_users = get_conf(plugin, "mute_users", [])
            mute_users = [
                m
                for m in mute_users
                if not (m["group_id"] == group_id and m["user_id"] == target_user_id)
            ]
            set_conf(plugin, "mute_users", mute_users)
            QQOperaterService._save_config(plugin)
            yield event.make_result().message(f"已恢复用户 {target_user_id}")
        else:
            # 恢复当前群
            mute_groups = get_conf(plugin, "mute_groups", [])
            mute_groups = [m for m in mute_groups if m["group_id"] != group_id]
            set_conf(plugin, "mute_groups", mute_groups)
            QQOperaterService._save_config(plugin)
            yield event.make_result().message("已恢复本群禁言")

    @staticmethod
    async def handle_mute_list(plugin, event: AstrMessageEvent):
        """处理查看禁言列表命令的逻辑

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        import time

        current_time = time.time()

        # 清理过期的群禁言
        changed = False
        mute_groups = get_conf(plugin, "mute_groups", [])
        active_groups = [m for m in mute_groups if m["end_time"] > current_time]
        if len(active_groups) != len(mute_groups):
            set_conf(plugin, "mute_groups", active_groups)
            changed = True

        # 清理过期的用户禁言
        mute_users = get_conf(plugin, "mute_users", [])
        active_users = [m for m in mute_users if m["end_time"] > current_time]
        if len(active_users) != len(mute_users):
            set_conf(plugin, "mute_users", active_users)
            changed = True

        if changed:
            QQOperaterService._save_config(plugin)

        result = "当前禁言状态：\n\n"

        if active_groups:
            result += "【群禁言】\n"
            for m in active_groups:
                remaining = int(m["end_time"] - current_time)
                result += f"  群{m['group_id']}：剩余{remaining}秒\n"
        else:
            result += "【群禁言】无\n"

        result += "\n"

        if active_users:
            result += "【用户禁言】\n"
            for m in active_users:
                remaining = int(m["end_time"] - current_time)
                result += f"  群{m['group_id']} 用户{m['user_id']}：剩余{remaining}秒\n"
        else:
            result += "【用户禁言】无\n"

        yield event.make_result().message(result)

    @staticmethod
    async def handle_muted_group_list(plugin, event: AstrMessageEvent):
        """处理获取被禁言群列表命令的逻辑

        使用示例：
        /被禁言群列表
        返回所有被禁言的群列表信息（调用 NapCat API）

        检测两种禁言状态：
        1. 全员禁言：群是否开启了全员禁言
        2. 单独禁言：机器人是否被单独禁言

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        # 获取客户端
        client = await QQOperaterService.get_client(plugin, event)
        if not client:
            yield event.make_result().message("当前平台不支持此命令")
            return

        try:
            # 获取机器人所在的所有群
            logger.info("获取被禁言群列表")
            group_list = await client.api.call_action("get_group_list", no_cache=False)

            # 调试：输出原始返回值
            logger.info(f"[调试] get_group_list 原始返回: {group_list}")

            # 处理返回格式
            if isinstance(group_list, dict) and "data" in group_list:
                group_list = group_list["data"]

            if not group_list or not isinstance(group_list, list):
                yield event.make_result().message("获取群列表失败或没有群")
                return

            logger.info(f"[调试] 共获取到 {len(group_list)} 个群")

            # 获取机器人自己的 ID
            bot_id = None
            try:
                login_info = await client.api.call_action("get_login_info")
                logger.info(f"[调试] get_login_info 原始返回: {login_info}")
                if isinstance(login_info, dict):
                    if login_info.get("status") == "ok" and "data" in login_info:
                        login_info = login_info["data"]
                    bot_id = str(login_info.get("user_id") or login_info.get("uin"))
                logger.info(f"[调试] 机器人 ID: {bot_id}")
            except Exception as e:
                logger.error(f"获取机器人 ID 失败: {e}")

            # 遍历所有群，检查哪些群被禁言
            muted_groups = []
            current_time = time.time()

            for group in group_list:
                group_id = group.get("group_id")
                group_name = group.get("group_name", "未知群名")

                try:
                    # 调用 API 获取群信息（包含全员禁言状态）
                    logger.info(
                        f"[调试] 正在检测群 {group_id} ({group_name}) 的禁言状态..."
                    )
                    group_info = await client.api.call_action(
                        "get_group_info", group_id=group_id, no_cache=True
                    )
                    logger.info(
                        f"[调试] 群 {group_id} 的 get_group_info 原始返回: {group_info}"
                    )

                    # 检查全员禁言状态
                    group_is_muted = False
                    bot_is_muted = False
                    bot_mute_end_time = 0

                    if isinstance(group_info, dict):
                        # 处理返回格式
                        data = group_info.get("data", group_info)
                        logger.info(f"[调试] 群 {group_id} 解析后的数据: {data}")

                        # 检查全员禁言字段 group_all_shut（NapCat 扩展字段）
                        # -1 表示全员禁言，0 表示未全员禁言
                        group_all_shut = data.get("group_all_shut")
                        logger.info(
                            f"[调试] 群 {group_id} group_all_shut={group_all_shut}"
                        )

                        if group_all_shut == -1:
                            group_is_muted = True
                            logger.info(f"[调试] 群 {group_id} 全员禁言已开启")

                        # 同时检查机器人是否被单独禁言
                        member_info = await client.api.call_action(
                            "get_group_member_info",
                            group_id=group_id,
                            user_id=int(bot_id),
                            no_cache=True,
                        )
                        logger.info(
                            f"[调试] 群 {group_id} 机器人成员信息: {member_info}"
                        )

                        if isinstance(member_info, dict):
                            member_data = member_info.get("data", member_info)
                            shut_up_timestamp = member_data.get("shut_up_timestamp", 0)
                            logger.info(
                                f"[调试] 群 {group_id} 机器人 shut_up_timestamp={shut_up_timestamp}"
                            )

                            if shut_up_timestamp > current_time:
                                bot_is_muted = True
                                bot_mute_end_time = shut_up_timestamp

                    logger.info(
                        f"[调试] 群 {group_id} 检测结果: group_is_muted={group_is_muted}, bot_is_muted={bot_is_muted}"
                    )

                    # 如果群被全员禁言或机器人被单独禁言，添加到列表
                    if group_is_muted or bot_is_muted:
                        muted_groups.append(
                            {
                                "group_id": group_id,
                                "group_name": group_name,
                                "group_is_muted": group_is_muted,
                                "bot_is_muted": bot_is_muted,
                                "bot_mute_remaining": int(
                                    bot_mute_end_time - current_time
                                )
                                if bot_is_muted
                                else 0,
                                "muted_users": [],
                            }
                        )

                except Exception as e:
                    logger.error(f"检测群 {group_id} 禁言状态失败: {e}")
                    continue

            # 格式化输出结果
            if not muted_groups:
                result = "✅ 当前没有被禁言的群\n"
            else:
                result = f"被禁言的群列表（共 {len(muted_groups)} 个）：\n\n"
                for group_info in muted_groups:
                    result += f"📍 群：{group_info['group_name']}（{group_info['group_id']}）\n"

                    # 显示全员禁言状态
                    if group_info.get("group_is_muted"):
                        result += "  🔇 全员禁言已开启\n"

                    # 显示机器人单独禁言状态
                    if group_info.get("bot_is_muted"):
                        result += f"  ⚠️ 机器人被单独禁言，剩余 {group_info['bot_mute_remaining']} 秒\n"

                    if group_info["muted_users"]:
                        result += (
                            f"  👥 被禁言用户：{len(group_info['muted_users'])} 人\n"
                        )
                        for user in group_info["muted_users"][:5]:  # 最多显示5个用户
                            result += f"    - 用户 {user['user_id']}：剩余 {user['remaining']} 秒\n"
                        if len(group_info["muted_users"]) > 5:
                            result += f"    ... 还有 {len(group_info['muted_users']) - 5} 人\n"

                    result += "\n"

            yield event.make_result().message(result)

        except Exception as e:
            logger.error(f"获取被禁言群列表失败: {e}")
            yield event.make_result().message(
                f"获取失败：{str(e)}\n\n可能原因：\n1. NapCat 不支持 get_group_shut_list API\n2. 权限不足"
            )

    @staticmethod
    async def handle_leave_muted_groups(plugin, event: AstrMessageEvent):
        """处理一键退出被禁言群命令的逻辑

        使用示例：
        /退出被禁言群
        一键退出所有被禁言的群（全员禁言或机器人被单独禁言）

        Args:
            plugin: 插件实例
            event: 消息事件对象
        """
        # 获取客户端
        client = await QQOperaterService.get_client(plugin, event)
        if not client:
            yield event.make_result().message("当前平台不支持此命令")
            return

        try:
            # 获取机器人所在的所有群
            logger.info("开始退出被禁言群")
            group_list = await client.api.call_action("get_group_list", no_cache=False)

            # 处理返回格式
            if isinstance(group_list, dict) and "data" in group_list:
                group_list = group_list["data"]

            if not group_list or not isinstance(group_list, list):
                yield event.make_result().message("获取群列表失败或没有群")
                return

            logger.info(f"[调试] 共获取到 {len(group_list)} 个群")

            # 获取机器人自己的 ID
            bot_id = None
            try:
                login_info = await client.api.call_action("get_login_info")
                if isinstance(login_info, dict):
                    if login_info.get("status") == "ok" and "data" in login_info:
                        login_info = login_info["data"]
                    bot_id = str(login_info.get("user_id") or login_info.get("uin"))
                logger.info(f"[调试] 机器人 ID: {bot_id}")
            except Exception as e:
                logger.error(f"获取机器人 ID 失败: {e}")

            # 遍历所有群，检查哪些群被禁言并退出
            left_groups = []
            failed_groups = []
            current_time = time.time()

            for group in group_list:
                group_id = group.get("group_id")
                group_name = group.get("group_name", "未知群名")

                try:
                    # 检查全员禁言状态
                    group_is_muted = False
                    bot_is_muted = False

                    # 获取群信息
                    group_info = await client.api.call_action(
                        "get_group_info", group_id=group_id, no_cache=True
                    )

                    if isinstance(group_info, dict):
                        data = group_info.get("data", group_info)

                        # 检查全员禁言字段 group_all_shut（NapCat 扩展字段）
                        # -1 表示全员禁言，0 表示未全员禁言
                        group_all_shut = data.get("group_all_shut")
                        if group_all_shut == -1:
                            group_is_muted = True

                        # 检查机器人是否被单独禁言
                        member_info = await client.api.call_action(
                            "get_group_member_info",
                            group_id=group_id,
                            user_id=int(bot_id),
                            no_cache=True,
                        )

                        if isinstance(member_info, dict):
                            member_data = member_info.get("data", member_info)
                            shut_up_timestamp = member_data.get("shut_up_timestamp", 0)

                            if shut_up_timestamp > current_time:
                                bot_is_muted = True

                    # 如果群被禁言，尝试退出
                    if group_is_muted or bot_is_muted:
                        reason = []
                        if group_is_muted:
                            reason.append("全员禁言")
                        if bot_is_muted:
                            reason.append("机器人被单独禁言")

                        logger.info(
                            f"尝试退出群 {group_id} ({group_name})，原因: {', '.join(reason)}"
                        )

                        try:
                            # 调用退出群 API
                            await client.api.call_action(
                                "set_group_leave", group_id=group_id
                            )
                            left_groups.append(
                                {
                                    "group_id": group_id,
                                    "group_name": group_name,
                                    "reason": reason,
                                }
                            )
                            logger.info(f"成功退出群 {group_id} ({group_name})")
                        except Exception as e:
                            failed_groups.append(
                                {
                                    "group_id": group_id,
                                    "group_name": group_name,
                                    "reason": reason,
                                    "error": str(e),
                                }
                            )
                            logger.error(f"退出群 {group_id} ({group_name}) 失败: {e}")

                except Exception as e:
                    logger.error(f"检测群 {group_id} 禁言状态失败: {e}")
                    continue

            # 格式化输出结果
            if not left_groups and not failed_groups:
                result = "✅ 没有被禁言的群，无需退出\n"
            else:
                result = "退出被禁言群操作完成：\n\n"

                if left_groups:
                    result += f"✅ 成功退出 {len(left_groups)} 个群：\n"
                    for group_info in left_groups:
                        result += f"  📍 {group_info['group_name']}（{group_info['group_id']}）\n"
                        result += f"     原因: {', '.join(group_info['reason'])}\n"
                    result += "\n"

                if failed_groups:
                    result += f"❌ 退出失败 {len(failed_groups)} 个群：\n"
                    for group_info in failed_groups:
                        result += f"  📍 {group_info['group_name']}（{group_info['group_id']}）\n"
                        result += f"     原因: {', '.join(group_info['reason'])}\n"
                        result += f"     错误: {group_info['error']}\n"
                    result += "\n"

            yield event.make_result().message(result)

        except Exception as e:
            logger.error(f"退出被禁言群失败: {e}")
            yield event.make_result().message(f"操作失败：{str(e)}")

    # ==================== 潜水成员清理功能 ====================

    # 单次清退潜水成员的数量上限，防止误操作导致大规模踢人
    MAX_KICK_COUNT = 50

    @staticmethod
    async def _get_login_bot_id(client):
        """通过 get_login_info 获取机器人自身QQ号

        仅供潜水清理排除自身使用，失败返回 None（不影响主流程）

        Args:
            client: QQ客户端实例

        Returns:
            str: 机器人QQ号字符串，获取失败返回None
        """
        try:
            login_info = await client.api.call_action("get_login_info")
            if isinstance(login_info, dict):
                if login_info.get("status") == "ok" and "data" in login_info:
                    login_info = login_info["data"]
                bot_id = login_info.get("user_id") or login_info.get("uin")
                return str(bot_id) if bot_id else None
        except Exception as e:
            logger.error(f"获取机器人ID失败: {e}")
        return None

    @staticmethod
    def _parse_silent_args(event: AstrMessageEvent, default_limit=10):
        """解析潜水名单/清退潜水指令的数字参数

        参数顺序（全部为纯数字）：
        - 群聊中：[数量] [静默天数] [群号]，群号缺省为当前群
        - 私聊中：[群号] / [数量] [群号] / [数量] [静默天数] [群号]（最后一个数字视为群号）

        静默天数为 0 表示不过滤发言时间；大于 0 时只保留超过 N 天未发言
        及从未发言的成员（从未发言者始终视为符合条件）。

        Returns:
            tuple: (limit, silent_days, group_id, error)
            error 不为 None 时表示参数有误，此时其余三项为 None
        """
        args = event.message_str.split()[1:]
        current_group = event.get_group_id()
        limit = default_limit
        silent_days = 0
        group_id = int(current_group) if current_group else None

        nums = []
        for arg in args:
            if not arg.isdigit():
                return None, None, None, f"参数必须是数字，收到：{arg}"
            nums.append(int(arg))

        if current_group:
            if len(nums) > 3:
                return None, None, None, "参数过多，格式：[数量] [静默天数] [群号]"
            if len(nums) >= 1:
                limit = nums[0]
            if len(nums) >= 2:
                silent_days = nums[1]
            if len(nums) >= 3:
                group_id = nums[2]
        else:
            if not nums:
                return None, None, None, "私聊使用请提供群号，格式：[群号] 或 [数量] [群号]"
            if len(nums) > 3:
                return None, None, None, "参数过多，格式：[数量] [静默天数] [群号]"
            group_id = nums[-1]
            if len(nums) >= 2:
                limit = nums[0]
            if len(nums) == 3:
                silent_days = nums[1]

        if not 1 <= limit <= QQOperaterService.MAX_KICK_COUNT:
            return None, None, None, (
                f"数量必须在 1~{QQOperaterService.MAX_KICK_COUNT} 之间"
            )
        if silent_days < 0:
            return None, None, None, "静默天数不能为负数"
        return limit, silent_days, group_id, None

    @staticmethod
    async def _get_silent_members(client, group_id, limit, silent_days=0, exclude_ids=None):
        """获取"最先进群且最久未发言"排序的潜水成员候选列表

        排序规则（均为升序）：
        1. 按最后发言时间：从未发言（last_sent_time=0）的成员排在最前
        2. 同组内按入群时间：越早进群越靠前

        自动排除群主、管理员、机器人自身以及 exclude_ids 中的成员
        （指令发送者被踢出后将无法回复确认，也一并排除）。

        Args:
            client: QQ客户端实例
            group_id: 群号
            limit: 返回数量上限
            silent_days: 静默天数过滤，0 表示不过滤
            exclude_ids: 需要额外排除的QQ号列表

        Returns:
            tuple: (members, error) members 为排序后的候选列表（最多 limit 个）
        """
        try:
            ret = await client.api.call_action(
                "get_group_member_list", group_id=group_id, no_cache=True
            )
        except Exception as e:
            logger.error(f"获取群 {group_id} 成员列表失败: {e}")
            return None, f"获取群成员列表失败：{e}"

        if isinstance(ret, dict) and "data" in ret:
            ret = ret["data"]
        if not isinstance(ret, list):
            return None, "获取群成员列表失败：协议端返回格式异常"

        exclude = {str(i) for i in (exclude_ids or [])}
        bot_id = await QQOperaterService._get_login_bot_id(client)
        if bot_id:
            exclude.add(bot_id)

        threshold = time.time() - silent_days * 86400 if silent_days > 0 else None
        candidates = []
        for m in ret:
            if not isinstance(m, dict):
                continue
            if m.get("role") in ("owner", "admin"):
                continue
            user_id = m.get("user_id")
            if user_id is None or str(user_id) in exclude:
                continue
            last_sent = m.get("last_sent_time") or 0
            # 指定静默天数时，近期发过言的成员跳过（从未发言者始终保留）
            if threshold is not None and last_sent and last_sent > threshold:
                continue
            candidates.append(
                {
                    "user_id": user_id,
                    "nickname": m.get("nickname") or "",
                    "card": m.get("card") or "",
                    "join_time": m.get("join_time") or 0,
                    "last_sent_time": last_sent,
                }
            )

        candidates.sort(key=lambda x: (x["last_sent_time"], x["join_time"]))
        return candidates[:limit], None

    @staticmethod
    def _format_silent_members(members, silent_days, show_limit=None):
        """把潜水成员候选列表格式化为消息文本

        Args:
            members: _get_silent_members 返回的候选列表
            silent_days: 本次使用的静默天数过滤（用于提示）
            show_limit: 名单最多逐条显示的人数，None 表示全部显示

        Returns:
            str: 可直接发送的名单文本
        """
        now = time.time()
        if silent_days > 0:
            header = f"潜水成员（按最先进群且最久未发言排序，仅统计 {silent_days} 天以上未发言及从未发言者）：\n"
        else:
            header = "潜水成员（按最先进群且最久未发言排序）：\n"

        shown = members if show_limit is None else members[:show_limit]
        lines = [header]
        for i, m in enumerate(shown, 1):
            name = m["card"] or m["nickname"] or str(m["user_id"])
            if m["last_sent_time"]:
                days_ago = max(int((now - m["last_sent_time"]) / 86400), 1)
                speak = (
                    f"最后发言 {QQOperaterService.format_timestamp(m['last_sent_time'])}"
                    f"（{days_ago} 天前）"
                )
            else:
                speak = "从未发言"
            lines.append(
                f"{i}. {name}（{m['user_id']}）\n"
                f"   进群 {QQOperaterService.format_timestamp(m['join_time'])} | {speak}"
            )
        if show_limit is not None and len(members) > show_limit:
            lines.append(f"……其余 {len(members) - show_limit} 人不逐一列出，共 {len(members)} 人")
        return "\n".join(lines)

    @staticmethod
    async def handle_silent_member_list(plugin, event: AstrMessageEvent):
        """处理查看潜水成员名单指令的逻辑（只预览，不踢人）

        使用示例：
        /潜水名单
        /潜水名单 20
        /潜水名单 20 30 123456789
        """
        client = await QQOperaterService.get_client(plugin, event)
        if not client:
            yield event.make_result().message("当前平台不支持此命令")
            return

        limit, silent_days, group_id, err = QQOperaterService._parse_silent_args(event)
        if err:
            yield event.make_result().message(err)
            return

        members, err = await QQOperaterService._get_silent_members(
            client, group_id, limit, silent_days, exclude_ids=[event.get_sender_id()]
        )
        if err:
            yield event.make_result().message(err)
            return
        if not members:
            yield event.make_result().message("✅ 没有符合条件的潜水成员")
            return

        yield event.make_result().message(
            QQOperaterService._format_silent_members(members, silent_days)
        )

    @staticmethod
    async def handle_kick_silent(plugin, event: AstrMessageEvent):
        """处理批量清退潜水成员指令的逻辑

        使用示例：
        /清退潜水 10
        /清退潜水 10 30
        /清退潜水 10 30 123456789

        踢人不可逆，执行前先展示完整名单，管理员在 60 秒内
        回复「确认」才执行踢出，回复「取消」放弃。
        """
        client = await QQOperaterService.get_client(plugin, event)
        if not client:
            yield event.make_result().message("当前平台不支持此命令")
            return

        limit, silent_days, group_id, err = QQOperaterService._parse_silent_args(event)
        if err:
            yield event.make_result().message(err)
            return

        members, err = await QQOperaterService._get_silent_members(
            client, group_id, limit, silent_days, exclude_ids=[event.get_sender_id()]
        )
        if err:
            yield event.make_result().message(err)
            return
        if not members:
            yield event.make_result().message("✅ 没有符合条件的潜水成员，无需清退")
            return

        async for result in QQOperaterService._kick_with_confirmation(
            plugin, event, client, group_id, members, silent_days
        ):
            yield result

    @staticmethod
    def _parse_inactive_args(event: AstrMessageEvent):
        """解析踢出潜水指令的数字参数：[静默天数] [数量] [群号]

        参数顺序（全部为纯数字）：
        - 群聊中：[天数] / [天数] [数量] / [天数] [数量] [群号]，群号缺省为当前群
        - 私聊中：[天数] [群号] / [天数] [数量] [群号]（最后一个数字视为群号）

        数量不指定时踢出所有符合条件的成员（不设上限，由名单确认环节把关）。

        Returns:
            tuple: (silent_days, limit, group_id, error)
            error 不为 None 时表示参数有误，此时其余三项为 None
        """
        args = event.message_str.split()[1:]
        current_group = event.get_group_id()
        silent_days = 0
        limit = None
        group_id = int(current_group) if current_group else None

        nums = []
        for arg in args:
            if not arg.isdigit():
                return None, None, None, f"参数必须是数字，收到：{arg}"
            nums.append(int(arg))

        if current_group:
            if not 1 <= len(nums) <= 3:
                return None, None, None, "格式：[天数] 或 [天数] [数量] 或 [天数] [数量] [群号]"
            silent_days = nums[0]
            if len(nums) >= 2:
                limit = nums[1]
            if len(nums) >= 3:
                group_id = nums[2]
        else:
            if not 2 <= len(nums) <= 3:
                return None, None, None, "私聊格式：[天数] [群号] 或 [天数] [数量] [群号]"
            silent_days = nums[0]
            if len(nums) == 2:
                group_id = nums[1]
            else:
                limit = nums[1]
                group_id = nums[2]

        if silent_days < 1:
            return None, None, None, "天数必须大于 0（0 会匹配全群普通成员）"
        if limit is not None and not 1 <= limit <= QQOperaterService.MAX_KICK_COUNT:
            return None, None, None, (
                f"数量必须在 1~{QQOperaterService.MAX_KICK_COUNT} 之间，"
                "不指定则踢出全部符合条件的成员"
            )
        return silent_days, limit, group_id, None

    @staticmethod
    async def handle_kick_inactive(plugin, event: AstrMessageEvent):
        """处理按天数批量踢出未发言成员指令的逻辑

        使用示例：
        /踢出潜水 30
        /踢出潜水 30 10
        /踢出潜水 30 10 123456789

        踢出所有超过 N 天未发言（含从未发言）的成员，数量不指定时不设上限。
        """
        client = await QQOperaterService.get_client(plugin, event)
        if not client:
            yield event.make_result().message("当前平台不支持此命令")
            return

        silent_days, limit, group_id, err = QQOperaterService._parse_inactive_args(event)
        if err:
            yield event.make_result().message(err)
            return

        members, err = await QQOperaterService._get_silent_members(
            client, group_id, limit, silent_days, exclude_ids=[event.get_sender_id()]
        )
        if err:
            yield event.make_result().message(err)
            return
        if not members:
            yield event.make_result().message(
                f"✅ 群 {group_id} 没有 {silent_days} 天以上未发言的成员，无需清退"
            )
            return

        async for result in QQOperaterService._kick_with_confirmation(
            plugin, event, client, group_id, members, silent_days
        ):
            yield result

    @staticmethod
    async def _kick_with_confirmation(
        plugin, event: AstrMessageEvent, client, group_id, members, silent_days
    ):
        """展示踢出名单，管理员确认后批量执行踢出（清退潜水/踢出潜水共用）

        名单超过 30 人时只逐条列出前 30 人；管理员在 60 秒内回复「确认」执行，
        回复「取消」放弃。
        """
        preview = QQOperaterService._format_silent_members(
            members, silent_days, show_limit=30
        )
        yield event.make_result().message(
            f"⚠️ 即将清退群 {group_id} 以下 {len(members)} 名成员：\n\n"
            f"{preview}\n\n"
            f"回复「确认」执行踢出，回复「取消」放弃（60 秒内有效）"
        )

        # 踢人间隔复用"消息发送间隔"配置，限制在 0.1~60 秒，避免操作过快触发风控
        try:
            kick_interval = float(get_conf(plugin, "send_interval", 1))
        except (TypeError, ValueError):
            kick_interval = 1.0
        kick_interval = max(0.1, min(kick_interval, 60.0))

        @session_waiter(timeout=60, record_history_chains=False)
        async def kick_confirm_waiter(
            controller: SessionController, confirm_event: AstrMessageEvent
        ):
            reply = confirm_event.message_str.strip()
            if reply in ["确认", "确定", "是", "Y", "y", "yes", "YES"]:
                # 先结束会话，踢出过程中收到的消息不再进入本会话
                controller.stop()
                await confirm_event.send(
                    confirm_event.make_result().message(
                        f"开始批量踢出 {len(members)} 名成员…"
                    )
                )
                kicked = []
                failed = []
                for i, m in enumerate(members):
                    try:
                        await client.api.call_action(
                            "set_group_kick",
                            group_id=group_id,
                            user_id=m["user_id"],
                            # 不拒绝被踢成员再次申请加群，误伤时可自行重新入群
                            reject_add_request=False,
                        )
                        kicked.append(m)
                    except Exception as e:
                        failed.append((m, str(e)))
                        logger.error(f"清退潜水：踢出成员 {m['user_id']} 失败: {e}")
                    if i < len(members) - 1:
                        await asyncio.sleep(kick_interval)

                summary = f"清退完成：成功踢出 {len(kicked)} 人，失败 {len(failed)} 人"
                if failed:
                    summary += "\n失败名单：\n"
                    for m, e in failed:
                        summary += (
                            f"  - {m['card'] or m['nickname'] or m['user_id']}"
                            f"（{m['user_id']}）：{e}\n"
                        )
                await confirm_event.send(confirm_event.make_result().message(summary))
            elif reply in ["取消", "否", "N", "n", "no", "NO"]:
                controller.stop()
                await confirm_event.send(
                    confirm_event.make_result().message("已取消清退操作")
                )
            else:
                await confirm_event.send(
                    confirm_event.make_result().message("请回复「确认」或「取消」")
                )
                controller.keep(timeout=60, reset_timeout=True)

        try:
            await kick_confirm_waiter(event)
        except TimeoutError:
            yield event.make_result().message("确认超时，已取消清退操作")
        except Exception as e:
            logger.error(f"清退潜水会话处理失败: {e}")
            yield event.make_result().message(f"清退操作失败：{str(e)}")
