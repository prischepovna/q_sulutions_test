import asyncio
import json
import os
import shutil
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.async_api import async_playwright

import magento_cart_agent as cart_agent


def chrome_executable():
    executable = shutil.which("chrome") or os.path.join(
        os.getenv("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"
    )
    if not os.path.isfile(executable):
        pytest.skip("Installed Chrome is required for this integration test")
    return executable


def test_input_cart_and_host_scoping(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_text("# comment\n\nshop.example\nhttps://www.other.example/item\n", encoding="utf-8")
    assert cart_agent.read_urls(path) == ["https://shop.example", "https://www.other.example/item"]
    assert cart_agent.same_site("https://store.shop.example/a", "shop.example")
    assert not cart_agent.same_site("https://shop.example.other/a", "shop.example")
    assert cart_agent.same_cart_site("https://www.shop.example/a", "https://shop.example/b")
    assert cart_agent.same_cart_site("https://shop.example:8443/a", "https://shop.example:8443/b")
    assert not cart_agent.same_cart_site("https://shop.example:8443/a", "https://shop.example/b")
    assert not cart_agent.same_cart_site("http://shop.example/a", "https://shop.example/b")

    assert not cart_agent.normalize_cart({"found": True, "cart": []})["in_cart"]
    assert not cart_agent.normalize_cart({"cart": {"items": [{}]}})["in_cart"]
    assert not cart_agent.normalize_cart({"cart": {"items": [{"sku": "ZERO", "qty": 0}]}})["in_cart"]
    assert cart_agent.normalize_cart({"cart": {"summary_count": "2"}})["summary_count"] == 2
    assert cart_agent.normalize_cart({"cart": {"items": [{"sku": "ONE", "qty": 1}]}})["in_cart"]
    enriched = cart_agent.normalize_cart({
        "cart": {
            "summary_count": 1,
            "items": [{"sku": "ABC-123", "product_id": "999", "qty": 1}],
            "subtotalAmount": "19.99",
        }
    })
    assert enriched["skus"] == ["ABC-123"]
    assert enriched["subtotal"] == 19.99


def test_cart_delta_and_exit_codes():
    empty = cart_agent.normalize_cart({})
    one = cart_agent.normalize_cart({"cart": {"summary_count": 1, "items": [{"sku": "A", "qty": 1}]}})
    two = cart_agent.normalize_cart({"cart": {"summary_count": 2, "items": [{"sku": "A", "qty": 1}, {"sku": "B", "qty": 1}]}})
    assert cart_agent.cart_added(empty, one)
    assert cart_agent.cart_added(one, two)
    assert not cart_agent.cart_added(one, one)
    assert not cart_agent.cart_added(one, empty)

    assert cart_agent.exit_code_for_results([{"status": "success"}, {"status": "blocked"}]) == 0
    assert cart_agent.exit_code_for_results([{"status": "platform_mismatch"}]) == 0
    assert cart_agent.exit_code_for_results([{"status": "cart_unverified"}]) == 1
    assert cart_agent.exit_code_for_results([{"status": "success"}, {"status": "http_error"}]) == 1


def test_cloudflare_markers():
    assert cart_agent.blocked_marker("Just a moment...", False, False, 200, "") == "cloudflare_challenge"
    assert cart_agent.blocked_marker("Denied", False, False, 403, "cloudflare") == "cloudflare_http_403"
    assert cart_agent.blocked_marker("Shop", False, False, 200, "cloudflare") is None
    assert cart_agent.platform_from_text("This is a Shopify store") == "shopify"
    assert cart_agent.platform_from_text("WooCommerce cart") == "woocommerce"


def test_env_file_loads_only_agent_settings_before_argparse(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("TEST_AGENT_UNRELATED", raising=False)
    env_path = tmp_path / "credentials"
    env_path.write_text(
        "TEST_AGENT_UNRELATED=unrelated\nexport DEEPSEEK_API_KEY='mock-key' # comment\n",
        encoding="utf-8",
    )
    args = cart_agent.parse_args(["--env-file", str(env_path), "--urls", str(tmp_path / "urls.txt")])
    assert args.llm == "auto"
    assert os.environ.get("DEEPSEEK_API_KEY") == "mock-key"
    assert "TEST_AGENT_UNRELATED" not in os.environ
    assert cart_agent.build_model(args) == "deepseek:deepseek-flash"


def test_cli_api_key_is_bound_to_provider(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    missing = tmp_path / "missing.env"
    args = cart_agent.parse_args([
        "--env-file", str(missing), "--api-key", "cli-key",
    ])
    assert cart_agent.build_model(args) == "deepseek:deepseek-flash"
    assert os.environ["DEEPSEEK_API_KEY"] == "cli-key"

    from pydantic_ai.models import infer_model
    assert infer_model("deepseek:deepseek-flash").model_name == "deepseek-flash"

    args = cart_agent.parse_args([
        "--env-file", str(missing), "--llm", "openai", "--api-key", "openai-key",
    ])
    assert cart_agent.build_model(args) == "openai:gpt-4o-mini"
    assert os.environ["OPENAI_API_KEY"] == "openai-key"


def test_custom_tool_registration():
    tools = cart_agent.make_tools(cart_agent.Visit("https://example.com", None))
    assert [tool.name for tool in tools.functions] == [
        "inspect_store", "search_catalog", "click_control", "choose_variant",
        "set_product_quantity", "report_platform", "verify_magento_cart",
        "open_verified_checkout",
    ]


def test_port_in_use():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        assert cart_agent.port_in_use(listener.getsockname()[1])


@pytest.fixture
def shop():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode("ascii"))
            if self.path != "/checkout/cart/add/" or fields.get("super_group[1]") != ["1"]:
                self.send_error(400)
                return
            self.send_response(303)
            self.send_header("Location", "/checkout/cart/")
            self.send_header("Set-Cookie", "fixture_cart=1; Path=/")
            self.end_headers()

        def do_GET(self):
            status = 200
            path = urlsplit(self.path).path
            pages = {
                "/": """<h1>Summer catalog</h1><form action="/search">
                    <input type="search" name="q"><button>Search</button></form>""",
                "/search": """<h1>Search results</h1><a href='/item'>Alpine mug</a>
                    <a class='product-item-link' style='pointer-events:none' href='/item-direct'>Summit mug</a>
                    <a class='product-item-link' style='pointer-events:none' href='/item-lookup'>Base mug</a>
                    <a href='/item-visible'>Grouped mug</a>""",
                "/item": """<select aria-label="Color"><option>Choose color</option><option>Blue</option></select>
                    <button onclick="setTimeout(() => localStorage.setItem('mage-cache-storage',
                        JSON.stringify({cart:{summary_count:1,items:[{sku:'ABC-123',qty:1}],subtotalAmount:19.99}})), 900)">Add to cart</button>
                    <a href="/basket">Open basket</a>""",
                "/basket": "<a href='/checkout/shipping'>Zur Kasse</a>",
                "/item-visible": """<form id="product_addtocart_form" action="/checkout/cart/add/" method="post">
                    <label>Grouped quantity <input type="number" name="super_group[1]" value="0"></label>
                    <button>Add to cart</button></form>""",
                "/checkout/cart/": (
                    '<table id="shopping-cart-table"><tbody class="cart item"><tr><td '
                    'class="product-item-name">Grouped mug</td></tr></tbody></table>'
                    '<a href="/afrekenen/">Afrekenen</a>'
                    if "fixture_cart=1" in self.headers.get("Cookie", "") else "<p>Cart is empty</p>"
                ),
                "/checkout/shipping": """<form hidden><label>Street <input name="street"></label>
                    <label>Postleitzahl <input name="postal"></label><label>City <input name="city"></label></form>
                    <div class="grecaptcha-badge"><iframe src="/recaptcha/badge"></iframe></div>
                    <script>setTimeout(() => document.querySelector('form').hidden = false, 700);</script>""",
                "/recaptcha/badge": "<title>Passive badge</title>",
                "/recaptcha/challenge": "<iframe src='/recaptcha/badge'></iframe>",
                "/other": "<script>window.Shopify = {}</script>",
                "/blocked": "<title>Just a moment...</title><div id='challenge-form'>Challenge</div>",
                "/isolated": "<h1>Fresh visit to the same origin</h1>",
                "/empty-cart": """<script>localStorage.setItem('mage-cache-storage',
                    JSON.stringify({cart:{summary_count:0,items:[]}}));</script>""",
            }
            pages["/item-direct"] = pages["/item"].split("<a href")[0] + (
                "<script>window.BASE_URL=location.origin+'/store/';</script>"
            )
            pages["/store/checkout/"] = (pages["/checkout/shipping"]
                .replace('Street <input name="street"', 'Straße <input name="field1"')
                .replace('Postleitzahl <input name="postal"', 'PLZ <input name="field2"')
                .replace('City <input name="city"', 'Ort <input name="field3"'))
            pages["/item-lookup"] = pages["/item-direct"].replace("+'/store/'", "+'/lookup/'")
            pages["/lookup/checkout/"] = """<form>
                <input placeholder="Vorname"><input placeholder="Nachname">
                <select name="country"><option>Deutschland</option></select>
                <input type="search" placeholder="Adresse"></form>"""
            pages["/afrekenen/"] = """<form>
                <input type="email"><input placeholder="Voornaam"><input placeholder="Achternaam">
                <input placeholder="Postcode"><input placeholder="Huisnummer">
                <button>Plaats bestelling</button></form>"""
            if path not in pages:
                status = 404
            html = pages.get(path, "")
            if path not in {"/other", "/blocked"}:
                html += "<script type='text/x-magento-init'>{}</script>"
            if path == "/":
                html += """<button onclick="this.remove()">Alle akzeptieren</button>"""
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize(
    "checkout_mode",
    ["agent", "visible_controls", "magento_base_url", "address_lookup", "visible_cart"],
)
def test_browser_workflow_and_platform_results(shop, tmp_path, checkout_mode):
    pytest.importorskip("browser_use")
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel

    executable = chrome_executable()
    direct_checkout = checkout_mode in {"magento_base_url", "address_lookup"}

    def navigator(messages, _info):
        parts = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
        if not parts:
            return ModelResponse(parts=[ToolCallPart("inspect_store", {})])
        observation = parts[-1].content
        if observation.get("path") == "/isolated":
            return ModelResponse(parts=[TextPart("I added a product and reached shipping.")])
        if observation.get("shipping_form"):
            return ModelResponse(parts=[TextPart("Reached the empty shipping form.")])
        if parts[-1].tool_name == "verify_magento_cart":
            if checkout_mode == "visible_cart":
                return ModelResponse(parts=[ToolCallPart("inspect_store", {})])
            assert observation["in_cart"]
            assert observation["added_since_start"]
            assert observation["summary_count"] == 1
            if direct_checkout:
                return ModelResponse(parts=[ToolCallPart("open_verified_checkout", {})])
            if checkout_mode == "visible_controls":
                return ModelResponse(parts=[TextPart("Cart verified.")])
            return ModelResponse(parts=[ToolCallPart("inspect_store", {})])

        actions = {action["label"]: action["index"] for action in observation.get("actions", [])}
        if "Alle akzeptieren" in actions:
            label = "Alle akzeptieren"
        elif observation.get("search_available"):
            return ModelResponse(parts=[ToolCallPart("search_catalog", {"query": "Alpine mug"})])
        elif "Alpine mug" in actions:
            label = {
                "magento_base_url": "Summit mug",
                "address_lookup": "Base mug",
                "visible_cart": "Grouped mug",
            }.get(checkout_mode, "Alpine mug")
        elif any(not quantity["hasQuantity"] for quantity in observation.get("product_quantities", [])):
            quantity = next(q for q in observation["product_quantities"] if not q["hasQuantity"])
            return ModelResponse(parts=[ToolCallPart("set_product_quantity", {"index": quantity["index"]})])
        elif "Color" in actions and not any(part.tool_name == "choose_variant" for part in parts):
            return ModelResponse(parts=[ToolCallPart("choose_variant", {"index": actions["Color"], "option": 1})])
        elif "Add to cart" in actions and not any(part.tool_name == "verify_magento_cart" for part in parts):
            if len(parts) > 1 and parts[-1].tool_name == "click_control" and parts[-2].tool_name == "choose_variant":
                return ModelResponse(parts=[ToolCallPart("verify_magento_cart", {})])
            label = "Add to cart"
        elif "Open basket" in actions:
            label = "Open basket"
        elif "Afrekenen" in actions:
            label = "Afrekenen"
        elif "Zur Kasse" in actions:
            label = "Zur Kasse"
        else:
            return ModelResponse(parts=[TextPart("No supported checkout action remains.")])
        return ModelResponse(parts=[ToolCallPart("click_control", {"index": actions[label]})])

    urls = tmp_path / "urls.txt"
    urls.write_text(
        f"{shop}/other\n{shop}/blocked\n{shop}/\n{shop}/isolated\n{shop}/recaptcha/challenge\n",
        encoding="utf-8",
    )
    args = cart_agent.parse_args([
        "--urls", str(urls), "--headless", "--executable-path", executable,
        "--output", str(tmp_path / "checkout_results.json"),
        "--screenshot-dir", str(tmp_path / "images"),
    ])
    results = asyncio.run(cart_agent.run(args, FunctionModel(navigator)))
    assert [result["status"] for result in results] == [
        "platform_mismatch", "blocked", "success", "cart_unverified", "blocked",
    ], [(result["status"], result["error"]) for result in results]
    assert results[0]["platform"] == "shopify"
    assert results[1]["marker"] == "cloudflare_challenge"
    assert results[2]["cart"]["summary_count"] == 1
    assert results[2]["cart_added"]
    assert not results[2]["cart_before"]["in_cart"]
    if checkout_mode == "visible_cart":
        assert results[2]["cart"]["source"] == "visible_cart"
    assert any(step["action"] == "magento_checkout" for step in results[2]["steps"]) == direct_checkout
    assert any(step["action"] == "open_product_link" for step in results[2]["steps"]) == direct_checkout
    assert results[3]["agent_success"] and not results[3]["cart"]["in_cart"]
    assert results[4]["marker"] == "captcha"
    screenshot = tmp_path / "images" / "03_127.0.0.1.png"
    assert screenshot.read_bytes().startswith(b"\x89PNG")
    assert json.loads(args.output.read_text(encoding="utf-8")) == results


def test_stop_after_verified_cart(tmp_path, monkeypatch):
    urls = tmp_path / "urls.txt"
    urls.write_text("one.example\ntwo.example\n", encoding="utf-8")
    args = cart_agent.parse_args(["--urls", str(urls), "--output", str(tmp_path / "results.json"), "--stop-on-success"])

    async def fake_run_url(_playwright, url, _number, _args, _model, **_kwargs):
        return {"url": url, "status": "cart_verified", "cart": {"in_cart": True}}

    monkeypatch.setattr(cart_agent, "run_url", fake_run_url)
    assert [result["url"] for result in asyncio.run(cart_agent.run(args))] == ["https://one.example"]


def test_cdp_cart_polling_and_multi_tab_preference(shop):
    pytest.importorskip("browser_use")
    executable = chrome_executable()

    async def exercise():
        async with async_playwright() as playwright:
            port = cart_agent.free_port()
            endpoint = f"http://127.0.0.1:{port}"
            with cart_agent.tempfile.TemporaryDirectory(prefix="profile-") as profile:
                context = await playwright.chromium.launch_persistent_context(
                    profile, executable_path=executable, headless=True,
                    args=[f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
                          "--remote-allow-origins=*"],
                )
                try:
                    empty = await context.new_page()
                    await empty.goto(f"{shop}/empty-cart", wait_until="domcontentloaded")
                    product = await context.new_page()
                    await product.goto(f"{shop}/item", wait_until="domcontentloaded")
                    await product.click("button")
                    return await cart_agent.read_cart_over_cdp(
                        endpoint, cart_agent.host_of(shop), shop, wait_seconds=2,
                    )
                finally:
                    await context.close()

    cart = asyncio.run(exercise())
    assert cart["in_cart"]
    assert cart["summary_count"] == 1
    assert cart["skus"] == ["ABC-123"]
    assert cart["subtotal"] == 19.99


def test_inspect_only_detects_blockers_platforms_and_cloudflare_cookie(shop, tmp_path):
    pytest.importorskip("browser_use")
    executable = chrome_executable()
    urls = tmp_path / "urls.txt"
    urls.write_text(f"{shop}/other\n{shop}/blocked\n{shop}/item\n", encoding="utf-8")
    args = cart_agent.parse_args([
        "--urls", str(urls), "--headless", "--executable-path", executable,
        "--output", str(tmp_path / "results.json"), "--inspect-only",
    ])
    results = asyncio.run(cart_agent.run(args))
    assert results[0]["status"] == "platform_mismatch"
    assert results[0]["platform"] == "shopify"
    assert results[1]["status"] == "blocked"
    assert results[1]["marker"] == "cloudflare_challenge"
    assert results[2]["platform"] == "magento"

    async def cookie_check():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, executable_path=executable)
            context = await browser.new_context()
            try:
                await context.add_cookies([{"name": "__cf_bm", "value": "test", "url": f"{shop}/"}])
                page = await context.new_page()
                await page.goto(f"{shop}/isolated", wait_until="domcontentloaded")
                visit = cart_agent.Visit(f"{shop}/isolated", page)
                await visit.inspect()
                return visit.marker
            finally:
                await context.close()
                await browser.close()

    assert asyncio.run(cookie_check()) == "cloudflare_cookie"


def test_shipping_form_requires_blank_fields():
    async def exercise():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, executable_path=chrome_executable())
            page = await browser.new_page()
            try:
                await page.set_content("""<form>
                    <label>Street <input name="street"></label>
                    <label>ZIP <input name="postcode"></label>
                    <label>City <input name="city"></label>
                    </form>""")
                assert await page.evaluate(cart_agent.SHIPPING_FORM, False)
                assert await page.evaluate(cart_agent.SHIPPING_FORM, True)
                await page.locator('input[name="street"]').fill("Prefilled street")
                assert not await page.evaluate(cart_agent.SHIPPING_FORM, True)
            finally:
                await browser.close()

    asyncio.run(exercise())
