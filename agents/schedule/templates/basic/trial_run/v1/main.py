from pathlib import Path
from plain_data_layer.runner import run
from plain_data_layer.runner.utils import read_json


def trial_run(package_dir, config: dict, output_dir):
    res = run(package_dir, config, output_dir, mode="trial")
    q = read_json(Path(res["batch_dir"]) / "quality.json")
    return {
        "run_id": res["run_id"],
        "exit_code": res["exit_code"],
        "duration_ms": res["duration_ms"],
        "ids": q["ids"],
        "missing": q["missing"],
        "failed_tasks": q["failed_tasks"],
        "attempts": q["attempts"],
        "recovered_timeouts": q["recovered_timeouts"],
        "batch_dir": res["batch_dir"],
    }
