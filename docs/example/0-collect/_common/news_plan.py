"""Shared state for a serial news window. Only the dispatcher executes requests."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import timedelta
import json
from pathlib import Path
import time
from typing import Callable
from urllib.parse import urlencode

from dispatch_runtime import ConnectionFailed, PageRequests, RawBatch, RequestTask, SessionPlan, Timeout, load_spec
from dataflow.snapshots import allow_raw_history
from raw_io import DispatchStopped, STOP_STATUSES, load_existing_envelopes, make_news_envelope, now_cn, raw_archive_stamp


@dataclass
class PageStats:
    new: int = 0
    duplicates: int = 0
    cutoff: bool = False
    missing_id: bool = False


def numeric_id(item, field="id"):
    value = str(item.get(field) or "")
    return int(value) if value.isdigit() else 0


def positive_pages(value):
    if isinstance(value, str):
        value = int(value)
    if type(value) is not int or value < 1:
        raise ValueError("max_pages must be a positive integer")
    return value


def check_news_access(body):
    """Explicit application-level denial is terminal, even for optional details."""
    if isinstance(body, dict):
        for key in ("code", "status"):
            code = str(body.get(key, "")).strip()
            if code.isdecimal() and len(code) == 3 and int(code) in STOP_STATUSES:
                raise DispatchStopped(f"News API rejected request ({key}={code})")


def news_rejected(body):
    if not isinstance(body, dict):
        return True
    code = str(body.get("code", "")).strip().lower()
    return bool(body.get("success") is False or body.get("error")
                or code in {"error", "fail", "failed", "-1"}
                or (len(code) == 3 and code.isdecimal() and 400 <= int(code) < 600))


def list_document(response, *, allow_array=False):
    """Check the original API response before a source projects its list fields."""
    status = getattr(response, "status_code", 200)
    if status != 200:
        raise DispatchStopped(f"News list HTTP {status}", status)
    try:
        body = response.json()
    except ValueError as exc:
        raise DispatchStopped("Invalid news list JSON") from exc
    if allow_array and isinstance(body, list):
        return {"data": body}
    check_news_access(body)
    if news_rejected(body):
        raise DispatchStopped("Invalid or rejected news list response")
    return body


def require_rows(rows):
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise DispatchStopped("Invalid news list payload")
    return rows


class NewsPlan:
    def __init__(self, spec_path: Path, raw_dir: Path, run_id, max_pages, lookback_days,
                 incremental_merge, *, date_of: Callable, stop_on_seen_page=None,
                 strategy="api_static_headless", url_key="api_url", load_archive=load_existing_envelopes):
        self.started = time.perf_counter()
        self.spec = spec = load_spec(spec_path)
        self.source_id = spec["source_id"]
        self.domain = spec.get("domain", "news")
        self.strategy = spec.get("strategy", strategy)
        self.url = spec[url_key]
        self.headers = dict(spec.get("headers") or {})
        self.timeout = int(spec.get("timeout", 20))
        self.max_pages = positive_pages(spec.get("max_pages", 10) if max_pages is None else max_pages)
        if self.domain != "news":
            raise ValueError("NewsPlan requires a news source")
        mode = spec.get("incremental_merge", True) if incremental_merge is None else incremental_merge
        self.merge = allow_raw_history({"incremental_merge": mode}, self.domain)
        self.early_stop = bool(spec.get("stop_on_seen_page", True) if stop_on_seen_page is None else stop_on_seen_page)

        now = now_cn()
        self.run_id = run_id or now.strftime("%Y%m%dT%H%M%S")
        self.collected_at = now.isoformat(timespec="seconds")
        self.date_of = date_of
        self.cutoff = (now - timedelta(days=lookback_days)).date().isoformat() if lookback_days else ""
        self.raw_dir = raw_dir
        self.archive_stamp = raw_archive_stamp(raw_dir) if self.merge else None
        self.archive = load_archive(raw_dir / "latest.jsonl") if self.merge else {}
        if self.merge and raw_archive_stamp(raw_dir) != self.archive_stamp:
            raise DispatchStopped("Raw archive changed while loading incremental base")
        self.fresh = {}
        self.errors = []
        self.session = SessionPlan()
        self.window = PageRequests(None)
        self.pages_fetched = 0
        self.stop_reason = "reached_max_pages"
        self.delay_range = self.next_page_delay = None

    def pages(self, default_delay=None, delay_min_ms=None, delay_max_ms=None):
        """Provide the source's delay once per new page. Dispatch owns the wait."""
        if default_delay:
            lo, hi = default_delay
            lo = int(self.spec.get("request_delay_min_ms", lo) if delay_min_ms is None else delay_min_ms)
            hi = int(self.spec.get("request_delay_max_ms", hi) if delay_max_ms is None else delay_max_ms)
            bounds = (max(0, lo), max(0, lo, hi))
            self.delay_range = [lo, max(lo, hi)]
        else:
            delay = max(0, float(self.spec.get("request_delay_ms", 800)))
            bounds = (delay, delay)
        for page in range(1, self.max_pages + 1):
            self.next_page_delay = bounds if page > 1 else None
            self.pages_fetched = page
            yield page

    def list_request(self, params=None, *, url=None):
        delay, self.next_page_delay = self.next_page_delay, None
        return RequestTask("GET", url or self.url, page_index=self.pages_fetched, session=self.session,
                           params=params, headers=self.headers, timeout=self.timeout, page_delay_ms=delay)

    def add_page(self, rows, endpoint, *, envelope=make_news_envelope, id_field="id", **meta):
        """Observe the live page before filtering. The first copy in this run wins."""
        def stable_id(item):
            return str(item.get(id_field) or "").strip()

        self.window.observe(self.pages_fetched, rows, stable_id)
        stats = PageStats()
        for index, item in enumerate(rows):
            if self.cutoff:
                date = self.date_of(item)
                if date and date < self.cutoff:
                    stats.cutoff = True
                    continue
            iid = stable_id(item)
            if not iid:
                stats.missing_id = True
                continue
            if iid not in self.archive:
                stats.new += 1
            if iid in self.fresh:
                stats.duplicates += 1
                continue
            self.fresh[iid] = envelope(
                source_id=self.source_id, domain=self.domain, run_id=self.run_id,
                collected_at=self.collected_at, strategy=self.strategy, endpoint=endpoint,
                item=item, page_index=self.pages_fetched, item_index=index, id_field=id_field,
            )
            self.fresh[iid]["meta"].update(meta)
        return stats

    def should_stop(self, stats, *, end=False):
        if stats.cutoff:
            self.stop_reason = "reached_cutoff_date"
        elif end:
            self.stop_reason = "end_of_feed"
        elif self.early_stop and self.archive and not stats.new and not stats.missing_id:
            self.stop_reason = "all_seen_incremental_stop"
        else:
            return False
        return True

    def json_pages(self, page_size, *, query, filters, envelope=make_news_envelope, allow_array=False, total_field=None):
        """GET pages with fixed parameters and either a page number or an offset."""
        total = None
        for page in self.pages():
            params = query(page)
            endpoint = f"{self.url}?{urlencode(params)}"
            params.update(filters)
            for attempt in range(3):
                try:
                    response = yield self.list_request(params)
                    status = getattr(response, "status_code", None)
                    if status in STOP_STATUSES:
                        raise DispatchStopped(f"page {page}: HTTP {status}", status)
                    response.raise_for_status()
                    break
                except (DispatchStopped, Timeout, ConnectionFailed):
                    raise
                except Exception as exc:
                    if attempt == 2:
                        raise DispatchStopped(f"News list page {page} failed") from exc
                    time.sleep(0.5 * (attempt + 1))

            try:
                body = list_document(response, allow_array=allow_array)
                items = require_rows(body.get("data"))
                if total is None and total_field and body.get(total_field) is not None:
                    total = int(body[total_field])
            except (ValueError, TypeError, OverflowError) as exc:
                raise DispatchStopped(f"Invalid news list on page {page}") from exc
            stats = self.add_page(items, endpoint, envelope=envelope)
            if not items or self.should_stop(stats, end=len(items) < page_size):
                break
            if total is not None and page * page_size >= total:
                break
        return total

    def ordered(self, key):
        merged = self.archive | self.fresh
        return sorted(merged.values(), key=lambda env: key(env.get("payload") or {}), reverse=True)

    def finish(self, ordered, **extra):
        """Keep historical row lineage. Counts and date range describe the merged archive."""
        dates = [date for env in ordered if (date := self.date_of(env.get("payload") or {}))]
        meta = {
            "source_id": self.source_id,
            "domain": self.domain,
            "run_id": self.run_id,
            "collected_at": self.collected_at,
            "strategy": self.strategy,
            "endpoint": self.url,
            "pages_fetched": self.pages_fetched,
            "max_pages_configured": self.max_pages,
            "fresh_fetched_count": len(self.fresh),
            "merged_from_archive": len(ordered) - len(self.fresh),
            "existing_before_count": len(self.archive),
            "record_count": len(ordered),
            "date_range": {"min": min(dates, default=""), "max": max(dates, default="")},
            **extra,
            "incremental_merge": self.merge,
            "errors": self.errors,
            "duration_ms": int((time.perf_counter() - self.started) * 1000),
        }
        if self.delay_range is not None:
            meta.update(stop_reason=self.stop_reason, delay_ms_range=self.delay_range)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        yield RawBatch(self.raw_dir, self.run_id, ordered, meta, expected_archive=self.archive_stamp)
        return meta


def news_parser(description, *, page_size=None, jitter=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--max-pages", type=positive_pages, help="Override the maximum number of pages to fetch")
    if page_size:
        parser.add_argument("--page-size", type=int, help=page_size)
    parser.add_argument("--lookback-days", type=int, help="Stop fetching once items are older than N days")
    if jitter:
        parser.add_argument("--full-window", dest="stop_on_seen_page", action="store_false", default=None,
                            help="Disable incremental early-stop on already-seen pages")
        parser.add_argument("--delay-min-ms", type=int, help="Override min random delay between pages (ms)")
        parser.add_argument("--delay-max-ms", type=int, help="Override max random delay between pages (ms)")
    parser.add_argument("--no-merge", dest="incremental_merge", action="store_false", default=None,
                        help="Do not merge with previously archived latest.jsonl")
    return parser


def run_cli(parser, collect):
    result = collect(**vars(parser.parse_args()))
    print(json.dumps(result, ensure_ascii=False, indent=2))
