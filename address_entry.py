"""address_entry.py - deterministic QWFV checkout address-entry scenario.

Kept separate from capture_address_video.py for unit testing (Task 5,
deliverable 2). Implements the core recording scenario:

1. country = Deutschland,
2. postcode click + type, poll for city autofill,
3. city letter-by-letter (500-700 ms per letter) + mouse-click suggestion,
4. street letter-by-letter + mouse-click suggestion,
5. house number appended after the street separated by a blank (or into a
   separate house-number field when the checkout has one).

The QWFV Chrome extension renders its autocomplete list as
``.q-autocomplete-container > ul.q-autocomplete-suggestions >
li.q-autocomplete-suggestion`` (verified against
extensions/qwfv-integration-chrome-extension-1.0.0/content.bundle.js) and
marks autofilled values with ``qvalue="true"`` / ``qoriginalvalue``. The
selectors below are configurable module constants; generic
``[role=option]``/``[role=listbox] li`` fallbacks cover other builds.
"""
from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeout

Q_DIALOG = "#q-dialog"


def _dialog_text(page: Page) -> str:
    try:
        dlg = page.locator(Q_DIALOG)
        if dlg.count() and dlg.first.is_visible():
            return dlg.inner_text(timeout=800) or ""
    except PlaywrightTimeout:
        pass
    return ""


def dismiss_q_dialog(page: Page, timeout_ms: float = 3000) -> bool:
    """Close the extension's modal (#q-dialog) if it is open.

    qWFV pops a dialog such as "Sie haben kein Land eingegeben" that covers
    the form and intercepts pointer events; clicks then time out unless it
    is dismissed first. Returns True when a dialog was closed.
    """
    try:
        dlg = page.locator(Q_DIALOG)
        if dlg.count() == 0 or not dlg.first.is_visible():
            return False
        for closer in (".q-dialog-close", "#q-dialog-close", "button.q-positiveButton",
                       "button.q-negativeButton", ".q-dialog-footer button"):
            btn = dlg.locator(closer)
            if btn.count():
                try:
                    btn.first.click(timeout=2000)
                except PlaywrightTimeout:
                    continue
                break
        else:
            page.keyboard.press("Escape")
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            if not dlg.first.is_visible():
                return True
            time.sleep(0.15)
    except PlaywrightTimeout:
        pass
    return False

# --- extension / suggestion DOM (inspect DevTools once, adjust here) -------
SUGGESTION_CONTAINER = ".q-autocomplete-container"
SUGGESTION_ITEM = (
    ".q-autocomplete-suggestions li.q-autocomplete-suggestion, "
    ".q-autocomplete-suggestions li, "
    "[role=listbox] [role=option], [role=listbox] li, "
    ".q-autocomplete-suggestion"
)
# Attribute the extension puts on a value it filled automatically.
AUTOFILL_ATTR = "qvalue"
# Marks that qWFV has initialized on the form (postcode check binding).
EXT_READY_SELECTOR = 'input[qautocomplete="on"], [qaddresscheck="on"]'


def wait_for_extension_ready(page: Page, timeout_ms: float = 12000) -> bool:
    """True once qWFV attached to the checkout (typing before this yields
    a stale 'no country' state where autofill/suggestions never fire)."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        try:
            if page.locator(EXT_READY_SELECTOR).count():
                return True
        except PlaywrightTimeout:
            pass
        time.sleep(0.4)
    return False

# Candidate selectors per checkout field, most Magento-specific first.
COUNTRY_SELECTORS: tuple[str, ...] = (
    "select#country_id", "select[name*='country' i]", "select#country",
    "#country", "[data-role=country] select",
    "input[name*='country' i]", "#country-input",
)
POSTCODE_SELECTORS: tuple[str, ...] = (
    "input#postcode", "input[name='postcode']", "input[name*='zip' i]",
    "input[name*='plz' i]", "input[autocomplete='postal-code']",
    "#zip", "#zip-city-field", "input[name*='postal' i]",
)
CITY_SELECTORS: tuple[str, ...] = (
    "input#city_1", "input#city", "input[name='city']",
    "input[name*='city' i]", "input[autocomplete='address-level2']",
)
STREET_SELECTORS: tuple[str, ...] = (
    "input#street_1", "input[name='street[0]']", "input[name='street[]']",
    "input#street0", "input[name*='street' i]",
    "input[autocomplete='address-line1']",
)
HOUSE_NO_SELECTORS: tuple[str, ...] = (
    "input#street_2", "input[name='street[1]']", "input#street1",
    "input[name*='housenum' i]", "input[autocomplete='address-line2']",
)

# Timing per the task: 500-700 ms pause after every typed letter.
LETTER_PAUSE_RANGE = (0.50, 0.70)
# How long to poll the city input after the postcode before deciding the
# extension did not autofill (autofill is async).
AUTOFILL_POLL_SECONDS = 3.0
AUTOFILL_POLL_TICK = 0.3
# Extra wait after the last letter while the list may still arrive.
SUGGESTION_SETTLE_SECONDS = 1.5


@dataclass
class AddressFields:
    """Locators for the checkout address form (None when absent)."""

    country: Locator | None = None
    postcode: Locator | None = None
    city: Locator | None = None
    street: Locator | None = None
    house_no: Locator | None = None


@dataclass
class ScenarioResult:
    country_set: bool = False
    country_label: str | None = None
    postcode_typed: bool = False
    city_autofilled: bool = False
    city_selected_from_suggestions: bool = False
    street_suggested: bool = False
    street_typed_manually: bool = False
    house_no: str | None = None
    house_no_mode: str | None = None  # "appended" | "separate_field"
    errors: list[str] = field(default_factory=list)

    def to_record(self) -> dict[str, Any]:
        return {
            "country_set": self.country_set,
            "country_label": self.country_label,
            "postcode_typed": self.postcode_typed,
            "city_autofilled": self.city_autofilled,
            "city_selected_from_suggestions": self.city_selected_from_suggestions,
            "street_suggested": self.street_suggested,
            "street_typed_manually": self.street_typed_manually,
            "house_no_mode": self.house_no_mode,
            "errors": list(self.errors),
        }


def _first_visible(page: Page, selectors: tuple[str, ...]) -> Locator | None:
    """First selector from `selectors` that matches exactly one visible node."""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            if loc.is_visible():
                return loc
        except PlaywrightTimeout:
            continue
    return None


def find_address_fields(page: Page) -> AddressFields:
    """Resolve all checkout address inputs using the candidate selector sets."""
    return AddressFields(
        country=_first_visible(page, COUNTRY_SELECTORS),
        postcode=_first_visible(page, POSTCODE_SELECTORS),
        city=_first_visible(page, CITY_SELECTORS),
        street=_first_visible(page, STREET_SELECTORS),
        house_no=_first_visible(page, HOUSE_NO_SELECTORS),
    )


def wait_for_address_form(
    page: Page,
    timeout_ms: float = 15000,
    tick_ms: float = 250,
) -> AddressFields | None:
    """Poll until postcode + street (or city) inputs are visible, then return."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        fields = find_address_fields(page)
        postcode_ready = fields.postcode is not None
        address_ready = fields.street is not None or fields.city is not None
        if postcode_ready and address_ready:
            return fields
        time.sleep(tick_ms / 1000.0)
    return None


def _normalized(text: str | None) -> str:
    return " ".join((text or "").split()).casefold()


def find_suggestion(page: Page, target: str, container: str | None = None) -> Locator | None:
    """Return a visible suggestion option whose text matches `target`.

    The extension list is shop-specific; match by trimmed, case-folded text
    on SUGGESTION_ITEM (tolerating German transliteration such as
    "Bahnhofstraße" vs "Bahnhofstrasse"), then fall back to any visible
    option-like node anywhere in the DOM with that exact text.
    """
    wanted = _normalized(target)
    wanted_key = _address_key(target)
    scopes = [container] if container else [None, SUGGESTION_CONTAINER]
    for scope in scopes:
        root = page.locator(scope) if scope else page
        try:
            items = root.locator(SUGGESTION_ITEM)
            count = min(items.count(), 30)
        except PlaywrightTimeout:
            continue
        for i in range(count):
            item = items.nth(i)
            try:
                if not item.is_visible():
                    continue
                text = _normalized(item.inner_text(timeout=1000))
            except PlaywrightTimeout:
                continue
            if text == wanted or _address_key(text) == wanted_key:
                return item
    # generic fallback: exact-text node inside any open popup/list container
    try:
        generic = page.get_by_text(target.strip(), exact=True)
        for i in range(min(generic.count(), 20)):
            node = generic.nth(i)
            try:
                if node.is_visible() and node.evaluate(
                    "el => !!el.closest('ul,ol,[role=listbox],[role=combobox],"
                    ".q-autocomplete-container,.q-dialog')"
                ):
                    return node
            except PlaywrightTimeout:
                continue
    except PlaywrightTimeout:
        pass
    return None


def visible_suggestions(page: Page) -> list[str]:
    """Texts of all currently visible suggestion options (for debugging)."""
    texts: list[str] = []
    try:
        items = page.locator(SUGGESTION_ITEM)
        for i in range(min(items.count(), 30)):
            item = items.nth(i)
            if item.is_visible():
                texts.append(item.inner_text(timeout=1000).strip())
    except PlaywrightTimeout:
        pass
    return texts


def _wait_country_value(loc: Locator, value: str, timeout: float = 2.0,
                        settle: float = 0.4) -> bool:
    """True when the select reports `value` and keeps it for `settle` seconds.

    Magento re-renders the country select after a change (region list load),
    so reading the value once right after `select_option` is not enough.
    """
    deadline = time.monotonic() + timeout
    stable_since: float | None = None
    while time.monotonic() < deadline:
        try:
            current = loc.input_value(timeout=500)
        except PlaywrightTimeout:
            current = None
        if current == value:
            stable_since = stable_since or time.monotonic()
            if time.monotonic() - stable_since >= settle:
                return True
        else:
            stable_since = None
        time.sleep(0.15)
    return False


def set_country(page: Page, label: str = "Deutschland", *,
                allow_retry: bool = True) -> bool:
    """Set the checkout country, preferring the native <select>.

    Returns True when the control afterwards reports the target country
    (label or ISO name contained, case-insensitive).
    """
    wanted = _normalized(label)
    loc = _first_visible(page, COUNTRY_SELECTORS)
    if loc is None:
        return False
    try:
        tag = loc.evaluate("el => el.tagName.toLowerCase()")
    except PlaywrightTimeout:
        tag = "select"
    # Task 5 §6 step 1 belongs to the recorded scenario, so even when the
    # field already shows the target country (primed before recording) we
    # re-run the *visible* interaction: click the control and re-select the
    # same option.
    try:
        if tag == "select":
            loc.click(timeout=3000)  # visible interaction for the recording
            target = loc.evaluate(
                """(el, wanted) => {
                    const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    const w = norm(wanted);
                    const options = Array.from(el.options);
                    const exact = options.find(o => norm(o.text) === w);
                    const hit = exact || options.find(o => {
                        const t = norm(o.text);
                        return t && (t.includes(w) || w.includes(t));
                    });
                    return hit ? {value: hit.value, text: hit.text} : null;
                }""",
                label,
            )
            if not target:
                return False
            # Select by value: an index drifts when Magento re-renders the
            # option list after the country change. Playwright already fires
            # the native input/change events, so no synthetic events on top
            # (a second change made knockout reset the select to "").
            for _ in range(3):
                loc.select_option(value=target["value"])
                if _wait_country_value(loc, target["value"]):
                    break
                dismiss_q_dialog(page)
            else:
                return False
        else:
            # text input (Hyva / one-step checkout): click, clear, type, pick
            loc.click()
            loc.fill("")
            page.keyboard.type(label, delay=60)
            hit = find_suggestion(page, label)
            if hit is not None:
                hit.click()
            else:
                page.keyboard.press("Enter")
        # The extension may answer with a dialog. Do not fail on it blindly:
        # dismiss first, then trust the actual control value.
        dismiss_q_dialog(page)
        shown = _normalized(
            loc.input_value(timeout=2000) if tag != "select"
            else loc.locator("option:checked").inner_text(timeout=2000)
        )
        if not (wanted and (wanted in shown or shown in wanted)):
            if not allow_retry:
                return False
            # a stale "no country" state: one recovery re-selection
            if not set_country(page, label, allow_retry=False):
                return False
            shown = _normalized(
                loc.input_value(timeout=2000) if tag != "select"
                else loc.locator("option:checked").inner_text(timeout=2000)
            )
        return bool(wanted and (wanted in shown or shown in wanted))
    except PlaywrightTimeout:
        dismiss_q_dialog(page)
        return False


def _read_value(loc: Locator | None) -> str:
    if loc is None:
        return ""
    try:
        return loc.input_value(timeout=1500) or ""
    except PlaywrightTimeout:
        return ""


def _extension_filled(loc: Locator) -> bool:
    try:
        return loc.get_attribute(AUTOFILL_ATTR, timeout=1000) == "true"
    except PlaywrightTimeout:
        return False


def _address_key(text: str | None) -> str:
    """Comparison key tolerant to case, spacing and German transliteration.

    Lets "Bahnhofstraße" match "Bahnhofstrasse" while still catching a click
    on the wrong suggestion ("Hauptstrasse" vs "Bahnhofstrasse").
    """
    key = _normalized(text)
    for source, target in (("ß", "ss"), ("ä", "ae"), ("ö", "oe"), ("ü", "ue")):
        key = key.replace(source, target)
    return key.strip(" ,.")


def verify_address_values(
    page: Page, fields: AddressFields, address: dict[str, str | None]
) -> list[str]:
    """Post-condition: the form must hold the address from the database.

    Returns a list of human-readable mismatches; the caller records them as
    scenario errors, so a video with a wrong postcode/city/street (wrong
    suggestion clicked, value overwritten by the shop) is never uploaded as
    a success.
    """
    problems: list[str] = []

    expected_postcode = re.sub(r"\s+", "", address.get("postcode") or "")
    if expected_postcode:
        actual_postcode = re.sub(r"\s+", "", _read_value(fields.postcode))
        if fields.postcode is None or actual_postcode != expected_postcode:
            problems.append(
                f"postcode mismatch: {actual_postcode!r} != {expected_postcode!r}")

    expected_city = _address_key(address.get("city"))
    if expected_city:
        actual_city = _address_key(_read_value(fields.city))
        if fields.city is None or not actual_city:
            problems.append("city value missing after the scenario")
        elif expected_city not in actual_city and actual_city not in expected_city:
            problems.append(f"city mismatch: {actual_city!r} vs {expected_city!r}")

    expected_street = _address_key(address.get("street"))
    if expected_street:
        raw_street = _read_value(fields.street)
        actual_street = _address_key(raw_street)
        if fields.street is None or not actual_street:
            problems.append("street value missing after the scenario")
        elif expected_street not in actual_street:
            problems.append(
                f"street mismatch: {actual_street!r} vs {expected_street!r}")

        house_no = _normalized(address.get("house_no"))
        if house_no:
            if fields.house_no is not None:
                actual_house = _normalized(_read_value(fields.house_no))
                if actual_house != house_no:
                    problems.append(
                        f"house number mismatch: {actual_house!r} != {house_no!r}")
            elif house_no not in _normalized(raw_street).split():
                problems.append(
                    f"house number {house_no!r} not appended to the street")

    return problems


def _click_field(page: Page, loc: Locator) -> None:
    """Click an input, clearing the qWFV modal if it steals the click."""
    loc.scroll_into_view_if_needed(timeout=5000)
    try:
        loc.click(timeout=3000)
    except PlaywrightTimeout:
        if dismiss_q_dialog(page):
            loc.click(timeout=5000)
        else:
            raise


def _clear_field(page: Page, loc: Locator) -> None:
    """Empty an input so typing appends nothing to a pre-filled value.

    A persistent Chrome profile can restore a saved postcode/city/street, and
    typing on top of it would record a corrupted address.
    """
    try:
        loc.fill("", timeout=2000)
    except PlaywrightTimeout:
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")


def click_and_type(page: Page, loc: Locator, text: str, delay_ms: int = 120) -> None:
    """Real mouse click into the field, clear it, then type visibly."""
    _click_field(page, loc)
    _clear_field(page, loc)
    page.keyboard.type(text, delay=delay_ms)


def type_letter_by_letter(
    page: Page,
    loc: Locator,
    value: str,
    *,
    pause_range: tuple[float, float] = LETTER_PAUSE_RANGE,
    log: Callable[[str], None] | None = None,
    on_dialog: Callable[[str], None] | None = None,
    clear: bool = True,
) -> Locator | None:
    """Click the field, clear it and type `value` one letter at a time.

    After every letter wait 500-700 ms (the extension needs the pause to
    fetch candidates), then look for the target in the suggestion list. On
    the first hit return the matching option locator without clicking it;
    the caller performs the required *mouse* selection. Returns None when
    the list never contained the exact value (the typed text stays in the
    field for manual completion).
    """
    log = log or (lambda msg: None)
    loc.scroll_into_view_if_needed(timeout=5000)
    _click_field(page, loc)
    if clear:
        _clear_field(page, loc)
    for ch in value:
        page.keyboard.type(ch, delay=40)
        time.sleep(random.uniform(*pause_range))
        hit = find_suggestion(page, value)
        if hit is not None:
            log(f"suggestion matched while typing: {value!r}")
            return hit
        dialog_text = _dialog_text(page)
        if dialog_text:
            log(f"q-dialog appeared while typing; dismissing and continuing")
            dismiss_q_dialog(page)
            if on_dialog:
                on_dialog(dialog_text)
    # give the async service a final chance after the whole word is typed
    deadline = time.monotonic() + SUGGESTION_SETTLE_SECONDS
    while time.monotonic() < deadline:
        hit = find_suggestion(page, value)
        if hit is not None:
            return hit
        time.sleep(0.2)
    log(f"no exact suggestion for {value!r}; visible={visible_suggestions(page)[:8]}")
    return None


def _close_open_suggestions(page: Page) -> None:
    """Dismiss a lingering dropdown without submitting anything."""
    try:
        page.keyboard.press("Escape")
    except PlaywrightTimeout:
        pass


def run_address_entry(
    page: Page,
    address: dict[str, str | None],
    fields: AddressFields | None = None,
    *,
    country_label: str = "Deutschland",
    log: Callable[[str], None] | None = None,
) -> ScenarioResult:
    """Execute the recorded scenario. Never submits the order.

    `address` must contain postcode, city, street, house_no (guaranteed by
    the caller after the Impressum fallback).
    """
    log = log or (lambda msg: None)
    res = ScenarioResult()
    postcode = (address.get("postcode") or "").strip()
    city = (address.get("city") or "").strip()
    street = (address.get("street") or "").strip()
    house_no = (address.get("house_no") or "").strip()

    fields = fields or find_address_fields(page)

    # 0. give the extension a moment to bind to the freshly rendered form
    if not wait_for_extension_ready(page):
        res.errors.append("extension not bound to the form within 12s")
        log("WARNING: qWFV did not attach to the form yet")

    # 1. country
    try:
        res.country_set = set_country(page, country_label)
    except Exception as exc:
        res.errors.append(f"country: {type(exc).__name__}: {exc}")
    res.country_label = country_label if res.country_set else None
    if not res.country_set:
        res.errors.append("country not set")

    # 2. postcode: click so the pointer shows up, then type
    if fields.postcode is None or not postcode:
        res.errors.append("postcode field or value missing")
        return res
    # City value before the postcode is known: a persistent profile can
    # restore a saved address, and that must not be mistaken for autofill.
    city_before = _read_value(fields.city).strip()
    try:
        click_and_type(page, fields.postcode, postcode)
        # qWFV validates the postcode (city autofill, dialogs) on blur only
        page.keyboard.press("Tab")
        res.postcode_typed = True
    except Exception as exc:
        res.errors.append(f"postcode: {type(exc).__name__}: {exc}")
        return res

    # a "no country entered" style dialog can pop now - it must not block later clicks
    txt = _dialog_text(page)
    if txt and "land" in txt.casefold():
        log("extension claims no country entered; re-selecting country")
        set_country(page, country_label)
    dismiss_q_dialog(page)

    # 3. poll for async city autofill before typing anything into the city
    deadline = time.monotonic() + AUTOFILL_POLL_SECONDS
    try:
        while time.monotonic() < deadline:
            if fields.city is not None and (
                ((_read_value(fields.city).strip()
                  and _read_value(fields.city).strip() != city_before)
                 or _extension_filled(fields.city))
            ):
                res.city_autofilled = True
                break
            time.sleep(AUTOFILL_POLL_TICK)
    except Exception as exc:
        res.errors.append(f"autofill poll: {exc}")
    log(f"city autofill={'yes' if res.city_autofilled else 'no'}")

    def handle_dialog(text: str) -> None:
        if "land" in text.casefold():
            log("dialog about missing country during typing; re-selecting")
            set_country(page, country_label)

    # 4. city by letters only when the extension did not autofill it
    if not res.city_autofilled and fields.city is not None and city:
        try:
            # focusing the city blurs the postcode -> late autofill chance
            _click_field(page, fields.city)
            time.sleep(1.0)
            value_now = _read_value(fields.city).strip()
            if (value_now and value_now != city_before) or _extension_filled(fields.city):
                res.city_autofilled = True
            else:
                hit = type_letter_by_letter(page, fields.city, city, log=log,
                                            on_dialog=handle_dialog)
                if hit is not None:
                    _click_field(page, hit)  # real mouse selection
                    res.city_selected_from_suggestions = True
                else:
                    # The task requires a mouse click on the suggestion list;
                    # a silent manual fallback must not pass as success.
                    res.errors.append(
                        "city: no matching suggestion, value typed manually")
                    _close_open_suggestions(page)
        except Exception as exc:
            res.errors.append(f"city: {type(exc).__name__}: {exc}")

    # 5. street by letters + mouse selection
    if fields.street is not None and street:
        try:
            hit = type_letter_by_letter(page, fields.street, street, log=log,
                                        on_dialog=handle_dialog)
            if hit is not None:
                _click_field(page, hit)
                res.street_suggested = True
                time.sleep(random.uniform(*LETTER_PAUSE_RANGE))
            else:
                res.street_typed_manually = True
                res.errors.append(
                    "street: no matching suggestion, value typed manually")
                _close_open_suggestions(page)
        except Exception as exc:
            res.errors.append(f"street: {type(exc).__name__}: {exc}")
    else:
        res.errors.append("street field or value missing")

    # 6. house number
    if house_no:
        try:
            if fields.house_no is not None:
                _click_field(page, fields.house_no)
                _clear_field(page, fields.house_no)
                page.keyboard.type(house_no, delay=90)
                res.house_no_mode = "separate_field"
            elif fields.street is not None:
                # append " <house_no>" to the selected suggestion without
                # refilling (a refill would discard the selected suggestion)
                current = _read_value(fields.street)
                if _normalized(house_no) not in _normalized(current).split():
                    _click_field(page, fields.street)
                    page.keyboard.press("End")
                    page.keyboard.type(f" {house_no}", delay=90)
                res.house_no_mode = "appended"
            res.house_no = house_no
            _close_open_suggestions(page)
            dismiss_q_dialog(page)
        except Exception as exc:
            res.errors.append(f"house_no: {type(exc).__name__}: {exc}")

    # 7. post-condition: the recorded form must hold the DB address, otherwise
    # a wrong suggestion click or a shop-side overwrite would be uploaded.
    try:
        problems = verify_address_values(page, fields, address)
    except Exception as exc:
        problems = [f"verification: {type(exc).__name__}: {exc}"]
    for problem in problems:
        log(f"address check: {problem}")
    res.errors.extend(problems)
    return res
