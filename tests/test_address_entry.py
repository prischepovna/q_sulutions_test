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

from address_entry import (
    find_address_fields,
    find_suggestion,
    run_address_entry,
    set_country,
    verify_address_values,
    wait_for_address_form,
)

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
        try:
            with pytest_import.sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{port}/checkout")
                yield page
                browser.close()
        finally:
            srv.shutdown()
            thread.join()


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


def test_prefilled_city_is_not_reported_as_autofill(fake_checkout_page):
    """A saved/pre-filled city (persistent profile) is not extension autofill."""
    page = fake_checkout_page
    page.evaluate("document.getElementById('city').value = 'Altstadt'")
    result = run_address_entry(page, {
        "postcode": "15711",
        "city": "Koenigs Wusterhausen",
        "street": "Bahnhofstrasse",
        "house_no": "12",
    })
    assert result.city_autofilled is False
    assert result.city_selected_from_suggestions is True
    assert page.input_value("#city") == "Koenigs Wusterhausen"


def test_prefilled_postcode_is_replaced_not_appended(fake_checkout_page):
    page = fake_checkout_page
    page.evaluate("document.getElementById('postcode').value = '99999'")
    result = run_address_entry(page, {
        "postcode": "15711",
        "city": "Koenigs Wusterhausen",
        "street": "Bahnhofstrasse",
        "house_no": "12",
    })
    assert result.postcode_typed
    assert page.input_value("#postcode") == "15711"


def test_find_suggestion_matches_case_insensitively(fake_checkout_page):
    page = fake_checkout_page
    page.fill("#city", "koenigs wusterhausen")
    hit = find_suggestion(page, "Koenigs Wusterhausen")
    assert hit is not None
    page.evaluate("document.getElementById('list').style.display='none'")
    page.fill("#city", "")


def test_find_suggestion_matches_german_transliteration(fake_checkout_page):
    """DB 'Bahnhofstrasse' must match an extension suggestion 'Bahnhofstraße'."""
    page = fake_checkout_page
    page.fill("#street_1", "Bahnhofstrasse")  # renders the suggestion item
    hit = find_suggestion(page, "Bahnhofstraße")
    assert hit is not None
    page.evaluate("document.getElementById('list').style.display='none'")
    page.fill("#street_1", "")


def test_missing_city_suggestion_is_reported(fake_checkout_page):
    """No autocomplete + manual typing must not silently count as success."""
    page = fake_checkout_page
    result = run_address_entry(page, {
        "postcode": "15711",
        "city": "Unbekanntstadt",
        "street": "Bahnhofstrasse",
        "house_no": "12",
    })
    assert result.city_selected_from_suggestions is False
    assert any("city" in e and "suggestion" in e for e in result.errors)


def test_missing_street_suggestion_is_reported(fake_checkout_page):
    page = fake_checkout_page
    result = run_address_entry(page, {
        "postcode": "15711",
        "city": "Koenigs Wusterhausen",
        "street": "Weg",
        "house_no": "12",
    })
    assert result.street_typed_manually is True
    assert any("street" in e and "suggestion" in e for e in result.errors)


ADDRESS = {"postcode": "15711", "city": "Koenigs Wusterhausen",
           "street": "Bahnhofstrasse", "house_no": "12"}


def test_verify_address_values_accepts_the_db_address(fake_checkout_page):
    page = fake_checkout_page
    fields = find_address_fields(page)
    page.fill("#postcode", "15711")
    page.fill("#city", "Koenigs Wusterhausen")
    page.fill("#street_1", "Bahnhofstrasse 12")
    assert verify_address_values(page, fields, ADDRESS) == []


def test_verify_address_values_accepts_transliterated_street(fake_checkout_page):
    """The extension may offer 'Bahnhofstraße' for a DB 'Bahnhofstrasse'."""
    page = fake_checkout_page
    fields = find_address_fields(page)
    page.fill("#postcode", "15711")
    page.fill("#city", "Königs Wusterhausen")
    page.fill("#street_1", "Bahnhofstraße 12")
    assert verify_address_values(page, fields, ADDRESS) == []


def test_verify_address_values_flags_wrong_values(fake_checkout_page):
    page = fake_checkout_page
    fields = find_address_fields(page)
    page.fill("#postcode", "99999")
    page.fill("#city", "Bremen")
    page.fill("#street_1", "Hauptstrasse 7")
    problems = verify_address_values(page, fields, ADDRESS)
    assert any("postcode" in p for p in problems)
    assert any("city" in p for p in problems)
    assert any("street" in p for p in problems)
    assert any("house number" in p for p in problems)


def test_verify_address_values_rejects_partial_matches(fake_checkout_page):
    page = fake_checkout_page
    fields = find_address_fields(page)
    page.fill("#postcode", "15711")
    page.fill("#city", "Koenigs")
    page.fill("#street_1", "Nebenbahnhofstrasse 12")
    problems = verify_address_values(page, fields, ADDRESS)
    assert any("city mismatch" in problem for problem in problems)
    assert any("street mismatch" in problem for problem in problems)

    page.fill("#street_1", "Bahnhofstrasse 12 Hinterhaus")
    problems = verify_address_values(page, fields, ADDRESS)
    assert any("house number" in problem for problem in problems)


def test_set_country_visible_even_when_already_selected(fake_checkout_page):
    """Task 5 §6 step 1 must be inside the recording: re-selecting an
    already-selected country still clicks the control and re-fires change."""
    page = fake_checkout_page
    page.evaluate("""() => {
        const sel = document.getElementById('country_id');
        sel.value = 'DE';
        window.__changeCount = 0;
        sel.addEventListener('change', () => window.__changeCount++);
    }""")
    assert set_country(page, "Deutschland")
    assert page.evaluate("window.__changeCount") >= 1
    assert page.eval_on_selector("#country_id", "el => el.value") == "DE"
    # a select that cannot be re-selected to the target must report failure
    page.evaluate("document.getElementById('country_id').value = ''")
    assert set_country(page, "Atlantis") is False


def test_set_country_recovers_when_magento_resets_the_select(fake_checkout_page):
    """Magento empties the country select while it re-renders the region list.

    Reproduces the nutrimmun failure: the first change is wiped by the shop,
    and set_country must notice that and re-apply the value.
    """
    page = fake_checkout_page.context.browser.new_context().new_page()
    page.set_content("""
        <select id="country_id" name="country_id">
          <option value="">Bitte wählen</option>
          <option value="DE">Deutschland</option>
        </select>
        <script>
          window.__attempts = 0;
          const el = document.getElementById('country_id');
          el.addEventListener('change', () => {
            if (window.__attempts++ === 0) {
              setTimeout(() => { el.value = ''; }, 80);
            }
          });
        </script>
    """)
    assert set_country(page, "Deutschland")
    assert page.input_value("#country_id") == "DE"
    page.context.close()
