from pathlib import Path
from plain_data_layer.runner.clean import run_clean
from plain_data_layer.runner.utils import read_json


def clean_batch(package_dir, batch_dir, clean_overrides=None):
    pkg = Path(package_dir)
    target = read_json(pkg / "target.json")
    return run_clean(pkg, target, Path(batch_dir), clean_overrides=clean_overrides)
