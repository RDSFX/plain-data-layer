from plain_data_layer.runner.diagnostics import classify_http_response


def classify_response(http_status: int | None, body: str = "", content_type: str = "") -> dict:
    return classify_http_response(http_status, body=body, content_type=content_type)
