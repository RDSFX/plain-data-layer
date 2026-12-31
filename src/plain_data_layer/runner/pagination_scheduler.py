"""Pure-stdlib pagination decision engine (`scheduler_agent` / `pagination_decide`).

Ported and adapted from `docs/example/data-flow/0-dispatch/{scheduler_agent,page_scheduler}.py`
so that exported flow packages remain 100% pure Python stdlib with zero external dependencies.

Responsibilities:
- Decide serial vs wave-parallel pagination per channel using bounded historical evidence
  (up to MAX_RUNS=6 successful batches within MAX_ATTEMPTS=32 newest directories).
- Never make HTTP calls, never mutate node bindings, never invoke LLMs.
- Produce structured, auditable decision & actual-concurrency cards for `run.json` and UI.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from heapq import nlargest
from math import isfinite
from pathlib import Path
from statistics import median
from typing import Any

AGENT_ID = "scheduler_agent"
TASK_ID = "pagination_decide"
MAX_ATTEMPTS = 32
MAX_RUNS = 6
MAX_LOG_BYTES = 8 * 1024 * 1024


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e13 and isfinite(value)


def _valid_attempt(row: Any, nodes: tuple[str, ...]) -> bool:
    if not isinstance(row, dict) or row.get("status") != "ok":
        return False
    node_id = row.get("node_id")
    if node_id not in nodes:
        return False
    return (
        isinstance(row.get("task_id"), str)
        and isinstance(row.get("http_status"), int)
        and 200 <= row["http_status"] < 300
        and _is_num(row.get("start_ms"))
        and _is_num(row.get("end_ms"))
        and _is_num(row.get("duration_ms"))
        and row["start_ms"] <= row["end_ms"]
    )


def _infer_kind(event: dict[str, Any]) -> str:
    k = event.get("kind")
    if k in ("list", "detail"):
        return k
    tid = str(event.get("task_id") or "")
    if tid.startswith("D"):
        return "detail"
    return "list"


def _infer_channel(event: dict[str, Any]) -> str:
    ch = event.get("channel")
    if isinstance(ch, str) and ch.strip():
        return ch.strip()
    tid = str(event.get("task_id") or "")
    if tid.startswith("V") and "_" in tid:
        return tid.split("_", 1)[0]
    return "default"


def _span(events: list[dict[str, Any]]) -> float:
    return max(float(e["end_ms"]) for e in events) - min(float(e["start_ms"]) for e in events)


def load_batch_history(runs_dir: Path | None, source_id: str, nodes: tuple[str, ...]) -> list[list[dict[str, Any]]]:
    """Load up to MAX_RUNS successful batch attempt logs from the newest MAX_ATTEMPTS dirs."""
    if not runs_dir or len(nodes) < 2 or not runs_dir.is_dir():
        return []
    try:
        candidates = nlargest(
            MAX_ATTEMPTS,
            (p for p in runs_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
        )
    except OSError:
        return []

    history: list[list[dict[str, Any]]] = []
    seen_modes: set[bool] = set()
    for folder in candidates:
        try:
            run_file = folder / "run.json"
            att_file = folder / "attempts.jsonl"
            if not run_file.is_file() or not att_file.is_file():
                continue
            meta = json.loads(run_file.read_text(encoding="utf-8"))
            if (
                not isinstance(meta, dict)
                or meta.get("source_id") != source_id
                or meta.get("exit_code") != 0
                or meta.get("mode") == "replay"
            ):
                continue
            if att_file.stat().st_size > MAX_LOG_BYTES:
                continue
            events = [
                json.loads(line)
                for line in att_file.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            ]
        except (OSError, ValueError, RecursionError):
            continue

        ok_events = [e for e in events if _valid_attempt(e, nodes)]
        if not ok_events or len(ok_events) != len(events):
            continue
        first = min(ok_events, key=lambda e: float(e["start_ms"]))
        if first.get("node_id") != nodes[0]:
            continue
        pooled = any(e.get("node_id") != nodes[0] for e in ok_events)
        if len(history) < MAX_RUNS:
            history.append(ok_events)
            seen_modes.add(pooled)
        elif pooled not in seen_modes:
            history[-1] = ok_events
            break
        if len(history) == MAX_RUNS and len(seen_modes) == 2:
            break
    return history


class AttemptEvidence:
    """Index one completed batch's attempts for fast channel/workload comparison."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.stages: dict[tuple[str, bool], list[dict[str, Any]]] = {}
        active = "default"
        comparable = True
        for event in events:
            is_detail = _infer_kind(event) == "detail"
            if not is_detail:
                active = _infer_channel(event)
            if "end_ms" not in event or "start_ms" not in event:
                comparable = False
                continue
            self.stages.setdefault((active, is_detail), []).append(event)

        self.span = _span(events) if (comparable and events) else 0.0
        self.costs: dict[str, float] = defaultdict(float)
        for (name, is_detail), rows in self.stages.items():
            if not is_detail:
                rows.sort(key=lambda e: int(e.get("page_index") or 0))
            if rows:
                self.costs[name] += _span(rows)

    def pages(self, channel: str, count: int | None = None) -> list[dict[str, Any]]:
        rows = self.stages.get((channel, False), [])
        if not rows or count is None:
            return rows
        if any(e.get("page_index") is None for e in rows):
            return []
        first = int(rows[0]["page_index"])
        if len(rows) != count or any(int(e["page_index"]) != first + i for i, e in enumerate(rows)):
            return []
        return rows

    def shared_costs(self, channel: str) -> tuple[float, float, float]:
        details = self.stages.get((channel, True), [])
        other = sum(ms for name, ms in self.costs.items() if name != channel)
        if not details:
            return 0.0, 0.0, other
        gaps = [max(0.0, float(b["start_ms"]) - float(a["end_ms"])) for a, b in zip(details, details[1:])]
        cost = float(median(float(e["duration_ms"]) for e in details)) + (float(median(gaps)) if gaps else 0.0)
        list_len = len(self.pages(channel))
        denom = max(1, list_len + len(details))
        return len(details) / denom, cost, other

    def workload(self, channel: str) -> tuple[Any, ...]:
        return tuple(
            sorted(
                (
                    name,
                    is_detail,
                    e.get("page_index"),
                    e.get("node_id") if (is_detail or name != channel) else "",
                )
                for (name, is_detail), rows in self.stages.items()
                for e in rows
            )
        )


def _latency(event: dict[str, Any], size: float) -> float:
    duration = float(event["duration_ms"])
    prior = event.get("response_bytes")
    headers = event.get("headers_ms")
    if size and _is_num(prior) and prior and _is_num(headers) and float(headers) < duration:
        scale = min(2.0, max(0.5, size / float(prior)))
        return float(headers) + (duration - float(headers)) * scale
    return duration


def _wave_cost(waves: list[list[float]], gap_ms: float, first_ms: float) -> float:
    elapsed = first_ms
    last_launch = 0.0
    for wave in waves:
        if not wave:
            continue
        start = elapsed + gap_ms if len(wave) == 1 else max(elapsed, last_launch + gap_ms)
        elapsed = start + max(i * gap_ms + d for i, d in enumerate(wave))
        last_launch = start + (len(wave) - 1) * gap_ms
    return elapsed


def _predicted_waves(count: int, warm: list[float], initial: list[float]) -> list[list[float]]:
    waves = [list(initial)]
    width = max(1, len(warm))
    for offset in range(1 + width, count, width):
        waves.append(sorted(warm[: count - offset], reverse=True))
    return waves


def _recorded_waves(pages: list[dict[str, Any]], width: int, size: float) -> list[list[float]]:
    prior = pages[0].get("response_bytes")
    ratio = size / float(prior) if (size and _is_num(prior) and prior) else 1.0

    def dur(e: dict[str, Any]) -> float:
        b = e.get("response_bytes")
        return _latency(e, float(b) * ratio if _is_num(b) else 0.0)

    waves: list[list[float]] = []
    for offset in range(1, len(pages), max(1, width)):
        wave = sorted(pages[offset : offset + max(1, width)], key=lambda e: float(e["start_ms"]))
        waves.append([dur(e) for e in wave])
    return waves


def _matched_gain(groups: dict[tuple[Any, ...], tuple[list[float], list[float]]]) -> tuple[float | None, int, int]:
    for serial_spans, pool_spans in groups.values():
        if serial_spans and pool_spans:
            med_s = float(median(serial_spans))
            if med_s > 0:
                return 1.0 - float(median(pool_spans)) / med_s, len(serial_spans), len(pool_spans)
    return None, 0, 0


def estimate(
    history: list[Any],
    nodes: tuple[str, ...],
    channel: str,
    count: int | None,
    delay_sec: float,
    first: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Estimate serial vs staggered multi-node wave costs. Returns None on cold start."""
    if count is None or count < 3 or len(nodes) < 2 or not first:
        return None
    eff_nodes = nodes[: count - 1]
    samples: dict[str, list[dict[str, Any]]] = {n: [] for n in eff_nodes}
    cold: dict[str, list[dict[str, Any]]] = {n: [] for n in eff_nodes}
    shared: list[tuple[float, float, float]] = []
    solo: list[dict[str, Any]] = []
    groups: dict[tuple[Any, ...], tuple[list[float], list[float]]] = {}
    serial_runs: list[list[dict[str, Any]]] = []
    pool_runs: list[list[dict[str, Any]]] = []

    for run_ev in history:
        ev = run_ev if isinstance(run_ev, AttemptEvidence) else AttemptEvidence(run_ev)
        pages = ev.pages(channel)
        if not pages:
            continue
        shared.append(ev.shared_costs(channel))
        by_node: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in sorted(pages, key=lambda x: float(x["start_ms"])):
            by_node[str(e["node_id"])].append(e)
        pooled = any(n != eff_nodes[0] for n in by_node)
        if pooled:
            for n in eff_nodes:
                if reqs := by_node.get(n):
                    cold[n].append(reqs[0])
                    samples[n].extend(reqs[1:])
        else:
            solo.extend(by_node.get(eff_nodes[0], [])[1:])

        if not ev.pages(channel, count) or pages[0].get("node_id") != eff_nodes[0]:
            continue
        if pooled:
            if any(e.get("node_id") != eff_nodes[i % len(eff_nodes)] for i, e in enumerate(pages[1:])):
                continue
            pool_runs.append(pages)
        else:
            serial_runs.append(pages)
        if ev.span > 0:
            groups.setdefault(ev.workload(channel), ([], []))[int(pooled)].append(ev.span)

    for i, n in enumerate(eff_nodes):
        if len(samples[n]) >= 2 or (i == 0 and len(solo) >= 2 and cold[n]):
            continue
        if i and count - 1 <= len(eff_nodes) + i and len(cold[n]) >= 2:
            continue
        return None

    sizes = [
        float(e["response_bytes"])
        for grp in (solo, *samples.values())
        for e in grp
        if _is_num(e.get("response_bytes")) and float(e["response_bytes"]) > 0
    ]
    homepage_size = float(first.get("response_bytes") or 0)
    size = homepage_size or (float(median(sizes)) if sizes else 0.0)
    warm = [float(median(_latency(e, size) for e in (samples[n] or cold[n]))) for n in eff_nodes]
    initial = [warm[0]] + [
        float(median(_latency(e, size) for e in cold[n])) if cold[n] else warm[i]
        for i, n in enumerate(eff_nodes[1:], start=1)
    ]
    first_ms = float(first.get("duration_ms") or 0.0)
    gap_ms = 1000.0 * max(0.0, float(delay_sec))

    serial_times = [_wave_cost(_recorded_waves(p, 1, size), gap_ms, first_ms) for p in serial_runs]
    pool_times = [_wave_cost(_recorded_waves(p, len(eff_nodes), size), gap_ms, first_ms) for p in pool_runs]
    serial_warm = float(median(_latency(e, size) for e in solo)) if solo else warm[0]
    serial_ms = float(median(serial_times)) if serial_times else first_ms + (count - 1) * (serial_warm + gap_ms)
    parallel_ms = (
        float(median(pool_times))
        if pool_times
        else _wave_cost(_predicted_waves(count, warm, initial), gap_ms, first_ms)
    )

    share, cost, other_ms = (float(median(col)) for col in zip(*shared))
    denom_share = max(0.01, 1.0 - share)
    detail_ms = count * share / denom_share * cost if share > 0 else 0.0
    channel_gain = (serial_ms - parallel_ms) / max(1.0, serial_ms + detail_ms)
    model_gain = (serial_ms - parallel_ms) / max(1.0, serial_ms + detail_ms + other_ms)
    observed, serial_n, pool_n = _matched_gain(groups)
    gain = min(model_gain, observed) if observed is not None else model_gain
    required_gain = 0.10 + 0.10 * min(1.0, size / (1024 * 1024))

    return {
        "reason": "predicted_gain" if gain >= required_gain else "insufficient_gain",
        "history_runs": len(shared),
        "page_count": count,
        "response_bytes": int(size),
        "historical_bytes_median": int(median(sizes)) if sizes else None,
        "warm_ms": {n: round(v, 1) for n, v in zip(eff_nodes, warm) if samples[n]},
        "first_wave_ms": {n: round(v, 1) for n, v in zip(eff_nodes, initial)},
        "serial_replays": len(serial_times),
        "parallel_replays": len(pool_times),
        "serial_warm_ms": round(serial_warm, 1),
        "other_channels_ms": round(other_ms),
        "serial_source_ms": round(serial_ms + detail_ms + other_ms),
        "parallel_source_ms": round(parallel_ms + detail_ms + other_ms),
        "channel_gain": round(channel_gain, 4),
        "model_gain": round(model_gain, 4),
        "matched_serial_runs": serial_n,
        "matched_parallel_runs": pool_n,
        "observed_gain": round(observed, 4) if observed is not None else None,
        "detail_share": round(share, 4),
        "detail_ms": round(detail_ms),
        "serial_list_ms": round(serial_ms),
        "parallel_list_ms": round(parallel_ms),
        "predicted_gain": round(gain, 4),
        "required_gain": round(required_gain, 4),
    }


def compute_actual_metrics(
    list_attempts: list[dict[str, Any]],
    *,
    expected_total: int | None = None,
    unique_count: int | None = None,
    pages: int | None = None,
) -> dict[str, Any]:
    """Compute exact sweep-line peak concurrency & per-node counts from completed list attempts."""
    if not list_attempts:
        return {
            "mode": "unknown",
            "peak_concurrency": 0,
            "duration_ms": None,
            "pages": pages or 0,
            "tasks_by_node": {},
            "unique_count": unique_count,
            "expected_total": expected_total,
            "remaining_gap": None,
        }

    events: list[tuple[float, int]] = []
    by_node: dict[str, int] = {}
    timed: list[dict[str, Any]] = []
    for a in list_attempts:
        nid = str(a.get("node_id") or "local-direct")
        by_node[nid] = by_node.get(nid, 0) + 1
        if _is_num(a.get("start_ms")) and _is_num(a.get("end_ms")):
            s_ms = float(a["start_ms"])
            e_ms = max(s_ms, float(a["end_ms"]))
            events.append((s_ms, 1))
            events.append((e_ms, -1))
            timed.append(a)

    # Sort end events (-1) before start events (+1) at identical timestamps
    events.sort(key=lambda x: (x[0], x[1]))
    cur = 0
    peak = 0
    for _, delta in events:
        cur += delta
        if cur > peak:
            peak = cur

    duration_ms = round(_span(timed)) if timed else None
    gap = None
    if expected_total is not None and unique_count is not None:
        gap = max(0, int(expected_total) - int(unique_count))

    return {
        "mode": "parallel" if peak > 1 else "serial",
        "peak_concurrency": peak if timed else 1,
        "duration_ms": duration_ms,
        "pages": pages if pages is not None else len(list_attempts),
        "tasks_by_node": dict(sorted(by_node.items())),
        "unique_count": unique_count,
        "expected_total": expected_total,
        "remaining_gap": gap,
    }


@dataclass(frozen=True)
class Decision:
    reason: str
    window_size: int = 1
    forecast: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "agent_id": AGENT_ID,
            "task_id": TASK_ID,
            "mode": "parallel" if self.window_size > 1 else "serial",
            "reason": self.reason,
            "window_size": self.window_size,
        }
        if self.forecast is not None:
            data["estimate"] = self.forecast
        return data


class PaginationScheduler:
    """One deterministic scheduler instance per collection run."""

    def __init__(
        self,
        source_id: str,
        runs_dir: Path | None,
        nodes: tuple[str, ...],
        scheduling: dict[str, Any] | None = None,
        *,
        independent: bool = True,
    ) -> None:
        cfg = scheduling if isinstance(scheduling, dict) else {}
        self.source_id = source_id
        self.runs_dir = runs_dir
        self.nodes = tuple(nodes) if nodes else ("local-direct",)
        self.independent = bool(independent)
        self.explicit_minimum = "min_parallel_pages" in cfg and cfg["min_parallel_pages"] is not None
        raw_min = cfg.get("min_parallel_pages")
        if raw_min is not None:
            val = int(raw_min)
            if val < 1:
                raise ValueError("min_parallel_pages must be a positive integer")
            self.minimum = val
        else:
            self.minimum = 16 if len(self.nodes) >= 3 else 3
        self.decisions: dict[str, Decision] = {}
        self._intervals: dict[str, float] = {}
        self._actuals: dict[str, dict[str, Any]] = {}
        self._history_cache: list[list[dict[str, Any]]] | None = None

    @property
    def history(self) -> list[list[dict[str, Any]]]:
        if self._history_cache is None:
            self._history_cache = load_batch_history(self.runs_dir, self.source_id, self.nodes)
        return self._history_cache

    def decide(
        self,
        channel: str,
        count: int | None,
        *,
        first: dict[str, Any] | None = None,
        delay_sec: float = 0.0,
        dependent: bool = False,
        observe_only: bool = False,
    ) -> Decision:
        if dependent:
            dec = Decision("dependent")
        elif observe_only:
            dec = Decision("observe_only")
        elif not self.independent:
            dec = Decision("serial_only")
        elif count == 1:
            dec = Decision("single_page")
        elif len(self.nodes) < 2:
            dec = Decision("single_route")
        elif count is None:
            dec = Decision("unknown_range")
        elif count < self.minimum and (self.explicit_minimum or count < 3):
            dec = Decision("below_threshold")
        elif count < 3:
            dec = Decision("short_range")
        else:
            dec = self._compare(channel, count, first, delay_sec)
        self.decisions[channel] = dec
        self._intervals[channel] = float(delay_sec or 0.0)
        return dec

    def _compare(
        self,
        channel: str,
        count: int,
        first: dict[str, Any] | None,
        delay_sec: float,
    ) -> Decision:
        prediction = estimate(self.history, self.nodes, channel, count, delay_sec, first)
        width = max(2, min(len(self.nodes), count - 1))
        if prediction is None:
            if count < self.minimum:
                return Decision("below_threshold")
            return Decision("parallel", width)
        reason = prediction["reason"]
        return Decision(reason, width if reason == "predicted_gain" else 1, prediction)

    def record_actual(self, channel: str, actual: dict[str, Any]) -> None:
        self._actuals[channel] = actual

    def result(
        self,
        run_id: str | None = None,
        *,
        collection_status: str | None = None,
        collection_ms: int | None = None,
        record_count: int | None = None,
        details: int | None = None,
    ) -> dict[str, Any]:
        rows = []
        for name, dec in self.decisions.items():
            row: dict[str, Any] = {
                "channel": name,
                **dec.public(),
                "min_parallel_pages": self.minimum,
                "delay_sec": self._intervals.get(name, 0.0),
                "node_pool": list(self.nodes),
            }
            if name in self._actuals:
                row["actual"] = self._actuals[name]
            rows.append(row)
        parallel = sum(1 for r in rows if r["mode"] == "parallel")
        out: dict[str, Any] = {
            "agent_id": AGENT_ID,
            "task_id": TASK_ID,
            "source_id": self.source_id,
            "run_id": run_id,
            "status": "ok",
            "summary": f"本轮 {len(rows)} 个渠道，{len(rows) - parallel} 个串行，{parallel} 个并发。",
            "min_parallel_pages": self.minimum,
            "node_pool": list(self.nodes),
            "decisions": rows,
        }
        if collection_status is not None:
            out["collection_status"] = collection_status
        if collection_ms is not None:
            out["collection_ms"] = collection_ms
        if record_count is not None:
            out["record_count"] = record_count
        if details is not None:
            out["details"] = details
        return out


def preview_source_pagination(
    source_id: str,
    site_cfg: dict[str, Any],
    dispatch_cfg: dict[str, Any],
    target: dict[str, Any],
    runs_dir: Path | None,
    nodes: list[str] | tuple[str, ...],
    scheduling: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only forecast based on latest completed batch. Never makes HTTP requests."""
    pag = site_cfg.get("pagination") or {}
    pag_mode = str(pag.get("mode") or "cursor")
    collection_mode = str(site_cfg.get("collection_mode") or "")
    scope_mode = str((target.get("scope") or {}).get("mode") or "snapshot")
    has_csrf = bool(site_cfg.get("csrf_handshake"))
    independent = pag_mode in ("page", "offset_auto") and collection_mode != "mokahr_cdp" and scope_mode != "window"
    eff_sched = dict(scheduling or site_cfg.get("pagination_scheduling") or {})
    delay_sec = float(eff_sched.get("request_delay_sec") or site_cfg.get("request_delay_sec") or 0.0)
    node_tuple = tuple(nodes) if nodes else ("local-direct",)

    sched = PaginationScheduler(source_id, runs_dir, node_tuple, eff_sched, independent=independent)

    # Locate latest completed batch to extract observed page count & first-page timing
    latest_pages: dict[str, int] = {}
    latest_first: dict[str, dict[str, Any]] = {}
    if runs_dir and runs_dir.is_dir():
        try:
            dirs = nlargest(MAX_ATTEMPTS, (p for p in runs_dir.iterdir() if p.is_dir()), key=lambda p: p.name)
            for folder in dirs:
                rf = folder / "run.json"
                qf = folder / "quality.json"
                af = folder / "attempts.jsonl"
                if not (rf.is_file() and af.is_file()):
                    continue
                meta = json.loads(rf.read_text(encoding="utf-8"))
                if meta.get("source_id") != source_id or meta.get("exit_code") != 0:
                    continue
                qual = json.loads(qf.read_text(encoding="utf-8")) if qf.is_file() else {}
                atts = [
                    json.loads(ln)
                    for ln in af.read_text(encoding="utf-8", errors="replace").splitlines()
                    if ln.strip()
                ]
                list_atts = [a for a in atts if a.get("status") == "ok" and _infer_kind(a) == "list"]
                by_ch: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for a in list_atts:
                    by_ch[_infer_channel(a)].append(a)
                for ch, rows in by_ch.items():
                    latest_pages[ch] = len(rows)
                    rows.sort(key=lambda x: int(x.get("page_index") or 0))
                    latest_first[ch] = rows[0]
                if not latest_pages and qual.get("completed_pages"):
                    latest_pages["default"] = int(qual["completed_pages"])
                break
        except Exception:
            pass

    if not latest_pages:
        variants = site_cfg.get("list_variants")
        if isinstance(variants, list) and variants:
            for vi in range(len(variants)):
                latest_pages[f"V{vi + 1}"] = None  # type: ignore[assignment]
        elif pag_mode == "page":
            pages = pag.get("pages") or []
            latest_pages["default"] = len(pages) if pages else None  # type: ignore[assignment]
        else:
            latest_pages["default"] = None  # type: ignore[assignment]

    for ch, cnt in latest_pages.items():
        sched.decide(
            ch,
            cnt,
            first=latest_first.get(ch),
            delay_sec=delay_sec,
            dependent=has_csrf or pag_mode == "cursor" or collection_mode == "mokahr_cdp",
        )
    return sched.result()
