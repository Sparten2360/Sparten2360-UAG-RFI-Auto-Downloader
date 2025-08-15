# UAG_automation_kebab_only.py
# Usage:
#   pip install playwright
#   playwright install chromium
#
# First run:
#   python UAG_automation_kebab_only.py
#   (Browser opens → complete login → when you see ACC pages, press ENTER in console)
#
# Later runs reuse storage_state.json.

import os
import re
import time
from pathlib import Path
from typing import Optional, List, Tuple
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse

from playwright.sync_api import Playwright, sync_playwright, TimeoutError as PWTimeoutError

# ========================
# ====== CONFIG ==========
# ========================

PROJECT_RFIS_URL = os.environ.get(
    "ACC_RFIS_URL",
    "https://acc.autodesk.com/build/rfis/projects/cf400074-446a-4720-b0e0-aa0f36e109f4"
)
ACC_PROJECT_NAME = os.environ.get("ACC_PROJECT_NAME", "")  # optional helper if ACC lands you on /projects

DOWNLOAD_DIR = Path(os.environ.get("ACC_DOWNLOAD_DIR", "./acc_rfi_downloads")).resolve()
STORAGE_STATE = Path(os.environ.get("ACC_STORAGE_STATE", "./storage_state.json")).resolve()

HEADLESS = os.environ.get("HEADLESS", "false").lower() == "false"
SLOW_MO = int(os.environ.get("SLOW_MO", "50"))
BROWSER_CHANNEL = os.environ.get("BROWSER_CHANNEL", "chrome")  # "" to use bundled Chromium

# Only keep this checkbox in the export drawer:
INCLUDE_OFFICIAL_ATTACHMENTS_RE = re.compile(r"include\s+official.*attachment.*response", re.I)


# ========================
# ====== HELPERS =========
# ========================

def ensure_dir(path: Path):
    path.mkdir(parents=True, exist_ok=True)
# --- Counting expected total from the footer ---

FOOTER_RE = re.compile(r"Showing\s+\d+\s*-\s*\d+\s*of\s*(\d+)", re.I)

def _expected_total_from_footer(page) -> Optional[int]:
    """
    Parse the number after 'of' in 'Showing 1 - 50 of 85'.
    Returns int or None if not found.
    """
    try:
        txt = (page.locator(".TablePagination > span").first.inner_text() or "").strip()
        m = FOOTER_RE.search(txt)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None

# --- Count unique RFI ids in the download dir ---

RFI_NAME_RE = re.compile(r"(?i)\bRFI-(\d+)\b.*\.pdf$")

def unique_rfi_ids_in_dir(download_dir: Path) -> set:
    ids = set()
    for p in download_dir.glob("*.pdf"):
        m = RFI_NAME_RE.search(p.name)
        if m:
            ids.add(m.group(1))  # keep as string; numeric works too
    return ids

def count_unique_rfi_pdfs(download_dir: Path) -> int:
    return len(unique_rfi_ids_in_dir(download_dir))
def human_sleep(sec: float = 0.25):
    time.sleep(sec)

def add_query_params(url: str, **params) -> str:
    u = urlparse(url)
    q = dict(parse_qsl(u.query, keep_blank_values=True))
    q.update(params)
    return urlunparse(u._replace(query=urlencode(q, doseq=True)))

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
def _get_page_numbers(page) -> Tuple[Optional[int], Optional[int]]:
    """
    Returns (current, total) from the TablePagination footer,
    or (None, None) if not found.
    """
    try:
        nums = page.locator(".TablePagination__page-number-text")
        if nums.count() >= 2:
            cur = int((nums.nth(0).inner_text() or "").strip())
            tot = int((nums.nth(1).inner_text() or "").strip())
            return cur, tot
    except Exception:
        pass
    return None, None

def _first_visible_row_id(page) -> str:
    """
    Returns data-testid of the first visible row in the frozen-right rail.
    """
    try:
        fr = matrix_frozen_body(page)
        row = fr.locator("[role='row'][data-testid^='MatrixTable__row-']").first
        if row.count():
            return (row.get_attribute("data-testid") or "").strip()
    except Exception:
        pass
    return ""

def _last_button(page):
    """Locator for the 'last page' chevrons button."""
    return page.locator(".TablePagination__last-page-button:visible").last

def go_to_last_page(page, wait_timeout_sec: float = 15.0) -> bool:
    """
    Clicks the 'last page' button and waits for either:
      - current page number to equal total, or
      - first visible row id to change.
    Returns True if we believe we're on the last page.
    """
    last = _last_button(page)
    if last.count() == 0:
        print("[WARN] Last-page button not found.")
        return False

    cur, tot = _get_page_numbers(page)
    if cur is not None and tot is not None and cur == tot:
        return True  # already at last page

    old_row = _first_visible_row_id(page)
    old_cur = cur

    # Close any open overlays that might block the click
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)
    except Exception:
        pass

    try:
        last.scroll_into_view_if_needed()
    except Exception:
        pass

    try:
        last.click()
    except Exception:
        page.wait_for_timeout(200)
        try:
            last.click()
        except Exception as e:
            print(f"[WARN] Could not click last-page button: {e}")
            return False

    # Wait for confirmation
    deadline = time.time() + wait_timeout_sec
    while time.time() < deadline:
        new_cur, new_tot = _get_page_numbers(page)
        if (new_cur is not None and new_tot is not None and
            new_cur == new_tot and new_cur != old_cur):
            try:
                scroll_matrix_to_top(page)
            except Exception:
                pass
            return True

        new_row = _first_visible_row_id(page)
        if old_row and new_row and new_row != old_row:
            try:
                scroll_matrix_to_top(page)
            except Exception:
                pass
            return True

        page.wait_for_timeout(250)

    print("[WARN] Last page did not load as expected.")
    return False
# ==============================
# ====== MATRIXTABLE API =======
# ==============================

def matrix_main_body(page):
    """Scrollable data viewport (drives virtualization)."""
    body = page.locator(
        ".ProjectGrid__table-container .MatrixTable__table-main .MatrixTable__body"
    ).first
    body.wait_for(timeout=10_000)
    return body

def matrix_frozen_body(page):
    """Frozen-right rail where the kebab lives."""
    body = page.locator(
        ".ProjectGrid__table-container .MatrixTable__table-frozen-right .MatrixTable__body"
    ).first
    body.wait_for(timeout=10_000)
    return body

def scroll_matrix_to_top(page):
    matrix_main_body(page).evaluate("el => el.scrollTo(0, 0)")
def _prev_button(page):
    return page.locator(".TablePagination__previous-page-button:visible").last

def go_to_prev_page(page, wait_timeout_sec: float = 15.0) -> bool:
    """
    Clicks the 'previous page' button and waits for either:
      - the page number to decrement, or
      - the first visible row id to change.
    Returns True if it looks like we moved to a previous page.
    """
    prev = _prev_button(page)
    if prev.count() == 0 or (prev.get_attribute("disabled") is not None):
        return False

    old_row = _first_visible_row_id(page)
    old_cur, _ = _get_page_numbers(page)

    try:
        prev.scroll_into_view_if_needed()
    except Exception:
        pass

    try:
        prev.click()
    except Exception:
        page.wait_for_timeout(200)
        try:
            prev.click()
        except Exception:
            return False

    deadline = time.time() + wait_timeout_sec
    while time.time() < deadline:
        new_cur, _ = _get_page_numbers(page)
        if old_cur is not None and new_cur is not None and new_cur != old_cur:
            try:
                scroll_matrix_to_top(page)
            except Exception:
                pass
            return True

        new_row = _first_visible_row_id(page)
        if old_row and new_row and new_row != old_row:
            try:
                scroll_matrix_to_top(page)
            except Exception:
                pass
            return True

        page.wait_for_timeout(250)

    return False
def matrix_scroll_step(page):
    """Scroll ~one viewport to load the next set of virtual rows."""
    main = matrix_main_body(page)
    main.evaluate("(el) => el.scrollBy(0, el.clientHeight - 64)")

def matrix_at_bottom(page) -> bool:
    main = matrix_main_body(page)
    return bool(main.evaluate("el => Math.ceil(el.scrollTop + el.clientHeight) >= el.scrollHeight"))

def harvest_kebab_buttons(page, expected_max: int = 60) -> List[Tuple[str, object]]:
    """
    Returns (row_testid, kebab_button) for each visible row,
    by scanning the frozen-right rail only. No row/cell reading.
    """
    frozen = matrix_frozen_body(page)
    scroll_matrix_to_top(page)
    page.wait_for_timeout(200)

    seen = set()
    found: List[Tuple[str, object]] = []
    stagnant_loops = 0

    while True:
        start_count = len(found)

        btns = frozen.locator("button[data-testid='action-button']")
        n = btns.count()
        for i in range(n):
            btn = btns.nth(i)
            row = btn.locator("xpath=ancestor::*[@role='row'][1]").first
            row_id = (row.get_attribute("data-testid") or "").strip()
            if not row_id or row_id in seen:
                continue
            seen.add(row_id)
            found.append((row_id, btn))

            if len(found) >= expected_max:
                return found

        if len(found) == start_count:
            stagnant_loops += 1
        else:
            stagnant_loops = 0

        if matrix_at_bottom(page) or stagnant_loops >= 3:
            # bottom reached or not discovering new rows after several scrolls
            return found

        matrix_scroll_step(page)
        page.wait_for_timeout(250)

# ==================================
# ====== EXPORT FROM A KEBAB ========
# ==================================

def _wait_for_export_drawer(page, timeout=15000):
    """
    Return the export drawer/panel (Locator) that contains controls.
    Picks the most recent matching panel.
    """
    page.wait_for_function(
        """() => !!document.querySelector(
            "[role='dialog'], [aria-modal='true'], .PanelBody___StyledDiv-sc-1irhvds-0, .PanelBody___StyledDiv-sc-ro1apg-0"
        )""",
        timeout=timeout,
    )
    containers = page.locator(
        "[role='dialog'], [aria-modal='true'], .PanelBody___StyledDiv-sc-1irhvds-0, .PanelBody___StyledDiv-sc-ro1apg-0"
    )
    cnt = containers.count()
    for i in range(cnt - 1, -1, -1):
        pan = containers.nth(i)
        if pan.get_by_role("button", name=re.compile(r"\bGenerate\b", re.I)).count() > 0:
            return pan
        if pan.get_by_role("button", name=re.compile(r"\bDownload\b", re.I)).count() > 0:
            return pan
        if pan.get_by_text(re.compile(r"Include.*Official.*Attachment.*Response", re.I)).count() > 0:
            return pan
        if pan.locator("button[data-testid='createReportButton']").count() > 0:
            return pan
    return containers.last  # property, not callable

def _click_export_in_latest_menu(page) -> bool:
    """
    Click 'Export' in the context menu after a kebab click.
    Prefers li[data-testid='menu-item-openExportPanel'].
    Returns True if clicked, else False.
    """
    # 1) Preferred: newest visible test-id item
    try:
        item = page.locator("[data-testid='menu-item-openExportPanel']:visible").last
        item.wait_for(state="visible", timeout=4000)
        # Re-resolve to avoid stale references (menus can re-render)
        item = page.locator("[data-testid='menu-item-openExportPanel']:visible").last
        try:
            item.scroll_into_view_if_needed()
        except Exception:
            pass
        item.click()
        return True
    except Exception:
        pass

    # 2) Fallback: any test-id item (iterate newest first)
    try:
        candidates = page.locator("[data-testid='menu-item-openExportPanel']").all()
        for cand in reversed(candidates):
            try:
                cand.click()
                return True
            except Exception:
                continue
    except Exception:
        pass

    # 3) Last resort: by text inside the newest menu-like container
    try:
        menu_like = page.locator("[role='menu'], [data-testid*='menu'], ul[role='listbox']").last
        by_text = menu_like.get_by_text(re.compile(r"^\s*Export\s*$", re.I))
        if by_text.count():
            by_text.first.click()
            return True
    except Exception:
        pass

    return False
def _configure_official_attachments_only(drawer):
    """
    Ensure ONLY the 'Include Official Attachments Response' toggle is ON.
    (input[name='embedOfficialResponseAttachments'])
    Turn every other checkbox OFF.
    """
    target_name = "embedOfficialResponseAttachments"

    # Grab all checkbox-like inputs in the drawer
    checks = drawer.locator("input[type='checkbox']")
    n = checks.count()

    # First pass: uncheck everything except the target
    for i in range(n):
        cb = checks.nth(i)
        try:
            name_attr = (cb.get_attribute("name") or "").strip()
        except Exception:
            name_attr = ""

        is_target = (name_attr == target_name)

        try:
            if is_target:
                # we'll make sure it's ON in the second pass
                continue
            # turn OFF all others
            if cb.is_enabled() and cb.is_visible() and cb.is_checked():
                cb.uncheck(timeout=1500)
        except Exception:
            # fallback: click the input or its label wrapper
            try:
                if cb.is_checked():
                    # click to toggle off
                    cb.click()
                else:
                    # already off
                    pass
            except Exception:
                try:
                    label = cb.locator("xpath=ancestor::label[1]")
                    if label.count():
                        label.click()
                except Exception:
                    pass

    # Second pass: ensure the target is ON
    target = drawer.locator("input[type='checkbox'][name='embedOfficialResponseAttachments']").first
    if target.count():
        try:
            # If it's off, turn it on
            if target.is_enabled() and target.is_visible() and not target.is_checked():
                target.check(timeout=1500)
        except Exception:
            # fallback: click input or its label
            try:
                if not target.is_checked():
                    target.click()
            except Exception:
                try:
                    label = target.locator("xpath=ancestor::label[1]")
                    if label.count():
                        label.click()
                except Exception:
                    pass
    else:
        # (Optional) log so we know if the selector ever stops matching
        print("[WARN] 'embedOfficialResponseAttachments' checkbox not found.")

def click_kebab_and_export(page, kebab_btn, download_root: Path) -> Optional[Path]:
    """
    Click kebab → Export → set checkboxes → (if present) Run report → wait for Download → save → rename.
    No row/cell reading. No 'Generate' step.
    """
    # Open the row menu
    try:
        kebab_btn.scroll_into_view_if_needed()
    except Exception:
        pass
    kebab_btn.click()
    page.wait_for_timeout(120)  # small render pause

    # Click 'Export' in the newest menu (uses data-testid when available)
    if not _click_export_in_latest_menu(page):
        print("[WARN] Could not click 'Export' from the kebab menu.")
        return None

    # ===== Land in the export drawer =====
    drawer = _wait_for_export_drawer(page, timeout=20000)

    # ===== Set checkboxes (keep ONLY 'Include Official Attachments Response') BEFORE running report =====
    # ===== Set checkboxes BEFORE running report =====
    _configure_official_attachments_only(drawer)

    # ===== Click 'Run report' if present (this starts building the file) =====
    run_btn = drawer.locator("button[data-testid='createReportButton']:visible").first
    if run_btn.count():
        try:
            run_btn.scroll_into_view_if_needed()
        except Exception:
            pass
        run_btn.click()

        # Drawer may morph/re-render; give the DOM a moment and re-acquire
        try:
            drawer.wait_for(state="detached", timeout=8000)
        except Exception:
            page.wait_for_timeout(300)

        drawer = _wait_for_export_drawer(page, timeout=20000)

    # ===== Wait for 'Download' (in this drawer or a re-rendered one) =====
    deadline = time.time() + 120  # 2 minutes
    dl_btn = None

    while time.time() < deadline:
        candidate = drawer.get_by_role("button", name=re.compile(r"\bDownload\b", re.I))
        if candidate.count():
            dl_btn = candidate.first
            break

        # Drawer may have been replaced; try to reacquire a newer one quickly
        try:
            drawer = _wait_for_export_drawer(page, timeout=2000)
        except Exception:
            pass

        # Also peek for any global visible Download button
        global_dl = page.get_by_role("button", name=re.compile(r"\bDownload\b", re.I)).last
        try:
            if global_dl.is_visible():
                dl_btn = global_dl
                break
        except Exception:
            pass

        page.wait_for_timeout(800)

    if not dl_btn:
        print("[WARN] Download button never appeared.")
        return None

    # ===== Perform the download =====
    try:
        dl_btn.scroll_into_view_if_needed()
    except Exception:
        pass

    with page.expect_download() as dl_info:
        dl_btn.click()
    download = dl_info.value
    temp_path = download_root / download.suggested_filename
    download.save_as(str(temp_path))

    final_path = rename_rfi_filename(temp_path)
    print(f"[INFO] Downloaded: {final_path.name}")
    return final_path
# =========================
# ====== NAVIGATION =======
# =========================

def bootstrap_login(page):
    """Let user complete SSO/2FA once, then persist storage_state.json."""
    start_url = "https://acc.autodesk.com/projects"
    print("[INFO] First run: opening Autodesk login. Complete SSO/2FA, then press ENTER here.")
    page.goto(start_url, wait_until="domcontentloaded")
    page.wait_for_load_state("domcontentloaded")
    input(">> Press ENTER AFTER ACC is fully loaded (projects or RFIs visible)...")
    page.context.storage_state(path=str(STORAGE_STATE))
    print(f"[INFO] Saved session to {STORAGE_STATE}")

def _project_id_from_spa_url(u: str) -> Optional[str]:
    m = re.search(r"/build/rfis/projects/([a-f0-9-]{6,})\b", u, re.I)
    return m.group(1) if m else None

def _click_project_card(page, project_id: Optional[str], project_name: str = ""):
    """If ACC lands on /projects, click our project card by id or name."""
    card = None
    if project_id:
        card = page.locator(f"a[href*='/projects/{project_id}']").first
    if (not card or card.count() == 0) and project_name:
        card = page.locator("a, button").filter(has_text=re.compile(re.escape(project_name), re.I)).first
    if not card or card.count() == 0:
        raise RuntimeError("Could not find project card on /projects.")
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
            card.click()
    except Exception:
        card.click()
        page.wait_for_timeout(600)

def wait_until_on_rfis(page, timeout=60000):
    """List is ready when a grid and the funnel icon exist."""
    page.locator("[role='grid'], [role='table'], .MatrixTable__table").first.wait_for(timeout=timeout)
    page.locator("svg[data-testid='funnel']").first.wait_for(timeout=timeout)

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

    # If ACC drops us on the projects hub, click our project card then push back to RFIs route.
    if re.search(r"/projects/?$", page.url, re.I):
        pid = _project_id_from_spa_url(PROJECT_RFIS_URL)
        if pid or ACC_PROJECT_NAME:
            try:
                _click_project_card(page, pid, ACC_PROJECT_NAME)
                parsed = urlparse(target_url)
                path_qs = parsed.path + ("?" + parsed.query if parsed.query else "")
                page.evaluate("path => history.pushState({}, '', path)", path_qs)
                page.wait_for_timeout(300)
            except Exception:
                pass

    wait_until_on_rfis(page)

# =============================
# ====== MAIN EXPORT LOOP =====
# =============================
import shutil

RFI_ID_RE = re.compile(r"RFI-(\d+)", re.I)
HASH_ID_RE = re.compile(r"#(\d+)")  # legacy variant, normalized by rename_rfi_filename

def _extract_rfi_id_from_name(name: str) -> Optional[int]:
    """Return the numeric RFI id from a filename, if present."""
    m = RFI_ID_RE.search(name)
    if m:
        try:
            return int(m.group(1))
        except Exception:
            return None
    # fallback: catch old '#123' names just in case
    m = HASH_ID_RE.search(name)
    if m:
        try:
            return int(m.group(1))
        except Exception:
            return None
    return None

def _unique_target(dirpath: Path, base_name: str) -> Path:
    """Return a non-clobbering target path inside dirpath for base_name."""
    target = dirpath / base_name
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    for i in range(1, 1000):
        candidate = dirpath / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
    # extremely unlikely
    return dirpath / f"{stem}-{int(time.time())}{suffix}"

def cleanup_duplicate_rfi_pdfs(download_root: Path, quarantine_subdir="__duplicates") -> None:
    """
    Ensure no duplicate PDFs for the same RFI id exist in download_root.
    - Detects id via 'RFI-###' (and normalizes legacy '####' first).
    - Keeps the largest file (ties: newest mtime).
    - Moves others to download_root/__duplicates.
    """
    if not download_root.exists():
        return

    # Normalize legacy '#123' names → 'RFI-123 ...'
    for p in download_root.iterdir():
        if p.is_file() and p.suffix.lower() == ".pdf" and p.name.startswith("#"):
            try:
                rename_rfi_filename(p)
            except Exception:
                pass

    # Group PDFs by RFI id
    groups: dict[int, list[Path]] = {}
    for p in download_root.iterdir():
        if not p.is_file() or p.suffix.lower() != ".pdf":
            continue
        rid = _extract_rfi_id_from_name(p.name)
        if rid is None:
            continue
        groups.setdefault(rid, []).append(p)

    if not groups:
        print("[CLEANUP] No PDFs with RFI-### found; nothing to dedupe.")
        return

    quarantine = download_root / quarantine_subdir
    ensure_dir(quarantine)

    moved_total = 0
    for rid, files in groups.items():
        if len(files) <= 1:
            continue

        # Pick the best file to keep: largest size, then newest mtime
        def _score(path: Path) -> tuple[int, float]:
            try:
                st = path.stat()
                return (st.st_size, st.st_mtime)
            except Exception:
                return (0, 0.0)

        files_sorted = sorted(files, key=_score)
        keep = files_sorted[-1]  # best by score
        dups = [f for f in files if f != keep]

        for dup in dups:
            try:
                target = _unique_target(quarantine, dup.name)
                dup.replace(target)  # move
                moved_total += 1
                print(f"[CLEANUP] RFI-{rid}: kept '{keep.name}', moved duplicate -> '{target.name}'")
            except Exception as e:
                print(f"[CLEANUP][WARN] Could not move duplicate '{dup.name}': {e}")

    if moved_total == 0:
        print("[CLEANUP] No duplicates found. ✅")
    else:
        print(f"[CLEANUP] Done. Moved {moved_total} duplicate file(s) to '{quarantine_subdir}'.")
def process_all_closed_rfis_until_count(page, download_dir: Path, max_wait_secs: int = 1200):
    """
    1) Read expected total from footer 'Showing 1 - 50 of N'
    2) Jump to LAST page
    3) Harvest kebabs + export; step to PREVIOUS page until unique RFI pdf count == N
    4) Stop early if we hit N; otherwise time out after max_wait_secs
    """
    download_dir.mkdir(parents=True, exist_ok=True)

    expected_total = _expected_total_from_footer(page)
    if expected_total is None:
        print("[WARN] Could not parse total from footer; proceeding without hard stop.")
        expected_total = float("inf")  # fallback: never early-stop by count

    # Early exit if we already have everything
    have = count_unique_rfi_pdfs(download_dir)
    print(f"[INFO] Footer expects {expected_total if expected_total != float('inf') else 'unknown'} RFIs; "
          f"found {have} unique RFI PDFs locally.")
    if have >= expected_total:
        print("[INFO] All expected RFIs already present. Nothing to do.")
        return

    # Go to last page first
    if not go_to_last_page(page, wait_timeout_sec=20.0):
        print("[INFO] Proceeding with current page (last-page detection uncertain).")

    start = time.time()
    page_loops = 0

    while True:
        # Safety timeout
        if time.time() - start > max_wait_secs:
            print("[WARN] Timed out before reaching expected total.")
            break

        print("[INFO] Harvesting kebabs on this page...")
        kebabs = harvest_kebab_buttons(page, expected_max=500)
        print(f"[INFO] Found {len(kebabs)} kebab(s).")

        for row_id, kebab in kebabs:
            try:
                result = click_kebab_and_export(page, kebab, download_dir)
            except Exception as e:
                print(f"[WARN] Export failed for row {row_id or '<unknown>'}: {e}")
                result = None

            # Clean up overlays for next click
            try:
                page.keyboard.press("Escape")
                page.wait_for_timeout(120)
            except Exception:
                pass

            # Progress check after each attempt
            have = count_unique_rfi_pdfs(download_dir)
            print(f"[INFO] Progress: {have}/{expected_total} unique RFI PDFs.")
            if have >= expected_total:
                print("[INFO] Reached expected total — all done.")
                return

        # Move to previous page; if we can't, we're done scanning
        moved = go_to_prev_page(page, wait_timeout_sec=15.0)
        page_loops += 1
        if not moved:
            print("[INFO] No previous page available. Stopping page traversal.")
            break

    # Final status
    have = count_unique_rfi_pdfs(download_dir)
    if have >= expected_total:
        print("[INFO] Completed with expected total.")
    else:
        print(f"[WARN] Stopped with {have}/{expected_total} unique RFI PDFs.")


# ========================
# ====== ENTRY POINT =====
# ========================

def run(playwright: Playwright):
    ensure_dir(DOWNLOAD_DIR)

    browser = playwright.chromium.launch(
        headless=HEADLESS,
        slow_mo=None,
        channel=BROWSER_CHANNEL or None,
    )

    ctx_kwargs = dict(
        accept_downloads=True,
        viewport={"width": 1440, "height": 900},
    )
    if STORAGE_STATE.exists():
        ctx_kwargs["storage_state"] = str(STORAGE_STATE)

    context = browser.new_context(**ctx_kwargs)
    context.set_default_navigation_timeout(90_000)
    context.set_default_timeout(90_000)
    page = context.new_page()

    if not STORAGE_STATE.exists():
        bootstrap_login(page)

    goto_rfis_filtered(page, status_value="closed")
    process_all_closed_rfis_until_count(page, DOWNLOAD_DIR, max_wait_secs=1200)
    cleanup_duplicate_rfi_pdfs(DOWNLOAD_DIR)

    context.close()
    browser.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        run(pw)
