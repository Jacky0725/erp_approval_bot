from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright


def test_log_highlighting_preserves_text_and_links_reject_active_schemes():
    source = (Path(__file__).resolve().parents[1] / "src/static/dashboard.js").read_text(encoding="utf-8")
    # Exercise the actual shipped helpers in a DOM, not a Python translation.
    helpers = source[source.index("    function safe("):source.index("    function displayTime(")]
    helpers += source[source.index("    function escapeHtml("):source.index("    function tableEmptyHtml(")]
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_content('<div id="log" style="overflow-wrap:anywhere"></div>')
            page.add_script_tag(content=helpers)
            line = 'amp lt quot <img src=x onerror="window.injected=true"> & "test" [a.b]'
            for width in (1280, 390):
                page.set_viewport_size({"width": width, "height": 840})
                for keyword in ("amp", "lt", "quot", "<", "&", "[a.b]", ""):
                    page.evaluate("([line,keyword]) => document.querySelector('#log').innerHTML = highlightLogText(line,keyword)", [line, keyword])
                    assert page.locator("#log").text_content() == line
                    assert page.locator("#log img").count() == 0
                    assert page.locator("#log mark").count() == (1 if keyword else 0)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            for url in ("javascript:alert(1)", "data:text/html,test", "file:///C:/secret", "/relative", "not a url"):
                assert page.evaluate("url => safeSourceUrl(url)", url) == ""
            assert page.evaluate("safeSourceUrl('https://example.test/sds')") == "https://example.test/sds"
            assert not errors
        finally:
            browser.close()
