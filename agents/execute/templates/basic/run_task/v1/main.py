from plain_data_layer.runner.collect import _http_fetch


def run_task(url: str, headers=None, timeout_sec: float = 10.0):
    return _http_fetch(url, headers=headers, timeout_sec=timeout_sec)
