from plain_data_layer.runner.utils import read_dotted_path


def map_field(payload: dict, path: str) -> dict:
    found, val = read_dotted_path(payload, path)
    return {"found": found, "value": val}
