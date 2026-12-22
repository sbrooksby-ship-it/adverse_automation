import os
import pickle
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaInMemoryUpload
from playwright.sync_api import sync_playwright


FIVE9_USER = "div5vcc@bonadmin.com"
FIVE9_PASS = "Div5Rules!"
GOOGLE_FOLDER_ID = os.environ.get("GOOGLE_FOLDER_ID", "1H5jrB7bxLLoneHY1GsG3aBsHKmMygvzZ")
HANDLED_FOLDER_ID = os.environ.get("HANDLED_FOLDER_ID", "1I4Xfnuvm31-rhEXypFVqFkpqzjR-a5nU")
CLIENT_SECRET_FILE = os.environ.get("CLIENT_SECRET_FILE", "client_secret.json")
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]
DATE_FILTER = os.environ.get("FIVE9_DATE_FILTER", "Today")
HEADLESS = os.environ.get("HEADLESS_MODE", "true").lower() == "true"

ALLOWED_SKILL = "customer care"
ALLOWED_CAMPAIGN = "customer care"
MIN_TALK_TIME = 100
EXCLUDED_DISPOSITIONS = {
    "dropped call", "agent error", "transferred to 3rd party", "cx disconnected",
    "unlvm - outreach", "unable to lvm", "wrong number", "vm processed",
    "voicemail processed", "unable to talk", "queue callback lvm", "not cx",
    "lvm - outreach", "lvm", "could not transfer", "callback scheduled", "call muted",
}

SCROLLER_ATTRIBUTE = "data-transcript-extractor-scroll"
ROW_SELECTOR = "[role='row'], tr"


def scan_table(grid, page, on_row=None):
    rows_by_number = {}
    set_scroll_position(grid, 0)
    page.wait_for_timeout(2000)
    stable_since = None
    signature = None
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        rows = visible_rows(grid)
        if not rows:
            raise RuntimeError("No readable table rows; scan is incomplete.")
        state = set_scroll_position(grid, grid.locator(
            f'[{SCROLLER_ATTRIBUTE}="true"]'
        ).evaluate("(element) => element.scrollTop"))
        for row in rows:
            number = row["row_number"]
            previous = rows_by_number.get(number)
            if previous is not None and previous != row:
                raise RuntimeError("Table rows changed during the scan; rerun against a stable report.")
            rows_by_number[number] = row
        if on_row is not None:
            processing_started = time.monotonic()
            for row in rows:
                set_scroll_position(grid, state["top"])
                page.wait_for_timeout(500)
                on_row(row)
            deadline += time.monotonic() - processing_started
            set_scroll_position(grid, state["top"])
            page.wait_for_timeout(500)
        loading = grid.locator('[aria-busy="true"], [role="progressbar"]').all()
        busy = any(item.is_visible() for item in loading)
        current = (len(rows_by_number), max(rows_by_number), state["height"], state["client"])
        at_bottom = state["top"] + state["client"] >= state["height"] - 2
        if busy or not at_bottom or current != signature:
            stable_since = None
        signature = current
        if at_bottom and not busy:
            if stable_since is None:
                stable_since = time.monotonic()
                print(f"Checking table end: {len(rows_by_number)} rows observed; last row {max(rows_by_number)}.", flush=True)
            elif time.monotonic() - stable_since >= 20:
                if 1 not in rows_by_number or len(rows_by_number) != max(rows_by_number):
                    raise RuntimeError("Table row numbers contain gaps; scan is incomplete.")
                return rows_by_number
            set_scroll_position(grid, max(0, state["top"] - min(100, state["client"] // 4)))
            page.wait_for_timeout(500)
            set_scroll_position(grid, state["top"])
        else:
            set_scroll_position(grid)
        page.wait_for_timeout(2000)
    raise RuntimeError("Table scan exceeded 30 minutes; extraction is incomplete.")


def get_drive_service():
    creds = None
    if os.path.exists("token.pickle"):
        with open("token.pickle", "rb") as token:
            creds = pickle.load(token)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_FILE, DRIVE_SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.pickle", "wb") as token:
            pickle.dump(creds, token)
    return build("drive", "v3", credentials=creds)


def existing_call_ids(drive):
    query = (
        f"('{GOOGLE_FOLDER_ID}' in parents or '{HANDLED_FOLDER_ID}' in parents) "
        "and trashed = false"
    )
    ids = set()
    page_token = None
    while True:
        results = drive.files().list(
            q=query, fields="nextPageToken,incompleteSearch,files(name)",
            pageSize=1000, pageToken=page_token,
        ).execute()
        if results.get("incompleteSearch"):
            raise RuntimeError("Drive file search was incomplete; duplicate check cannot be trusted.")
        for file in results.get("files", []):
            match = re.fullmatch(r".*_(\d{7,})\.txt", file["name"], re.I)
            if match:
                ids.add(match.group(1))
        page_token = results.get("nextPageToken")
        if not page_token:
            return ids


def upload_transcript_to_drive(drive, filename, content):
    metadata = {"name": filename, "parents": [GOOGLE_FOLDER_ID]}
    media = MediaInMemoryUpload(content.encode("utf-8"), mimetype="text/plain")
    drive.files().create(body=metadata, media_body=media, fields="id").execute()


def visible_rows(grid):
    rows = grid.locator(ROW_SELECTOR).evaluate_all(r"""
        rows => rows.map(row => {
          const cells = Array.from(row.querySelectorAll("[role='gridcell'], td"))
            .map(cell => (cell.innerText || "").trim());
          if (cells.length < 10) return null;
          const id = cells[1].match(/^\d{7,}$/);
          const rowNumber = cells[0].replace(/,/g, "").match(/^\d+$/);
          if (!id || !rowNumber) return null;
          return {
            row_number: Number(rowNumber[0]), call_id: id[0],
            campaign: cells[4], skill: cells[5],
            disposition: cells[8], talk_time: cells[9]
          };
        }).filter(Boolean)
    """)
    return rows


def find_scroller(grid):
    # The table has its own vertical scrollbar; use the nearest scrollable
    # ancestor of an actual call row rather than scrolling the page body.
    return grid.locator(ROW_SELECTOR).evaluate_all(r"""
        rows => {
          const attr = "data-transcript-extractor-scroll";
          document.querySelectorAll("[" + attr + "]").forEach(el => el.removeAttribute(attr));
          const row = rows.find(item => {
            const cells = item.querySelectorAll("[role='gridcell'], td");
            return cells.length >= 10 && /^\d{7,}$/.test((cells[1].innerText || "").trim());
          });
          if (!row) return false;
          for (let el = row.parentElement; el && el !== document.body; el = el.parentElement) {
            const style = getComputedStyle(el);
            if (/(auto|scroll)/.test(style.overflowY) && el.scrollHeight > el.clientHeight + 2) {
              el.setAttribute(attr, "true");
              return true;
            }
          }
          return false;
        }
    """)


def set_scroll_position(grid, top=None):
    locator = grid.locator(f'[{SCROLLER_ATTRIBUTE}="true"]')
    if locator.count() != 1:
        raise RuntimeError("The table scroll container disappeared; extraction is incomplete.")
    return locator.evaluate("""(element, top) => {
      const previous = element.scrollTop;
      if (top === null) {
        element.scrollTop += Math.max(100, Math.floor(element.clientHeight * 0.6));
      } else {
        element.scrollTop = top;
      }
      return {previous, top: element.scrollTop, height: element.scrollHeight, client: element.clientHeight};
    }""", top)


def close_transcript(transcripts_frame, page):
    close = transcripts_frame.get_by_role("button", name="Close")
    cancel = transcripts_frame.get_by_role("button", name="Cancel")
    if close.count() and close.first.is_visible():
        close.first.click()
    elif cancel.count() and cancel.first.is_visible():
        cancel.first.click()
    else:
        page.keyboard.press("Escape")


def download_transcript(grid, transcripts_frame, page, call_id):
    stage = "opening the call menu"
    opened = False
    try:
        button = grid.get_by_role("button", name=re.compile(rf"\b{re.escape(call_id)}\b")).first
        button.evaluate("(element) => element.scrollIntoView({block: 'center', inline: 'nearest'})", timeout=5000)
        page.wait_for_timeout(800)
        box = button.bounding_box(timeout=5000)
        if box is None:
            raise RuntimeError("Call button is not visible.")
        viewport = page.viewport_size
        if viewport is None:
            raise RuntimeError("Browser viewport size is unavailable.")
        offset = min(200, max(0, box["y"] - (viewport["height"] - 300)))
        if offset:
            grid.locator(f'[{SCROLLER_ATTRIBUTE}="true"]').evaluate(
                "(element, offset) => { element.scrollTop += offset; }", offset
            )
            page.wait_for_timeout(1000)
        button.click(timeout=8000)
        page.wait_for_timeout(1000)
        stage = "opening View Transcript"
        menu = grid.get_by_role("menuitem", name=re.compile("View Transcript", re.I)).first
        menu.click(timeout=8000)
        opened = True
        stage = "waiting for the transcript view"
        transcripts_frame.get_by_test_id("Dropdown").get_by_role("button", name="Transcript").wait_for(
            state="visible", timeout=15000
        )
        stage = "opening the transcript download menu"
        transcripts_frame.get_by_test_id("Dropdown").get_by_role("button", name="Transcript").click(timeout=8000)
        page.wait_for_timeout(1000)
        stage = "downloading the transcript"
        with page.expect_download(timeout=15000) as download_info:
            transcripts_frame.get_by_role("menuitem", name="Download Transcript").click(force=True, timeout=8000)
        download = download_info.value
        stage = "checking the downloaded filename"
        filename = Path(download.suggested_filename).name
        if not re.fullmatch(rf".*_{re.escape(call_id)}\.txt", filename, re.I):
            raise RuntimeError("Downloaded filename does not match the call ID.")
        stage = "reading the downloaded transcript"
        with tempfile.TemporaryDirectory(prefix="five9-transcript-") as directory:
            filepath = Path(directory) / filename
            download.save_as(str(filepath))
            content = filepath.read_text(encoding="utf-8")
        if not content.strip():
            raise RuntimeError("Downloaded transcript is empty.")
        return filename, content
    except Exception as error:
        try:
            page.screenshot(path="transcript_failure.png", full_page=True)
            print("Saved transcript_failure.png before closing the transcript.", file=sys.stderr)
        except Exception as screenshot_error:
            print(f"Could not capture transcript failure screenshot ({type(screenshot_error).__name__}).", file=sys.stderr)
        raise RuntimeError(f"Call {call_id}: failed while {stage} ({type(error).__name__}).") from error
    finally:
        if opened:
            if sys.exc_info()[0] is None:
                close_transcript(transcripts_frame, page)
            else:
                try:
                    close_transcript(transcripts_frame, page)
                except Exception as cleanup_error:
                    print(f"Could not close transcript ({type(cleanup_error).__name__}).", file=sys.stderr)


def run_hourly_extraction():
    if DATE_FILTER not in ("Today", "Yesterday"):
        raise ValueError("FIVE9_DATE_FILTER must be Today or Yesterday.")
    drive = get_drive_service()
    drive_call_ids = existing_call_ids(drive)
    print(f"Drive duplicate index: {len(drive_call_ids)} call IDs in accessible source and handled folders.", flush=True)
    counts = Counter()
    processed_ids = set()
    expected_text = os.environ.get("FIVE9_EXPECTED_ROWS", "").strip()
    if expected_text and (not expected_text.isdigit() or int(expected_text) < 1):
        raise ValueError("FIVE9_EXPECTED_ROWS must be a positive whole number.")
    expected_rows = int(expected_text) if expected_text else None
    extraction_completed = False
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=HEADLESS)
        try:
            if os.path.exists("state.json"):
                context = browser.new_context(storage_state="state.json", accept_downloads=True, viewport={"width": 1280, "height": 1200})
            else:
                context = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 1200})
            page = context.new_page()
            page.goto("https://admin.us.five9.net/", wait_until="networkidle")
            page.wait_for_timeout(3000)
            if not page.get_by_text("AI Insights").first.is_visible():
                if FIVE9_PASS == "PASTE_ROTATED_PASSWORD_HERE":
                    raise RuntimeError("Replace FIVE9_PASS with the rotated password before logging in.")
                page.get_by_test_id("input").first.fill(FIVE9_USER)
                page.get_by_role("button", name="Next").click()
                page.wait_for_timeout(2000)
                page.get_by_role("textbox", name="Password Password").fill(FIVE9_PASS)
                page.get_by_role("button", name="Sign In").click()
                page.wait_for_timeout(8000)
                context.storage_state(path="state.json")

            page.goto("https://admin.us.five9.net/ai-insights", wait_until="domcontentloaded")
            page.wait_for_timeout(6000)
            ai_frame = page.frame_locator('iframe[title="AI Insights"]')
            transcripts_frame = ai_frame.frame_locator("#Transcripts")
            grid = transcripts_frame.frame_locator("iframe")
            ai_frame.get_by_role("menuitem", name="Transcripts").first.click()
            page.wait_for_timeout(4000)

            date_button = grid.get_by_role("button", name=re.compile(r"^(Last 7 Days|Today|Yesterday)$")).first
            date_button.click(timeout=10000)
            grid.get_by_role("menuitem", name=DATE_FILTER, exact=True).click(timeout=10000)
            grid.get_by_role("button", name="Update").click(timeout=10000)
            page.wait_for_timeout(6000)
            print(f"Date filter: {DATE_FILTER}. Existing Five9 UI filters may restrict results; clear unintended filters before running.")
            print("Python rules: Customer Care campaign and skill; talk time >100 seconds; excluded dispositions.")
            page.screenshot(path="debug_grid_state.png", full_page=True)
            print("Saved debug_grid_state.png.", flush=True)

            if not find_scroller(grid):
                raise RuntimeError("Could not identify a scrollable transcript table with visible rows; extraction is incomplete.")
            print("Phase 1: scanning rows without opening transcripts.", flush=True)
            scanned = scan_table(grid, page)
            unique_ids = {row["call_id"] for row in scanned.values()}
            print(f"Scan: {len(scanned)} rows; {len(unique_ids)} distinct call IDs; {len(scanned) - len(unique_ids)} repeated-ID rows.", flush=True)
            if expected_rows is not None and len(scanned) != expected_rows:
                raise RuntimeError(f"Expected {expected_rows} Five9 rows but scanned {len(scanned)}; extraction is incomplete.")
            print("Phase 2: processing the scanned calls.", flush=True)

            def process_row(pending):
                if scanned.get(pending["row_number"]) != pending:
                    raise RuntimeError("Report changed between scanning and processing; rerun against a stable report.")
                call_id = pending["call_id"]
                if call_id in processed_ids:
                    return
                campaign = pending["campaign"].lower()
                skill = pending["skill"].lower()
                disposition = pending["disposition"].strip().lower()
                talk_text = pending["talk_time"].replace(",", "").strip()
                if not talk_text.isdigit():
                    raise RuntimeError(f"Unrecognized talk time for call {call_id}; extraction is incomplete.")
                if ALLOWED_CAMPAIGN not in campaign:
                    counts["excluded_campaign"] += 1
                elif ALLOWED_SKILL not in skill:
                    counts["excluded_skill"] += 1
                elif int(talk_text) <= MIN_TALK_TIME:
                    counts["excluded_duration"] += 1
                elif disposition in EXCLUDED_DISPOSITIONS:
                    counts["excluded_disposition"] += 1
                else:
                    counts["eligible"] += 1
                    if call_id in drive_call_ids:
                        counts["already_in_drive"] += 1
                    else:
                        filename, content = download_transcript(grid, transcripts_frame, page, call_id)
                        try:
                            upload_transcript_to_drive(drive, filename, content)
                        except Exception as error:
                            status = getattr(getattr(error, "resp", None), "status", None)
                            detail = f", HTTP {status}" if isinstance(status, int) else ""
                            raise RuntimeError(f"Call {call_id}: Drive upload failed ({type(error).__name__}{detail}). Rerun to retry.") from error
                        drive_call_ids.add(call_id)
                        counts["uploaded"] += 1
                processed_ids.add(call_id)
                if len(processed_ids) % 25 == 0:
                    print(f"Checked {len(processed_ids)} unique calls; uploaded {counts['uploaded']}; already in Drive {counts['already_in_drive']}.", flush=True)

            processed_rows = scan_table(grid, page, process_row)
            if processed_rows != scanned or processed_ids != unique_ids:
                raise RuntimeError("Processing did not cover the scanned report; extraction is incomplete.")
            print(f"Rows observed: {len(scanned)}; repeated-ID rows: {len(scanned) - len(unique_ids)}.")
            page.screenshot(path="debug_grid_complete.png", full_page=True)
            print("Saved debug_grid_complete.png.", flush=True)
            print(f"Unique calls checked: {len(processed_ids)}")
            for name in ("eligible", "uploaded", "already_in_drive", "excluded_campaign",
                         "excluded_skill", "excluded_duration", "excluded_disposition"):
                print(f"{name}: {counts[name]}")
            if expected_rows is None:
                print(
                    "Warning: All scanned calls were processed, but full-report completeness is UNVERIFIED. "
                    "Set FIVE9_EXPECTED_ROWS to the row count from the same Five9 report to verify it.",
                    flush=True,
                )
            else:
                print(f"Verified against expected Five9 row count: {expected_rows}.")
            extraction_completed = True
        finally:
            if not extraction_completed and "page" in locals() and not page.is_closed():
                try:
                    page.screenshot(path="error_screenshot.png", full_page=True)
                    print("Saved error_screenshot.png.", file=sys.stderr)
                except Exception:
                    pass
            browser.close()


if __name__ == "__main__":
    try:
        run_hourly_extraction()
    except Exception as error:
        print(f"Extraction failed: {error}", file=sys.stderr)
        sys.exit(1)
