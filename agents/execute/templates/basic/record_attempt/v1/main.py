from plain_data_layer.runner.utils import append_jsonl, redact_url


def record_attempt(attempts_file, attempt: dict):
    rec = dict(attempt)
    if "url" in rec:
        rec["url"] = redact_url(rec["url"])
    append_jsonl(attempts_file, rec)
    return rec
