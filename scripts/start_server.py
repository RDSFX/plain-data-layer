"""Start the plain-data-layer platform HTTP server and Web Console."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from plain_data_layer.platform.server import create_server
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package, build_demo_news_package


def main() -> None:
    parser = argparse.ArgumentParser(description="Start plain-data-layer platform server")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default 8765)")
    parser.add_argument("--auth-token", default=os.environ.get("PDL_API_TOKEN"), help="Optional API bearer token (or set PDL_API_TOKEN env var)")
    parser.add_argument("--with-mock", action="store_true", help="Also start built-in fixture mock server & register sample sources")
    parser.add_argument("--pg-dsn", default=None, help="Override PostgreSQL DSN (e.g. postgresql://user:pass@host:5432/db)")
    parser.add_argument("--no-pg", action="store_true", help="Disable PostgreSQL backend and use local JSON fallback only")
    args = parser.parse_args()

    mock_srv = None
    mock_url = None
    if args.with_mock:
        mock_srv = FixtureMockServer()
        mock_url = mock_srv.start()
        print(f"Fixture mock server listening on {mock_url}")

    srv, service = create_server(
        ROOT,
        host=args.host,
        port=args.port,
        default_mock_base_url=mock_url,
        pg_dsn=args.pg_dsn,
        enable_pg=False if args.no_pg else None,
        auth_token=args.auth_token,
    )
    has_auth = bool((args.auth_token or "").strip())
    if args.host not in ("127.0.0.1", "localhost", "::1") and not has_auth:
        print(
            f"[SECURITY WARNING] Server bound to non-loopback address {args.host}:{args.port} "
            "without --auth-token / PDL_API_TOKEN!"
        )
    elif has_auth:
        print("API token authentication enabled for REST endpoints.")
    db_st = service.get_db_status()
    if db_st.get("connected"):
        print(f"PostgreSQL connected ({db_st.get('dsn_source')}, v{db_st.get('server_version')}, {db_st.get('latency_ms')}ms)")
    else:
        print(f"Storage: {db_st['backend']} ({db_st.get('last_error') or db_st.get('dsn_source')})")

    # Only seed demo fixture packages when explicitly running with --with-mock
    if args.with_mock and not db_st["read_only"] and not service.store.read().get("sources"):
        from plain_data_layer.runner.packager import verify_package_manifest
        jobs_pkg = ROOT / "packages" / "samples" / "demo_jobs_v1"
        news_pkg = ROOT / "packages" / "samples" / "demo_news_v1"
        if not (jobs_pkg / "manifest.json").exists() or not verify_package_manifest(jobs_pkg)["valid"]:
            build_demo_jobs_package(jobs_pkg, base_url=mock_url or "http://127.0.0.1:18765")
        if not (news_pkg / "manifest.json").exists() or not verify_package_manifest(news_pkg)["valid"]:
            build_demo_news_package(news_pkg, base_url=mock_url or "http://127.0.0.1:18765")
        service.register_package_version(jobs_pkg, trusted_sample=True, activate=True, note="Initial B1 jobs sample")
        service.register_package_version(news_pkg, trusted_sample=True, activate=True, note="Initial B4 news sample")

    service.scheduler.start()
    service.singbox.reload(service.list_nodes())

    print(f"plain-data-layer console running at http://{args.host}:{args.port}/")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        service.scheduler.stop()
        service.singbox.stop()
        srv.shutdown()
        if mock_srv:
            mock_srv.stop()


if __name__ == "__main__":
    main()
