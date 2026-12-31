"""Five-field Cron expression parser (UTC+8) and lightweight background scheduler (A6)."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import logging
import re
import threading
from typing import Any, Callable

logger = logging.getLogger(__name__)

BEIJING = timezone(timedelta(hours=8))
MONTHS = dict(zip("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), range(1, 13)))
DAYS = dict(zip("SUN MON TUE WED THU FRI SAT".split(), range(7)))


class ScheduleError(ValueError):
    """Invalid Cron expression."""


def _field(text: str, low: int, high: int, label: str, names: dict[str, int] | None = None) -> list[int]:
    def number(token: str) -> int:
        if names and token in names:
            return names[token]
        if not re.fullmatch(r"[0-9]{1,3}", token) or not low <= int(token) <= high:
            raise ScheduleError(f"Cron 的{label}字段须在 {low} 到 {high} 之间。")
        return int(token)

    values: set[int] = set()
    for part in text.upper().split(","):
        base, slash, step = part.partition("/")
        if slash and (not re.fullmatch(r"[0-9]{1,3}", step) or int(step) == 0):
            raise ScheduleError(f"Cron 的{label}步长须为正整数。")
        if base == "*":
            start, end = low, high
        else:
            left, dash, right = base.partition("-")
            start = number(left)
            end = number(right) if dash else (high if slash else start)
        if end < start:
            raise ScheduleError(f"Cron 的{label}范围顺序有误。")
        values.update(range(start, end + 1, int(step) if slash else 1))
    return sorted(values)


@lru_cache(maxsize=128)
def _parse(expr: str) -> tuple[list[int], list[int], list[int], list[int], set[int], bool]:
    fields = expr.split()
    if len(fields) != 5:
        raise ScheduleError("Cron 需要五个字段，依次为分、时、日、月、星期。")
    minute, hour, day, month, weekday = fields
    return (
        _field(minute, 0, 59, "分钟"),
        _field(hour, 0, 23, "小时"),
        _field(day, 1, 31, "日"),
        _field(month, 1, 12, "月", MONTHS),
        {d % 7 for d in _field(weekday, 0, 7, "星期", DAYS)},
        not day.startswith("*") and not weekday.startswith("*"),
    )


def next_cron(expr: str, after: datetime | None = None) -> datetime:
    if not isinstance(expr, str) or len(expr) > 160:
        raise ScheduleError("Cron 表达式须为 160 字符以内的文本。")
    minutes, hours, days, months, weekdays, either = _parse(expr)
    local = (after or datetime.now(BEIJING)).astimezone(BEIJING)
    date = local.date()
    for _ in range(366 * 8 + 1):
        if date.month in months:
            dom, dow = date.day in days, date.isoweekday() % 7 in weekdays
            matches = (dom or dow) if either else (dom and dow)
            if matches:
                for h in hours:
                    if date == local.date() and h < local.hour:
                        continue
                    for m in minutes:
                        if date != local.date() or (h, m) > (local.hour, local.minute):
                            return datetime(date.year, date.month, date.day, h, m, tzinfo=BEIJING)
        date += timedelta(days=1)
    raise ScheduleError("Cron 没有可执行的日期，请检查日和月。")


class CronScheduler:
    """Lightweight daemon thread ticking enabled schedules and invoking runner only (never Agents)."""

    def __init__(
        self,
        get_schedules: Callable[[], list[dict[str, Any]]],
        on_trigger: Callable[[dict[str, Any]], None],
        poll_sec: float = 20.0,
        *,
        max_workers: int = 4,
    ) -> None:
        self._get_schedules = get_schedules
        self._on_trigger = on_trigger
        self._poll_sec = poll_sec
        self._max_workers = max(1, int(max_workers))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._running_ids: set[str] = set()
        self._executor: ThreadPoolExecutor | None = None
        self._thread: threading.Thread | None = None

    def _ensure_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="cron-worker",
                )
            return self._executor

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._ensure_executor()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="cron-scheduler")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=False)

    def _run_one(self, sched_id: str, sched: dict[str, Any]) -> None:
        try:
            self._on_trigger(sched)
        except Exception:
            logger.warning("Cron trigger failed for schedule_id=%s", sched_id, exc_info=True)
        finally:
            if sched_id:
                with self._lock:
                    self._running_ids.discard(sched_id)

    def tick_once(self, now: datetime | None = None) -> list[Future[Any]]:
        current = now or datetime.now(BEIJING)
        executor = self._ensure_executor()
        futures: list[Future[Any]] = []
        for sched in self._get_schedules():
            if not sched.get("enabled"):
                continue
            due_str = sched.get("next_run_at")
            if not due_str:
                continue
            try:
                due = datetime.fromisoformat(due_str)
            except ValueError:
                continue
            if due <= current:
                sched_id = str(sched.get("schedule_id") or "")
                with self._lock:
                    if sched_id and sched_id in self._running_ids:
                        logger.debug("Schedule %s still running; skipping overlapping trigger", sched_id)
                        continue
                    if sched_id:
                        self._running_ids.add(sched_id)
                futures.append(executor.submit(self._run_one, sched_id, dict(sched)))
        return futures

    def _loop(self) -> None:
        while not self._stop.wait(self._poll_sec):
            try:
                self.tick_once()
            except Exception:
                logger.warning("Cron scheduler loop error", exc_info=True)
