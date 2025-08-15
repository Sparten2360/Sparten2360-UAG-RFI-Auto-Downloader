# UAG_automation_min.py
# Usage:
#   pip install playwright
#   playwright install chromium
#
# First run:
#   python UAG_automation_min.py
#   (Browser opens → complete login → when you see ACC pages, press ENTER in console)
#
# Subsequent runs re-use storage_state.json (no login).

import os
import re
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse

from playwright.sync_api import Playwright, sync_playwright, TimeoutError as PWTimeoutError

# ========================
# ====== CONFIG ==========
# ========================

# Your ACC RFIs SPA URL
PROJECT_RFIS_URL = os.environ.get(
    "ACC_RFIS_URL",
    "https://acc.autodesk.com/build/rfis/projects/cf400074-446a-4720-b0e0-aa0f36e109f4"
)

# Optional: if ACC drops you on /projects, we can click a project card by name
ACC_PROJECT_NAME = os.environ.get("ACC_PROJECT_NAME", "")

DOWNLOAD_DIR = Path(os.environ.get("ACC_DOWNLOAD_DIR", "./acc_rfi_downloads")).resolve()
STORAGE_STATE = Path(os.environ.get("ACC_STORAGE_STATE", "./storage_state.json")).resolve()

HEADLESS = os.environ.get("HEADLESS", "false").lower() == "true"
SLOW_MO = int(os.environ.get("SLOW_MO", "50"))
BROWSER_CHANNEL = os.environ.get("BROWSER_CHANNEL", "chrome")  # "" to use bundled Chromium

# Text used in the export drawer to keep only this checkbox
INCLUDE_OFFICIAL_ATTACHMENTS_RE = re.compile(r"include\s+official.*attachment.*response", re.I)


# ========================
# ====== HELPERS =========
# ========================

def ensure_dir(path: Path):
    path.mkdir(parents=True, exist_ok=True)

def human_sleep(sec: float = 0.3):
    time.sleep(sec)

def _is_on_login(page) -> bool:
    u = page.url.lower()
    return any(k in u for k in ("login", "signin", "auth", "sso"))

def rename_rfi_filename(file_path: Path) -> Path:
    """Rename '#000 something.pdf' → 'RFI-000 something.pdf' (keep rest intact)."""
    p = Path(file_path)
    new_name = re.sub(r"^#(\d+)", r"RFI-\1", p.name)
    target = p.with_name(new_name)
    if target != p:
        try:
            p.replace(target)
        except Exception:
            pass
    return target

def add_query_params(url: str, **params) -> str:
    """Return `url` with the given query params merged/overwritten."""
    u = urlparse(url)
    q = dict(parse_qsl(u.query, keep_blank_values=True))
    q.update(params)
    return urlunparse(u._replace(query=urlencode(q, doseq=True)))

def _project_id_from_spa_url(u: str) -> Optional[str]:
    """Extract project ID from /build/rfis/projects/<id>."""
    m = re.search(r"/build/rfis/projects/([a-f0-9-]{6,})\b", u, re.I)
    return m.group(1) if m else None

def _click_project_card(page, project_id: Optional[str], project_name: str = ""):
    """If ACC lands on /projects, click our project card by id or name."""
    card = None
    if project_id:
        card = page.locator(f"a[href*='/projects/{project_id}']").first
        if card.count() == 0:
            # Sometimes cards are buttons
            card = page.locator(f"[href*='/projects/{project_id}'], button").filter(
                has_text=re.compile(project_id[:6], re.I)
            ).first
    if (not project_id or (card and card.count() == 0)) and project_name:
        card = page.locator("a, button").filter(has_text=re.compile(re.escape(project_name), re.I)).first

    if not card or card.count() == 0:
        raise RuntimeError("Could not find project card on /projects.")

    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
            card.click()
    except Exception:
        card.click()
        page.wait_for_timeout(800)

def wait_until_on_rfis(page, timeout=60000):
    """
    RFIs list is ready if:
      - a table/grid exists, and
      - the filter funnel icon exists
    """
    page.locator("table, [role='grid']").first.wait_for(timeout=timeout)
    page.locator("svg[data-testid='funnel']").first.wait_for(timeout=timeout)

def find_rfi_rows(page):
    """Return Locator for data rows (skip header)."""
    rows = page.locator("table tbody tr")
    if rows.count() == 0:
        rows = page.locator("[role='row']").filter(has=page.locator("a, [role='cell'], td"))
    return rows

def row_kebab_button(row):
    """Find the per-row 3-dot/overflow button."""
    candidates = [
        "button[aria-label*='More']",
        "button[aria-label*='Actions']",
        "button[aria-label*='Options']",
        "button:has(svg)",          # broad fallback, scoped to row
        "button:has-text('⋮')",
    ]
    for sel in candidates:
        b = row.locator(sel)
        if b.count():
            return b.first
    by_role = row.get_by_role("button", name=re.compile(r"more|actions|options|menu|kebab|⋮", re.I))
    if by_role.count():
        return by_role.first
    return None

def _open_row_menu_and_click_export(page, row):
    """Open the row's menu, click 'Export' inside that exact menu (not elsewhere)."""
    kebab = row_kebab_button(row)
    if not kebab:
        print("[WARN] No kebab/menu button on row; skipping.")
        return False

    kebab.click()

    # Menus are often portaled to document root. Find the most recent one that has "Export".
    menu = page.locator("[role='menu'], [data-testid*='menu'], ul[role='listbox']").filter(
        has=page.get_by_text(re.compile(r"^\s*Export\s*$", re.I))
    ).last()

    try:
        menu.wait_for(state="visible", timeout=4000)
    except Exception:
        # fallback: best recent menu
        menu = page.locator("[role='menu'], [data-testid*='menu'], ul[role='listbox']").last()
        menu.wait_for(state="visible", timeout=4000)

    export_item = menu.get_by_role("menuitem", name=re.compile(r"^\s*Export\s*$", re.I))
    if export_item.count() == 0:
        export_item = menu.get_by_text(re.compile(r"^\s*Export\s*$", re.I))
    if export_item.count() == 0:
        print("[WARN] 'Export' not found in row menu; skipping row.")
        return False

    export_item.first.click()
    return True

def _wait_for_export_drawer(page, timeout=12000):
    """
    Return the export drawer/panel that has Generate/Download controls.
    Prefer the most recent container that matches expected controls.
    """
    page.wait_for_function(
        """() => !!document.querySelector(
            "[role='dialog'], [aria-modal='true'], .PanelBody___StyledDiv-sc-1irhvds-0"
        )""",
        timeout=timeout,
    )
    candidates = page.locator("[role='dialog'], [aria-modal='true'], .PanelBody___StyledDiv-sc-1irhvds-0")
    count = candidates.count()
    for i in range(count - 1, -1, -1):
        pan = candidates.nth(i)
        if pan.get_by_role("button", name=re.compile(r"\bGenerate\b", re.I)).count() > 0:
            return pan
        if pan.get_by_role("button", name=re.compile(r"\bDownload\b", re.I)).count() > 0:
            return pan
        if pan.get_by_text(re.compile(r"Include.*Official.*Attachment.*Response", re.I)).count() > 0:
            return pan
    return candidates.last()

def export_rfi_from_row(page, row, download_root: Path) -> Optional[Path]:
    """
    Row menu → Export → export drawer: keep only "Include Official Attachments Response"
    → Generate → Download → rename.
    """
    download_root.mkdir(parents=True, exist_ok=True)

    if not _open_row_menu_and_click_export(page, row):
        return None

    drawer = _wait_for_export_drawer(page, timeout=15000)

    # Toggle checkboxes: keep ONLY the "Include Official Attachments Response"
    checks = drawer.locator("input[type='checkbox']")
    for i in range(checks.count()):
        cb = checks.nth(i)
        label_text = ""
        try:
            label_text = cb.evaluate("el => el.closest('label')?.innerText || ''") or ""
        except Exception:
            try:
                label_text = cb.locator("xpath=..").inner_text(timeout=500)
            except Exception:
                pass

        keep = bool(INCLUDE_OFFICIAL_ATTACHMENTS_RE.search(label_text))
        try:
            if keep:
                cb.check(timeout=2000)
            else:
                cb.uncheck(timeout=2000)
        except Exception:
            # Some UIs require clicking the label
            try:
                if keep and not cb.is_checked():
                    cb.click()
                elif not keep and cb.is_checked():
                    cb.click()
            except Exception:
                pass

    # Generate report (some tenants label 'Generate report')
    gen = drawer.get_by_role("button", name=re.compile(r"\bGenerate(\s+report)?\b", re.I))
    if gen.count() == 0:
        gen = drawer.locator("button:has-text('Generate')")
    if gen.count() == 0:
        print("[WARN] Generate button not found; skipping row.")
        return None
    gen.first.click()

    # Wait for Download in the SAME drawer (generation can take a while)
    try:
        dl_btn = drawer.get_by_role("button", name=re.compile(r"\bDownload\b", re.I))
        dl_btn.first.wait_for(timeout=120000)
    except PWTimeoutError:
        print("[WARN] Download button never appeared; skipping row.")
        return None

    with page.expect_download() as dl_info:
        dl_btn.first.click()
    download = dl_info.value
    suggested = download.suggested_filename
    temp_path = download_root / suggested
    download.save_as(str(temp_path))

    final_path = rename_rfi_filename(temp_path)
    print(f"[INFO] Downloaded: {final_path.name}")
    return final_path


# ========================
# ====== FLOWS ===========
# ========================

def bootstrap_login(page):
    """Let user do SSO/2FA once, then save storage_state.json for reuse."""
    start_url = "https://acc.autodesk.com/projects"
    print("[INFO] First run: opening Autodesk login. Complete SSO/2FA, then press ENTER here.")
    page.goto(start_url, wait_until="domcontentloaded")
    page.wait_for_load_state("domcontentloaded")
    input(">> Press ENTER AFTER ACC is fully loaded (projects or RFIs visible)...")
    page.context.storage_state(path=str(STORAGE_STATE))
    print(f"[INFO] Saved session to {STORAGE_STATE}")

def goto_rfis_filtered(page, status_value="closed"):
    """Go straight to RFIs with URL query (?status=closed)."""
    if not PROJECT_RFIS_URL:
        raise RuntimeError("Set ACC_RFIS_URL to your SPA RFIs URL.")

    target_url = add_query_params(PROJECT_RFIS_URL, status=status_value)
    print(f"[INFO] Going to: {target_url}")
    page.goto(target_url, wait_until="domcontentloaded", timeout=90000)

    if _is_on_login(page):
        print("[WARN] Redirected to login; bootstrapping...")
        bootstrap_login(page)
        page.goto(target_url, wait_until="domcontentloaded", timeout=90000)

    # If ACC puts us on the projects hub, click card then push back to RFIs path
    if re.search(r"/projects/?$", page.url, re.I):
        pid = _project_id_from_spa_url(PROJECT_RFIS_URL)
        if pid or ACC_PROJECT_NAME:
            try:
                _click_project_card(page, pid, ACC_PROJECT_NAME)
                # Push the SPA route+query (safer than full reload)
                parsed = urlparse(target_url)
                path_qs = parsed.path + ("?" + parsed.query if parsed.query else "")
                page.evaluate("path => history.pushState({}, '', path)", path_qs)
                page.wait_for_timeout(400)
            except Exception:
                pass

    wait_until_on_rfis(page)

    # Optional: sanity log
    try:
        qs = dict(parse_qsl(urlparse(page.url).query))
        if qs.get("status", "").lower() != status_value.lower():
            print(f"[WARN] URL param status={status_value} not reflected in address bar; list may still be filtered in UI.")
    except Exception:
        pass

def process_all_closed_rfis(page, download_dir: Path):
    """Iterate rows (current page + pagination) and export each RFI."""
    page_index = 1
    total = 0

    while True:
        print(f"[INFO] Scanning RFIs (page {page_index})...")
        rows = find_rfi_rows(page)
        rcount = rows.count()
        print(f"[INFO] Found {rcount} RFI rows.")
        if rcount == 0:
            # quick diagnostics
            for label, sel in [
                ("tables", "table"),
                ("tbody rows", "table tbody tr"),
                ("role=row", "[role='row']"),
                ("grid", "[role='grid']"),
            ]:
                try:
                    print(f"[DEBUG] {label}: {page.locator(sel).count()}")
                except Exception:
                    pass

        for i in range(rcount):
            row = rows.nth(i)
            try:
                if export_rfi_from_row(page, row, download_dir):
                    total += 1
            except Exception as e:
                print(f"[WARN] Row {i+1} export failed: {e}")

        # Pagination
        nxt = page.get_by_role("button", name=re.compile(r"\bnext\b", re.I))
        if nxt.count() == 0:
            nxt = page.get_by_role("link", name=re.compile(r"\bnext\b", re.I))
        if nxt.count() == 0:
            break

        try:
            disabled = nxt.first.get_attribute("disabled")
            aria_disabled = (nxt.first.get_attribute("aria-disabled") or "").lower()
            if disabled is not None or aria_disabled == "true":
                break
        except Exception:
            pass

        try:
            with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                nxt.first.click()
        except Exception:
            nxt.first.click()
            page.wait_for_timeout(800)

        page_index += 1

    print(f"[INFO] Done. Downloaded {total} file(s) total.")


# ========================
# ====== ENTRY ===========
# ========================

def run(playwright: Playwright):
    ensure_dir(DOWNLOAD_DIR)

    browser = playwright.chromium.launch(
        headless=HEADLESS,
        slow_mo=SLOW_MO,
        channel=BROWSER_CHANNEL or None,
    )

    ctx_kwargs = dict(
        accept_downloads=True,
        viewport={"width": 1440, "height": 900},
    )
    if STORAGE_STATE.exists():
        ctx_kwargs["storage_state"] = str(STORAGE_STATE)

    context = browser.new_context(**ctx_kwargs)
    context.set_default_navigation_timeout(90000)
    context.set_default_timeout(90000)
    page = context.new_page()

    if not STORAGE_STATE.exists():
        bootstrap_login(page)

    goto_rfis_filtered(page, status_value="closed")
    process_all_closed_rfis(page, DOWNLOAD_DIR)

    context.close()
    browser.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        run(pw)
