from pathlib import Path
from plain_data_layer.runner.inspect import run_inspect
from plain_data_layer.runner.utils import read_json


def inspect_batch(package_dir, batch_dir, baseline_dir=None):
    pkg = Path(package_dir)
    bdir = Path(batch_dir)
    target = read_json(pkg / "target.json")
    old_q = read_json(bdir / "quality.json") if (bdir / "quality.json").exists() else {}
    return run_inspect(
        pkg,
        target,
        bdir,
        collect_summary={"completed": old_q.get("exit_code", 0) != 3, "declared_total": old_q.get("declared_total"), "completed_pages": old_q.get("completed_pages")},
        clean_summary={"keyword_hits": old_q.get("keyword_hits", [])},
        baseline_dir=Path(baseline_dir) if baseline_dir else None,
    )
