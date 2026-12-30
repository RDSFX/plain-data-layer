from __future__ import annotations
from typing import Any

MOKA_OBSERVER_INIT_SCRIPT = """
(() => {
  window.__MOKA_LIST_BATCHES__ = [];
  window.__MOKA_DETAILS__ = {};
  const _origParse = JSON.parse;
  JSON.parse = function(text, reviver) {
    const res = _origParse.call(this, text, reviver);
    try {
      if (res && res.code === 0 && res.data && typeof res.data === 'object') {
        if (res.data.jobStats && Array.isArray(res.data.jobs)) {
          window.__MOKA_LIST_BATCHES__.push({ total: res.data.jobStats.total, jobs: res.data.jobs });
        } else if (res.data.id && typeof res.data.jobDescription === 'string') {
          window.__MOKA_DETAILS__[res.data.id] = res.data;
        }
      }
    } catch (e) {}
    return res;
  };
})();
""".strip()


def extract_mokahr_batches(captured_batches: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate & deduplicate two observed MokaHR SPA list batches."""
    if not captured_batches:
        return {"ok": False, "issue": "no_batches_captured", "ready_for_build": False}
    b1 = captured_batches[0]
    ids1 = [str(j.get("id") or "") for j in b1.get("jobs", []) if j.get("id")]
    total = b1.get("total")
    ids2: list[str] = []
    dup_page = False
    if len(captured_batches) >= 2:
        b2 = captured_batches[1]
        ids2 = [str(j.get("id") or "") for j in b2.get("jobs", []) if j.get("id")]
        if ids2 and not [i for i in ids2 if i not in set(ids1)]:
            dup_page = True
    return {
        "ok": not dup_page and bool(ids1),
        "issue": "duplicate_first_page" if dup_page else None,
        "ready_for_build": not dup_page and bool(ids1),
        "runtime_level": "L3",
        "required_capabilities": ["http", "headed_cdp"],
        "declared_total": total,
        "first_ids": ids1,
        "second_ids": ids2,
        "unique_ids": list(dict.fromkeys(ids1 + ids2)),
    }
