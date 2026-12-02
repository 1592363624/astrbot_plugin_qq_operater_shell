"""报时服务模块

按规则在群内自动发送报时消息：
- daily：每天固定时间点（HH:MM），由 APScheduler CronTrigger 调度
- interval：每 N 分钟（以 00:00 为起点对齐），由 IntervalTrigger 调度

同一分钟内的多条规则只发送一次；规则配置保存在插件配置中，重启后仍然有效。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from astrbot.api import logger

from .qq_operater_service import QQOperaterService, get_conf, set_conf

MAX_RULES = 50
MAX_GROUPS = 50
MIN_EVERY = 1
MAX_EVERY = 1440
GROUP_CACHE_TTL = 300

DEFAULT_TEMPLATE = "现在时间 {time}\n{greeting} · {date} {weekday}"

WEEKDAY_NAMES = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

# 全部群缓存：避免每分钟调用一次 get_group_list
_GROUP_CACHE_AT = 0.0
_GROUP_CACHE_IDS: list[str] = []


class TimeSignalService:
    """报时：规则管理 + 后台触发"""

    # ==================== 配置读取 ====================

    @staticmethod
    def settings(plugin) -> dict:
        """读取并归一化报时配置"""
        groups = get_conf(plugin, "time_signal_groups", [])
        if isinstance(groups, str):
            groups = re.split(r"[,，\s]+", groups)
        if not isinstance(groups, list):
            groups = []
        clean_groups = []
        for group in groups:
            text = str(group).strip()
            if text.isdigit() and text not in clean_groups:
                clean_groups.append(text)
        clean_groups = clean_groups[:MAX_GROUPS]

        template = str(get_conf(plugin, "time_signal_template", DEFAULT_TEMPLATE) or "")
        template = template[:500] or DEFAULT_TEMPLATE
        # 配置界面输入的 \n 视作换行
        template = template.replace("\\n", "\n")

        return {
            "enabled": bool(get_conf(plugin, "time_signal_enabled", False)),
            "groups": clean_groups,
            "template": template,
            "send_interval": TimeSignalService._send_interval(plugin),
        }

    @staticmethod
    def rules(plugin) -> list[dict]:
        """读取并规范化规则列表，非法项直接丢弃"""
        raw = get_conf(plugin, "time_signal_rules", [])
        if not isinstance(raw, list):
            return []
        rules: list[dict] = []
        seen: set[str] = set()
        for item in raw[:MAX_RULES]:
            rule = TimeSignalService._normalize_rule(item)
            if not rule or rule["id"] in seen:
                continue
            seen.add(rule["id"])
            rules.append(rule)
        return rules

    @staticmethod
    def rules_view(plugin) -> list[dict]:
        """规则列表 + 下次触发时间，供管理页展示"""
        now = datetime.now()
        scheduler = getattr(plugin, "time_signal_scheduler", None)
        view = []
        for rule in TimeSignalService.rules(plugin):
            item = dict(rule)
            next_time = None
            if scheduler:
                job = scheduler.get_job(rule["id"])
                next_time = getattr(job, "next_run_time", None) if job else None
            if next_time is None:
                next_time = TimeSignalService.next_run(rule, now)
            item["next_run"] = next_time.strftime("%Y-%m-%d %H:%M")
            item["text"] = TimeSignalService.rule_text(rule)
            view.append(item)
        return view

    @staticmethod
    def summary(plugin) -> dict:
        return {
            "settings": TimeSignalService.settings(plugin),
            "rules": TimeSignalService.rules_view(plugin),
            "rule_limit": MAX_RULES,
            "running": TimeSignalService._running(plugin),
        }

    # ==================== 规则增删改 ====================

    @staticmethod
    def add_rule(plugin, rule_type, time_text="", every=None) -> tuple[dict | None, str]:
        """新增规则，返回（规则, 错误信息）"""
        rules = TimeSignalService.rules(plugin)
        if len(rules) >= MAX_RULES:
            return None, f"最多只能添加 {MAX_RULES} 条规则"

        if rule_type == "daily":
            time_value = TimeSignalService.normalize_time(time_text)
            if not time_value:
                return None, "时间点格式必须为 HH:MM"
            if any(r["type"] == "daily" and r["time"] == time_value for r in rules):
                return None, f"每天 {time_value} 的报时规则已存在"
            rule = {
                "id": TimeSignalService._new_id("daily", time_value),
                "type": "daily",
                "time": time_value,
                "enabled": True,
            }
        elif rule_type == "interval":
            minutes = TimeSignalService._to_int(every)
            if minutes is None or not MIN_EVERY <= minutes <= MAX_EVERY:
                return None, f"间隔必须是 {MIN_EVERY}~{MAX_EVERY} 的整数分钟"
            if any(r["type"] == "interval" and r["every"] == minutes for r in rules):
                return None, f"每 {minutes} 分钟的报时规则已存在"
            rule = {
                "id": TimeSignalService._new_id("interval", minutes),
                "type": "interval",
                "every": minutes,
                "enabled": True,
            }
        else:
            return None, "规则类型必须是 daily 或 interval"

        rules.append(rule)
        TimeSignalService._save_rules(plugin, rules)
        logger.info(f"报时：新增规则 {TimeSignalService.rule_text(rule)}")
        return rule, ""

    @staticmethod
    def set_enabled(plugin, rule_id: str, enabled: bool) -> tuple[dict | None, str]:
        """启用/停用单条规则"""
        rule_id = str(rule_id or "").strip()
        rules = TimeSignalService.rules(plugin)
        for rule in rules:
            if rule["id"] == rule_id:
                rule["enabled"] = bool(enabled)
                TimeSignalService._save_rules(plugin, rules)
                state = "启用" if rule["enabled"] else "停用"
                logger.info(f"报时：已{state}规则 {TimeSignalService.rule_text(rule)}")
                return rule, ""
        return None, "未找到该报时规则"

    @staticmethod
    def delete_rule(plugin, rule_id: str) -> tuple[dict | None, str]:
        """删除单条规则"""
        rule_id = str(rule_id or "").strip()
        rules = TimeSignalService.rules(plugin)
        kept = [rule for rule in rules if rule["id"] != rule_id]
        if len(kept) == len(rules):
            return None, "未找到该报时规则"
        removed = next(rule for rule in rules if rule["id"] == rule_id)
        TimeSignalService._save_rules(plugin, kept)
        logger.info(f"报时：已删除规则 {TimeSignalService.rule_text(removed)}")
        return removed, ""

    @staticmethod
    def rule_text(rule: dict) -> str:
        if rule.get("type") == "daily":
            return f"每天 {rule.get('time', '')}"
        return f"每 {rule.get('every', 0)} 分钟"

    # ==================== 时间计算 ====================

    @staticmethod
    def next_run(rule: dict, now: datetime | None = None) -> datetime:
        """计算规则的下次对齐时间（供 IntervalTrigger 与管理页展示使用）"""
        now = now or datetime.now()
        if rule.get("type") == "daily":
            hour, minute = (int(part) for part in rule["time"].split(":"))
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            return target

        every = int(rule["every"])
        base = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        remainder = (base.hour * 60 + base.minute) % every
        if remainder:
            base += timedelta(minutes=every - remainder)
        return base

    @staticmethod
    def render_message(template: str, now: datetime) -> str:
        """按变量渲染报时文案，未知变量保留原样"""
        values = {
            "time": now.strftime("%H:%M"),
            "date": now.strftime("%Y-%m-%d"),
            "weekday": WEEKDAY_NAMES[now.weekday()],
            "greeting": TimeSignalService.greeting(now.hour),
        }
        return re.sub(
            r"\{(\w+)\}",
            lambda match: str(values.get(match.group(1), match.group(0))),
            template or DEFAULT_TEMPLATE,
        ).strip()

    @staticmethod
    def greeting(hour: int) -> str:
        if hour < 5:
            return "夜深了"
        if hour < 9:
            return "早上好"
        if hour < 12:
            return "上午好"
        if hour < 14:
            return "中午好"
        if hour < 18:
            return "下午好"
        if hour < 23:
            return "晚上好"
        return "夜深了"

    # ==================== 调度 ====================

    @staticmethod
    def start(plugin):
        """启动 APScheduler，并按当前规则创建任务"""
        scheduler = getattr(plugin, "time_signal_scheduler", None)
        if scheduler and getattr(scheduler, "running", False):
            TimeSignalService.sync_jobs(plugin)
            return

        scheduler = AsyncIOScheduler()
        plugin.time_signal_scheduler = scheduler
        scheduler.start()
        TimeSignalService.sync_jobs(plugin)
        logger.info("报时：APScheduler 已启动")

    @staticmethod
    def stop(plugin):
        """停止调度器并清理任务"""
        scheduler = getattr(plugin, "time_signal_scheduler", None)
        if scheduler:
            try:
                scheduler.shutdown(wait=False)
            except Exception as e:
                logger.warning(f"报时：关闭调度器失败: {e}")
        plugin.time_signal_scheduler = None

    @staticmethod
    def sync_jobs(plugin):
        """按当前配置重建任务：每天规则用 CronTrigger，周期规则用 IntervalTrigger"""
        scheduler = getattr(plugin, "time_signal_scheduler", None)
        if not scheduler or not getattr(scheduler, "running", False):
            return
        try:
            scheduler.remove_all_jobs()
        except Exception as e:
            logger.warning(f"报时：清理旧任务失败: {e}")

        now = datetime.now()
        for rule in TimeSignalService.rules(plugin):
            if not rule["enabled"]:
                continue
            try:
                if rule["type"] == "daily":
                    hour, minute = (int(part) for part in rule["time"].split(":"))
                    trigger = CronTrigger(hour=hour, minute=minute)
                else:
                    trigger = IntervalTrigger(
                        minutes=int(rule["every"]),
                        start_date=TimeSignalService.next_run(rule, now),
                    )
                scheduler.add_job(
                    TimeSignalService._job_callback,
                    trigger=trigger,
                    args=[plugin],
                    id=rule["id"],
                    replace_existing=True,
                    coalesce=True,
                    max_instances=1,
                    misfire_grace_time=60,
                )
            except Exception as e:
                logger.error(
                    f"报时：规则「{TimeSignalService.rule_text(rule)}」调度失败: {e}"
                )

    @staticmethod
    async def _job_callback(plugin):
        """APScheduler 回调：同一分钟内的多条规则只发送一次"""
        try:
            await TimeSignalService.deliver(plugin, datetime.now())
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"报时：发送任务失败: {e}")

    @staticmethod
    async def deliver(plugin, now: datetime | None = None):
        """执行一次报时发送"""
        settings = TimeSignalService.settings(plugin)
        if not settings["enabled"]:
            return

        now = now or datetime.now()
        minute_key = now.strftime("%Y-%m-%d %H:%M")
        if getattr(plugin, "time_signal_last_minute", "") == minute_key:
            return
        # 先占位，避免同一分钟多个规则任务并发重复发送
        plugin.time_signal_last_minute = minute_key

        text = TimeSignalService.render_message(settings["template"], now)
        client = await QQOperaterService.get_client(plugin, None)
        if not client:
            logger.warning("报时：没有可用的 QQ 客户端，跳过本次报时")
            return

        group_ids = await TimeSignalService._target_groups(client, settings["groups"])
        if not group_ids:
            logger.warning("报时：没有可发送的群，跳过本次报时")
            return

        await TimeSignalService._broadcast(
            client, group_ids, text, settings["send_interval"]
        )

    @staticmethod
    async def _broadcast(client, group_ids: list[str], text: str, interval: float):
        """逐个群发送报时，间隔与全局发送间隔一致"""
        ok = 0
        for index, group_id in enumerate(group_ids):
            try:
                await client.api.call_action(
                    "send_group_msg",
                    group_id=int(group_id),
                    message=[{"type": "text", "data": {"text": text}}],
                )
                ok += 1
            except Exception as e:
                logger.warning(f"报时：向群 {group_id} 发送失败: {e}")
            if index < len(group_ids) - 1:
                await asyncio.sleep(interval)
        logger.info(f"报时：已向 {ok}/{len(group_ids)} 个群发送报时")

    @staticmethod
    async def _target_groups(client, configured: list[str]) -> list[str]:
        """目标群：配置优先；留空表示全部群（缓存 5 分钟）"""
        if configured:
            return list(configured)

        global _GROUP_CACHE_AT, _GROUP_CACHE_IDS
        now = time.monotonic()
        if _GROUP_CACHE_IDS and now - _GROUP_CACHE_AT < GROUP_CACHE_TTL:
            return list(_GROUP_CACHE_IDS)

        try:
            ret = await client.api.call_action("get_group_list", no_cache=False)
            if isinstance(ret, dict) and "data" in ret:
                ret = ret["data"]
            if not isinstance(ret, list):
                return list(_GROUP_CACHE_IDS)
            ids = []
            for group in ret:
                if not isinstance(group, dict):
                    continue
                group_id = str(group.get("group_id", "")).strip()
                if group_id.isdigit() and group_id not in ids:
                    ids.append(group_id)
            _GROUP_CACHE_IDS = ids
            _GROUP_CACHE_AT = now
            return list(ids)
        except Exception as e:
            logger.warning(f"报时：获取群列表失败: {e}")
            return list(_GROUP_CACHE_IDS)

    # ==================== 内部工具 ====================

    @staticmethod
    def _normalize_rule(item) -> dict | None:
        """规范化单条规则，非法返回 None；缺失 id 时按内容生成稳定 id"""
        if not isinstance(item, dict):
            return None
        rule_type = str(item.get("type", "")).strip().lower()
        rule: dict = {"type": rule_type}

        if rule_type == "daily":
            time_value = TimeSignalService.normalize_time(item.get("time"))
            if not time_value:
                return None
            rule["time"] = time_value
            fallback_id = TimeSignalService._new_id("daily", time_value)
        elif rule_type == "interval":
            minutes = TimeSignalService._to_int(item.get("every"))
            if minutes is None or not MIN_EVERY <= minutes <= MAX_EVERY:
                return None
            rule["every"] = minutes
            fallback_id = TimeSignalService._new_id("interval", minutes)
        else:
            return None

        rule_id = str(item.get("id") or "").strip() or fallback_id
        rule["id"] = rule_id
        rule["enabled"] = bool(item.get("enabled", True))
        return rule

    @staticmethod
    def normalize_time(value) -> str:
        """把 HH:MM / H:M 规范化为 HH:MM，非法返回空串"""
        text = str(value or "").strip()
        match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text)
        if not match:
            return ""
        return f"{int(match.group(1)):02d}:{match.group(2)}"

    @staticmethod
    def _to_int(value) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _new_id(rule_type: str, value) -> str:
        """按规则内容生成稳定 ID，避免手改配置缺少 id 时无法操作"""
        return "r" + hashlib.sha1(f"{rule_type}:{value}".encode()).hexdigest()[:8]

    @staticmethod
    def _save_rules(plugin, rules: list[dict]):
        set_conf(plugin, "time_signal_rules", rules)
        QQOperaterService._save_config(plugin)
        TimeSignalService.sync_jobs(plugin)

    @staticmethod
    def _send_interval(plugin) -> float:
        try:
            value = float(get_conf(plugin, "send_interval", 1))
        except (TypeError, ValueError):
            value = 1.0
        return max(0.1, min(value, 60.0))

    @staticmethod
    def _running(plugin) -> bool:
        scheduler = getattr(plugin, "time_signal_scheduler", None)
        return bool(scheduler and getattr(scheduler, "running", False))
