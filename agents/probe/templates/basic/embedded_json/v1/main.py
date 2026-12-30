from __future__ import annotations
from typing import Any
from plain_data_layer.runner.utils import extract_embedded_json


def embedded_json(html_text: str, selector: str) -> Any:
    return extract_embedded_json(html_text, selector)
