"""Shared recruitment plan operations. The dispatcher owns transport and publication."""
from __future__ import annotations

import argparse
import html
import json
import re
from pathlib import Path
import time
from typing import NamedTuple

from dispatch_runtime import PageRequests, RawBatch, RequestTask, load_spec, subplan
from raw_io import make_envelope, now_cn

_FLAT = object()


def job_cli(description, collect, *args, allow_run_id=False):
    """Parse overrides only. Each source defines what zero budget means."""
    parser = argparse.ArgumentParser(description=description)
    if allow_run_id:
        parser.add_argument("--run-id")
    parser.add_argument("--detail-budget", type=int,
                        help=None if allow_run_id else "Override detail fetch budget per run (0=all)")
    options = vars(parser.parse_args())
    options["detail_budget_override"] = options.pop("detail_budget")
    print(json.dumps(collect(*args, **options), ensure_ascii=False, indent=2))


def html_lines(raw: str, *, separate_tags=False) -> str:
    """Preserve inline text boundaries according to the source's HTML convention."""
    breaks = r"<br\s*/?>|</(?:p|div|li|tr|h[1-6])>" if separate_tags else r"<br\s*/?>|</(?:p|div|li|tr)>"
    text = re.sub(r"<[^>]+>", " " if separate_tags else "", re.sub(breaks, "\n", raw, flags=re.I))
    lines = html.unescape(text).replace("\xa0", " ").splitlines()
    return "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in lines if line.strip())


def page_options(config: dict, *, size: int, limit: int, delay: float = 0.15) -> tuple[int, int, float]:
    """Resolve a channel's page size, page cap and delay without changing the shared spec."""
    return (
        int(config.get("page_size", size)),
        int(config.get("max_pages", limit)),
        float(config.get("request_delay_sec", delay)),
    )


class Job(NamedTuple):
    item: dict
    page: int
    review: bool


class JobPages(PageRequests):
    """One independent channel with a verified, fixed page size."""

    def collect(self, decode, job_id, page_size, max_pages, *, start=1):
        """Decode each reply into (rows, total, page count). Only the first sets the bounds."""
        jobs: dict[str, Job] = {}
        self.page_count = self.duplicate_count = self.missing_id_count = 0
        for index in self.indices(start, max_pages, page_size=page_size):
            response = yield from self.fetch(index, self.last_page)
            response.raise_for_status()
            items, reported, page_count = decode(response.json(), index)
            last, total = self.last_page, self.total
            if index == start and not self.reviewing:
                total = int(reported) if reported is not None else None
                if page_count is not None:
                    last = start + int(page_count) - 1
                elif total is not None:
                    last = start + (total + page_size - 1) // page_size - 1
            if self.reviewing and page_count is not None and start + int(page_count) - 1 != last:
                self.fail(f"{self.channel}: page count changed during review")
            if items is None and last == start - 1:
                items = []
            if not isinstance(items, list):
                self.fail(f"{self.channel}: missing list on page {index}")
            self.check_page(index, items, page_size, last, total=total)
            self.page_count += int(not self.reviewing)
            items = self.observe(index, items, job_id, total=reported if total is not None else None,
                                 last_page=last)
            for item in items:
                uid = job_id(item)
                if not uid:
                    self.missing_id_count += 1
                elif uid in jobs:
                    self.duplicate_count += 1
                else:
                    jobs[uid] = Job(item, index, self.reviewing)
        return jobs


class JobPlan:
    """One source run. Reuse the same identity for every envelope and the final RawBatch."""

    def __init__(self, spec_path: Path, base_dir: Path, run_id: str | None, raw_dir: Path | None = None):
        self.started = time.perf_counter()
        self.spec = load_spec(spec_path)
        self.source_id = self.spec["source_id"]
        self.api = self.spec["api"]
        self.strategy = self.spec["strategy"]
        self.endpoint = self.api.get("list_endpoint", self.api.get("social_list_endpoint"))
        self.base_dir = base_dir
        self.raw_dir = raw_dir or base_dir / ".data" / "0-raw" / self.source_id
        now = now_cn()
        self.run_id = run_id or now.strftime("%Y%m%dT%H%M%S")
        self.collected_at = now.isoformat(timespec="seconds")
        self.envelopes = []

    def add(self, item_id, payload, **meta):
        self.envelopes.append(make_envelope(
            source_id=self.source_id, item_id=item_id, payload=payload, run_id=self.run_id,
            collected_at=self.collected_at, meta=meta,
        ))

    def ranked(self, uid, item, *, detail=_FLAT, **meta):
        """Omitted detail means a flat payload. Explicit None records an unfilled detail."""
        payload = item
        if detail is not _FLAT:
            payload = {"list": item, "detail": detail}
            meta["has_detail"] = detail is not None
        meta.setdefault("endpoint", self.endpoint)
        self.add(uid, payload, strategy=self.strategy, rank=len(self.envelopes) + 1, **meta)

    def add_ranked_jobs(self, jobs, details=None, **shared):
        """Use first-seen portal metadata, distinguishing flat from unfilled detail."""
        for uid, (item, meta) in jobs.items():
            detail = _FLAT if details is None else details.get(uid)
            self.ranked(uid, item, detail=detail, **shared, **meta)

    @subplan
    def detail_json(self, method, session, headers, *, params=None, json=None):
        """Reuse the list session and defer business-code checks to the source."""
        response = yield RequestTask(method, self.api["detail_endpoint"], session=session, kind="detail",
                                     headers=headers, params=params, json=json, timeout=15)
        response.raise_for_status()
        return response.json()

    def detail_options(self, budget, *, delay=0.15):
        """Keep explicit zero overrides. The detail cache applies its own budget semantics."""
        cfg = self.api.get("detail_enrichment") or {}
        return {
            "budget_per_run": int(budget if budget is not None else cfg.get("budget_per_run", 50)),
            "delay_sec": float(cfg.get("request_delay_sec", delay)),
            "enabled": bool(cfg.get("enabled", True)),
        }

    def enrich(self, cache, jobs, job_id, version, fetch_detail, budget, *, metadata=None, **options):
        """Standard list-plus-detail channels keep their own cache key, version and fetch callback."""
        details, stats, errors = cache.enrich_items(
            list_items=[job.item for job in jobs.values()],
            get_id=job_id,
            get_version=version,
            fetch_detail=fetch_detail,
            collected_at=self.collected_at,
            **self.detail_options(budget),
            **options,
        )
        for uid, job in jobs.items():
            self.ranked(uid, job.item, detail=details.get(uid), **(metadata or {}))
        return stats, errors[:20]

    def enrich_channel(self, cache, items, key, version, fetch, *, budget, delay):
        """Bank channels have independent budgets. Zero disables new requests."""
        return cache.enrich_items(list_items=items, get_id=key, get_version=version,
                                  fetch_detail=fetch, collected_at=self.collected_at,
                                  budget_per_run=budget, delay_sec=delay, enabled=budget > 0)

    def finish(self, pages_fetched, api_reported_count, *, errors=None, attachments=None, **extra):
        run_file = self.raw_dir / f"{self.run_id}.jsonl"
        meta = {
            "source_id": self.source_id,
            "run_id": self.run_id,
            "collected_at": self.collected_at,
            "strategy": self.strategy,
            "endpoint": self.endpoint,
            "pages_fetched": pages_fetched,
            "api_reported_count": api_reported_count,
            "collected_count": len(self.envelopes),
            "duration_ms": int((time.perf_counter() - self.started) * 1000),
            "errors": errors or [],
            "raw_file": run_file.relative_to(self.base_dir).as_posix(),
            **extra,
        }
        yield RawBatch(self.raw_dir, self.run_id, self.envelopes, meta, attachments or {})
        return meta
