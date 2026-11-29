import asyncio
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

import magento_cart_agent as cart_agent


def test_input_and_cart(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_text("# comment\n\nshop.example\nhttps://www.other.example/item\n", encoding="utf-8")
    assert cart_agent.read_urls(path) == ["https://shop.example", "https://www.other.example/item"]
    assert cart_agent.same_site("https://store.shop.example/a", "shop.example")
    assert not cart_agent.same_site("https://shop.example.other/a", "shop.example")
    assert not cart_agent.normalize_cart({"found": True, "cart": []})["in_cart"]
    assert cart_agent.normalize_cart({"cart": {"summary_count": "2"}})["summary_count"] == 2
    assert cart_agent.normalize_cart({"cart": {"items": [{}]}})["in_cart"]


def test_cloudflare_markers():
    assert cart_agent.blocked_marker("Just a moment...", False, False, 200, "") == "cloudflare_challenge"
    assert cart_agent.blocked_marker("Denied", False, False, 403, "cloudflare") == "cloudflare_http_403"
    assert cart_agent.blocked_marker("Shop", False, False, 200, "cloudflare") is None


def test_deepseek_reads_only_its_key(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("TEST_AGENT_UNRELATED", raising=False)
    path = tmp_path / "credentials"
    path.write_text(
        "TEST_AGENT_UNRELATED=unrelated\nexport DEEPSEEK_API_KEY='mock-key' # comment\n",
        encoding="utf-8",
    )
    assert cart_agent.load_deepseek_key(path) == "mock-key"
    assert "DEEPSEEK_API_KEY" not in os.environ
    assert "TEST_AGENT_UNRELATED" not in os.environ
    monkeypatch.setenv("DEEPSEEK_API_KEY", "mock-override")
    assert cart_agent.load_deepseek_key(path) == "mock-override"
    assert "DEEPSEEK_API_KEY" not in os.environ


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
                        JSON.stringify({cart:{summary_count:1,items:[{}]}})), 900)">Add to cart</button>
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


@pytest.mark.parametrize("checkout_mode", ["agent", "visible_controls", "magento_base_url", "address_lookup", "visible_cart"])
def test_browser_workflow_and_platform_results(shop, tmp_path, checkout_mode):
    pytest.importorskip("browser_use")
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel

    executable = shutil.which("chrome") or os.path.join(
        os.getenv("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"
    )
    if not os.path.isfile(executable):
        pytest.skip("Installed Chrome is required for this integration test")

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
            assert observation["summary_count"] == 1
            if direct_checkout:
                return ModelResponse(parts=[ToolCallPart("open_verified_checkout", {})])
            if checkout_mode == "visible_controls":
                return ModelResponse(parts=[TextPart("Cart verified.")])
            return ModelResponse(parts=[ToolCallPart("inspect_store", {})])
        if (checkout_mode == "visible_cart" and observation.get("path") == "/checkout/cart/"
                and not any(p.tool_name == "verify_magento_cart" for p in parts)):
            return ModelResponse(parts=[ToolCallPart("verify_magento_cart", {})])
        actions = {a["label"]: a["index"] for a in observation["actions"]}
        if "Alle akzeptieren" in actions:
            label = "Alle akzeptieren"
        elif observation.get("search_available"):
            return ModelResponse(parts=[ToolCallPart("search_catalog", {"query": "Alpine mug"})])
        elif "Alpine mug" in actions:
            label = {"magento_base_url": "Summit mug", "address_lookup": "Base mug",
                     "visible_cart": "Grouped mug"}.get(checkout_mode, "Alpine mug")
        elif any(not q["hasQuantity"] for q in observation["product_quantities"]):
            quantity = next(q for q in observation["product_quantities"] if not q["hasQuantity"])
            return ModelResponse(parts=[ToolCallPart("set_product_quantity", {"index": quantity["index"]})])
        elif "Color" in actions and not any(p.tool_name == "choose_variant" for p in parts):
            return ModelResponse(parts=[ToolCallPart("choose_variant", {"index": actions["Color"], "option": 1})])
        elif "Add to cart" in actions and not any(p.tool_name == "verify_magento_cart" for p in parts):
            if len(parts) > 1 and parts[-1].tool_name == "click_control" and parts[-2].tool_name == "choose_variant":
                return ModelResponse(parts=[ToolCallPart("verify_magento_cart", {})])
            label = "Add to cart"
        elif "Open basket" in actions:
            label = "Open basket"
        elif "Afrekenen" in actions:
            label = "Afrekenen"
        else:
            label = "Zur Kasse"
        return ModelResponse(parts=[ToolCallPart("click_control", {"index": actions[label]})])

    urls = tmp_path / "urls.txt"
    urls.write_text(
        f"{shop}/other\n{shop}/blocked\n{shop}/\n{shop}/isolated\n{shop}/recaptcha/challenge\n",
        encoding="utf-8",
    )
    args = cart_agent.parse_args([
        "--urls", str(urls), "--headless", "--executable-path", executable,
        "--output", str(tmp_path / "checkout_results.json"), "--screenshot-dir", str(tmp_path / "images"),
    ])
    results = asyncio.run(cart_agent.run(args, FunctionModel(navigator)))
    assert [r["status"] for r in results] == [
        "platform_mismatch", "blocked", "success", "cart_unverified", "blocked",
    ], [(r["status"], r["error"]) for r in results]
    assert results[0]["platform"] == "shopify"
    assert results[1]["marker"] == "cloudflare_challenge"
    assert results[2]["cart"]["summary_count"] == 1
    if checkout_mode == "visible_cart":
        assert results[2]["cart"]["source"] == "visible_cart"
    assert any(s["action"] == "magento_checkout" for s in results[2]["steps"]) == direct_checkout
    assert any(s["action"] == "open_product_link" for s in results[2]["steps"]) == direct_checkout
    assert results[3]["agent_success"] and not results[3]["cart"]["in_cart"]
    assert results[4]["marker"] == "captcha"
    assert (tmp_path / "images" / "03_127.0.0.1.png").read_bytes().startswith(b"\x89PNG")
    assert json.loads(args.output.read_text(encoding="utf-8")) == results


def test_stop_after_verified_cart(tmp_path, monkeypatch):
    urls = tmp_path / "urls.txt"
    urls.write_text("one.example\ntwo.example\n", encoding="utf-8")
    args = cart_agent.parse_args(["--urls", str(urls), "--output", str(tmp_path / "results.json"), "--stop-on-success"])

    async def fake_run_url(_playwright, url, _number, _args, _model):
        return {"url": url, "status": "cart_verified", "cart": {"in_cart": True}}

    monkeypatch.setattr(cart_agent, "run_url", fake_run_url)
    assert [r["url"] for r in asyncio.run(cart_agent.run(args))] == ["https://one.example"]
