from pathlib import Path


def save_response(raw_dir: str | Path, filename: str, text: str) -> str:
    p = Path(raw_dir) / filename
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return f"raw/{filename}"
