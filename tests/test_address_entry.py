"""Unit tests for the deterministic QWFV address-entry scenario.

The fake checkout page reproduces the extension's DOM contract
(.q-autocomplete-container / .q-autocomplete-suggestions /
li.q-autocomplete-suggestion, qvalue attribute) and deliberately never
autofills the city, so the letter-by-letter + mouse-click path runs.
"""
from __future__ import annotations

import http.server
import socketserver
import threading

import pytest

from address_entry import find_suggestion, run_address_entry, wait_for_address_form

HTML = """<!doctype html><html><body>
<form>
<select id="country_id"><option value="">Bitte waehlen</option>
<option value="DE">Deutschland</option><option value="FR">Frankreich</option></select>
<input id="postcode"><input id="city"><input id="street_1">
<div id="list" class="q-autocomplete-container" style="display:none">
<ul class="q-autocomplete-suggestions"></ul></div>
</form>
<script>
function attach(input, values) {
  input.addEventListener('input', () => {
    const v = input.value.trim().toLowerCase();
    const list = document.querySelector('.q-autocomplete-suggestions');
    const box = document.getElementById('list');
    list.innerHTML = '';
    const hit = values.find(x => x.toLowerCase() === v);
    if (hit) {
      box.style.display = 'block';
      const li = document.createElement('li');
      li.className = 'q-autocomplete-suggestion';
      li.textContent = hit;
      li.addEventListener('click', () => {
        input.value = hit;
        input.dataset.qvalue = 'true';
        box.style.display = 'none';
      });
      list.appendChild(li);
    } else box.style.display = 'none';
  });
}
attach(document.getElementById('city'), ['Koenigs Wusterhausen']);
attach(document.getElementById('street_1'), ['Bahnhofstrasse']);
</script></body></html>"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(HTML.encode())

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def fake_checkout_page():
    pytest_import = pytest.importorskip("playwright.sync_api")
    with socketserver.TCPServer(("127.0.0.1", 0), _Handler) as srv:
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        with pytest_import.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{port}/checkout")
            yield page
            browser.close()


def test_wait_for_address_form_detects_fields(fake_checkout_page):
    fields = wait_for_address_form(fake_checkout_page, timeout_ms=4000)
    assert fields is not None
    assert fields.postcode is not None and fields.city is not None
    assert fields.street is not None and fields.country is not None


def test_full_scenario_without_autofill(fake_checkout_page):
    page = fake_checkout_page
    # mimic qWFV binding markers so wait_for_extension_ready passes
    page.evaluate(
        """() => { document.getElementById('city').setAttribute('qautocomplete','on');
                    document.body.setAttribute('qaddresscheck','on'); }"""
    )
    result = run_address_entry(page, {
        "postcode": "15711",
        "city": "Koenigs Wusterhausen",
        "street": "Bahnhofstrasse",
        "house_no": "12",
    })
    assert result.country_set
    assert result.postcode_typed
    assert not result.city_autofilled
    assert result.city_selected_from_suggestions
    assert result.street_suggested
    assert result.house_no_mode == "appended"
    assert page.input_value("#city") == "Koenigs Wusterhausen"
    assert page.input_value("#street_1") == "Bahnhofstrasse 12"
    assert not result.errors


def test_find_suggestion_matches_case_insensitively(fake_checkout_page):
    page = fake_checkout_page
    page.fill("#city", "koenigs wusterhausen")
    hit = find_suggestion(page, "Koenigs Wusterhausen")
    assert hit is not None
    page.evaluate("document.getElementById('list').style.display='none'")
    page.fill("#city", "")
