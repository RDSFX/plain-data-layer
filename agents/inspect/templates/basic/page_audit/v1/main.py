from __future__ import annotations
from collections import Counter
from typing import Any, Callable


class PageAudit:
    def __init__(self, channel: str = "default") -> None:
        self.channel = channel
        self.seen: dict[str, int] = {}
        self.duplicates: Counter[int] = Counter()
        self.events: list[dict[str, Any]] = []
        self.total: int | None = None
        self.first_page: int | None = None
        self.last_page: int | None = None
        self.total_changed: bool = False
        self.reviewing: bool = False

    def observe(self, index: int, rows: list[dict[str, Any]], key: Callable[[dict[str, Any]], Any], *, total: int | None = None, last_page: int | None = None) -> list[dict[str, Any]]:
        if total is not None and total < 0:
            raise ValueError("Negative pagination total")
        if not self.events:
            self.first_page = index
            self.last_page = last_page
            self.total = total
        elif total is not None and self.total is not None and total != self.total:
            self.total_changed = True
        ids, fresh = [], []
        missing = 0
        for row in rows:
            val = key(row)
            uid = str(val).strip() if val is not None else ""
            ids.append(uid)
            if not uid:
                missing += 1
            elif uid in self.seen:
                if not self.reviewing:
                    self.duplicates.update((index, self.seen[uid]))
            else:
                self.seen[uid] = index
                fresh.append(row)
        self.events.append({
            "channel": self.channel,
            "page_index": index,
            "review": self.reviewing,
            "returned": len(rows),
            "new_ids": len(fresh),
            "duplicates": len(ids) - len(fresh) - missing,
            "missing_ids": missing,
        })
        return fresh if self.reviewing else rows

    def review_candidates(self) -> list[int]:
        if self.first_page is None or self.last_page is None:
            return []
        seeds = [p for p, _ in self.duplicates.most_common()]
        seeds.extend(e["page_index"] for e in self.events if e["missing_ids"])
        return list(dict.fromkeys(
            i + d for d in (0, -1, 1) for i in seeds if self.first_page <= i + d <= self.last_page
        ))

    def summary(self) -> dict[str, Any]:
        gap = max(0, self.total - len(self.seen)) if self.total is not None else None
        return {
            "channel": self.channel,
            "declared_total": self.total,
            "unique_ids": len(self.seen),
            "remaining_gap": gap,
            "total_changed": self.total_changed,
            "duplicate_pages": dict(self.duplicates),
            "review_candidates": self.review_candidates(),
        }
