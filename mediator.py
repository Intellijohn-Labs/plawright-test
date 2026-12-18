import asyncio
import base64
import contextvars
import functools
import logging
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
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
DROPDOWN_WAIT_MS = int(os.getenv("DROPDOWN_WAIT_MS", "5000"))  # how long to wait for the User Type dropdown / password after the entity
LOW_MEMORY_ARGS = [  # keep Chromium small enough for a 512 MB Render instance
    "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions",
    "--disable-software-rasterizer", "--disable-background-networking", "--mute-audio",
]
# --single-process saves the most RAM but is flaky in Chromium (can crash on new pages/contexts), so it is opt-in.
if os.getenv("CHROMIUM_SINGLE_PROCESS", "0") == "1":
    LOW_MEMORY_ARGS.append("--single-process")
# In headless runs, skip images/fonts/media: big RAM saving, and screenshots stay readable. Set to 0 to keep them.
BLOCK_HEAVY = os.getenv("BLOCK_HEAVY_RESOURCES", "1") == "1"
LOGIN_TIMEOUT_MS = 120_000  # time allowed for login to finish (covers manual OTP/CAPTCHA)

# ---------------------------------------------------------------------------
# Selectors for the eBridge2 "NEW WARRANTY REGISTRATION" wizard (from form_fields.json + live probe).
# ">> visible=true" skips the hidden copies of the same control that live in other wizard steps.
# ---------------------------------------------------------------------------
V = " >> visible=true"
SEL = {
    "nav_warranty_claim": "a:has-text('WARRANTY')" + V,                       # home page menu link
    "new_registration": "button:has-text('NEW WARRANTY REGISTRATION')" + V,   # opens the wizard
    # step 1 - customer. NB: the landing page has its own mobile search box, so use the LAST visible one.
    "mobile": 'input[formcontrolname="mobileNumber"]' + V,
    "first_name": 'input[formcontrolname="firstName"]' + V,
    "last_name": 'input[formcontrolname="lastName"]' + V,
    # later steps (only visible once the wizard reaches them)
    "vehicle_reg": 'input[formcontrolname="vehicleRegNo"]' + V,
    "tyre_size": 'input[formcontrolname="tyreSize"]' + V,
    "pattern": 'input[formcontrolname="pattern"]' + V,
    "serial_no": 'input[formcontrolname="dotSerialNumber"]' + V,
    "purchase_date": 'input[formcontrolname="dateOfRegn"]' + V,
    # No <input type=file> exists in form_fields.json; the attach step reports if none is found.
    "invoice_file": "input[type='file']",
    "next": "button:has-text('NEXT'):not([disabled])" + V,   # enabled NEXT only
    "spinner": ".ngx-spinner-overlay",
    "submit": "button:has-text('SUBMIT')" + V,   # final submit - highlighted only, NEVER clicked
}
DATE_FORMAT = "%d/%m/%Y"  # format typed into dateOfRegn (portal format unverified; adjust if rejected)
MAX_NEXT_CLICKS = 4
SELECTORS_CONFIGURED = not any(v.startswith("TODO_") for v in SEL.values())

logger = logging.getLogger("mediator")


async def launch_browser(pw, headless: bool):
    return await pw.chromium.launch(headless=headless, args=LOW_MEMORY_ARGS)


async def new_ctx(browser, headless: bool, **kw):
    """New browser context; in headless mode abort heavy resources (images, fonts, media) to save RAM."""
    ctx = await browser.new_context(**kw)
    if headless and BLOCK_HEAVY:
        async def lean(route):
            if route.request.resource_type in ("image", "font", "media"):
                await route.abort()
            else:
                await route.continue_()
        await ctx.route("**/*", lean)
    return ctx

# Per-request screenshot state (each request runs in its own task, so this is isolated).
_shots_var: contextvars.ContextVar = contextvars.ContextVar("shots", default=None)
_page_var: contextvars.ContextVar = contextvars.ContextVar("page", default=None)


async def shoot(page, label: str, shots: Optional[list] = None) -> Optional[str]:
    """JPEG screenshot of the current viewport as a data URL; also appended to the request's list."""
    if page is None:
        return None
    try:
        raw = await page.screenshot(type="jpeg", quality=65, full_page=False, timeout=8000)
    except Exception:
        return None
    url = "data:image/jpeg;base64," + base64.b64encode(raw).decode()
    lst = shots if shots is not None else _shots_var.get()
    if lst is not None:
        lst.append({"label": label, "image": url})
    return url


def shot_fields(shots: Optional[list]) -> dict:
    shots = shots or []
    return {"screenshot": shots[-1]["image"] if shots else None, "screenshots": shots}


SCRAPE_JS = r"""() => {
  const SEL = '.alert, .alert-danger, .alert-warning, .error, .errors, .toast, .toast-message, .toast-error, .toast-warning, .text-danger, .invalid-feedback, .mat-error, .mat-mdc-form-field-error, [role=alert], .swal2-popup, .swal2-html-container, .snackbar, .notification, .modal.show .modal-body, .modal.in .modal-body, .error-msg, .errorMsg, .err-msg, .validation-error';
  const KEY = /already\s+(?:registered|exist)|duplicate|invalid|not\s+valid|exist|not\s+allowed|not\s+eligible|cannot|can't|unable|failed|failure|error|mandatory|required|expired|blocked|incorrect|mismatch|not\s+found|try\s+again/i;
  const txt = s => (s || '').replace(/\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(), c = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && c.display !== 'none' && c.visibility !== 'hidden' && c.opacity !== '0'; };
  const isRed = e => { const m = getComputedStyle(e).color.match(/\d+/g); if (!m) return false;
    const [r, g, b] = m.map(Number); return r >= 150 && g <= 90 && b <= 90; };
  const out = [], seen = new Set();
  const add = (t, kind) => { t = txt(t); if (t.length < 8 || t.length > 400 || seen.has(t)) return; seen.add(t); out.push({ text: t, kind }); };
  document.querySelectorAll(SEL).forEach(e => { if (vis(e)) add(e.innerText, 'alert'); });
  // leaf elements whose text reads like an error, or which are rendered in red
  document.querySelectorAll('body *').forEach(e => {
    if (!vis(e) || e.children.length > 0 || /^(SCRIPT|STYLE|OPTION|BUTTON|LABEL|INPUT|A)$/.test(e.tagName) || e.closest('button, a, label, nav, header, footer')) return;
    const t = txt(e.innerText);
    if (t.length < 8 || t.length > 400) return;
    if (isRed(e)) add(t, 'red-text'); else if (KEY.test(t) && !/^skip to/i.test(t)) add(t, 'keyword');
  });
  // drop containers whose text merely wraps another, more specific message
  return out.filter(a => !out.some(b => b !== a && a.text.length > b.text.length && a.text.includes(b.text)));
}"""

# Messages that mean "the portal refused / flagged something" (vs. harmless red text).
BLOCK_RE = re.compile(
    r"already\s+(?:registered|exist)|duplicate|invalid|not\s+valid|exist|not\s+allowed|not\s+eligible|cannot|can't|"
    r"unable|failed|failure|error|mandatory|required|expired|blocked|incorrect|mismatch|not\s+found|try\s+again", re.I)


# Ordinary page chrome that the scraper sees as red text but which is not a message about our action.
IGNORE_RE = re.compile(r"^\s*(?:forgot\s+(?:your\s+)?(?:password|user\s*id|username)\s*\??|resend\s+otp|need\s+help\s*\??)\s*$", re.I)


async def scrape_messages(page) -> list[str]:
    """Visible alert / toast / validation / modal messages currently shown by the portal."""
    if page is None:
        return []
    try:
        found = await page.evaluate(SCRAPE_JS)
    except Exception:
        return []
    return [f["text"] for f in found if not IGNORE_RE.match(f["text"])]


def json_errors(fn):
    """Log the full traceback and always answer with JSON {"status": "ERROR", "message", "screenshot"} (HTTP 500)."""
    @functools.wraps(fn)  # keeps the signature so FastAPI still parses the form/file params
    async def wrapper(*args, **kwargs):
        _shots_var.set([])
        _page_var.set(None)
        try:
            return await fn(*args, **kwargs)
        except Exception as e:
            logger.exception("Unhandled error in %s", fn.__name__)
            msgs = await scrape_messages(_page_var.get())
            await shoot(_page_var.get(), "error")
            return JSONResponse(status_code=500, content={
                "status": "ERROR", "message": str(e) or type(e).__name__,
                "portal_message": msgs[-1] if msgs else None, "portal_messages": msgs,
                **shot_fields(_shots_var.get())})
    return wrapper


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
    """Drive the portal login; the result carries `screenshot` / `screenshots` of the final screen."""
    shots: list = []
    msgs: list = []
    res = await _do_login(browser, entity_no, user_type, password, shots, msgs)
    return {**res, "portal_message": msgs[-1] if msgs else None, "portal_messages": msgs, **shot_fields(shots)}


async def _do_login(browser, entity_no: str, user_type: str, password: str, shots: list, msgs: list) -> dict:
    """Drive the portal login in a fresh context and save the session on success."""
    context = await new_ctx(browser, LOGIN_HEADLESS)
    page = None
    try:
        page = await context.new_page()
        _page_var.set(page)
        page.set_default_timeout(20_000)
        await page.goto(LOGIN_URL, wait_until="domcontentloaded")

        # LOGIN WITH PASSWORD
        await click_first_visible(page, ["LOGIN WITH PASSWORD"])

        # Entity number. The portal only reveals the User Type dropdown and the password field after this
        # field loses focus and it has looked the entity up, so blur it (Tab) instead of waiting blindly.
        entity = page.locator(
            "input[type='text']:visible, input[type='number']:visible, "
            "input:not([type='password']):not([type='hidden']):not([type='checkbox']):not([type='radio']):visible"
        ).first
        await entity.wait_for(state="visible")
        await entity.fill(entity_no)
        await entity.press("Tab")

        # User Type: a native <select> (seen on the live page) or a custom dropdown. Short waits, never 20s.
        native = page.locator("select").first
        custom = page.locator("[role=combobox], mat-select, ng-select").first

        async def wait_dropdown(ms: int):
            for loc in (native, custom):
                try:
                    await loc.wait_for(state="attached", timeout=ms // 2)
                    return loc
                except Exception:
                    continue
            return None

        dropdown = await wait_dropdown(DROPDOWN_WAIT_MS)
        if dropdown is None:   # nudge once: some builds only look the entity up on "Proceed"
            await click_first_visible(page, ["Proceed"])
            dropdown = await wait_dropdown(DROPDOWN_WAIT_MS)

        if dropdown is not None and dropdown == native:
            try:
                await native.select_option(label=user_type, timeout=3000)
            except Exception:
                labels = await native.locator("option").all_inner_texts()
                norm = lambda s: re.sub(r"\s+", "", s).lower()
                match = next((l for l in labels if norm(l) == norm(user_type)), None)
                if match is None:
                    return {"status": "FAILED", "url": page.url,
                            "message": f"User type '{user_type}' not in dropdown. Options: {labels}"}
                await native.select_option(label=match)
        elif dropdown is not None:   # custom dropdown: open it and click the matching option
            await custom.click()
            opt = page.get_by_role("option", name=re.compile(re.escape(user_type), re.I))
            if await opt.count() == 0:
                opt = page.get_by_text(user_type, exact=False)
            await opt.first.click(timeout=4000)

        # Password (appears together with the dropdown)
        pwd = page.locator("input[type='password']").first
        try:
            await pwd.wait_for(state="attached", timeout=DROPDOWN_WAIT_MS if dropdown is not None else 1000)
        except Exception:
            seen = await page.evaluate(DISCOVER_JS)
            summary = ", ".join(sorted({f"{c['tag']}:{c.get('formcontrolname') or c.get('placeholder') or c.get('text') or '?'}"
                                        for c in seen if c.get("tag") != "button" or c.get("text")}))
            return {"status": "FAILED", "url": page.url,
                    "message": ("The portal did not show the User Type / Password fields "
                                f"~{2 * DROPDOWN_WAIT_MS // 1000}s after the Entity Number was entered "
                                "(entity not recognised, or the portal is blocking/slow for this server). "
                                f"Controls on screen: {summary}")}
        if dropdown is None:
            log_note = "User Type dropdown not shown; continued without selecting it."
            logger.warning(log_note)
        await pwd.fill(password)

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

        await page.wait_for_timeout(2000)  # portal keeps polling, so networkidle never fires
        await context.storage_state(path=str(AUTH_FILE))
        return {"status": "SUCCESS", "url": page.url, "message": "Logged in; session saved."}
    except Exception as e:
        return {"status": "ERROR", "url": "", "message": str(e)}
    finally:
        msgs.extend(await scrape_messages(page))
        await shoot(page, "login result", shots)   # page is still open here (never captured while typing the password)
        await context.close()


@app.post("/api/login")
@json_errors
async def login(
    entity_no: str = Form(...),
    user_type: str = Form(...),
    password: str = Form(...),
):
    async with lock:
        async with async_playwright() as p:
            browser = None
            try:
                browser = await launch_browser(p, LOGIN_HEADLESS)
                return await do_login(browser, entity_no, user_type, password)
            finally:
                if browser is not None:       # never leave an orphaned Chromium holding RAM
                    try:
                        await browser.close()
                    except Exception:
                        pass


load_dotenv(BASE / ".env")
FIELDS = ("customer_name", "invoice_no", "tyre_serial_no", "purchase_date", "phone", "tyre_size", "pattern", "vehicle_reg")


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
    for row in lines_after(text, r"(?<!Tax )\bInvoice No\.", 4):  # header may sit mid-line; value can be a few lines down
        cands = re.findall(INVOICE_NO_RE, row)
        if cands:
            invoice_no = cands[0]
            dates = re.findall(DATE_RE, row)
            date = dates[-1] if dates else None
            break
    if not invoice_no:
        invoice_no = first([
            rf"Tax[ \t]*Invoice[ \t]*[\-:][ \t]*([A-Z0-9][A-Z0-9/\-]{{2,}})",
            rf"(?:Tax[ \t]*)?Invoice[ \t]*(?:No\.?|Number|Num){sep}([A-Z0-9][A-Z0-9/\-]{{2,}})",
            rf"Bill[ \t]*(?:No\.?|Number){sep}([A-Z0-9][A-Z0-9/\-]{{2,}})",
        ], text)
        if invoice_no and re.fullmatch(r"(?i)dated?|e-?way|no", invoice_no):
            invoice_no = None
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
        "vehicle_reg": first([r"\b([A-Z]{2}[ -]?\d{1,2}[ -]?[A-Z]{1,3}[ -]?\d{4})\b"], text, 0),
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


# ---------------------------------------------------------------------------
# Pending review sessions: after READY_FOR_REVIEW the browser/context/page stay alive so the UI can
# Confirm & Submit or Cancel. Abandoned sessions are closed automatically after PENDING_TTL_S.
# ---------------------------------------------------------------------------
PENDING_TTL_S = int(os.getenv("PENDING_TTL_S", "300"))
_pending: dict[str, dict] = {}


async def _close_pending_entry(entry: dict):
    t = entry.get("timer")
    if t and t is not asyncio.current_task():
        t.cancel()
    for closer in (entry["context"].close, entry["browser"].close, entry["pw"].stop):
        try:
            await closer()
        except Exception:
            pass


async def close_all_pending():
    while _pending:
        _, entry = _pending.popitem()
        await _close_pending_entry(entry)


async def _expire_pending(sid: str):
    await asyncio.sleep(PENDING_TTL_S)
    entry = _pending.pop(sid, None)
    if entry:
        logger.info("Pending session %s expired - closing browser", sid)
        await _close_pending_entry(entry)


def register_pending(pw, browser, context, page) -> str:
    sid = uuid.uuid4().hex
    entry = {"pw": pw, "browser": browser, "context": context, "page": page}
    entry["timer"] = asyncio.create_task(_expire_pending(sid))
    _pending[sid] = entry
    return sid


async def _session_from_body(request: Request):
    """(entry, None) for a live session (removed from the store so it cannot be used twice), else (None, error response)."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    sid = (body or {}).get("session_id") if isinstance(body, dict) else None
    entry = _pending.pop(sid, None) if sid else None
    if entry is None:
        return None, JSONResponse(status_code=404, content={
            "status": "ERROR", "message": "No pending review session (it may have expired or already been used). Run the automation again.",
            "screenshot": None, "screenshots": []})
    if entry.get("timer"):
        entry["timer"].cancel()
    return entry, None


async def _click_visible(scope, patterns: list[str]) -> Optional[str]:
    """Click the first visible button / submit input matching a pattern (case-insensitive); returns its label."""
    for pat in patterns:
        rx = re.compile(pat, re.I)
        for loc in (scope.get_by_role("button", name=rx),
                    scope.locator("input[type=submit], input[type=button]"),
                    scope.get_by_role("link", name=rx)):
            for i in range(await loc.count()):
                el = loc.nth(i)
                try:
                    if not await el.is_visible():
                        continue
                    label = ((await el.inner_text()) or (await el.get_attribute("value")) or pat).strip()
                    if not rx.search(label):
                        continue
                    await el.scroll_into_view_if_needed(timeout=3000)
                    await el.click(timeout=8000)
                    return label
                except Exception:
                    continue
    return None


async def _settle(page):
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    try:
        await page.locator(SEL["spinner"]).first.wait_for(state="hidden", timeout=8000)
    except Exception:
        pass
    await page.wait_for_timeout(1500)


@app.post("/api/warranty/confirm")
@json_errors
async def warranty_confirm(request: Request):
    """Click the portal's CONFIRM / SUBMIT button on the kept-open page and report the outcome."""
    entry, err = await _session_from_body(request)
    if err:
        return err
    page = entry["page"]
    _page_var.set(page)
    try:
        clicked = await _click_visible(page, [r"^\s*submit\s*$", r"^\s*confirm", r"submit", r"confirm"])
        if not clicked:
            await shoot(page, "confirm: button not found")
            return JSONResponse(status_code=409, content={
                "status": "ERROR", "message": "No visible CONFIRM / SUBMIT button was found on the portal page.",
                "portal_message": None, **shot_fields(_shots_var.get())})
        logger.info("Clicked portal button %r", clicked)
        await _settle(page)
        # many portals show a modal asking to confirm again
        dialog = page.locator(".modal.show, .modal.in, [role=dialog], .swal2-popup, .mat-mdc-dialog-container, .mat-dialog-container").first
        if await dialog.count() and await dialog.is_visible():
            again = await _click_visible(dialog, [r"^\s*confirm", r"^\s*(yes|ok|proceed)\s*$"])
            if again:
                logger.info("Clicked confirmation dialog button %r", again)
                await _settle(page)
        msgs = await scrape_messages(page)
        blocking = [m for m in msgs if BLOCK_RE.search(m)]
        await shoot(page, "after CONFIRM / SUBMIT")
        portal_message = (blocking or msgs or [None])[-1]
        status = "BLOCKED" if blocking else "SUBMITTED"
        return {"status": status, "portal_message": portal_message, "portal_messages": msgs,
                "message": (f"Clicked {clicked.upper()!r}. " if clicked else "") +
                           ("The portal rejected the submission." if blocking else "Submitted to the portal."),
                **shot_fields(_shots_var.get())}
    finally:
        await _close_pending_entry(entry)


@app.post("/api/warranty/cancel")
@json_errors
async def warranty_cancel(request: Request):
    """Best-effort click of Cancel/Back on the kept-open page, then close the browser."""
    entry, err = await _session_from_body(request)
    if err:
        return err
    page = entry["page"]
    _page_var.set(page)
    try:
        try:
            clicked = await _click_visible(page, [r"^\s*cancel\s*$", r"^\s*back\s*$", r"cancel"])
            if clicked:
                await _settle(page)
        except Exception:
            pass
        await shoot(page, "after cancel")
        return {"status": "CANCELLED", "message": "Registration cancelled by user.", **shot_fields(_shots_var.get())}
    finally:
        await _close_pending_entry(entry)


DISCOVER_JS = """() => {
  const txt = s => (s || '').replace(/\\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(), c = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && c.display !== 'none' && c.visibility !== 'hidden'; };
  const lab = e => { const g = e.closest('.form-group, .mat-form-field, .col, [class*="col-"], div');
    const l = g && g.querySelector('label'); return l ? txt(l.innerText) : ''; };
  const out = [];
  document.querySelectorAll('input, select, textarea, ng-select, button, [role=combobox]').forEach(e => {
    if (!vis(e)) return;
    const tag = e.tagName.toLowerCase(), type = e.getAttribute('type');
    if (tag === 'input' && e.closest('ng-select')) return;     // inner search box of an ng-select
    const o = { tag, type, label: lab(e), formcontrolname: e.getAttribute('formcontrolname'), id: e.id || null,
                placeholder: e.getAttribute('placeholder') || (tag === 'ng-select' ? e.getAttribute('placeholder') : null),
                text: txt(e.innerText || e.value).slice(0, 60), disabled: !!e.disabled, required: !!e.required || /\\*/.test(lab(e)) };
    if (tag === 'select') o.options = [...e.options].map(x => txt(x.text));
    if (type === 'file') o.kind = 'FILE_UPLOAD';
    out.push(o);
  });
  return out;
}"""


def is_todo(sel: str) -> bool:
    return sel.startswith("TODO_")


@app.post("/api/warranty/submit")
@json_errors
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
    wizard: list = []  # controls discovered on each wizard step
    portal_msgs: list = []  # [{"step", "text"}] alerts/validation messages the portal showed
    latest_scan: list = []  # messages visible on the most recent scan

    def current_portal_message():
        """Most relevant message on screen now (blocking-looking first), else the last one ever seen."""
        for pool in (latest_scan, [m["text"] for m in portal_msgs]):
            hits = [t for t in pool if BLOCK_RE.search(t)]
            if hits:
                return hits[-1]
        return latest_scan[-1] if latest_scan else None
    needs_selector: list[str] = []
    failed: dict = {}
    result = lambda status, **kw: {"status": status, "steps": steps, "filled": filled,
                                   "needs_manual_selectors": needs_selector, "failed": failed, "wizard_steps": wizard,
                                   "portal_message": current_portal_message(), "portal_messages": portal_msgs,
                                   **shot_fields(_shots_var.get()), **kw}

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
            "phone": ex["phone"], "tyre_size": ex["tyre_size"], "pattern": ex["pattern"], "vehicle_reg": ex["vehicle_reg"],
        }
        for k, v in data.items():
            log(f"Extracted {k}: {v if v else 'NOT FOUND'}")
        extracted = {**data, "raw_text": text.strip()[:1500]}

        async with lock:
            await close_review_browser()
            await close_all_pending()
            keep_open = False
            handed_off = False
            try:
                _review_pw = await async_playwright().start()
                browser = _review_browser = await launch_browser(_review_pw, CLAIM_HEADLESS)

                async def open_portal():
                    """New context from saved session; returns (context, page, session_ok)."""
                    ctx = await new_ctx(browser, CLAIM_HEADLESS, storage_state=str(AUTH_FILE)) if AUTH_FILE.exists() \
                        else await new_ctx(browser, CLAIM_HEADLESS)
                    pg = await ctx.new_page()
                    _page_var.set(pg)
                    pg.set_default_timeout(20_000)
                    await pg.goto(PORTAL_URL, wait_until="domcontentloaded")
                    await pg.wait_for_timeout(3000)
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
                    if res.get("portal_message"):
                        portal_msgs.append({"step": "login", "text": res["portal_message"]})
                        log(f"PORTAL MESSAGE [login]: {res['portal_message']}")
                    _shots_var.get().extend(res.get("screenshots") or [])
                    if res["status"] != "SUCCESS":
                        return result("AUTH_EXPIRED", message=res["message"], extracted=extracted)
                    context, page, ok = await open_portal()
                    if not ok:
                        return result("AUTH_EXPIRED", message="Login succeeded but the session was not accepted.",
                                      extracted=extracted)
                keep_open = not CLAIM_HEADLESS
                log("Session OK.")
                await shoot(page, "portal home (session OK)")

                # 2. Home page -> WARRANTY -> NEW WARRANTY REGISTRATION
                try:
                    await page.locator(SEL["nav_warranty_claim"]).first.click()
                    await page.wait_for_url("**/warranty**")
                    await page.locator(SEL["new_registration"]).first.click()
                    await page.locator(SEL["first_name"]).first.wait_for(state="visible")
                except Exception as e:
                    log(f"Could not open the registration form: {str(e).splitlines()[0]}. Open it manually.")
                    return result("PARTIAL", message="Could not open NEW WARRANTY REGISTRATION.", extracted=extracted)
                if on_login_page(page):
                    return result("AUTH_EXPIRED", message="Session expired.", extracted=extracted)
                log("NEW WARRANTY REGISTRATION form opened.")
                await shoot(page, "registration form opened")

                # 3. Fill whatever the current wizard step shows, click NEXT, repeat.
                name_parts = (data["customer_name"] or "").split(None, 1)
                date_txt = None
                if data["purchase_date"]:
                    from datetime import datetime
                    date_txt = datetime.strptime(data["purchase_date"], "%Y-%m-%d").strftime(DATE_FORMAT)
                plan = [  # (key, selector, value, use last visible match?)
                    ("mobile", SEL["mobile"], data["phone"], True),
                    ("first_name", SEL["first_name"], name_parts[0] if name_parts else None, False),
                    ("last_name", SEL["last_name"], name_parts[1] if len(name_parts) > 1 else None, False),
                    ("vehicle_reg", SEL["vehicle_reg"], data["vehicle_reg"], False),
                    ("tyre_size", SEL["tyre_size"], data["tyre_size"], False),
                    ("pattern", SEL["pattern"], data["pattern"], False),
                    ("serial_no", SEL["serial_no"], data["serial_no"], False),
                    ("purchase_date", SEL["purchase_date"], date_txt, False),
                ]
                done: set = set()

                async def fill_visible_fields():
                    for key, sel, value, last in plan:
                        if key in done:
                            continue
                        loc = page.locator(sel)
                        if await loc.count() == 0:
                            continue  # belongs to a later wizard step
                        done.add(key)
                        if not value:
                            failed[key] = "no value extracted from invoice"
                            log(f"SKIP {key}: no value extracted from invoice - fill manually on screen")
                            continue
                        try:
                            target = loc.last if last else loc.first
                            if key in ("first_name", "last_name"):
                                current = (await target.input_value()).strip()
                                if current:  # portal auto-filled an existing customer: don't overwrite it
                                    log(f"KEPT {key} = {current} (portal already has this customer; invoice says: {value})")
                                    continue
                            await target.fill(value)
                            filled[key] = value
                            log(f"Filled {key} = {value}")
                            if key == "mobile":
                                await target.press("Tab")  # blur triggers the portal's customer lookup
                                await settle(appear_wait_ms=6000)
                                log("Customer lookup finished")
                        except Exception as e:
                            failed[key] = str(e).splitlines()[0]
                            log(f"FAILED {key}: {failed[key]}")

                SPIN_JS = """() => [...document.querySelectorAll('.ngx-spinner-overlay')].some(e => {
                    const r = e.getBoundingClientRect(), c = getComputedStyle(e);
                    return r.width > 0 && r.height > 0 && c.display !== 'none' && c.visibility !== 'hidden';
                })"""

                async def settle(appear_wait_ms: int = 0):
                    """Wait for the portal's loading overlay (optionally waiting for it to appear first) to clear."""
                    if appear_wait_ms:
                        try:
                            await page.wait_for_function(f"({SPIN_JS})()", timeout=appear_wait_ms)
                        except Exception:
                            pass  # it may never appear
                    try:
                        await page.wait_for_function(f"() => !({SPIN_JS})()", timeout=15_000)
                    except Exception:
                        pass
                    await page.wait_for_timeout(700)

                async def scan(label: str):
                    """Scrape visible portal alerts; log any that are new."""
                    msgs = await scrape_messages(page)
                    latest_scan[:] = msgs
                    for t in msgs:
                        if not any(m["text"] == t for m in portal_msgs):
                            portal_msgs.append({"step": label, "text": t})
                            log(f"PORTAL MESSAGE [{label}]: {t}")

                async def snapshot(label: str):
                    await scan(label)
                    try:
                        controls = await page.evaluate(DISCOVER_JS)
                    except Exception as e:
                        controls = [{"error": str(e).splitlines()[0]}]
                    wizard.append({"step": label, "controls": controls})
                    await shoot(page, label)
                    log(f"[{label}] {len(controls)} visible controls recorded")

                await fill_visible_fields()
                await settle()
                await snapshot('step 1 (customer)')
                for _ in range(MAX_NEXT_CLICKS):
                    nxt = page.locator(SEL["next"])
                    try:
                        await nxt.first.wait_for(state="visible", timeout=6000)
                    except Exception:
                        log("NEXT is still disabled - this step needs manual input")
                        await scan("NEXT disabled")
                        break
                    try:
                        # only NEXT is ever clicked - never Confirm/Yes/OK/SUBMIT
                        await nxt.first.click(timeout=8000)
                    except Exception as e:
                        log(f"NEXT click problem: {str(e).splitlines()[0]}")
                        break
                    log("Clicked NEXT")
                    await settle()
                    before = len(done)
                    await fill_visible_fields()
                    await snapshot(f"after NEXT #{len(wizard)}")
                    if len(done) == before:
                        break                        # nothing new to fill: the step needs manual input

                for key, *_ in plan:
                    if key not in done:
                        needs_selector.append(key)
                        log(f"NOT REACHED {key}: field not visible - complete the earlier steps manually, then fill it")

                # 4. Invoice file (the portal form has no <input type=file> in form_fields.json)
                if await page.locator(SEL["invoice_file"]).count() == 0:
                    failed["invoice_file"] = "no file-upload input on the visible form"
                    log("SKIP invoice_file: no file-upload input found on the form")
                else:
                    try:
                        await page.locator(SEL["invoice_file"]).first.set_input_files(tmp_path)
                        filled["invoice_file"] = invoice_file.filename
                        log(f"Attached invoice file {invoice_file.filename}")
                    except Exception as e:
                        failed["invoice_file"] = str(e).splitlines()[0]
                        log(f"FAILED invoice_file: {failed['invoice_file']}")

                # 5. Final SUBMIT: highlight only
                sub = page.locator(SEL["submit"])
                if await sub.count():
                    await sub.first.scroll_into_view_if_needed()
                    await sub.first.evaluate("e => { e.style.outline = '3px solid #6366f1'; }")
                    log("STOPPED before SUBMIT (button highlighted). Review the form and click it yourself.")
                else:
                    log("STOPPED: the final SUBMIT button is not on screen yet - continue the wizard manually.")

                await scan("final screen")
                await shoot(page, "final screen (stopped before CONFIRM / SUBMIT)")
                complete = not (needs_selector or failed)
                blocking = current_portal_message()
                if not complete and blocking and BLOCK_RE.search(blocking):
                    log(f"BLOCKED by portal: {blocking}")
                    return result("BLOCKED", extracted=extracted,
                                  message="The portal blocked this registration (see the portal message above).")
                if not CLAIM_HEADLESS:
                    log("Browser left open for your review.")
                if complete:
                    # hand the live browser over to the pending-session store (auto-closed after PENDING_TTL_S)
                    sid = register_pending(_review_pw, browser, context, page)
                    _review_pw = _review_browser = None
                    handed_off = True
                    return result("READY_FOR_REVIEW", extracted=extracted, session_id=sid, expires_in=PENDING_TTL_S,
                                  message="Form filled; not submitted.")
                return result("PARTIAL", extracted=extracted,
                              message="Some fields need manual attention (see needs_manual_selectors / failed).")
            except Exception as e:
                logger.exception("Automation failed")
                log(f"ERROR: {e}")
                try:
                    await scan("error")
                except Exception:
                    pass
                await shoot(_page_var.get(), "error")
                return result("ERROR", message=str(e), extracted=extracted)
            finally:
                if not keep_open and not handed_off:
                    await close_review_browser()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
