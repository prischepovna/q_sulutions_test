"""capture_address_video.py - Task 5: record the postal-address entry on the
Magento checkout with the QWFV address-autofill Chrome extension.

For every company in PostgreSQL that has no video yet:
1. ensure postcode/city/street/house_no (Task 3 Impressum fallback),
2. open the shop, add a product, reach the checkout address form (Task 4),
   all inside one headed persistent Chromium profile that loads the QWFV
   extension (required: extensions never load in incognito contexts),
3. start a per-page screencast exactly when the form is visible, with
   cursor + click highlighting (playwright>=1.59 Screencast API),
4. run the deterministic address-entry scenario from address_entry.py,
5. stop the recording, upload it via the Task 1 POST /upload endpoint and
   update the companies row, writing a per-company results JSON.

Usage:
    python capture_address_video.py --limit 1 --company "ACME GmbH"
    python capture_address_video.py --stop-on-first --output address_results.json
"""
from __future__ import annotations

import argparse
from inspect import signature
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

from dotenv import dotenv_values
import psycopg2
from psycopg2.extras import RealDictCursor

from impressum import CompanyStatus, process_company
from video_client import UploadVideo
from qscript import INJECT_EFFECTS_JS
from address_entry import (
    SUGGESTION_CONTAINER,
    ScenarioResult,
    find_address_fields,
    run_address_entry,
    wait_for_address_form,
)

# Task 4 knowledge reused for the deterministic cart -> checkout walk.
from magento_cart_agent import (
    ADD_TO_CART,
    CART_CONTROL,
    CHECKOUT_CONTROL,
    CHECKOUT_PATH,
    blocked_marker,
    normalize_url,
)

DEFAULT_EXTENSION_DIR = "extensions/qwfv-integration-chrome-extension-1.0.0"
DEFAULT_PROFILE_DIR = ".chrome-profile"
DEFAULT_VIDEO_DIR = "address_videos"
DEFAULT_SERVER = "http://localhost:8010"
DEFAULT_OUTPUT = "address_video_results.json"

PRODUCT_LINK = (
    ".product-item-link:visible, a[data-product-link]:visible, "
    ".product-item a:visible, .product-card a:visible"
)
CONSENT_BUTTON = re.compile(
    r"\b(?:accept(?: all|ieren)?|alle akzeptieren|akzeptieren|einwilligen|"
    r"zustimmen|verstanden|got it|i agree|allow all|accept cookies|"
    r"cookie (?:einstellungen )?bestätigen)\b", re.I,
)
CLOSE_BUTTON = re.compile(
    r"\b(?:close|schließen|später|later|no thanks|nicht jetzt|newsletter)\b", re.I,
)


def _configure_stdio() -> None:
    """Keep logging alive for non-ASCII names (German umlauts, Cyrillic).

    A Windows console in cp1251/cp1252 raises UnicodeEncodeError on
    ``print("München")`` and would abort the recorded scenario mid-way.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def load_env_file(argv: list[str] | None = None) -> None:
    """Load `.env` (or --env-file) before argparse reads env-based defaults.

    Two quirks are handled here:
    * `parse_args` builds defaults from `os.environ`, so the file must be read
      first, otherwise QWFV_*/DEEPSEEK_MODEL values in `.env` are ignored.
    * importing `magento_cart_agent` sets PYTHON_DOTENV_DISABLED=1 (for Browser
      Use), which makes `load_dotenv()` a no-op process-wide. Reading the
      values with `dotenv_values` keeps `.env` working for this tool.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    env_file = Path(".env")
    for index, arg in enumerate(argv):
        if arg == "--env-file" and index + 1 < len(argv):
            env_file = Path(argv[index + 1])
        elif arg.startswith("--env-file="):
            env_file = Path(arg.split("=", 1)[1])
    if not env_file.is_file():
        return
    for key, value in dotenv_values(env_file).items():
        if value is not None:
            os.environ.setdefault(key, value)  # never override the real env


def make_logger(company: str) -> Callable[[str], None]:
    def log(msg: str) -> None:
        line = f"[{company}] {msg}"
        try:
            print(line, flush=True)
        except UnicodeEncodeError:
            # stdout could not be reconfigured (e.g. a captured stream):
            # degrade the offending characters instead of crashing the run.
            encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
            print(line.encode(encoding, "replace").decode(encoding, "replace"),
                  flush=True)
    return log


# --------------------------------------------------------------------------
# database
# --------------------------------------------------------------------------

def get_db_connection(retries: int = 3, delay: float = 1.0):
    """Connect to the Task 1 PostgreSQL using DB_* environment variables."""
    # No hard-coded credentials (Task 5 constraints): the password must come
    # from the environment / .env, never from a default in the source.
    password = os.environ.get("DB_PASSWORD")
    if not password:
        raise RuntimeError(
            "DB_PASSWORD is not set; configure it in .env (see .env.example)")
    params = dict(
        host=os.environ.get("DB_HOST", "localhost"),
        port=os.environ.get("DB_PORT", "5432"),
        dbname=os.environ.get("DB_NAME", "videos"),
        user=os.environ.get("DB_USER", "video_user"),
        password=password,
        cursor_factory=RealDictCursor,
        connect_timeout=5,
    )
    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return psycopg2.connect(**params)
        except psycopg2.OperationalError as exc:
            last = exc
            if attempt < retries:
                time.sleep(delay)
    raise last or RuntimeError("Failed to connect to database")


def fetch_companies_without_video(
    cur: Any, company_name: str | None = None, limit: int | None = None
) -> list[dict[str, Any]]:
    """Companies with no videos row carrying a non-empty video_url (Task 5 §2)."""
    query = (
        "SELECT c.id, c.company_name, c.web, c.postcode, c.city, c.street, "
        "c.house_no, c.status "
        "FROM companies c "
        "LEFT JOIN videos v ON v.company_name = c.company_name "
        "  AND COALESCE(v.video_url, '') <> '' "
        "WHERE v.company_name IS NULL"
    )
    params: list[Any] = []
    if company_name:
        query += " AND c.company_name = %s"
        params.append(company_name)
    query += " ORDER BY c.id"
    if limit is not None:
        query += " LIMIT %s"
        params.append(limit)
    cur.execute(query, tuple(params))
    return list(cur.fetchall())


def ensure_postal_address(
    conn: Any,
    company: dict[str, Any],
    api_key: str | None,
    model: str | None,
    log: Callable[[str], None],
) -> tuple[dict[str, str | None] | None, str]:
    """Return (address, source). source is 'DB' or 'Impressum'.

    Never overwrites non-empty columns; a company whose address cannot be
    completed after the Task 3 extraction is marked status=3 and skipped.
    """
    cols = ("postcode", "city", "street", "house_no")
    address = {c: (company.get(c) or "").strip() or None for c in cols}
    source = "DB"

    if not all(address.values()):
        if not (company.get("web") or "").strip():
            mark_company(conn, company["id"], status=int(CompanyStatus.ADDRESS_INCOMPLETE))
            log("no website and incomplete address -> skipped")
            return None, "DB"
        log("address incomplete, running Impressum extraction (Task 3)...")
        result = process_company(company["web"], company_name=company["company_name"],
                                 api_key=api_key, model=model)
        postal = (result.raw_json or {}).get("postal_address") or {}
        for col in cols:
            if not address[col]:
                value = (postal.get(col) or "").strip() or None
                if value:
                    address[col] = value
                    source = "Impressum"
        complete = all(address.values())
        mark_company(
            conn,
            company["id"],
            # Task 5 §3: a row whose address cannot be completed after the
            # extraction is marked ADDRESS_INCOMPLETE (3), whatever stage
            # (link fetch, LLM, validation) failed.
            status=int(CompanyStatus.OK if complete
                       else CompanyStatus.ADDRESS_INCOMPLETE),
            address=address if source == "Impressum" else None,
        )
        if not complete:
            log(f"address still incomplete after Impressum (status={int(result.status)}) -> skipped")
            return None, source

    return address, source


def mark_company(
    conn: Any,
    company_id: int,
    status: int | None = None,
    address: dict[str, str | None] | None = None,
) -> None:
    """Update companies status/address and updated_at (psycopg2 %s only)."""
    sets, params = [], []
    if address:
        for col in ("postcode", "city", "street", "house_no"):
            if address.get(col):
                sets.append(f"{col} = COALESCE(NULLIF({col}, ''), %s)")
                params.append(address[col])
    if status is not None:
        sets.append("status = %s")
        params.append(status)
    if not sets:
        return
    sets.append("updated_at = NOW()")
    params.append(company_id)
    with conn.cursor() as cur:
        cur.execute(f"UPDATE companies SET {', '.join(sets)} WHERE id = %s", tuple(params))
    conn.commit()


# --------------------------------------------------------------------------
# browser
# --------------------------------------------------------------------------

def launch_context(p, extension_dir: Path, profile_dir: Path, width: int, height: int,
                   fresh_profile: bool):
    """Headed persistent Chromium with the QWFV extension side-loaded.

    launch()+new_context() never load extensions and Chrome/Edge forbid
    --load-extension, so this must be the bundled Chromium in a real
    user_data_dir (Task 5 §1).
    """
    if not (extension_dir / "manifest.json").exists():
        raise SystemExit(
            f"Extension manifest not found in {extension_dir}. Unzip "
            "qwfv-integration-chrome-extension-1.0.0.zip there first."
        )
    manifest = json.loads((extension_dir / "manifest.json").read_text(encoding="utf-8-sig"))
    extension_dir = extension_dir.resolve()
    profile_dir = profile_dir.resolve()
    worker_script = manifest.get("background", {}).get("service_worker")
    prepared_dir = profile_dir / "qwfv-unpacked"
    if not worker_script and prepared_dir.is_relative_to(extension_dir):
        raise SystemExit("The Chromium profile must be outside the unpacked QWFV extension.")
    if fresh_profile and extension_dir.is_relative_to(profile_dir):
        raise SystemExit("Cannot reset a Chromium profile that contains the QWFV extension.")
    if fresh_profile and profile_dir.exists():
        shutil.rmtree(profile_dir, ignore_errors=True)
    profile_dir.mkdir(parents=True, exist_ok=True)
    if not worker_script:
        # Keep the original archive intact and give the prepared extension a
        # stable path (and Chromium extension ID) for this persistent profile.
        bundled_worker = Path(__file__).resolve().parent / DEFAULT_EXTENSION_DIR / "background.js"
        shutil.copytree(extension_dir, prepared_dir, dirs_exist_ok=True)
        worker_script = "qwfv-background.js"
        shutil.copyfile(bundled_worker, prepared_dir / worker_script)
        manifest["background"] = {"service_worker": worker_script}
        (prepared_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        extension_dir = prepared_dir
    context = p.chromium.launch_persistent_context(
        str(profile_dir),
        headless=False,
        args=[
            f"--disable-extensions-except={extension_dir.resolve()}",
            f"--load-extension={extension_dir.resolve()}",
        ],
        viewport={"width": width, "height": height},
    )
    try:
        def is_extension_worker(worker):
            url = urlsplit(worker.url)
            return url.scheme == "chrome-extension" and url.path == f"/{worker_script}"

        worker = next((w for w in context.service_workers if is_extension_worker(w)), None)
        if worker is None:
            worker = context.wait_for_event(
                "serviceworker", predicate=is_extension_worker, timeout=10000
            )
        info = worker.evaluate("""() => typeof qwfvHealth === 'function'
            ? qwfvHealth()
            : { id: chrome.runtime.id, ...chrome.runtime.getManifest() }""")
        if (info["name"] != manifest["name"] or info["version"] != manifest["version"]
                or info["id"] != urlsplit(worker.url).netloc):
            raise ValueError(f"unexpected extension worker: {worker.url}")
        print(f"[*] QWFV extension service worker: {info['id']}", flush=True)
    except Exception as exc:
        context.close()
        raise SystemExit(f"Could not verify QWFV extension: {exc}") from exc
    return context


def detect_extension(page) -> str | None:
    """Extension id from any chrome-extension:// resource injected in the page."""
    try:
        return page.evaluate(
            """() => {
                const el = document.querySelector(
                    'link[href^="chrome-extension://"], script[src^="chrome-extension://"]');
                return el ? (el.href || el.src).split('/')[2] : null;
            }"""
        )
    except Exception:
        return None


def dismiss_overlays(page, log: Callable[[str], None], rounds: int = 3) -> None:
    """Best-effort cookie/newsletter gate removal (same heuristics as Task 4)."""
    for _ in range(rounds):
        clicked = False
        try:
            controls = page.locator("a:visible, button:visible, [role=button]:visible")
            for i in range(min(controls.count(), 80)):
                el = controls.nth(i)
                try:
                    label = (el.inner_text(timeout=300) or "").strip()
                except Exception:
                    continue
                if CONSENT_BUTTON.search(label) and not CLOSE_BUTTON.search(label):
                    el.click(timeout=1500)
                    clicked = True
                    log(f"dismissed overlay: {label[:40]!r}")
                    break
        except Exception:
            pass
        if not clicked:
            return
        page.wait_for_timeout(600)


def click_first_matching(page, pattern: re.Pattern, selector: str) -> bool:
    try:
        items = page.locator(selector)
        for i in range(min(items.count(), 60)):
            el = items.nth(i)
            try:
                label = (el.inner_text(timeout=300) or el.get_attribute("aria-label")
                         or el.get_attribute("value") or "").strip()
            except Exception:
                continue
            if pattern.search(label) and el.is_visible() and not el.is_disabled():
                el.scroll_into_view_if_needed(timeout=2000)
                el.click(timeout=4000)
                return True
    except Exception:
        pass
    return False


def iter_product_candidates(page, base_url: str, log: Callable[[str], None]) -> list[str]:
    """Candidate product URLs from Magento sitemaps + search, best guesses first."""
    candidates: list[str] = []
    for path in ("sitemap.xml", "pub/sitemap.xml", "media/sitemap/sitemap.xml"):
        try:
            resp = page.request.get(base_url.rstrip("/") + "/" + path, timeout=15000)
            if resp.ok:
                candidates += re.findall(r"<loc>([^<]+)</loc>", resp.text())
        except Exception as exc:
            log(f"sitemap probe {path}: {exc}")
    try:
        resp = page.request.get(
            base_url.rstrip("/") + "/catalogsearch/result/?q=a", timeout=15000)
        if resp.ok:
            candidates += re.findall(
                r'href="(https?://[^"]+)"[^>]*class="[^"]*product-item-link', resp.text())
            candidates += re.findall(
                r'class="[^"]*product-item-link[^"]*"[^>]*href="(https?://[^"]+)"', resp.text())
    except Exception as exc:
        log(f"search probe failed: {exc}")
    noise = re.compile(
        r"(?:^|/)(?:category|kategorien?|blog|news?|pages?|cms|"
        r"datenschutz|impressum|agb|kontakt|ueber-uns|about|cart|checkout|"
        r"anwendungsbereiche|darmwissen|akademie|fachkreise|ratgeber)(?:/|$)", re.I)
    scored = []
    for url in dict.fromkeys(candidates):
        path = urlsplit(url).path.strip("/")
        if not path or path.lower() in {"index", "index.php"}:
            continue
        depth = path.count("/") + 1
        penalty = (2 if noise.search(url) else 0) + abs(depth - 2)
        scored.append((penalty, url))
    scored.sort()
    return [u for _, u in scored][:40]


def open_product_page(page, base_url: str, log: Callable[[str], None]) -> bool:
    """Land on a page that actually shows the add-to-cart form.

    Candidates are screened with plain HTTP first (cheap), so we navigate
    only to URLs whose HTML really contains the Magento add-to-cart form.
    """
    if page.locator("form#product_addtocart_form").count():
        return True
    seen = 0
    for url in iter_product_candidates(page, base_url, log):
        if seen >= 25:
            break
        seen += 1
        try:
            resp = page.request.get(url, timeout=15000)
            if resp.ok and re.search(
                    r"product_addtocart_form|data-role=.add-to-cart.|add-to-cart.*button",
                    resp.text()):
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                dismiss_overlays(page, log)
                if page.locator("form#product_addtocart_form").count():
                    log(f"product page found: {url}")
                    return True
        except Exception:
            continue
    # last resort: browse a category-looking page for product links
    for url in iter_product_candidates(page, base_url, log):
        if not re.search(r"produkt|shop|kategor|sortiment|artikel", url, re.I):
            continue
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            dismiss_overlays(page, log)
            link = page.locator(PRODUCT_LINK).first
            if link.count() and link.is_visible():
                link.click(timeout=8000)
                page.wait_for_load_state("domcontentloaded", timeout=30000)
                if page.locator("form#product_addtocart_form").count():
                    log(f"product via category: {url}")
                    return True
        except Exception:
            continue
    return False


def add_product_to_cart(page, base_url: str, log: Callable[[str], None], attempts: int = 2) -> bool:
    """Deterministic Task 4 walk: open a product, click add-to-cart."""
    for attempt in range(1, attempts + 1):
        try:
            if not page.url or page.url == "about:blank":
                page.goto(base_url, wait_until="domcontentloaded", timeout=45000)
            dismiss_overlays(page, log)
            if not open_product_page(page, base_url, log):
                log(f"attempt {attempt}: no product page with add-to-cart form found")
                break
            if click_first_matching(page, ADD_TO_CART,
                                    "form#product_addtocart_form button, "
                                    "form#product_addtocart_form [type=submit]"):
                page.wait_for_timeout(2500)
                log(f"attempt {attempt}: clicked add-to-cart")
                return True
            page.goto(base_url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            log(f"attempt {attempt}: add-to-cart error: {exc}")
            try:
                page.goto(base_url, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                continue
    return False


def reach_checkout(page, base_url: str, log: Callable[[str], None]) -> bool:
    """Navigate to the checkout with visible address form, without filling it."""
    for _ in range(2):
        dismiss_overlays(page, log)
        if click_first_matching(page, CHECKOUT_CONTROL,
                                "a:visible, button:visible, [role=button]:visible"):
            page.wait_for_load_state("domcontentloaded", timeout=30000)
        elif click_first_matching(page, CART_CONTROL, "a:visible, button:visible"):
            page.wait_for_load_state("domcontentloaded", timeout=30000)
            click_first_matching(page, CHECKOUT_CONTROL, "a:visible, button:visible")
            page.wait_for_load_state("domcontentloaded", timeout=30000)
        if not CHECKOUT_PATH.search(page.url):
            try:
                page.goto(base_url.rstrip("/") + "/checkout/",
                          wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:
                log(f"checkout direct nav failed: {exc}")
        if wait_for_address_form(page, timeout_ms=6000) is not None:
            log(f"address form visible at {page.url}")
            return True
        log(f"no address form yet at {page.url}")
    return False


# --------------------------------------------------------------------------
# per-company pipeline
# --------------------------------------------------------------------------

def detect_blocker(page, status: int | None) -> str | None:
    """Cloudflare/CAPTCHA walls (Task 4 heuristics) - never try to solve them."""
    try:
        title = page.title() or ""
    except Exception:
        title = ""
    try:
        challenge = page.evaluate(
            "() => !!document.querySelector('#challenge-running, .cf-browser-verification,"
            " #cf-challenge, input[name=\\'cf_chl_opt\\']')"
        )
        captcha = page.evaluate(
            "() => !!document.querySelector('iframe[src*=recaptcha],"
            " iframe[src*=hcaptcha], .g-recaptcha, .h-captcha')"
        )
    except Exception:
        challenge = captcha = False
    lowered = title.lower()
    server = "cloudflare" if "just a moment" in lowered or "attention required" in lowered else ""
    return blocked_marker(title, bool(challenge), bool(captcha), status or 0, server)


def record_company(
    context,
    company: dict[str, Any],
    address: dict[str, str | None],
    video_path: Path,
    size: dict[str, int],
    log: Callable[[str], None],
) -> tuple[ScenarioResult, str | None]:
    """Cart -> checkout -> screencast -> scenario. Returns (result, error)."""
    page = context.new_page()
    scenario = ScenarioResult()
    error: str | None = None
    started = False
    try:
        base = normalize_url(company["web"])
        response = page.goto(base, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(1500)
        blocker = detect_blocker(page, response.status if response else None)
        if blocker:
            return scenario, f"blocked: {blocker}"
        ext_id = detect_extension(page)
        if ext_id:
            log(f"extension id detected in DOM: {ext_id}")
        if not add_product_to_cart(page, base, log):
            error = "no product could be added to the cart"
            return scenario, error
        if not reach_checkout(page, base, log):
            error = "checkout address form never became visible"
            return scenario, error

        # Task 5 §4: the address form must already be on screen when capture
        # starts, otherwise the first frames show an unrelated page area.
        form = find_address_fields(page)
        anchor = form.postcode or form.city or form.street
        if anchor is not None:
            try:
                anchor.scroll_into_view_if_needed(timeout=5000)
                page.wait_for_timeout(500)
            except Exception as exc:
                log(f"scroll into view failed: {exc}")

        # Recording starts exactly when the form is visible (Task 5 §5).
        video_path.parent.mkdir(parents=True, exist_ok=True)
        screencast = page.screencast
        if "cursor" in signature(screencast.show_actions).parameters:
            screencast.show_actions(cursor="pointer", duration=600)
        else:
            page.evaluate(INJECT_EFFECTS_JS)
            screencast.show_actions(duration=600)
        recording_options = {"size": size} if "size" in signature(screencast.start).parameters else {}
        screencast.start(path=str(video_path), **recording_options)
        started = True
        log(f"recording -> {video_path}")

        scenario = run_address_entry(page, address, log=log)
        if ext_id is None:
            present = page.locator(SUGGESTION_CONTAINER).count() > 0
            log(f"extension DOM {'seen' if present else 'NOT seen'} during recording")
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        log(f"ERROR {error}")
    finally:
        if started:
            try:
                page.screencast.stop()
                log("screencast stopped, file written")
            except Exception as exc:
                # The page/browser may already be gone (crash, closed tab).
                # Keep a usable file if one was written and report the reason.
                msg = f"screencast.stop failed: {exc}"
                log(msg)
                try:
                    usable = video_path.exists() and video_path.stat().st_size > 0
                except OSError:
                    usable = False
                if not usable:
                    error = error or msg
        try:
            page.close()
        except Exception:
            pass
    return scenario, error


def process_company_row(
    conn, context, company: dict[str, Any], args, api_key: str | None,
) -> dict[str, Any]:
    log = make_logger(company["company_name"])
    result: dict[str, Any] = {
        "company_name": company["company_name"],
        "status": None,
        "video_path": None,
        "video_url": None,
        "address_source": None,
        "country": "Deutschland",
        "city_autofilled": False,
        "street_suggested": False,
        "error": None,
    }

    address, source = ensure_postal_address(conn, company, api_key, args.model, log)
    result["address_source"] = source
    if address is None:
        result["status"] = "skipped_address"
        result["error"] = "postal address could not be completed"
        return result
    if not (company.get("web") or "").strip():
        mark_company(conn, company["id"], status=int(CompanyStatus.NO_WEBSITE))
        result["status"] = "failed"
        result["error"] = "company has no website URL"
        return result

    safe = re.sub(r"[^\w.-]+", "_", company["company_name"]).strip("_")
    video_path = Path(args.video_dir) / f"{safe}_{int(time.time())}.webm"
    scenario, error = record_company(
        context, company, address, video_path,
        {"width": args.width, "height": args.height}, log,
    )
    result.update(scenario.to_record())
    if error is None and scenario.errors:
        # A recording that misses part of the required scenario (extension not
        # bound, city/street not selected, ...) must not count as success:
        # uploading it would mark the company as done and the idempotent
        # re-run would skip it forever.
        error = "scenario incomplete: " + "; ".join(scenario.errors)
    result["error"] = error

    if error is None and video_path.exists() and video_path.stat().st_size > 0:
        result["video_path"] = str(video_path)
        try:
            result["video_url"] = UploadVideo(args.server, str(video_path),
                                              company["company_name"])
            log(f"uploaded: {result['video_url']}")
        except Exception as exc:
            error = f"upload failed: {exc}"
            result["error"] = error
        mark_company(conn, company["id"],
                     status=int(CompanyStatus.OK) if error is None else None,
                     address=address)
        result["status"] = "ok" if error is None else "upload_failed"
    else:
        result["status"] = "failed"
        if error is None:
            result["error"] = "no video file produced"
    return result


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--company", help="Process a single company by name.")
    parser.add_argument("--limit", type=int, help="Process at most N companies.")
    parser.add_argument("--extension-dir", default=os.environ.get("QWFV_EXTENSION_DIR", DEFAULT_EXTENSION_DIR))
    parser.add_argument("--profile-dir", default=os.environ.get("QWFV_PROFILE_DIR", DEFAULT_PROFILE_DIR))
    parser.add_argument("--server", default=os.environ.get("QWFV_SERVER", DEFAULT_SERVER),
                        help="Web-service base URL for POST /upload.")
    parser.add_argument("--video-dir", default=os.environ.get("QWFV_VIDEO_DIR", DEFAULT_VIDEO_DIR))
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--stop-on-first", action="store_true",
                        help="Stop after the first successfully recorded video.")
    parser.add_argument("--reset-profile", action="store_true",
                        help="Delete the Chrome profile before launching (clean state).")
    parser.add_argument("--env-file", default=".env", type=Path)
    parser.add_argument("--output", default=os.environ.get("QWFV_OUTPUT", DEFAULT_OUTPUT),
                        help="Per-company results JSON path.")
    parser.add_argument("--model", default=os.environ.get("DEEPSEEK_MODEL"),
                        help="DeepSeek model for the Impressum fallback.")
    args = parser.parse_args(argv)
    # Honour --width/--height as given (they used to be silently raised to
    # 1280x720), but reject values that cannot produce a usable recording.
    if args.width < 320 or args.height < 240:
        parser.error("--width/--height must be at least 320x240")
    return args


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    load_env_file(argv)
    args = parse_args(argv)
    api_key = os.environ.get("DEEPSEEK_API_KEY")

    try:
        conn = get_db_connection()
    except Exception as exc:
        print(f"Database connection error: {exc}", file=sys.stderr)
        return 2

    results_path = Path(args.output)
    results: list[dict[str, Any]] = []

    def save_results() -> None:
        results_path.write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    from playwright.sync_api import sync_playwright

    try:
        with conn.cursor() as cur:
            companies = fetch_companies_without_video(cur, args.company, args.limit)
        if not companies:
            print("No companies without a video found.")
            return 0
        print(f"[{len(companies)}] companies pending a QWFV address video.")

        with sync_playwright() as p:
            context = launch_context(
                p, Path(args.extension_dir), Path(args.profile_dir),
                args.width, args.height, args.reset_profile,
            )
            try:
                for company in companies:
                    print("\n" + "=" * 70)
                    try:
                        res = process_company_row(conn, context, company, args, api_key)
                    except Exception as exc:  # one bad row must not kill the batch
                        log = make_logger(company["company_name"])
                        log(f"unexpected error: {exc}")
                        res = {
                            "company_name": company["company_name"], "status": "failed",
                            "video_path": None, "video_url": None, "address_source": None,
                            "country": "Deutschland", "city_autofilled": False,
                            "street_suggested": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                    results.append(res)
                    save_results()  # incremental, survives Ctrl-C between rows
                    print(json.dumps(res, ensure_ascii=False))
                    if res["status"] == "ok" and args.stop_on_first:
                        break
            finally:
                context.close()
    finally:
        conn.close()
        save_results()

    ok = sum(1 for r in results if r["status"] == "ok")
    failed = len(results) - ok
    print(f"\nDone: {ok} ok / {failed} failed of {len(results)} -> {results_path}")
    if ok == 0:
        return 2 if results else 1  # everything failed (or nothing produced)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
