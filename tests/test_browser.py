"""Real-browser tests with public-name fixtures and a test-only DNS seam."""

import asyncio
import os
import shutil
import struct
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import BrowserType, async_playwright

from page_archiver.capture import browser_executable, capture, session_cookies
from page_archiver.config import Settings
from page_archiver.network import public_addresses


CHROME = (
    os.environ.get("PAGE_ARCHIVER_BROWSER_EXECUTABLE")
    or shutil.which("chromium")
    or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
)
pytestmark = pytest.mark.skipif(not Path(CHROME).exists(), reason="installed Chromium required")


@asynccontextmanager
async def fixture_server(
    monkeypatch,
    page,
    status=200,
    resource_status=200,
    *,
    secure=False,
    data_delay=0,
    resource_delay=0,
    require_identification=False,
    require_cookie=None,
):
    requests = []

    async def handle(reader, writer):
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            requests.append(raw)
            path = raw.split(b" ")[1].decode()
            if path == "/":
                mime, body = "text/html", page
            elif path == "/article":
                await asyncio.sleep(data_delay)
                mime, body = "text/plain", "Late article body"
            elif path == "/style.css":
                mime, body = (
                    "text/css",
                    "body { background: rgb(20, 40, 80); color: white; min-height: 1200px } h1 { font-size: 48px } @media (min-width: 1400px) { #columns { display: flex } #columns > div { width: 50% } }",
                )
            elif path == "/image.svg":
                await asyncio.sleep(resource_delay)
                mime, body = (
                    "image/svg+xml",
                    '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="120"><rect width="240" height="120" fill="orange"/></svg>',
                )
            else:
                mime, body = "text/plain", "unexpected"
            response_status = status if path == "/" else resource_status
            if require_identification and path == "/image.svg" and b"PageArchiver/" not in raw:
                response_status = 403
            if require_cookie and require_cookie not in raw:
                if path == "/":
                    body = "<title>Sign in</title><p>Please sign in</p><input type=password>"
                else:
                    response_status = 403
            data = body.encode()
            writer.write(
                f"HTTP/1.1 {response_status} Fixture\r\nContent-Type: {mime}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    # Pin only the fixture hostname. All other requests use real production policy.
    monkeypatch.setattr(
        "page_archiver.network.public_addresses",
        lambda host, port: (
            ["127.0.0.1"] if host == "fixture.example" else public_addresses(host, port)
        ),
    )
    if secure:
        launch = BrowserType.launch

        async def secure_fixture(browser_type, **kwargs):
            # Trusted Types requires a secure context. Trust only this test origin;
            # production capture never relaxes transport or page policy.
            kwargs["args"] = [
                *kwargs.get("args", []),
                f"--unsafely-treat-insecure-origin-as-secure=http://fixture.example:{port}",
            ]
            return await launch(browser_type, **kwargs)

        monkeypatch.setattr(BrowserType, "launch", secure_fixture)
    try:
        yield f"http://fixture.example:{port}/", requests
    finally:
        server.close()
        server.close_clients()
        await server.wait_closed()


def test_real_browser_embeds_assets_and_reopens_offline(tmp_path, monkeypatch):
    async def scenario():
        page = '<!doctype html><title>Archive fixture</title><link rel="stylesheet" href="/style.css"><section id="columns"><div><style>#columns { outline: 3px solid red }</style><h1>Saved fixture</h1></div><div><form><input name="append"><input name="prepend"></form><img src="/image.svg"></div></section><noscript><img src="http://127.0.0.1:9/pixel"></noscript><script>document.body.dataset.loaded = "yes";</script>'
        settings = Settings(browser_executable=CHROME, capture_timeout=60)
        async with fixture_server(monkeypatch, page) as (url, requests):
            result = await capture(url, tmp_path / "result", settings)
        assert result.status == "succeeded", result
        html = Path(result.html.path).read_text()
        assert "data:image/svg+xml" in html
        assert "background:" in html
        assert "<script" not in html
        assert all(
            b"Authorization:" not in request and b"Cookie:" not in request for request in requests
        )
        png = Path(result.png.path).read_bytes()
        width, height = struct.unpack(">II", png[16:24])
        assert width == 1440 and height >= 1200
        async with async_playwright() as driver:
            browser = await driver.chromium.launch(
                executable_path=browser_executable(settings), chromium_sandbox=True
            )
            try:
                context = await browser.new_context(
                    offline=True,
                    java_script_enabled=False,
                    viewport={"width": 1440, "height": 1000},
                )
                page = await context.new_page()
                await page.goto(Path(result.html.path).as_uri())
                assert await page.locator("h1").inner_text() == "Saved fixture"
                assert (
                    await page.locator("#columns").evaluate("e => getComputedStyle(e).outlineWidth")
                    == "3px"
                )
                assert (
                    await page.locator("#columns").evaluate("e => getComputedStyle(e).display")
                    == "flex"
                )
                assert await page.locator("img").evaluate("(img) => img.naturalWidth") == 240
                assert (
                    await page.locator("body").evaluate(
                        "(body) => getComputedStyle(body).backgroundColor"
                    )
                    == "rgb(20, 40, 80)"
                )
            finally:
                await browser.close()

    asyncio.run(scenario())


def test_browser_redirect_to_loopback_never_reaches_target(tmp_path, monkeypatch):
    async def scenario():
        hits = []

        async def private(reader, writer):
            hits.append(True)
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(private, "127.0.0.1", 0)
        private_port = server.sockets[0].getsockname()[1]
        try:
            page = f'<title>Redirect</title><body>Redirecting<script>location.href="http://127.0.0.1:{private_port}/"</script>'
            async with fixture_server(monkeypatch, page) as (url, _):
                result = await capture(
                    url,
                    tmp_path / "result",
                    Settings(browser_executable=CHROME, capture_timeout=15),
                )
            assert result.status != "succeeded"
            assert hits == []
            assert not (tmp_path / "result").exists()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


def test_real_bot_wall_is_classified_without_artifacts(tmp_path, monkeypatch):
    async def scenario():
        async with fixture_server(
            monkeypatch, "<title>Robot Check</title><body>Enter the characters you see"
        ) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "blocked"
        assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


def test_browser_subresources_and_websockets_cannot_bypass_proxy(tmp_path, monkeypatch):
    async def scenario():
        hits = []

        async def private(reader, writer):
            hits.append(True)
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(private, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            page = f'<title>Boundary fixture</title><body>Public content<img src="http://127.0.0.1:{port}/"><script>new WebSocket("ws://127.0.0.1:{port}/"); fetch("http://localhost:{port}/").catch(()=>{{}});</script>'
            async with fixture_server(monkeypatch, page) as (url, _):
                await capture(
                    url,
                    tmp_path / "result",
                    Settings(browser_executable=CHROME, capture_timeout=15),
                )
            assert hits == []
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "page,status,resource_status,expected",
    [
        ("<title>Fixture</title><body>Truncated article", 206, 200, "partial"),
        ('<title>Fixture</title><body>Article<img src="/image.svg">', 200, 206, "partial"),
        (
            '<title>Fixture</title><body>Loading product details...<script>fetch("http://127.0.0.1:9/data").catch(()=>{});</script>',
            200,
            200,
            "partial",
        ),
        (
            '<title>Fixture</title><body><main aria-busy="true">Article</main><script>fetch("/data").catch(()=>{});</script>',
            200,
            500,
            "partial",
        ),
        (
            '<title>Sign in</title><body>Sign in to continue<form><input type="email"><button>Continue</button></form>',
            200,
            200,
            "login_required",
        ),
        (
            "<title>Sign in</title><body>Sign in to continue<button>Continue with your provider</button>",
            200,
            200,
            "login_required",
        ),
    ],
)
def test_partial_pages_and_login_gates_never_publish(
    tmp_path, monkeypatch, page, status, resource_status, expected
):
    async def scenario():
        async with fixture_server(monkeypatch, page, status, resource_status) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == expected
        assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


def test_complete_page_with_failed_background_request_records_warning(tmp_path, monkeypatch):
    async def scenario():
        page = '<title>Article</title><body><main><h1>Complete article</h1><p>The article content is available.</p></main><script>fetch("/metrics").catch(()=>{});</script>'
        async with fixture_server(monkeypatch, page, resource_status=500) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        assert result.page_request_failures == 1
        assert "Complete article" in Path(result.html.path).read_text()

    asyncio.run(scenario())


def test_capture_strict_csp_without_enabling_site_inline_scripts(tmp_path, monkeypatch):
    async def scenario():
        page = """<!doctype html><meta http-equiv="Content-Security-Policy" content="script-src 'none'"><title>CSP fixture</title><body><h1>Public article</h1><script>document.querySelector('h1').textContent='Unwanted inline script';</script>"""
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        assert "Public article" in Path(result.html.path).read_text()
        assert "Unwanted inline script" not in Path(result.html.path).read_text()

    asyncio.run(scenario())


def test_unused_styles_do_not_make_complete_article_partial(tmp_path, monkeypatch):
    async def scenario():
        page = "<title>Article</title><style>.absent-signup-alert { background-image: url(/missing.svg) } h1 { color: rgb(10, 20, 30) }</style><body><h1>Complete public article</h1>"
        async with fixture_server(monkeypatch, page, resource_status=404) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        html = Path(result.html.path).read_text()
        assert "Complete public article" in html
        assert "missing.svg" not in html
        async with async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=CHROME)
            try:
                context = await browser.new_context(offline=True, java_script_enabled=False)
                saved = await context.new_page()
                await saved.goto(Path(result.html.path).as_uri())
                assert (
                    await saved.locator("h1").evaluate("e => getComputedStyle(e).color")
                    == "rgb(10, 20, 30)"
                )
            finally:
                await browser.close()

    asyncio.run(scenario())


def test_missing_visible_image_still_rejects_capture(tmp_path, monkeypatch):
    async def scenario():
        page = '<title>Article</title><body><h1>Public article</h1><img src="/missing.svg">'
        async with fixture_server(monkeypatch, page, resource_status=404) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "partial"
        assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


def test_article_discussing_captchas_is_not_a_bot_wall(tmp_path, monkeypatch):
    async def scenario():
        page = (
            "<title>Repository: CAPTCHA testing library</title><body><h1>Documentation</h1>"
            + "<p>Detailed documentation about browser testing.</p>" * 100
        )
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result

    asyncio.run(scenario())


def test_delayed_article_content_is_allowed_to_render(tmp_path, monkeypatch):
    async def scenario():
        page = '<title>Article</title><body><script>setTimeout(() => document.body.insertAdjacentHTML("beforeend", "<h1>Loaded article</h1>"), 500)</script>'
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        assert "Loaded article" in Path(result.html.path).read_text()

    asyncio.run(scenario())


def test_pending_article_request_finishes_before_snapshot(tmp_path, monkeypatch):
    async def scenario():
        page = '<title>Article</title><body><nav>Navigation</nav><main></main><script>fetch("/article").then(response => response.text()).then(text => document.querySelector("main").textContent = text);</script>'
        async with fixture_server(monkeypatch, page, data_delay=2) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        assert "Late article body" in Path(result.html.path).read_text()

    asyncio.run(scenario())


def test_background_long_poll_does_not_prevent_complete_capture(tmp_path, monkeypatch):
    async def scenario():
        page = '<title>Article</title><body><h1>Complete article</h1><script>fetch("/article").catch(() => {});</script>'
        async with fixture_server(monkeypatch, page, data_delay=30) as (url, _):
            result = await capture(
                url, tmp_path / "result", Settings(browser_executable=CHROME, capture_timeout=10)
            )
        assert result.status == "succeeded", result
        assert "Complete article" in Path(result.html.path).read_text()

    asyncio.run(scenario())


def test_trusted_types_site_captures_without_relaxing_site_policy(tmp_path, monkeypatch):
    async def scenario():
        page = """<!doctype html><meta http-equiv="Content-Security-Policy" content="require-trusted-types-for 'script'; trusted-types 'none'; script-src 'nonce-fixture'"><title>Article</title><body><p id="nested"></p><img src="/image.svg"><script nonce="fixture">setTimeout(() => { const heading = document.createElement('h1'); heading.textContent = 'Protected article'; heading.dataset.secure = String(window.isSecureContext); document.body.appendChild(heading); const nested = document.createElement('div'); nested.textContent = 'Nested content'; document.getElementById('nested').appendChild(nested); }, 300);</script><script>document.body.textContent='Unwanted script';</script>"""
        async with fixture_server(monkeypatch, page, secure=True) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        html = Path(result.html.path).read_text()
        assert "Protected article" in html
        assert 'data-secure="true"' in html
        assert "Unwanted script" not in html
        assert "data:image/svg+xml" in html

    asyncio.run(scenario())


def test_trusted_types_shadow_scripts_are_excluded_without_rewriting(tmp_path, monkeypatch):
    async def scenario():
        page = """<!doctype html><meta http-equiv="Content-Security-Policy" content="require-trusted-types-for 'script'; trusted-types 'none'"><title>Shadow article</title><body><h1>Public article</h1><div><template shadowrootmode="open"><p>Retained shadow content</p><script type="application/json">{"state":"private-script-data"}</script></template></div>"""
        async with fixture_server(monkeypatch, page, secure=True) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        html = Path(result.html.path).read_text()
        assert "Retained shadow content" in html
        assert "private-script-data" not in html
        assert "<script" not in html

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "pixel_limit,expected", [(50_000_000, "too_large"), (60_000_000, "succeeded")]
)
def test_tall_pages_keep_full_resolution_within_configured_pixel_budget(
    tmp_path, monkeypatch, pixel_limit, expected
):
    async def scenario():
        page = '<title>Long article</title><body style="margin:0;height:40000px"><h1 style="margin:0">Long article</h1><footer style="position:absolute;top:39950px">End of article</footer>'
        settings = Settings(browser_executable=CHROME, max_screenshot_pixels=pixel_limit)
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", settings)
        assert result.status == expected, result
        if expected == "succeeded":
            assert struct.unpack(">II", Path(result.png.path).read_bytes()[16:24]) == (1440, 40000)
            assert "End of article" in Path(result.html.path).read_text()
        else:
            assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


def test_resource_requests_identify_archiver_without_credentials(tmp_path, monkeypatch):
    async def scenario():
        page = '<title>Public article</title><body>Article<img src="/image.svg">'
        async with fixture_server(monkeypatch, page, require_identification=True) as (
            url,
            requests,
        ):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        assert "data:image/svg+xml" in Path(result.html.path).read_text()
        identified = [raw for raw in requests if b"PageArchiver/" in raw]
        assert identified
        assert all(
            b"authorization:" not in raw.lower() and b"cookie:" not in raw.lower()
            for raw in identified
        )

    asyncio.run(scenario())


def test_waits_for_loading_screen_to_become_content(tmp_path, monkeypatch):
    async def scenario():
        page = '<title>Article</title><body>Loading page...<script>setTimeout(() => { document.body.textContent = "Ready article body"; }, 2000)</script>'
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        assert "Ready article body" in Path(result.html.path).read_text()

    asyncio.run(scenario())


SITE_FRAME = """<!doctype html><title>{title}</title><header><nav>Tree Search</nav></header>
    <main id="content">{main}</main><footer><p>{footer}</p></footer>"""
SKELETON = '<div style="height:20px;background:#eee"></div><svg width="20" height="20"></svg><span>|</span>'


@pytest.mark.parametrize(
    "main", [SKELETON, "<p>Loading...</p>" + SKELETON, "<nav>Records Images</nav>" + SKELETON]
)
def test_page_whose_main_content_never_arrives_is_not_retained(tmp_path, monkeypatch, main):
    async def scenario():
        page = SITE_FRAME.format(title="Records", main=main, footer="Site footer text. " * 40)
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "partial"
        assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


def test_waits_for_main_content_behind_a_loading_shell(tmp_path, monkeypatch):
    async def scenario():
        page = (
            SITE_FRAME.format(title="Records", main=SKELETON, footer="Site footer text. " * 40)
            + "<script>setTimeout(() => { document.title = 'One record';"
            "content.innerHTML = '<h1>Record of a baptism</h1>' }, 7000)</script>"
        )
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded" and result.title == "One record"
        assert "Record of a baptism" in Path(result.html.path).read_text()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "main",
    [
        '<img src="/image.svg">',
        "<p>7</p>",
        '<x-app></x-app><script>document.querySelector("x-app").attachShadow({mode: "open"})'
        '.innerHTML = "<p>Component content</p>"</script>',
    ],
)
def test_sparse_main_content_is_complete(tmp_path, monkeypatch, main):
    async def scenario():
        page = SITE_FRAME.format(title="Gallery", main=main, footer="Footer")
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result

    asyncio.run(scenario())


def test_not_found_page_answering_200_is_not_retained(tmp_path, monkeypatch):
    async def scenario():
        page = SITE_FRAME.format(
            title="Page Not Found",
            main="<p>We can't seem to find the page you're looking for.</p>",
            footer="Footer",
        )
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "not_found"
        assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("title", ["Design Inspiration", "Blog Index"])
def test_public_titles_containing_login_substrings_capture(tmp_path, monkeypatch, title):
    async def scenario():
        page = f"<title>{title}</title><body><nav>Sign in</nav><main>Public articles and examples</main>"
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        assert "Public articles and examples" in Path(result.html.path).read_text()

    asyncio.run(scenario())


def test_readable_page_with_stalled_image_retains_warned_partial(tmp_path, monkeypatch):
    async def scenario():
        page = '<title>Product</title><body><main><h1>Product details</h1><p>Readable description and price.</p><img src="/image.svg"></main>'
        async with fixture_server(monkeypatch, page, resource_delay=30) as (url, _):
            result = await capture(
                url,
                tmp_path / "result",
                Settings(browser_executable=CHROME, retain_partial=True, capture_timeout=25),
            )
        assert result.status == "partial", result
        assert result.html and result.png and result.missing_resources > 0
        assert "Product details" in Path(result.html.path).read_text()
        assert "Incomplete archive:" in Path(result.html.path).read_text()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "page,resource_status,retained",
    [
        ('<title>Article</title><body><h1>Readable article</h1><img src="/image.svg">', 404, True),
        ('<title>Article</title><body><main aria-busy="true">Still loading</main>', 200, False),
    ],
)
def test_opt_in_partial_retention_requires_readable_finished_page(
    tmp_path, monkeypatch, page, resource_status, retained
):
    async def scenario():
        async with fixture_server(monkeypatch, page, resource_status=resource_status) as (url, _):
            result = await capture(
                url, tmp_path / "result", Settings(browser_executable=CHROME, retain_partial=True)
            )
        assert result.status == "partial", result
        assert bool(result.html and result.png) is retained
        if retained:
            html = Path(result.html.path).read_text()
            assert "Readable article" in html
            assert "Incomplete archive:" in html
            assert result.missing_resources > 0
        else:
            assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("height,expected", [(2000, "succeeded"), (4000, "too_large")])
def test_optional_screenshot_scaling_is_bounded_and_keeps_full_page(
    tmp_path, monkeypatch, height, expected
):
    async def scenario():
        page = f'<title>Long article</title><body style="margin:0;height:{height}px"><h1>Article</h1><footer style="position:absolute;bottom:0">End of article</footer>'
        settings = Settings(
            browser_executable=CHROME, max_screenshot_pixels=1_000_000, min_screenshot_scale=0.5
        )
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", settings)
        assert result.status == expected, result
        if expected == "succeeded":
            width, png_height = struct.unpack(">II", Path(result.png.path).read_bytes()[16:24])
            assert 720 <= width < 1440
            assert width * png_height <= 1_000_000
            assert abs(width / png_height - 1440 / height) < 0.002
            html = Path(result.html.path).read_text()
            assert "End of article" in html and f"{height}px" in html

    asyncio.run(scenario())


@pytest.mark.parametrize("pixel_limit", [1_000_000, 4_000_000])
def test_scaled_and_full_resolution_screenshots_finish_delayed_animations(
    tmp_path, monkeypatch, pixel_limit
):
    import base64

    async def scenario():
        page = '<title>Article</title><style>@keyframes appear { from { opacity:0 } to { opacity:1 } } #article { position:absolute;top:0;left:0;width:200px;height:200px;background:rgb(255,0,0);animation:appear 1s 120s both }</style><body style="margin:0;height:2000px"><h1>Public article</h1><div id="article">Animated article</div>'
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(
                url,
                tmp_path / "result",
                Settings(
                    browser_executable=CHROME,
                    max_screenshot_pixels=pixel_limit,
                    min_screenshot_scale=0.5,
                ),
            )
        assert result.status == "succeeded", result
        data_url = (
            "data:image/png;base64," + base64.b64encode(Path(result.png.path).read_bytes()).decode()
        )
        async with async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=CHROME, chromium_sandbox=True)
            try:
                image_page = await browser.new_page()
                pixel = await image_page.evaluate(
                    """async url => {
                    const img = new Image(); img.src = url; await img.decode();
                    const canvas = document.createElement('canvas'); canvas.width=1; canvas.height=1;
                    const ctx = canvas.getContext('2d'); ctx.drawImage(img, 10, 10, 1, 1, 0, 0, 1, 1);
                    return [...ctx.getImageData(0, 0, 1, 1).data];
                }""",
                    data_url,
                )
                assert pixel == [255, 0, 0, 255]
            finally:
                await browser.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "start,end,budget,on_end",
    [
        (2000, 3000, 2_000_000, False),
        (1200, 3000, 2_000_000, False),
        (4000, 2000, 1_000_000, False),
        (2000, 3000, 2_000_000, True),
    ],
)
def test_screenshot_measures_finished_animation_geometry(
    tmp_path, monkeypatch, start, end, budget, on_end
):
    import base64

    async def scenario():
        animated_end = start if on_end else end
        callback = (
            f'<script>document.body.addEventListener("animationend", () => {{ document.body.style.height="{end}px"; document.body.style.animation="none"; }})</script>'
            if on_end
            else ""
        )
        page = f"<title>Article</title><style>@keyframes grow {{ from {{ height:{start}px }} to {{ height:{animated_end}px }} }} body {{ margin:0;position:relative;animation:grow 1s 120s both }} footer {{ position:absolute;bottom:0;width:100%;height:50px;background:rgb(0,255,0) }}</style><body><h1>Public article</h1><footer>Article end</footer>{callback}"
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(
                url,
                tmp_path / "result",
                Settings(
                    browser_executable=CHROME,
                    max_screenshot_pixels=budget,
                    min_screenshot_scale=0.5,
                ),
            )
        assert result.status == "succeeded", result
        png = Path(result.png.path).read_bytes()
        width, height = struct.unpack(">II", png[16:24])
        assert abs(width / height - 1440 / end) < 0.002
        assert width * height <= budget
        data_url = "data:image/png;base64," + base64.b64encode(png).decode()
        async with async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=CHROME, chromium_sandbox=True)
            try:
                image_page = await browser.new_page()
                pixel = await image_page.evaluate(
                    """async url => {
                    const img = new Image(); img.src=url; await img.decode();
                    const canvas = document.createElement('canvas'); canvas.width=1; canvas.height=1;
                    const ctx = canvas.getContext('2d'); ctx.drawImage(img, 10, img.height-10, 1, 1, 0, 0, 1, 1);
                    return [...ctx.getImageData(0,0,1,1).data];
                }""",
                    data_url,
                )
                assert pixel == [0, 255, 0, 255]
            finally:
                await browser.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "busy_main,busy_heading,retain,retained",
    [
        (False, False, True, True),
        (True, False, True, False),
        (False, True, True, False),
        (False, False, False, False),
    ],
)
@pytest.mark.parametrize("root_tag", ["main", "div"])
def test_unfinished_secondary_sections_require_readable_main_content(
    tmp_path, monkeypatch, busy_main, busy_heading, retain, retained, root_tag
):
    async def scenario():
        content = (
            "<h1>Product details</h1><article><p>"
            + ("A useful product description with its price and specifications. " * 8)
            + "</p></article>"
        )
        if busy_heading:
            content = '<section aria-busy="true">' + content + "</section>"
        page = (
            "<title>Product</title><body><"
            + root_tag
            + (' aria-busy="true"' if busy_main else "")
            + ">"
            + content
            + '<section aria-busy="true">Recommendations loading</section></'
            + root_tag
            + ">"
        )
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(
                url, tmp_path / "result", Settings(browser_executable=CHROME, retain_partial=retain)
            )
        assert result.status == "partial", result
        assert bool(result.html and result.png) == retained
        if retained:
            assert result.incomplete_regions == 1 and result.missing_resources == 0
            html = Path(result.html.path).read_text()
            assert "Product details" in html and "1 section was still loading" in html
        else:
            assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "description,retained",
    [
        ("Price" + (" " * 400) + "$50", False),
        ("Useful product description. " * 9, True),
    ],
)
def test_primary_readability_uses_rendered_content_not_whitespace(
    tmp_path, monkeypatch, description, retained
):
    async def scenario():
        navigation = "<nav>" + ("Navigation item " * 60) + "</nav>" if not retained else ""
        page = (
            "<title>Product</title><body>"
            + navigation
            + "<main><h1>Product</h1><p>"
            + description
            + '</p><section aria-busy="true">Recommendations loading</section></main>'
        )
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(
                url, tmp_path / "result", Settings(browser_executable=CHROME, retain_partial=True)
            )
        assert result.status == "partial", result
        assert bool(result.html and result.png) == retained

    asyncio.run(scenario())


def test_replacing_loading_region_after_snapshot_rejects_unreported_content(tmp_path, monkeypatch):
    import importlib

    module = importlib.import_module("page_archiver.capture")
    serialize = module.serialize

    async def swapped(page, *args, **kwargs):
        result = await serialize(page, *args, **kwargs)
        await page.evaluate("""() => {
            document.querySelector('#recommendations').setAttribute('aria-busy','false');
            document.querySelector('#reviews').setAttribute('aria-busy','true');
        }""")
        return result

    monkeypatch.setattr(module, "serialize", swapped)

    async def scenario():
        page = (
            "<title>Product</title><body><main><h1>Product details</h1><p>"
            + ("Detailed specifications and description. " * 15)
            + '</p><section id="recommendations" aria-busy="true">Recommendations loading</section><section id="reviews" aria-busy="false">Reviews</section></main>'
        )
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(
                url, tmp_path / "result", Settings(browser_executable=CHROME, retain_partial=True)
            )
        assert result.status == "partial" and not result.html and not result.png

    asyncio.run(scenario())


@pytest.mark.parametrize("headless", [True, False])
@pytest.mark.skipif(
    os.sys.platform != "darwin" and not os.environ.get("DISPLAY"),
    reason="windowed browser needs a graphical session",
)
def test_configured_browser_mode_preserves_fresh_proxy_and_environment(
    tmp_path, monkeypatch, headless
):
    calls = []
    launch = BrowserType.launch

    async def tracked(self, **kwargs):
        calls.append(kwargs)
        return await launch(self, **kwargs)

    monkeypatch.setattr(BrowserType, "launch", tracked)
    monkeypatch.setenv("PAGE_ARCHIVER_HUB_TOKEN", "must-not-reach-browser")

    async def scenario():
        async with fixture_server(
            monkeypatch, "<title>Product</title><body><h1>Readable product</h1>"
        ) as (url, _):
            result = await capture(
                url,
                tmp_path / "result",
                Settings(browser_executable=CHROME, browser_headless=headless),
            )
        assert result.status == "succeeded", result
        assert len(calls) == 1 and calls[0]["headless"] is headless
        assert calls[0]["proxy"]["server"].startswith("http://127.0.0.1:")
        assert "PAGE_ARCHIVER_HUB_TOKEN" not in calls[0]["env"]
        assert calls[0]["chromium_sandbox"] is True

    asyncio.run(scenario())


def test_declines_optional_cookie_consent_before_saving(tmp_path, monkeypatch):
    async def scenario():
        page = """<title>Product</title><body><h1>Product details</h1>
        <div id="onetrust-consent-sdk"><div id="onetrust-banner-sdk" style="position:fixed;inset:0;background:white">Cookie choices cover the product</div></div>
        <script>window.OneTrust={
          RejectAll(){document.querySelector('#onetrust-banner-sdk').remove();document.body.dataset.consent='necessary-only'},
          AllowAll(){document.body.dataset.consent='all'}
        };</script>"""
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        html = Path(result.html.path).read_text()
        assert "Cookie choices cover the product" not in html
        assert 'data-consent="necessary-only"' in html
        assert 'data-consent="all"' not in html

    asyncio.run(scenario())


@pytest.mark.parametrize("password", [False, True])
def test_dismisses_optional_email_dialog_without_submitting(tmp_path, monkeypatch, password):
    async def scenario():
        page = """<title>Product</title><body><h1>Product details</h1>
        <div role="dialog" aria-modal="true"><input type="email">
        <button type="button" onclick="this.parentElement.remove();document.body.dataset.dismissed='true'">Continue to site</button>
        <button type="submit" onclick="document.body.dataset.submitted='true'">Sign up</button>"""
        if password:
            page += '<input type="password">'
        page += "</div>"
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        if password:
            assert result.status == "succeeded", result
            assert 'data-dismissed="true"' not in Path(result.html.path).read_text()
        else:
            assert result.status == "succeeded", result
            html = Path(result.html.path).read_text()
            assert 'data-dismissed="true"' in html
            assert 'data-submitted="true"' not in html
            assert "Continue to site" not in html

    asyncio.run(scenario())


@pytest.mark.parametrize("behavior", ["remove", "disabled", "stays"])
def test_optional_dialog_dismissal_is_best_effort_and_keeps_identity(
    tmp_path, monkeypatch, behavior
):
    async def scenario():
        action = "this.parentElement.remove()" if behavior == "remove" else "void 0"
        disabled = "disabled" if behavior == "disabled" else ""
        page = f'''<title>Product</title><body><h1>Product details</h1>
        <div role="dialog" aria-modal="true"><input type="email">
        <button type="button" {disabled} onclick="{action}">Continue to site</button></div>
        <div role="dialog" aria-modal="true">Unrelated visible dialog</div>'''
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result

    asyncio.run(scenario())


def test_dismisses_dialog_that_appears_during_serialization(tmp_path, monkeypatch):
    import page_archiver.capture as module

    original = module.serialize
    calls = 0

    async def late(page, *args):
        nonlocal calls
        if not calls:
            await page.locator('[role="dialog"]').evaluate("el => el.hidden=false")
        calls += 1
        return await original(page, *args)

    monkeypatch.setattr(module, "serialize", late)

    async def scenario():
        page = """<title>Product</title><body><h1>Product details</h1><img src="/missing.svg" width="100" height="100">
        <div role="dialog" aria-modal="true" hidden><input type="email">
        <button type="button" onclick="this.parentElement.remove()">Continue to site</button></div>"""
        async with fixture_server(monkeypatch, page, resource_status=404) as (url, _):
            result = await capture(
                url, tmp_path / "result", Settings(browser_executable=CHROME, retain_partial=True)
            )
        assert result.status == "partial", result
        assert f"{result.missing_resources} resource requests" in Path(result.html.path).read_text()
        assert "Continue to site" not in Path(result.html.path).read_text()

    asyncio.run(scenario())


@pytest.mark.parametrize("endless", [False, True])
def test_content_arriving_during_serialization_is_in_both_artifacts(tmp_path, monkeypatch, endless):
    import page_archiver.capture as module

    original = module.serialize
    calls = 0

    async def late(page, *args):
        nonlocal calls
        calls += 1
        result = await original(page, *args)
        if endless or calls == 1:
            await page.evaluate(
                """call => { document.title = "Record " + call;
                document.body.append("Late record " + call) }""",
                calls,
            )
        return result

    monkeypatch.setattr(module, "serialize", late)

    async def scenario():
        page = "<title>Site</title><h1>Site frame</h1><p>Navigation and footer</p>"
        async with fixture_server(monkeypatch, page) as (url, _):
            result = await capture(url, tmp_path / "result", Settings(browser_executable=CHROME))
        assert result.status == "succeeded", result
        assert "Late record 1" in Path(result.html.path).read_text()
        assert calls == (3 if endless else 2)
        assert result.title == ("Record 3" if endless else "Record 1")

    asyncio.run(scenario())


@asynccontextmanager
async def signed_in_browser(tmp_path, url):
    """A stand-in for a person's running browser: own profile, debugging port, open tab."""
    async with async_playwright() as driver:
        context = await driver.chromium.launch_persistent_context(
            tmp_path / "profile",
            executable_path=CHROME,
            args=[
                "--remote-debugging-port=0",
                "--host-resolver-rules=MAP fixture.example 127.0.0.1",
            ],
        )
        try:
            await context.add_cookies([{"name": "member", "value": "fixture", "url": url}])
            port = int((tmp_path / "profile/DevToolsActivePort").read_text().split()[0])
            yield context, port
        finally:
            await context.close()


def test_attached_capture_uses_the_session_and_leaves_the_browser_alone(tmp_path, monkeypatch):
    async def scenario():
        page = """<!doctype html><title>Member record</title><h1>Member record</h1>
            <p>Private family record</p><img src="/image.svg">
            <div id="onetrust-banner-sdk">Cookies?</div>
            <script>window.OneTrust = {RejectAll() { document.cookie = "consent=rejected" }}</script>"""
        settings = Settings(browser_executable="/nonexistent", capture_timeout=60)
        async with (
            fixture_server(monkeypatch, page, require_cookie=b"member=fixture") as (url, requests),
            signed_in_browser(tmp_path, url) as (context, port),
        ):
            other = context.pages[0]
            await other.set_content("<h1>Someone else</h1>")
            dialogs = []
            context.on("dialog", lambda dialog: dialogs.append(dialog))
            before = await context.cookies()
            running = asyncio.create_task(capture(url, tmp_path / "result", settings, attach=port))
            while not requests:
                await asyncio.sleep(0.05)
            answer = asyncio.create_task(other.evaluate("confirm('Keep going?')"))
            result = await running
            assert dialogs and not answer.done(), "another page's dialog was answered"
            await dialogs[0].accept()
            assert await answer is True
            assert context.pages == [other]
            assert await other.inner_text("h1") == "Someone else"
            assert await context.cookies() == before
        assert result.status == "succeeded", result
        assert result.session == "attached"
        html = Path(result.html.path).read_text()
        assert "Private family record" in html and "data:image/svg+xml" in html
        assert "<script" not in html and "member=fixture" not in html
        assert "attached" in (tmp_path / "result/capture.json").read_text()
        assert "fixture" not in (tmp_path / "result/capture.json").read_text().replace(
            "fixture.example", ""
        )
        width, _ = struct.unpack(">II", Path(result.png.path).read_bytes()[16:24])
        assert width == 1440

    asyncio.run(scenario())


def test_attached_capture_of_a_signed_out_page_retains_nothing(tmp_path, monkeypatch):
    async def scenario():
        async with (
            fixture_server(monkeypatch, "unused", require_cookie=b"other=1") as (url, _),
            signed_in_browser(tmp_path, url) as (context, port),
        ):
            result = await capture(url, tmp_path / "result", Settings(), attach=port)
            assert len(context.pages) == 1
        assert result.status == "login_required" and result.session == "attached"
        assert not (tmp_path / "result").exists()

    asyncio.run(scenario())


def test_attach_without_a_browser_reports_unavailable(tmp_path):
    result = asyncio.run(capture("https://example.com/", tmp_path / "result", Settings(), attach=1))
    assert result.status == "browser_unavailable"


def test_session_cookies_follow_same_site_rules():
    def cookie(name, domain, same_site):
        return {"name": name, "value": "1", "domain": domain, "sameSite": same_site}

    class Page:
        url = "https://www.example.test/record"

        class context:
            async def cookies(target):
                return [
                    cookie("shared", ".example.test", "Lax"),
                    cookie("embed", ".cdn.test", "None"),
                    cookie("foreign", ".cdn.test", "Lax"),
                    cookie("lookalike", "ample.test", "Strict"),
                ]

    assert asyncio.run(session_cookies(Page, "https://x.test/")) == "shared=1; embed=1"
