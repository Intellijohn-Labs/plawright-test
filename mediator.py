import asyncio
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from playwright.async_api import Page, TimeoutError as PWTimeout, async_playwright

BASE = Path(__file__).parent
AUTH_FILE = BASE / "bridgestone_auth.json"
LOGIN_URL = "https://ebridge2.bridgestone.co.in/login"
PORTAL_URL = "https://ebridge2.bridgestone.co.in/"

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------
# Login runs headed by default so you can watch it / solve OTP or CAPTCHA.
# Set LOGIN_HEADLESS=1 to hide it. CLAIM_HEADLESS=0 (default) keeps the claim browser open for review.
LOGIN_HEADLESS = os.getenv("LOGIN_HEADLESS", "0") == "1"
CLAIM_HEADLESS = os.getenv("CLAIM_HEADLESS", "0") == "1"  # headed locally so you can review before Submit
LOGIN_TIMEOUT_MS = 120_000  # time allowed for login to finish (covers manual OTP/CAPTCHA)

# ---------------------------------------------------------------------------
# PLACEHOLDER SELECTORS for the claim form - fill from form_fields.json
# ---------------------------------------------------------------------------
SEL = {
    "nav_warranty_claim": "TODO_WARRANTY_CLAIM_MENU_LINK",
    "customer_name": "TODO_CUSTOMER_NAME_INPUT",
    "invoice_no": "TODO_INVOICE_NO_INPUT",
    "serial_no": "TODO_TYRE_SERIAL_NO_INPUT",
    "purchase_date": "TODO_PURCHASE_DATE_INPUT",
    "invoice_file": "TODO_INVOICE_FILE_INPUT",   # input[type=file]
    "submit": "TODO_SUBMIT_BUTTON",
}
SELECTORS_CONFIGURED = not any(v.startswith("TODO_") for v in SEL.values())

app = FastAPI(title="Bridgestone eBridge2 Mediator")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # dev only; restrict to your frontend origin in production
    allow_methods=["*"],
    allow_headers=["*"],
)

lock = asyncio.Lock()  # one browser session at a time


def on_login_page(page: Page) -> bool:
    return "/login" in page.url


async def click_first_visible(page: Page, names: list[str]) -> bool:
    """Click the first visible button/link whose text matches one of `names`."""
    for name in names:
        for role in ("button", "link"):
            loc = page.get_by_role(role, name=re.compile(name, re.I))
            for i in range(await loc.count()):
                el = loc.nth(i)
                if await el.is_visible():
                    await el.click()
                    return True
        loc = page.get_by_text(re.compile(rf"^\s*{name}\s*$", re.I))
        for i in range(await loc.count()):
            el = loc.nth(i)
            if await el.is_visible():
                await el.click()
                return True
    return False


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/")
async def index():
    return FileResponse(BASE / "index.html")


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "auth_file_exists": AUTH_FILE.exists(),
        "selectors_configured": SELECTORS_CONFIGURED,
        "login_headless": LOGIN_HEADLESS,
        "claim_headless": CLAIM_HEADLESS,
    }


async def do_login(browser, entity_no: str, user_type: str, password: str) -> dict:
    """Drive the portal login in a fresh context and save the session on success."""
    context = await browser.new_context()
    try:
        page = await context.new_page()
        page.set_default_timeout(20_000)
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")

        # LOGIN WITH PASSWORD
        await click_first_visible(page, ["LOGIN WITH PASSWORD"])

        # Entity number (+ Proceed if shown)
        entity = page.locator(
            "input[type='text']:visible, input[type='number']:visible, "
            "input:not([type='password']):not([type='hidden']):not([type='checkbox']):not([type='radio']):visible"
        ).first
        await entity.wait_for(state="visible")
        await entity.fill(entity_no)
        await click_first_visible(page, ["Proceed"])

        # User type <select>, by label (exact, then whitespace-insensitive)
        select = page.locator("select").first
        await select.wait_for(state="attached")
        try:
            await select.select_option(label=user_type, timeout=3000)
        except Exception:
            labels = await select.locator("option").all_inner_texts()
            norm = lambda s: re.sub(r"\s+", "", s).lower()
            match = next((l for l in labels if norm(l) == norm(user_type)), None)
            if match is None:
                return {
                    "status": "FAILED",
                    "url": page.url,
                    "message": f"User type '{user_type}' not in dropdown. Options: {labels}",
                }
            await select.select_option(label=match)

        # Password
        await page.locator("input[type='password']").first.fill(password)

        # Submit (fallback: Enter)
        clicked = await click_first_visible(page, ["Login", "Submit", "Proceed", "Sign in"])
        if not clicked:
            await page.keyboard.press("Enter")

        # Wait to leave /login (gives time for manual OTP/CAPTCHA if headed)
        try:
            await page.wait_for_url(lambda u: "/login" not in u, timeout=LOGIN_TIMEOUT_MS)
        except PWTimeout:
            err = ""
            alert = page.locator("[role=alert], .error, .alert-danger, .toast-error")
            if await alert.count():
                err = (await alert.first.inner_text()).strip()
            return {
                "status": "FAILED",
                "url": page.url,
                "message": err or "Still on login page (wrong credentials, OTP or CAPTCHA required?).",
            }

        await page.wait_for_load_state("networkidle")
        await context.storage_state(path=str(AUTH_FILE))
        return {"status": "SUCCESS", "url": page.url, "message": "Logged in; session saved."}
    except Exception as e:
        return {"status": "ERROR", "url": "", "message": str(e)}
    finally:
        await context.close()


@app.post("/api/login")
async def login(
    entity_no: str = Form(...),
    user_type: str = Form(...),
    password: str = Form(...),
):
    async with lock:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=LOGIN_HEADLESS)
            try:
                return await do_login(browser, entity_no, user_type, password)
            finally:
                await browser.close()


load_dotenv(BASE / ".env")
FIELDS = ("customer_name", "invoice_no", "tyre_serial_no", "purchase_date", "phone", "tyre_size", "pattern")


PDF_EXT = {".pdf"}
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif"}


class ExtractionError(Exception):
    pass


MANUAL_MSG = "Could not read text from this file. Please fill in the preview boxes manually."


def _ocr(image) -> str:
    try:
        import pytesseract
        return pytesseract.image_to_string(image)
    except Exception:  # pytesseract or the tesseract binary not installed
        return ""


def read_text(path: str) -> str:
    """Local text extraction: pdfplumber for PDFs, OCR fallback for scans/images."""
    ext = Path(path).suffix.lower()
    if ext in PDF_EXT:
        import pdfplumber
        text = ""
        with pdfplumber.open(path) as pdf:
            text = "\n".join((pg.extract_text() or "") for pg in pdf.pages)
            if not text.strip():  # scanned PDF -> OCR each page
                text = "\n".join(_ocr(pg.to_image(resolution=200).original) for pg in pdf.pages)
        return text
    if ext in IMG_EXT:
        from PIL import Image
        with Image.open(path) as img:
            return _ocr(img)
    raise ExtractionError("Unsupported file type. Upload a PDF, PNG, JPG, WEBP or TIFF.")


MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
DATE_RE = (
    r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
    r"|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}"
    r"|\d{1,2}[ -](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[ ,.\-]*\d{2,4})"
)


def norm_date(s: str) -> Optional[str]:
    """Normalise to YYYY-MM-DD (day-first for ambiguous dd/mm/yyyy, as is usual in India)."""
    s = s.strip()
    m = re.match(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$", s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.match(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})$", s)
        if m:
            d, mo, y = map(int, m.groups())
        else:
            m = re.match(r"(\d{1,2})[ -]([A-Za-z]{3})[a-z]*[ ,.\-]*(\d{2,4})$", s)
            if not m:
                return None
            d, y = int(m.group(1)), int(m.group(3))
            mo = MONTHS.get(m.group(2).lower())
            if not mo:
                return None
    if y < 100:
        y += 2000
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def first(patterns: list[str], text: str, flags=re.I) -> Optional[str]:
    for pat in patterns:
        m = re.search(pat, text, flags)
        if m and m.group(1).strip():
            return m.group(1).strip(" \t:-.,")
    return None


def lines_after(text: str, heading_re: str, n: int = 1) -> list[str]:
    """Up to n non-empty lines following the first line that matches heading_re."""
    lines = [l.strip() for l in text.splitlines()]
    for i, l in enumerate(lines):
        if re.search(heading_re, l, re.I):
            return [x for x in lines[i + 1:] if x][:n]
    return []


def block_after(text: str, heading_re: str, stop_re: str) -> str:
    m = re.search(heading_re, text, re.I)
    if not m:
        return ""
    rest = text[m.end():]
    s = re.search(stop_re, rest, re.I)
    return rest[: s.start()] if s else rest[:400]


PHONE_RE = r"(?:PH|Ph|Phone|Mob|Mobile|Cell)[\s.:,\-]*\+?(?:91[\s\-]?)?([6-9]\d{9})\b"
SIZE_RE = r"\b(\d{3}/\d{2}\s?Z?R\s?\d{2})\b"
SERIAL_LINE_RE = r"^[A-Z0-9][A-Z0-9\-]{7,}$"
INVOICE_NO_RE = r"\b([A-Z][A-Z0-9]*(?:/[A-Z0-9]+){1,3})\b"  # e.g. APMC/2627/0138


def parse_fields(text: str) -> dict:
    sep = r"[ \t]*[:\-#]?[ \t]*"

    # ---- customer + phone: the "Buyer (Bill to)" block, falling back to "Consignee (Ship to)"
    stop = r"Sl\s*\n?\s*No|Description of|GSTIN"
    buyer = block_after(text, r"Buyer\s*\(Bill to\)", r"Sl\s*\n?\s*No|Description of")
    consignee = block_after(text, r"Consignee\s*\(Ship to\)", r"Dispatched through|Buyer\s*\(Bill to\)")
    name = None
    for heading in (r"Buyer\s*\(Bill to\)", r"Consignee\s*\(Ship to\)"):
        got = lines_after(text, heading, 1)
        if got and not re.match(r"(Dispatch|Terms|Buyer|Consignee)", got[0], re.I):
            name = got[0]
            break
    if not name:
        name = first([
            rf"Customer[ \t]*Name{sep}([^\n]+)",
            rf"Name[ \t]*of[ \t]*(?:the[ \t]*)?Customer{sep}([^\n]+)",
            rf"(?:Billed|Sold)[ \t]*To{sep}([^\n]+)",
            rf"M/s\.?{sep}([^\n]+)",
        ], text)
        if name:
            name = re.split(r"\s{3,}|\t|(?:Invoice|Date|Mobile|Phone|GST)\b", name, flags=re.I)[0].strip(" :-.,")
    phone = first([PHONE_RE], buyer) or first([PHONE_RE], consignee) or first([PHONE_RE], text)

    # ---- invoice no + date: the row under "Invoice No. ... Dated"
    invoice_no, date = None, None
    row = lines_after(text, r"^Invoice No\.", 1)
    if row:
        cands = re.findall(INVOICE_NO_RE, row[0])
        invoice_no = cands[0] if cands else None
        dates = re.findall(DATE_RE, row[0])
        date = dates[-1] if dates else None
    if not invoice_no:
        invoice_no = first([
            rf"Tax[ \t]*Invoice[ \t]*[\-:][ \t]*([A-Z0-9][A-Z0-9/\-]{{2,}})",
            rf"(?:Tax[ \t]*)?Invoice[ \t]*(?:No\.?|Number|Num){sep}([A-Z0-9][A-Z0-9/\-]{{2,}})",
            rf"Bill[ \t]*(?:No\.?|Number){sep}([A-Z0-9][A-Z0-9/\-]{{2,}})",
        ], text)
    if not date:
        date = first([
            rf"(?:Purchase|Invoice|Bill)[ \t]*Date{sep}{DATE_RE}",
            rf"\bDate{sep}{DATE_RE}",
            DATE_RE,
        ], text)

    # ---- tyre size / pattern / serial: item lines "195/55R16", "STURDO TL", "4WL3KBD2626-2"
    tyre_size = pattern = serial = None
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for i, l in enumerate(lines):
        m = re.search(SIZE_RE, l)
        if not m:
            continue
        tyre_size = re.sub(r"\s", "", m.group(1)).upper()
        tail = l[m.end():].strip()  # e.g. "BRIDGESTONE 195/55R16 STURDO TL" on one line
        nxt = [x for x in lines[i + 1:i + 4]]
        if tail and not re.search(r"\d{2,}", tail):
            pattern = tail
        for x in nxt:
            if re.match(SERIAL_LINE_RE, x) and re.search(r"[A-Z]", x) and re.search(r"\d", x):
                serial = x
                break
            if pattern is None and re.match(r"^[A-Za-z][A-Za-z0-9 \-]{2,30}$", x) and not re.search(
                    r"wheel|balanc|align|refit", x, re.I):
                pattern = x
        break
    if not serial:
        found = re.findall(
            rf"(?:Tyre[ \t]*|Tire[ \t]*)?(?:Serial|DOT){sep}(?:No\.?|Number)?{sep}([A-Z0-9][A-Z0-9\-]{{5,}})", text, re.I)
        serial = ", ".join(dict.fromkeys(s.upper() for s in found)) or None

    return {
        "customer_name": name or None,
        "invoice_no": invoice_no or None,
        "tyre_serial_no": serial or None,
        "purchase_date": norm_date(date) if date else None,
        "phone": phone or None,
        "tyre_size": tyre_size or None,
        "pattern": pattern or None,
    }


async def extract_invoice(path: str) -> tuple[dict, str]:
    """Extract claim fields locally (pdfplumber / OCR + regex). Returns (fields, raw_text)."""
    try:
        text = await asyncio.to_thread(read_text, path)
    except ExtractionError:
        raise
    except Exception as e:
        raise ExtractionError(f"{MANUAL_MSG} ({e})")
    if not text.strip():
        raise ExtractionError(
            MANUAL_MSG + " (No selectable text, and OCR is unavailable: install pytesseract + the tesseract binary.)")
    return parse_fields(text), text


async def save_upload(upload: UploadFile, tmp_dir: str) -> str:
    path = os.path.join(tmp_dir, Path(upload.filename or "invoice").name)
    with open(path, "wb") as f:
        shutil.copyfileobj(upload.file, f)
    return path


@app.post("/api/warranty/extract")
async def extract(invoice_file: UploadFile = File(...)):
    tmp_dir = tempfile.mkdtemp(prefix="extract_")
    try:
        path = await save_upload(invoice_file, tmp_dir)
        fields, text = await extract_invoice(path)
        return {
            "status": "SUCCESS", **fields,
            "missing": [k for k, v in fields.items() if not v],
            "raw_text": text.strip()[:1500],  # snippet for debugging the regexes
        }
    except ExtractionError as e:
        return {"status": "ERROR", "message": str(e)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# Browser kept open after a run so the user can review the filled form and click Submit themselves.
_review_pw = None
_review_browser = None


async def close_review_browser():
    global _review_pw, _review_browser
    for closer in (lambda: _review_browser.close(), lambda: _review_pw.stop()):
        try:
            await closer()
        except Exception:
            pass
    _review_pw = _review_browser = None


def is_todo(sel: str) -> bool:
    return sel.startswith("TODO_")


@app.post("/api/warranty/submit")
async def submit(
    invoice_file: UploadFile = File(...),
    entity_no: Optional[str] = Form(None),   # optional: only used if the saved session has expired
    user_type: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
):
    """Extract data from the invoice, open the portal, fill the claim form and STOP before the final Submit."""
    global _review_pw, _review_browser
    steps: list[str] = []
    log = steps.append
    filled: dict = {}
    needs_selector: list[str] = []
    failed: dict = {}
    result = lambda status, **kw: {"status": status, "steps": steps, "filled": filled,
                                   "needs_manual_selectors": needs_selector, "failed": failed, **kw}

    tmp_dir = tempfile.mkdtemp(prefix="warranty_")
    try:
        tmp_path = await save_upload(invoice_file, tmp_dir)

        # 1. Local extraction (pdfplumber / OCR) - no user input needed
        log(f"Reading invoice '{invoice_file.filename}' locally…")
        try:
            ex, text = await extract_invoice(tmp_path)
        except ExtractionError as e:
            log(f"Extraction failed: {e}")
            return result("ERROR", message=str(e))
        data = {
            "customer_name": ex["customer_name"], "invoice_no": ex["invoice_no"],
            "serial_no": ex["tyre_serial_no"], "purchase_date": ex["purchase_date"],
        }
        for k, v in data.items():
            log(f"Extracted {k}: {v if v else 'NOT FOUND'}")
        extracted = {**data, "raw_text": text.strip()[:1500]}

        async with lock:
            await close_review_browser()
            _review_pw = await async_playwright().start()
            browser = _review_browser = await _review_pw.chromium.launch(headless=CLAIM_HEADLESS)
            keep_open = False
            try:
                async def open_portal():
                    """New context from saved session; returns (context, page, session_ok)."""
                    ctx = await browser.new_context(storage_state=str(AUTH_FILE)) if AUTH_FILE.exists() \
                        else await browser.new_context()
                    pg = await ctx.new_page()
                    pg.set_default_timeout(20_000)
                    await pg.goto(PORTAL_URL, wait_until="networkidle")
                    ok = AUTH_FILE.exists() and not on_login_page(pg) \
                        and await pg.locator("input[type=password]").count() == 0
                    return ctx, pg, ok

                log("Opening portal with saved session…")
                context, page, ok = await open_portal()
                if not ok:
                    await context.close()
                    if not (entity_no and user_type and password):
                        log("Session missing/expired and no credentials supplied.")
                        return result("AUTH_EXPIRED", message="Session expired. Log in (card 1) and try again.",
                                      extracted=extracted)
                    log("Session expired - logging in with the supplied credentials…")
                    res = await do_login(browser, entity_no, user_type, password)
                    log(f"Login {res['status']}: {res['message']}")
                    if res["status"] != "SUCCESS":
                        return result("AUTH_EXPIRED", message=res["message"], extracted=extracted)
                    context, page, ok = await open_portal()
                    if not ok:
                        return result("AUTH_EXPIRED", message="Login succeeded but the session was not accepted.",
                                      extracted=extracted)
                keep_open = not CLAIM_HEADLESS
                log("Session OK.")

                # 2. Navigate to the Warranty Claim form
                if is_todo(SEL["nav_warranty_claim"]):
                    needs_selector.append("nav_warranty_claim")
                    log("Cannot open Warranty Claim form: nav_warranty_claim selector not configured. "
                        "Browser left on the portal home - navigate manually.")
                    return result("PARTIAL", message="Navigation selector missing.", extracted=extracted)
                await page.click(SEL["nav_warranty_claim"])
                await page.wait_for_load_state("networkidle")
                if on_login_page(page):
                    return result("AUTH_EXPIRED", message="Session expired.", extracted=extracted)
                log("Warranty Claim form opened.")

                # 3. Fill every configured field
                async def step(key: str, value):
                    sel = SEL[key]
                    if is_todo(sel):
                        needs_selector.append(key)
                        log(f"SKIP {key}: selector not configured")
                    elif not value:
                        failed[key] = "no value extracted from invoice"
                        log(f"SKIP {key}: no value extracted from invoice - fill manually on screen")
                    else:
                        try:
                            await page.fill(sel, value)
                            filled[key] = value
                            log(f"Filled {key} = {value}")
                        except Exception as e:
                            failed[key] = str(e).splitlines()[0]
                            log(f"FAILED {key}: {failed[key]}")

                for key in ("customer_name", "invoice_no", "serial_no", "purchase_date"):
                    await step(key, data[key])

                if is_todo(SEL["invoice_file"]):
                    needs_selector.append("invoice_file")
                    log("SKIP invoice_file: selector not configured")
                else:
                    try:
                        await page.set_input_files(SEL["invoice_file"], tmp_path)
                        filled["invoice_file"] = invoice_file.filename
                        log(f"Attached invoice file {invoice_file.filename}")
                    except Exception as e:
                        failed["invoice_file"] = str(e).splitlines()[0]
                        log(f"FAILED invoice_file: {failed['invoice_file']}")

                # 4. Stop at the Submit button - never click it
                if is_todo(SEL["submit"]):
                    needs_selector.append("submit")
                    log("Submit selector not configured; review the form and submit manually.")
                else:
                    try:
                        btn = page.locator(SEL["submit"]).first
                        await btn.scroll_into_view_if_needed()
                        await btn.evaluate("e => { e.style.outline = '3px solid #6366f1'; }")
                        log("STOPPED before Submit (button highlighted). Review the form and click Submit yourself.")
                    except Exception as e:
                        failed["submit"] = str(e).splitlines()[0]
                        log(f"Could not locate Submit button: {failed['submit']}")

                complete = not (needs_selector or failed)
                if not CLAIM_HEADLESS:
                    log("Browser left open for your review.")
                return result("READY_FOR_REVIEW" if complete else "PARTIAL", extracted=extracted,
                              message="Form filled; not submitted." if complete
                              else "Some fields need manual attention (see needs_manual_selectors / failed).")
            except Exception as e:
                log(f"ERROR: {e}")
                return result("ERROR", message=str(e), extracted=extracted)
            finally:
                if not keep_open:
                    await close_review_browser()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
