"""M04 console authentication and response boundaries."""

import re
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch

import pytest

from plain_data_layer.platform.server import create_server

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("host", ["", "0.0.0.0", "192.0.2.1", "example.test"])
def test_explicit_public_listener_still_accepts_optional_token(tmp_path, host):
    # Check the chosen bind address without opening any external listener.
    with patch("plain_data_layer.platform.server.ThreadingHTTPServer") as listener:
        create_server(ROOT, host=host, port=0, data_dir=tmp_path, enable_pg=False, auth_token="  ")
        assert listener.call_args.args[0] == (host, 0)


def test_public_cli_warns_without_token(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT))
    from scripts import start_server

    monkeypatch.delenv("PDL_API_TOKEN", raising=False)
    monkeypatch.setattr("sys.argv", ["start_server.py", "--host", "0.0.0.0", "--no-pg"])
    with patch.object(start_server, "create_server") as factory:
        server = Mock()
        service = Mock()
        service.get_db_status.return_value = {"connected": False, "backend": "json"}
        factory.return_value = server, service
        start_server.main()
        server.serve_forever.assert_called_once()
    assert "[SECURITY WARNING]" in capsys.readouterr().out


def test_security_headers_and_token_isolation(tmp_path, capsys):
    token = "dummy-console-token"
    server, _ = create_server(ROOT, port=0, data_dir=tmp_path, enable_pg=False, auth_token=token)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(method, path, headers, expected):
        client = HTTPConnection(*server.server_address, timeout=5)
        try:
            client.request(method, path, headers=headers)
            response = client.getresponse()
            assert response.status == expected
            assert token.encode("utf-8") not in response.read()
            assert token not in str(response.headers)
            assert "script-src 'self'" in response.headers["Content-Security-Policy"].split("; ")
            assert response.headers["Referrer-Policy"] == "no-referrer"
            assert response.headers["X-Content-Type-Options"] == "nosniff"
        finally:
            client.close()

    try:
        request("GET", "/", {}, 200)
        request("DELETE", "/api/schedules/missing", {}, 401)
        request("POST", "/api/health", {}, 401)
        request("GET", f"/api/state?token={token}", {}, 401)
        request("GET", "/api/state", {"X-API-Token": "é"}, 401)
        bearer = {"Authorization": "Bearer " + token}
        request("GET", "/api/state", bearer, 200)
        with patch("plain_data_layer.platform.server.dispatch_route", side_effect=RuntimeError(token)):
            request("GET", "/api/state", bearer, 500)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err

def test_console_uses_external_scripts_and_delegated_events():
    web = ROOT / "src/plain_data_layer/platform/web"
    markup = "\n".join((web / name).read_text(encoding="utf-8") for name in ("index.html", "ui.js", "app.js"))
    assert not re.search(r"\son[a-z]+\s*=", markup, re.I)
    assert not re.search(r"<script(?!\s+src=)", markup, re.I)
    assert 'localStorage.setItem("pdl-api-token"' not in markup
    assert 'localStorage.getItem("pdl-api-token"' not in markup
