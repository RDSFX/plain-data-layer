"""Parse JS stack traces captured from CDP JSON.parse / WebCrypto decrypt hooks."""
from __future__ import annotations

import re
from typing import Any


def parse_stack_caller(stack_text: str) -> dict[str, Any] | None:
    for ln in (stack_text or "").splitlines():
        m = re.search(r"(https?://[^\s\)]+):(\d+):(\d+)", ln)
        if m:
            return {
                "script_url": m.group(1),
                "line": int(m.group(2)),
                "column": int(m.group(3)),
                "raw_frame": ln.strip(),
            }
    return None
