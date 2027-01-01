"""群聊/私聊主动推送核心。"""

import asyncio
import contextlib
import json
import time
from collections import defaultdict, deque

from core.base.logger import PLUGIN, get_logger

from ..storage import repository as store

log = get_logger(PLUGIN, "主动推送")

_RAW_MAX = 1000
_MAX_ERROR_TYPES = 100
_MODES = ("group", "private")


def _new_job_status(mode, *, queued=False):
    return {
        "job_id": str(time.monotonic_ns()) if queued else "",
        "state": "queued" if queued else "idle",
        "mode": mode,
        "total": 0,
        "done": 0,
        "success": 0,
        "failed_count": 0,
        "skipped": 0,
        "failed": [],
        "error_stats": [],
        "message": "推送任务已进入后台队列" if queued else "",
        "_started_at": time.monotonic() if queued else 0.0,
        "_finished_at": 0.0,
        "_first_send_at": 0.0,
        "_last_send_at": 0.0,
        "_attempts": 0,
    }


class _SendPacer:
    """按目标频率均匀启动请求，并以实际启动时间限制任一滑动窗口内的发送量。"""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.starts: deque[float] = deque(
            maxlen=max(limit.maximum for limit in store.RATE_LIMITS.values())
        )
        self.scheduled_at = 0.0

    async def acquire(self, bot, mode, send_rate, target_id=None) -> float | None:
        period = store.RATE_LIMITS[mode].period_seconds
        spacing = period / send_rate
        async with self.lock:
            due = 0.0
            if self.starts:
                due = self.scheduled_at + spacing
                if len(self.starts) >= send_rate:
                    due = max(due, self.starts[-send_rate] + period)
                while (delay := due - time.perf_counter()) > 0:
                    await asyncio.sleep(delay)
            # 试发可指定列表外的目标，批量推送则在排队结束后复核权限。
            if target_id is not None and not await _still_eligible(bot, mode, target_id):
                return None
            now = time.perf_counter()
            # 高频发送时抵消定时器的小幅延迟，明显卡顿后从当前时刻重新排期。
            self.scheduled_at = due if spacing < 1 and now - due < spacing / 2 else now
            self.starts.append(now)
            return now


_push_locks = {mode: asyncio.Lock() for mode in _MODES}
_send_pacers = defaultdict(_SendPacer)
_job_tasks: dict[str, asyncio.Task | None] = {mode: None for mode in _MODES}
_job_status = {mode: _new_job_status(mode) for mode in _MODES}
_stopping_modes: set[str] = set()


def _mode_busy(mode, owner=None):
    task = _job_tasks[mode]
    return (
        mode in _stopping_modes
        or _push_locks[mode].locked()
        or (task is not None and not task.done() and task is not owner)
    )


def _busy_result(mode):
    label = "群聊" if mode == "group" else "私聊"
    return {"ok": False, "message": f"已有{label}推送任务进行中, 请稍后再试"}


def build_button_rows(buttons_cfg):
    """按钮配置 = 框架原生按钮行 [[{text, data/link, enter, ...}, ...], ...],
    原样透传给 build_keyboard; 兼容扁平 [{...}, ...] (视为单行); 空则 None。"""
    raw = buttons_cfg
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(raw, list) or not raw:
        return None
    rows = [r for r in raw if isinstance(r, list) and r]
    if rows:
        return rows
    flat = [b for b in raw if isinstance(b, dict)]
    return [flat] if flat else None


def _raw(data):
    """序列化发送接口的原始返回 (截断保存)"""
    try:
        s = json.dumps(data, ensure_ascii=False, default=str)
    except Exception:
        s = str(data)
    return s[:_RAW_MAX]


def _get_bot(appid=""):
    """按 appid 取 bot, 只有未指定账号时才使用第一个 bot。"""
    try:
        from core.bot.manager import _bot_manager_ref

        if not _bot_manager_ref:
            return None
        if appid:
            return _bot_manager_ref.get_bot(str(appid))
        return next(iter(_bot_manager_ref._bots.values()), None)
    except Exception:
        return None


def _bot_appid(bot):
    return str(getattr(bot, "appid", "") or "")


def _require_table(service, table, required):
    # query_data 在 SQL 错误时也返回空列表, 不能据此判断没有目标。
    columns = {row["name"] for row in service.query_data(f"PRAGMA table_info({table})")}
    if not set(required) <= columns:
        raise RuntimeError(f"{table} 数据库不可读或结构未升级, 请先完成框架数据库迁移")
    return columns


def _target_sql(service, mode):
    """面板统计和实际群发共用同一套目标过滤条件，兼容旧版单列好友表。"""
    if mode == "group":
        _require_table(
            service,
            "groups_users",
            ("group_id", "in_group", "allow_proactive_msg"),
        )
        return (
            "SELECT group_id AS target_id FROM groups_users "
            "WHERE allow_proactive_msg=1 AND in_group=1 AND group_id!=''"
        )
    columns = _require_table(service, "members", ("user_id",))
    condition = " AND allow_proactive_msg=1" if "allow_proactive_msg" in columns else ""
    return "SELECT user_id AS target_id FROM members WHERE user_id!=''" + condition


def get_targets(mode, appid=""):
    bot = _get_bot(appid)
    if bot is None:
        return []
    try:
        sql = _target_sql(bot.log_service, mode)
        rows = bot.log_service.query_data(
            sql + " UNION ALL SELECT '' ORDER BY target_id"
        )
        if not rows:
            raise RuntimeError("框架目标数据查询失败")
        return [str(row["target_id"]) for row in rows if row.get("target_id")]
    except Exception as e:
        label = "主动推送群" if mode == "group" else "私聊用户"
        raise RuntimeError(f"读取{label}失败: {e}") from e


def get_full_access_groups(appid=""):
    return get_targets("group", appid)


def get_private_users(appid=""):
    return get_targets("private", appid)


def get_target_counts(bot, mode):
    service = bot.log_service
    sql = _target_sql(service, mode)
    # 由当前机器人的框架连接提供实际路径，避免猜测日志目录或混用机器人。
    databases = service.query_data("PRAGMA database_list")
    path = next((db["file"] for db in databases if db["name"] == "main"), "")
    if not path:
        raise RuntimeError("无法读取当前机器人的目标数据库")
    return store.get_target_counts(_bot_appid(bot), mode, path, sql)


def list_bots():
    """枚举已配置的机器人 (appid + robot_qq), 供面板下拉选择"""
    try:
        from core.base.config import cfg as core_cfg

        out = []
        for b in core_cfg.get_bot_configs() or []:
            appid = str(b.get("appid") or "").strip()
            if appid:
                out.append({"appid": appid, "qq": str(b.get("robot_qq") or "").strip()})
        return out
    except Exception:
        return []


async def _send(bot, mode, target_id, content, buttons):
    if mode == "group":
        return await bot.sender.send_to_group(
            target_id, content, buttons=buttons, skip_suffix=True
        )
    return await bot.sender.send_to_user(
        target_id, content, buttons=buttons, skip_suffix=True
    )


async def _still_eligible(bot, mode, target_id):
    """限速队列可能持续很久，临发送前重新确认当前机器人的目标状态。"""
    if mode == "group":
        sql = "SELECT 1 FROM groups_users WHERE group_id=? AND in_group=1 AND allow_proactive_msg=1"
    else:
        allowed = getattr(bot.log_service, "can_push_to_friend", None)
        if allowed:
            return await allowed(target_id)
        sql = "SELECT 1 FROM members WHERE user_id=?"
    return bool(await bot.log_service.db_fetch_value(sql, (target_id,)))


async def send_to_test_target(mode, content, source="web"):
    """发送到当前模式配置的测试目标，测试发送不写入已推送记录。"""
    if mode not in _MODES:
        return False, "未知推送模式"
    cfg = await asyncio.to_thread(store.get_mode_config, mode)
    target_id = str(cfg.get("test_target") or "").strip()
    if not target_id:
        label = "测试群" if mode == "group" else "测试用户"
        return False, f"未设置{label}, 请先在面板保存"
    bot = _get_bot(cfg.get("push_appid", ""))
    if bot is None or not getattr(bot, "sender", None):
        return False, "没有可用的机器人"
    buttons = build_button_rows(cfg.get("buttons"))
    try:
        await _send_pacers[_bot_appid(bot), mode].acquire(bot, mode, cfg["send_rate"])
        ok, data, _payload = await _send(bot, mode, target_id, content, buttons)
    except Exception as e:
        ok, data = False, {"message": f"发送异常: {e}"}
    if ok:
        target_label = "测试群" if mode == "group" else "测试用户"
        return True, f"已发送到{target_label} {target_id}"
    msg = data.get("message", str(data)) if isinstance(data, dict) else str(data)
    return False, f"发送失败: {msg}"


def get_broadcast_status(mode="group"):
    job = _job_status[mode]
    started_at = job.get("_started_at", 0.0)
    finished_at = job.get("_finished_at", 0.0)
    elapsed = (
        max((finished_at or time.monotonic()) - started_at, 0.0) if started_at else 0.0
    )
    # N 次实际发送之间有 N-1 个间隔。跳过的目标和首条之前的准备时间不参与计算。
    span = job["_last_send_at"] - job["_first_send_at"]
    per_second = (job["_attempts"] - 1) / span if span > 0 else 0.0
    return {
        **{key: value for key, value in job.items() if not key.startswith("_")},
        "failed": [dict(item) for item in job.get("failed") or []],
        "error_stats": [dict(item) for item in job.get("error_stats") or []],
        "elapsed": round(elapsed, 1),
        "average_per_second": round(per_second, 2),
        "average_per_minute": round(per_second * 60, 2),
    }


def start_broadcast(mode, content, source="web", continue_only=False):
    if mode not in _MODES:
        return {"ok": False, "message": "未知推送模式"}
    if _mode_busy(mode):
        return _busy_result(mode)

    _job_status[mode] = _new_job_status(mode, queued=True)
    _job_tasks[mode] = asyncio.create_task(
        broadcast(mode, content, source=source, continue_only=continue_only),
        name=f"broadcast-{mode}",
    )
    return {"ok": True, "message": "推送任务已在后台启动"}


async def broadcast(
    mode,
    content,
    source="web",
    progress=None,
    continue_only=False,
    progress_every=20,
    failure=None,
):
    """群聊与私聊各自运行一个任务，指令和面板共享同模式的占用状态。"""
    if mode not in _MODES:
        return {"ok": False, "message": "未知推送模式"}
    task = asyncio.current_task()
    if _mode_busy(mode, owner=task):
        return _busy_result(mode)
    if _job_tasks[mode] is not task:
        _job_status[mode] = _new_job_status(mode, queued=True)
    _job_tasks[mode] = task
    job = _job_status[mode]

    error_counts: dict[tuple[str, str], int] = {}

    async def on_progress(done, total, ok_count, failed_count, skipped):
        job.update(
            {
                "state": "running",
                "total": total,
                "done": done,
                "success": ok_count,
                "failed_count": failed_count,
                "skipped": skipped,
            }
        )
        if progress and (done % callback_every == 0 or done == total):
            await progress(done, total, ok_count)

    async def on_failure(data):
        if isinstance(data, dict):
            code = str(data.get("err_code", data.get("code")) or "")
            message = str(data.get("message") or data)[:100]
        else:
            code = ""
            message = str(data)[:100]
        key = (code, message)
        if key not in error_counts and len(error_counts) >= _MAX_ERROR_TYPES:
            key = ("other", "其他错误")
        error_counts[key] = error_counts.get(key, 0) + 1
        job["error_stats"] = [
            {"code": item_code, "message": item_message, "count": count}
            for (item_code, item_message), count in sorted(
                error_counts.items(),
                key=lambda item: item[1],
                reverse=True,
            )
        ]
        if failure:
            await failure(data)

    try:
        callback_every = max(int(progress_every or 1), 1)
        result = await _broadcast(
            mode,
            content,
            source=source,
            progress=on_progress,
            continue_only=continue_only,
            progress_every=1,
            failure=on_failure,
        )
    except asyncio.CancelledError:
        job.update({"state": "cancelled", "message": "推送任务已取消"})
        raise
    except Exception as e:
        log.exception(f"{mode} 推送任务异常: {e}")
        result = {
            "ok": False,
            "message": f"推送异常: {e}",
            **{
                key: job[key]
                for key in ("total", "success", "failed_count", "skipped", "failed")
            },
        }
    finally:
        job["_finished_at"] = time.monotonic()
        if _job_tasks[mode] is task:
            _job_tasks[mode] = None

    job.update(
        {
            "state": "completed" if result.get("ok") else "failed",
            "total": result.get("total", 0),
            "done": result.get("total", 0) if result.get("ok") else job["done"],
            "success": result.get("success", 0),
            "failed_count": result.get("failed_count", 0),
            "skipped": result.get("skipped", 0),
            "failed": result.get("failed", []),
            "message": result.get("message", "推送结束"),
        }
    )
    return result


async def stop_broadcast(mode=None):
    modes = _MODES if mode is None else (mode,)
    if any(item not in _MODES for item in modes):
        raise ValueError("未知推送模式")
    _stopping_modes.update(modes)
    try:
        tasks = {item: _job_tasks[item] for item in modes}
        for task in tasks.values():
            if task is not None and not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(
            *(task for task in tasks.values() if task is not None),
            return_exceptions=True,
        )
        for item, task in tasks.items():
            if _job_tasks[item] is task:
                _job_tasks[item] = None
            # 未开始执行就被取消的后台任务也要结束 queued 状态。
            if _job_status[item]["state"] in ("queued", "running"):
                _job_status[item].update(
                    {
                        "state": "cancelled",
                        "message": "推送任务已取消",
                        "_finished_at": time.monotonic(),
                    }
                )
    finally:
        _stopping_modes.difference_update(modes)


async def _broadcast(
    mode,
    content,
    source="web",
    progress=None,
    continue_only=False,
    progress_every=20,
    failure=None,
):
    """向全部目标异步并发发送主动消息。

    progress: 内部回调，按处理数、目标数、成功数、失败数和跳过数更新任务。
    """
    if mode not in _MODES:
        return {"ok": False, "message": "未知推送模式"}
    push_lock = _push_locks[mode]
    if push_lock.locked():
        return _busy_result(mode)
    async with push_lock:
        cfg = await asyncio.to_thread(store.get_mode_config, mode)
        appid = cfg.get("push_appid", "")
        bot = _get_bot(appid)
        if bot is None or not getattr(bot, "sender", None):
            return {"ok": False, "message": "没有可用的机器人"}
        resolved_appid = _bot_appid(bot)
        try:
            targets = await asyncio.to_thread(get_targets, mode, resolved_appid)
        except RuntimeError as e:
            return {"ok": False, "message": str(e)}
        target_label = "可主动推送群" if mode == "group" else "私聊用户"
        if not targets:
            return {"ok": False, "message": f"暂无{target_label}记录"}
        skipped = 0
        if continue_only:
            sent = await asyncio.to_thread(
                store.get_sent_target_ids, resolved_appid, mode, targets
            )
            pending = [target_id for target_id in targets if target_id not in sent]
            skipped = len(targets) - len(pending)
            targets = pending
            if not targets:
                return {
                    "ok": True,
                    "message": f"没有待推送的{target_label}, 已推送记录共 {skipped} 条",
                    "total": 0,
                    "success": 0,
                    "failed_count": 0,
                    "skipped": skipped,
                    "failed": [],
                }
        send_rate = cfg["send_rate"]
        pacer = _send_pacers[resolved_appid, mode]
        # 容纳一秒内发出的请求，另留一个协程排队等候下一次发送。
        workers_needed = 1 + send_rate // store.RATE_LIMITS[mode].period_seconds
        progress_every = max(int(progress_every or 1), 1)
        buttons = build_button_rows(cfg.get("buttons"))
        ok_count = 0
        failed_count = 0
        failed: list[dict[str, str]] = []
        completed = 0
        fatal_error = ""
        target_iter = iter(targets)

        async def report_progress(*, advance=False):
            nonlocal completed
            if advance:
                completed += 1
                if completed % progress_every and completed != len(targets):
                    return
            if progress:
                with contextlib.suppress(Exception):
                    await progress(completed, len(targets), ok_count, failed_count, skipped)

        async def worker():
            nonlocal ok_count, failed_count, skipped, fatal_error
            while not fatal_error:
                target_id = next(target_iter, None)
                if target_id is None:
                    return
                try:
                    launched_at = await pacer.acquire(bot, mode, send_rate, target_id)
                    if fatal_error:
                        return
                    if launched_at is None:
                        # 排队期间退群、删除好友或关闭推送，未向平台发起请求。
                        skipped += 1
                        await report_progress(advance=True)
                        continue
                    job = _job_status[mode]
                    if not job["_attempts"]:
                        job["_first_send_at"] = launched_at
                    job["_last_send_at"] = launched_at
                    job["_attempts"] += 1
                    ok, data, _payload = await _send(
                        bot, mode, target_id, content, buttons
                    )
                except Exception as e:
                    ok, data = False, {"message": str(e)}
                if ok:
                    try:
                        await store.aadd_sent_target(
                            resolved_appid,
                            mode,
                            target_id,
                            content,
                            source,
                            _raw(data),
                        )
                    except Exception as e:
                        log.error(f"目标 {target_id} 已送达但写入推送记录失败: {e}")
                        fatal_error = (
                            f"目标 {target_id} 已送达但记录失败, 已停止后续推送"
                        )
                        return
                    ok_count += 1
                else:
                    failed_count += 1
                    msg = (
                        data.get("message", str(data))
                        if isinstance(data, dict)
                        else str(data)
                    )
                    # 目标清理由框架按请求路径和 err_code 统一完成。
                    # 失败不写入已送达记录，重新加好友后仍可继续推送。
                    if failure:
                        with contextlib.suppress(Exception):
                            await failure(data)
                    if len(failed) < 20:
                        failed.append(
                            {"target_id": target_id, "message": str(msg)[:100]}
                        )
                await report_progress(advance=True)

        await report_progress()
        workers = [
            asyncio.create_task(worker())
            for _ in range(min(workers_needed, len(targets)))
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            for task in workers:
                if not task.done() and not task.cancelling():
                    task.cancel()
            # 等待所有发送及正在提交的记录结束，再释放该模式或卸载数据库。
            await asyncio.gather(*workers, return_exceptions=True)
        if fatal_error:
            await report_progress()
            return {
                "ok": False,
                "message": fatal_error,
                "total": len(targets),
                "success": ok_count,
                "failed_count": failed_count,
                "skipped": skipped,
                "failed": failed[:20],
            }
        action = "继续推送" if continue_only else "全量推送"
        log.info(
            f"{target_label}{action}完成: 成功 {ok_count}, 失败 {failed_count}, 跳过 {skipped}"
        )
        return {
            "ok": True,
            "message": f"推送完成: 成功 {ok_count}, 失败 {failed_count}"
            + (f", 跳过 {skipped}" if skipped else ""),
            "total": len(targets),
            "success": ok_count,
            "failed_count": failed_count,
            "skipped": skipped,
            "failed": failed[:20],
        }
