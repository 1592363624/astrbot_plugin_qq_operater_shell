"""
QQ操作插件

【仅QQ】调用QQ接口来实现QQ群操作管理等行为。
"""

import asyncio
import time

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.web import error_response, json_response, request
from astrbot.core.star import Star
from astrbot.core.star.context import Context

from .checkin_service import CheckinService
from .feedback_todo import FeedbackTodoService
from .feedback_web import FeedbackWebService
from .profile_service import ProfileService
from .qq_operater_service import (
    QQOperaterService,
    apply_settings_payload,
    get_conf,
    migrate_flat_config,
)
from .time_signal_service import TimeSignalService
from .webapi_imitate import register as register_imitate_web_api
from .webapi_memberops import register as register_memberops_web_api
from .webapi_mute import register as register_mute_web_api
from .webapi_settings import register as register_settings_web_api
from .webapi_time_signal import register as register_time_signal_web_api
from .webapi_webfeedback import register as register_webfeedback_web_api

PLUGIN_NAME = "astrbot_plugin_qq_operater_shell"

# 插件模块导入先于 AstrBotConfig 按新 schema 构建配置，此处先把旧版扁平配置
# 迁移为分板块结构，避免旧值被配置完整性检查当作多余键删除
migrate_flat_config(PLUGIN_NAME)


class MockEvent:
    """模拟事件对象，用于初始化时调用服务方法"""

    def get_author_id(self):
        return None

    def get_platform_name(self):
        return "aiocqhttp"


class QQOperaterPlugin(Star):
    """QQ操作插件主类"""

    def __init__(self, context: Context, config: AstrBotConfig):
        """初始化插件"""
        super().__init__(context)
        self.config = config
        # 存储平台实例和客户端的全局变量
        self.qq_platform = None
        self.qq_client = None
        # 模仿功能相关变量
        self.imitate_task = None  # 存储模仿任务
        self.imitate_target = None  # 存储目标用户信息 {group_id, user_id}
        self.imitate_cache = (
            None  # 存储上一次模仿的信息，用于对比 {avatar_url, nickname, card}
        )
        # 报时调度器（APScheduler）与同分钟去重标记
        self.time_signal_scheduler = None
        self.time_signal_last_minute = ""
        # 真实禁言检测缓存，仅保存在内存中，避免写进插件配置
        self.real_mute_cache = {}
        # 注册反馈待办管理页面的后端 API
        self._register_feedback_todo_web_api()
        # 注册群签到管理页面的后端 API
        self._register_checkin_web_api()
        # 注册报时管理页面的后端 API
        register_time_signal_web_api(self)
        # 注册资料卡管理页面的后端 API
        self._register_profile_web_api()
        # 注册模仿 / 禁言 / 网页反馈 / 基础设置 / 工具箱页面的后端 API
        register_imitate_web_api(self)
        register_mute_web_api(self)
        register_webfeedback_web_api(self)
        register_settings_web_api(self)
        register_memberops_web_api(self)
        # 注册网页反馈的公开路由（复用面板端口，群友免登录访问）
        self.feedback_web_ready = FeedbackWebService.register(self)

    # ==================== 反馈待办 Web API（供插件页面调用） ====================

    def _register_feedback_todo_web_api(self):
        """注册反馈待办管理页面的后端 API（页面在 pages/feedback-todo）"""
        base = f"/{PLUGIN_NAME}/feedback_todo"
        self.context.register_web_api(
            f"{base}/list", self.web_todo_list, ["GET"], "反馈待办列表"
        )
        self.context.register_web_api(
            f"{base}/images", self.web_todo_images, ["GET"], "获取反馈待办附图"
        )
        self.context.register_web_api(
            f"{base}/update", self.web_todo_update, ["POST"], "编辑反馈待办"
        )
        self.context.register_web_api(
            f"{base}/resummarize", self.web_todo_resummarize, ["POST"], "重新总结反馈待办"
        )
        self.context.register_web_api(
            f"{base}/delete", self.web_todo_delete, ["POST"], "删除反馈待办"
        )
        self.context.register_web_api(
            f"{base}/complete", self.web_todo_complete, ["POST"], "完成反馈待办"
        )

    async def web_todo_list(self):
        """待办列表（按编号倒序）"""
        store = await FeedbackTodoService._load_store(self)
        items = sorted(store["items"], key=lambda x: x.get("id", 0), reverse=True)
        return json_response({"items": items, "next_id": store.get("next_id", 1)})

    async def web_todo_images(self):
        """待办附图（base64，供页面缩略图展示）"""
        todo_id = request.query.get("id", type=int)
        if not todo_id:
            return error_response("id 必须是整数", status_code=400)
        images = await FeedbackTodoService.get_todo_images(self, todo_id)
        if images is None:
            return error_response(f"未找到待办 #{todo_id}", status_code=404)
        return json_response({"images": images})

    async def web_todo_update(self):
        """编辑待办的 AI 摘要/补充原因"""
        payload = await request.json(default={})
        todo_id = payload.get("id")
        if not isinstance(todo_id, int) or isinstance(todo_id, bool):
            return error_response("id 必须是整数", status_code=400)
        fields = {}
        if "llm_summary" in payload:
            if not isinstance(payload["llm_summary"], str):
                return error_response("llm_summary 必须是字符串", status_code=400)
            fields["llm_summary"] = payload["llm_summary"]
        if "reason" in payload:
            if not isinstance(payload["reason"], str):
                return error_response("reason 必须是字符串", status_code=400)
            fields["reason"] = payload["reason"]
        ok, msg = await FeedbackTodoService.update_todo_fields(self, todo_id, fields)
        if not ok:
            return error_response(msg, status_code=400)
        return json_response({"message": msg})

    async def web_todo_resummarize(self):
        """基于已存储的上下文重新调用 LLM 总结"""
        payload = await request.json(default={})
        todo_id = payload.get("id")
        if not isinstance(todo_id, int) or isinstance(todo_id, bool):
            return error_response("id 必须是整数", status_code=400)
        ok, msg = await FeedbackTodoService.resummarize_todo(self, todo_id)
        if not ok:
            return error_response(msg, status_code=500)
        return json_response({"summary": msg})

    async def web_todo_delete(self):
        """批量删除待办"""
        payload = await request.json(default={})
        ids = payload.get("ids")
        if (
            not isinstance(ids, list)
            or not ids
            or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids)
        ):
            return error_response("ids 必须是非空整数数组", status_code=400)
        deleted, missing = await FeedbackTodoService.delete_todos(self, ids)
        return json_response({"deleted": deleted, "missing": missing})

    async def web_todo_complete(self):
        """完成待办并把处理结果引用回复给报告人"""
        payload = await request.json(default={})
        todo_id = payload.get("id")
        result_text = str(payload.get("result") or "").strip()
        if not isinstance(todo_id, int) or isinstance(todo_id, bool):
            return error_response("id 必须是整数", status_code=400)
        if not result_text:
            return error_response("处理结果不能为空", status_code=400)
        ok, msg = await FeedbackTodoService.complete_todo(self, todo_id, result_text)
        if not ok:
            return error_response(msg, status_code=500)
        return json_response({"message": msg})

    # ==================== 群签到 Web API（供插件页面调用） ====================

    def _register_checkin_web_api(self):
        """注册群签到管理页面的后端 API（模块在 pages/console/modules/checkin.js）"""
        base = f"/{PLUGIN_NAME}/checkin"
        self.context.register_web_api(
            f"{base}/summary", self.web_checkin_summary, ["GET"], "签到概览"
        )
        self.context.register_web_api(
            f"{base}/users", self.web_checkin_users, ["GET"], "签到详情"
        )
        self.context.register_web_api(
            f"{base}/preview", self.web_checkin_preview, ["GET"], "签到卡片预览"
        )
        self.context.register_web_api(
            f"{base}/settings", self.web_checkin_settings, ["POST"], "保存签到设置"
        )

    async def web_checkin_summary(self):
        """全局签到概览 + 当前配置 + 调色板"""
        return json_response(await CheckinService.web_summary(self))

    async def web_checkin_users(self):
        """全局签到详情：今日名次与成员榜"""
        sort = str(request.query.get("sort", "total") or "total")
        if sort not in ("total", "points", "streak", "month"):
            sort = "total"
        limit = request.query.get("limit", 50, type=int) or 50
        data = await CheckinService.web_users(self, sort, limit)
        return json_response(data)

    async def web_checkin_preview(self):
        """渲染签到卡片预览（base64）"""
        user_id = str(request.query.get("user_id", "")).strip()
        theme = str(request.query.get("theme", "") or "")
        if not user_id.isdigit():
            return error_response("user_id 必须是数字", status_code=400)
        result = await CheckinService.web_preview(self, user_id, theme)
        if result.get("error"):
            return error_response(result["error"], status_code=404)
        return json_response(result)

    async def web_checkin_settings(self):
        """保存签到展示参数（只接受白名单字段）"""
        payload = await request.json(default={})
        if not isinstance(payload, dict) or not payload:
            return error_response("请求体不能为空", status_code=400)

        updated, error = apply_settings_payload(
            self,
            payload,
            int_fields={
                "checkin_points_min": (0, 100000),
                "checkin_points_max": (0, 100000),
                "checkin_bonus_top": (0, 1000),
                "checkin_bonus_min": (0, 100000),
                "checkin_bonus_max": (0, 100000),
                "checkin_re_mute": (0, 86400),
                "checkin_rank_size": (3, 30),
                "checkin_color_fixed": (1, 16),
            },
            text_fields={
                "checkin_label_sign": 6,
                "checkin_label_rank": 6,
                "checkin_label_active": 6,
                "checkin_footer": 120,
                "checkin_quote_file": 260,
            },
            enum_fields={
                "checkin_quote_source": {"poetry", "hitokoto", "file", "off"},
                "checkin_color_mode": {"daily", "user", "fixed"},
                "checkin_bg_mode": {"auto", "day", "night"},
            },
            bool_fields={"checkin_enabled", "checkin_show_avatar"},
            list_fields={
                "checkin_cmd_names": (False, 10),
                "checkin_groups": (True, 10),
            },
        )
        if error:
            return error_response(error, status_code=400)
        if not updated:
            return error_response("没有可更新的字段", status_code=400)

        QQOperaterService._save_config(self)
        return json_response(
            {"updated": updated, "settings": CheckinService.settings(self)}
        )

    # ==================== 资料卡 Web API（供插件页面调用） ====================

    def _register_profile_web_api(self):
        """注册资料卡管理页面的后端 API（模块在 pages/console/modules/profile.js）"""
        base = f"/{PLUGIN_NAME}/profile"
        self.context.register_web_api(
            f"{base}/summary", self.web_profile_summary, ["GET"], "资料卡概览"
        )
        self.context.register_web_api(
            f"{base}/members", self.web_profile_members, ["GET"], "群成员列表"
        )
        self.context.register_web_api(
            f"{base}/preview", self.web_profile_preview, ["GET"], "资料卡预览"
        )
        self.context.register_web_api(
            f"{base}/settings", self.web_profile_settings, ["POST"], "保存资料卡设置"
        )

    async def web_profile_summary(self):
        """群列表 + 当前配置 + 支持的徽章"""
        return json_response(await ProfileService.web_summary(self))

    async def web_profile_members(self):
        """单个群的成员列表（供挑选预览对象）"""
        group_id = str(request.query.get("group_id", "")).strip()
        if not group_id.isdigit():
            return error_response("group_id 必须是数字", status_code=400)
        force = str(request.query.get("refresh", "0")).lower() in ("1", "true", "yes")
        return json_response(
            await ProfileService.web_members(self, group_id, force=force)
        )

    async def web_profile_preview(self):
        """渲染资料卡预览（base64）"""
        group_id = str(request.query.get("group_id", "")).strip()
        user_id = str(request.query.get("user_id", "")).strip()
        theme = str(request.query.get("theme", "") or "")
        if not group_id.isdigit() or not user_id.isdigit():
            return error_response("group_id / user_id 必须是数字", status_code=400)
        result = await ProfileService.web_preview(self, group_id, user_id, theme)
        if result.get("error"):
            return error_response(result["error"], status_code=404)
        return json_response(result)

    async def web_profile_settings(self):
        """保存资料卡展示参数（只接受白名单字段）"""
        payload = await request.json(default={})
        if not isinstance(payload, dict) or not payload:
            return error_response("请求体不能为空", status_code=400)

        updated, error = apply_settings_payload(
            self,
            payload,
            int_fields={
                "profile_cache_ttl": (0, 3600),
                "profile_cooldown": (0, 600),
            },
            text_fields={"profile_footer": 120},
            enum_fields={"profile_bg_mode": {"auto", "day", "night"}},
            bool_fields={
                "profile_enabled",
                "profile_allow_other",
                "profile_show_honor",
                "profile_show_level_icons",
            },
            list_fields={
                "profile_cmd_names": (False, 10),
                "profile_groups": (True, 20),
            },
        )
        if error:
            return error_response(error, status_code=400)
        if not updated:
            return error_response("没有可更新的字段", status_code=400)

        QQOperaterService._save_config(self)
        return json_response(
            {"updated": updated, "settings": ProfileService.settings(self)}
        )

    async def initialize(self):
        """插件初始化完成后调用"""
        await super().initialize()
        # 插件构造早于面板就绪时，路由注册会失败，这里补一次
        if not self.feedback_web_ready:
            self.feedback_web_ready = FeedbackWebService.register(self)
        # 启动报时调度器（总开关关闭时只注册任务，不发送）
        TimeSignalService.start(self)
        # 检查配置中是否有模仿目标
        imitate_target = get_conf(self, "imitate", "")
        if imitate_target:
            # 启动自动模仿任务
            await self.start_auto_imitate()

    async def terminate(self):
        """插件卸载/重载时取消后台任务"""
        # 先摘掉公开反馈页路由，避免留下指向即将销毁实例的处理函数
        FeedbackWebService.unregister()
        if self.imitate_task and not self.imitate_task.done():
            self.imitate_task.cancel()
            try:
                await self.imitate_task
            except asyncio.CancelledError:
                pass
        self.imitate_task = None
        self.imitate_target = None
        TimeSignalService.stop(self)
        self.real_mute_cache.clear()

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=100)
    async def on_group_message_mute_filter(self, event: AstrMessageEvent):
        """群消息禁言过滤器，高优先级执行

        在消息到达其他处理逻辑前，检查是否处于禁言状态
        """
        group_id = event.get_group_id()
        if not group_id:
            return

        # 指令消息不参与禁言过滤，否则 /恢复 等指令会被 stop_event 提前终止。
        # handlers_parsed_params 由 AstrBot 在指令匹配成功后写入。
        if event.get_extra("handlers_parsed_params", {}):
            return

        sender_id = event.get_sender_id()
        current_time = time.time()

        logger.debug(
            f"消息过滤器：群ID={group_id}, sender_id={sender_id}, 类型={type(sender_id)}"
        )

        # 检查群是否被禁言
        mute_groups = get_conf(self, "mute_groups", [])
        logger.debug(f"消息过滤器：mute_groups={mute_groups}")
        for m in mute_groups:
            logger.debug(
                f"消息过滤器：群对比 group_id={m['group_id']}(类型{type(m['group_id'])}) == {group_id}(类型{type(group_id)})?"
            )
            if str(m["group_id"]) == str(group_id) and m["end_time"] > current_time:
                logger.debug(f"消息过滤：群{group_id}处于禁言状态，忽略消息")
                event.stop_event()
                return

        # 检查用户是否被禁言
        mute_users = get_conf(self, "mute_users", [])
        logger.debug(f"消息过滤器：mute_users={mute_users}")
        for m in mute_users:
            logger.debug(
                f"消息过滤器：用户对比 group_id={m['group_id']}(类型{type(m['group_id'])}) == {group_id}(类型{type(group_id)}), user_id={m['user_id']}(类型{type(m['user_id'])}) == {sender_id}(类型{type(sender_id)})?"
            )
            if (
                str(m["group_id"]) == str(group_id)
                and str(m["user_id"]) == str(sender_id)
                and m["end_time"] > current_time
            ):
                logger.debug(f"消息过滤：用户{sender_id}在群{group_id}被禁言，忽略消息")
                event.stop_event()
                return

        # 检查是否启用真实禁言检测
        if get_conf(self, "enable_real_mute_check", False):
            # 检查缓存，避免频繁调用 API
            cache_key = f"real_mute_cache_{group_id}"
            cache_data = self.real_mute_cache.get(cache_key, {})
            cache_time = cache_data.get("time", 0)
            cache_interval = 60  # 缓存 60 秒

            # 如果缓存未过期，使用缓存数据
            if current_time - cache_time < cache_interval:
                muted_users = cache_data.get("muted_users", [])
                if sender_id in muted_users:
                    logger.debug(
                        f"消息过滤（真实禁言）：用户{sender_id}在群{group_id}被真实禁言，忽略消息"
                    )
                    event.stop_event()
                    return
            else:
                # 缓存过期，调用 API 检测真实禁言状态
                try:
                    client = await QQOperaterService.get_client(self, event)
                    if client:
                        shut_list = await client.api.call_action(
                            "get_group_shut_list", group_id=group_id
                        )
                        muted_users = []

                        # 解析禁言列表
                        if isinstance(shut_list, list):
                            for user_info in shut_list:
                                user_id = str(user_info.get("user_id", ""))
                                muted_users.append(user_id)
                        elif isinstance(shut_list, dict) and "data" in shut_list:
                            shut_list_data = shut_list["data"]
                            if isinstance(shut_list_data, list):
                                for user_info in shut_list_data:
                                    user_id = str(user_info.get("user_id", ""))
                                    muted_users.append(user_id)

                        # 更新缓存
                        self.real_mute_cache[cache_key] = {
                            "time": current_time,
                            "muted_users": muted_users,
                        }

                        # 检查发送者是否被禁言
                        if sender_id in muted_users:
                            logger.debug(
                                f"消息过滤（真实禁言）：用户{sender_id}在群{group_id}被真实禁言，忽略消息"
                            )
                            event.stop_event()
                            return
                except Exception as e:
                    logger.error(f"真实禁言检测失败：{e}")
                    # 检测失败不影响正常流程，继续处理消息

    @filter.event_message_type(filter.EventMessageType.ALL, priority=101)
    async def on_add_feedback_todo(self, event: AstrMessageEvent):
        """监听管理员引用消息回复"加待办"添加反馈待办

        使用示例：
        （引用某条消息）加待办 这里报错了
        （引用某条消息）/加待办

        优先级高于禁言过滤器(100)，管理员的登记操作不受群禁言影响；
        未命中触发条件时静默放行，不影响其他消息处理。
        """
        async for result in FeedbackTodoService.handle_add_todo_by_quote(self, event):
            yield result

    async def start_auto_imitate(self):
        """启动自动模仿任务"""
        # 获取QQ客户端
        client = None
        for platform in self.context.platform_manager.platform_insts:
            platform_name = platform.meta().name
            if platform_name in ["aiocqhttp", "qq_official"]:
                if platform_name == "aiocqhttp":
                    client = platform.get_client()
                    break

        if client:
            try:
                # 解析配置中的模仿目标：群号,QQ号
                imitate_config = get_conf(self, "imitate", "").strip()
                if not imitate_config:
                    logger.info("配置为空, 不启动自动模仿任务")
                    return

                # 验证配置格式
                if "," not in imitate_config:
                    logger.error(
                        f"启动自动模仿任务失败：配置格式错误，应为'群号,QQ号'，实际为'{imitate_config}'"
                    )
                    return

                # 分割并清理配置项
                parts = imitate_config.split(",", 1)
                if len(parts) != 2:
                    logger.error(
                        f"启动自动模仿任务失败：配置格式错误，应为'群号,QQ号'，实际为'{imitate_config}'"
                    )
                    return

                group_id_str = parts[0].strip()
                user_id_str = parts[1].strip()

                # 验证群号和QQ号是否为有效数字
                if not group_id_str.isdigit() or not user_id_str.isdigit():
                    logger.error(
                        f"启动自动模仿任务失败：群号或QQ号必须为数字，实际为'{group_id_str},{user_id_str}'"
                    )
                    return

                group_id = int(group_id_str)
                user_id = int(user_id_str)

                # 检查群是否存在
                groups = await client.api.call_action("get_group_list")
                if not groups:
                    logger.error("启动自动模仿任务失败：获取群列表失败")
                    return

                if isinstance(groups, dict) and "data" in groups:
                    groups = groups["data"]

                # 检查群是否存在
                group_exists = any(group["group_id"] == group_id for group in groups)
                if group_exists:
                    # 启动模仿任务
                    self.imitate_target = {"group_id": group_id, "user_id": user_id}
                    # 创建模仿任务
                    mock_event = MockEvent()
                    self.imitate_task = asyncio.create_task(
                        QQOperaterService._imitate_monitor(self, mock_event)
                    )
                    logger.info(f"自动模仿任务已启动，目标：群{group_id}用户{user_id}")
                else:
                    logger.error(f"启动自动模仿任务失败：群 {group_id} 不存在")
            except ValueError as e:
                logger.error(f"启动自动模仿任务失败：配置值转换错误 - {e}")
            except Exception as e:
                logger.error(f"启动自动模仿任务失败：未知错误 - {e}")


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("获取群列表")
async def get_group_list(self, event: AstrMessageEvent):
    """获取群列表"""
    async for result in QQOperaterService.handle_get_group_list(self, event):
        yield result
    # 指令已处理完毕，终止事件传播，避免该指令消息继续被其他插件和 LLM 处理
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("获取群成员信息")
async def get_group_member_info(self, event: AstrMessageEvent):
    """获取群成员信息
    使用示例：
    /获取群成员信息 722252868 1592363624
    """
    async for result in QQOperaterService.handle_get_group_member_info(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("模仿")
async def imitate_user(self, event: AstrMessageEvent):
    """模仿指定用户的头像和群名片
    使用示例：
    /模仿 @目标用户
    /模仿 123456789
    """
    async for result in QQOperaterService.handle_imitate_user(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("停止模仿")
async def stop_imitate(self, event: AstrMessageEvent):
    """停止当前模仿任务
    使用示例：
    /停止模仿
    """
    async for result in QQOperaterService.handle_stop_imitate(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("更新头像")
async def update_avatar(self, event: AstrMessageEvent):
    """更新头像
    使用示例：
    /更新头像
    （然后发送头像图片）
    """
    async for result in QQOperaterService.handle_update_avatar(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("更新头像URL")
async def update_avatar_url(self, event: AstrMessageEvent):
    """通过URL更新头像
    使用示例：
    /更新头像URL http://example.com/avatar.jpg
    """
    async for result in QQOperaterService.handle_update_avatar_url(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("更新昵称")
async def update_nickname(self, event: AstrMessageEvent):
    """更新昵称
    使用示例：
    /更新昵称 新昵称
    """
    async for result in QQOperaterService.handle_update_nickname(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("群发消息")
async def broadcast_message(self, event: AstrMessageEvent):
    """群发消息到所有群或指定群
    使用示例：
    /群发消息 你好，这是测试消息
    /群发消息 你好 123456 789012
    """
    async for result in QQOperaterService.handle_broadcast_message(self, event):
        yield result
    event.stop_event()


# ==================== 禁言功能指令 ====================


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("闭嘴")
async def group_mute(self, event: AstrMessageEvent):
    """群禁言指令
    使用示例：
    /闭嘴 60
    机器人在当前群禁言60秒，期间无视任何用户消息（但可执行指令）
    """
    async for result in QQOperaterService.handle_group_mute(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("不回复")
async def user_mute(self, event: AstrMessageEvent):
    """用户禁言指令
    使用示例：
    /不回复 @用户 60
    机器人在60秒内不回复该用户的消息
    """
    async for result in QQOperaterService.handle_user_mute(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("恢复")
async def unmute(self, event: AstrMessageEvent):
    """恢复禁言指令
    使用示例：
    /恢复
    恢复当前群的禁言状态
    /恢复 @用户
    恢复指定用户的禁言状态
    """
    async for result in QQOperaterService.handle_unmute(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("禁言列表")
async def mute_list(self, event: AstrMessageEvent):
    """查看禁言列表
    使用示例：
    /禁言列表
    """
    async for result in QQOperaterService.handle_mute_list(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("被禁言群列表")
async def muted_group_list(self, event: AstrMessageEvent):
    """获取被禁言的群列表
    使用示例：
    /被禁言群列表
    返回所有被禁言的群列表信息（调用 NapCat API）
    检测全员禁言和机器人单独禁言两种状态
    """
    async for result in QQOperaterService.handle_muted_group_list(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("退出被禁言群")
async def leave_muted_groups(self, event: AstrMessageEvent):
    """一键退出被禁言的群
    使用示例：
    /退出被禁言群
    自动检测并退出所有被禁言的群（全员禁言或机器人被单独禁言）
    """
    async for result in QQOperaterService.handle_leave_muted_groups(self, event):
        yield result
    event.stop_event()


# ==================== 潜水成员清退指令 ====================


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("潜水名单")
async def silent_member_list(self, event: AstrMessageEvent):
    """查看潜水成员名单（按最先进群且最久未发言排序，只预览不踢人）
    使用示例：
    /潜水名单
    /潜水名单 20
    /潜水名单 20 30 123456789
    """
    async for result in QQOperaterService.handle_silent_member_list(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("清退潜水")
async def kick_silent_members(self, event: AstrMessageEvent):
    """批量踢出潜水成员（先展示名单，回复「确认」后执行）
    使用示例：
    /清退潜水 10
    /清退潜水 10 30
    /清退潜水 10 30 123456789
    """
    async for result in QQOperaterService.handle_kick_silent(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("踢出潜水")
async def kick_inactive_members(self, event: AstrMessageEvent):
    """按天数批量踢出未发言成员（数量不指定则踢出全部符合条件的）
    使用示例：
    /踢出潜水 30
    /踢出潜水 30 10
    /踢出潜水 30 10 123456789
    """
    async for result in QQOperaterService.handle_kick_inactive(self, event):
        yield result
    event.stop_event()


# ==================== 反馈待办功能指令 ====================


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("待办列表")
async def feedback_todo_list(self, event: AstrMessageEvent):
    """查看反馈待办列表
    使用示例：
    /待办列表
    /待办列表 全部
    /待办列表 已完成
    """
    async for result in FeedbackTodoService.handle_todo_list(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("完成待办")
async def feedback_todo_complete(self, event: AstrMessageEvent):
    """完成待办并把处理结果引用回复给报告人
    使用示例：
    /完成待办 3 已修复，新版本已发布
    """
    async for result in FeedbackTodoService.handle_complete_todo(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("删除待办")
async def feedback_todo_delete(self, event: AstrMessageEvent):
    """删除指定待办
    使用示例：
    /删除待办 3
    """
    async for result in FeedbackTodoService.handle_delete_todo(self, event):
        yield result
    event.stop_event()


# ==================== 网页反馈指令 ====================


@filter.command("反馈")
async def feedback_page(self, event: AstrMessageEvent):
    """获取网页反馈地址（所有人可用）
    使用示例：
    /反馈
    机器人会返回一个免登录的反馈页链接，可填文字、传截图、选发生时间。
    """
    async for result in FeedbackWebService.handle_feedback_link(self, event):
        yield result
    event.stop_event()


@filter.permission_type(filter.PermissionType.ADMIN)
@filter.command("反馈链接")
async def feedback_page_link(self, event: AstrMessageEvent):
    """查看或重置网页反馈地址
    使用示例：
    /反馈链接
    /反馈链接 重置
    """
    async for result in FeedbackWebService.handle_admin_link(self, event):
        yield result
    event.stop_event()

# ==================== 群签到指令 ====================


@filter.event_message_type(filter.EventMessageType.ALL, priority=20)
async def checkin_sign(self, event: AstrMessageEvent):
    """群签到（指令名可在配置中自定义，默认「签到」「打卡」）

    优先级高于普通指令（0），可替代其他插件的签到；
    低于群禁言过滤器（100），群被禁言时不响应。
    """
    handled = False
    async for result in CheckinService.handle_sign(self, event):
        handled = True
        yield result
    if handled:
        event.stop_event()


@filter.event_message_type(filter.EventMessageType.ALL, priority=21)
async def checkin_rank(self, event: AstrMessageEvent):
    """签到排行（签到排行 / 签到排名）"""
    handled = False
    async for result in CheckinService.handle_rank(self, event):
        handled = True
        yield result
    if handled:
        event.stop_event()


@filter.event_message_type(filter.EventMessageType.ALL, priority=22)
async def checkin_debug(self, event: AstrMessageEvent):
    """签到诊断（签到诊断 / 签到检查）：排查数据文件与计数"""
    handled = False
    async for result in CheckinService.handle_debug(self, event):
        handled = True
        yield result
    if handled:
        event.stop_event()


# ==================== 资料卡指令 ====================


@filter.event_message_type(filter.EventMessageType.ALL, priority=20)
async def profile_card(self, event: AstrMessageEvent):
    """群成员资料卡（指令名可在配置中自定义，默认「资料卡」「我的资料卡」）

    支持三种触发：`资料卡`（自己）、`资料卡 @某人`、`资料卡 QQ号`；
    优先级与签到一致，低于群禁言过滤器。
    """
    handled = False
    async for result in ProfileService.handle(self, event):
        handled = True
        yield result
    if handled:
        event.stop_event()
