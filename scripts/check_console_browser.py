"""Run with python scripts/check_console_browser.py after installing Playwright and Chromium."""

import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Route, sync_playwright

WEB = Path(__file__).resolve().parents[1] / "src/plain_data_layer/platform/web"
IDENTIFIER = """O'Reilly"\\<&雪🌱>"""
CSP = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'"


def main() -> None:
    provenance = []
    errors = []

    def serve(route: Route) -> None:
        url = urlsplit(route.request.url)
        assert url.netloc == "console.test"
        assert "test-token" not in route.request.url
        if url.path == "/":
            route.fulfill(
                body=(WEB / "index.html").read_text(encoding="utf-8"),
                content_type="text/html; charset=utf-8",
                headers={"Content-Security-Policy": CSP},
            )
        elif url.path.startswith("/assets/"):
            route.fulfill(path=WEB / Path(url.path).name)
        elif url.path == "/api/db/sync":
            assert route.request.post_data_json == {"dry_run": True}
            route.fulfill(json={"preview": {"diff": {"sources": [IDENTIFIER]}}})
        elif url.path.endswith("/records"):
            route.fulfill(json={"items": [{"record_id": IDENTIFIER}], "total": 1, "page": 1, "page_size": 5})
        elif url.path.endswith("/provenance"):
            provenance.append(parse_qs(url.query)["record_id"])
            assert route.request.headers["authorization"] == "Bearer test-token"
            route.fulfill(json={"record": {"raw_refs": [IDENTIFIER]}})
        else:
            route.fulfill(json={})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("PDL_TEST_BROWSER"))
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", serve)
        page.add_init_script("""localStorage.setItem("pdl-api-token", "legacy");
            window.violations = [];
            document.addEventListener("securitypolicyviolation", e => violations.push(e.violatedDirective));""")
        page.goto("http://console.test/", wait_until="networkidle")
        assert page.evaluate("df.getApiToken()") == ""
        page.evaluate("df.setApiToken('test-token')")
        assert page.evaluate("localStorage.getItem('pdl-api-token')") is None
        assert page.evaluate("""async () => {
            try { await df.api("https://other.test/api/"); } catch (e) { return e.message; }
        }""") == "无效的 API 地址"
        page.evaluate("""async id => {
          selectedBatchId = id;
          await loadBatchRecordsPage(1);
          stateCache = {domains: [{domain: id, name: id, sources: [{source_id: id}]}]};
          renderPipelines(stateCache);
        }""", IDENTIFIER)
        assert page.locator("#insRecordsBody code").text_content() == IDENTIFIER
        page.locator("#insRecordsBody button").dispatch_event("click")
        page.wait_for_function("id => df.el('provRecordPill').textContent === id", arg=IDENTIFIER)
        assert provenance == [[IDENTIFIER]]
        assert page.locator(".pipe-name code").text_content() == IDENTIFIER
        page.locator(".pipe-name").click()
        assert IDENTIFIER in page.locator("#pipeDrawer h3").text_content()
        page.locator("#pipeDrawer .df-close").click()
        assert not page.locator("#pipeDrawer").is_visible()
        page.evaluate("""() => {
            dbCache = {read_only: true, backend: "json_read_only"};
            updateRailPgBadge(dbCache);
            renderServicesView();
        }""")
        assert "只读" in page.locator("#railPgText").text_content()
        assert "只读" in page.locator("#svcDbBackendBadge").text_content()
        page.locator('[data-click="previewLocalToPg"]').first.dispatch_event("click")
        assert json.loads(page.locator("#migrationPreview pre").text_content()) == {"sources": [IDENTIFIER]}
        assert page.evaluate("""() => [...document.querySelectorAll('*')].every(
            el => el.getAttributeNames().every(k => !k.startsWith('on')))""")
        assert not page.evaluate("window.violations")
        assert not errors, errors
        browser.close()
    print("Console browser checks passed")


if __name__ == "__main__":
    main()
