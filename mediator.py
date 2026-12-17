import asyncio
import base64
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from anthropic import AsyncAnthropic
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
# Set env LOGIN_HEADLESS=1 to hide it. Claim submission is controlled by CLAIM_HEADLESS.
LOGIN_HEADLESS = os.getenv("LOGIN_HEADLESS", "0") == "1"
CLAIM_HEADLESS = os.getenv("CLAIM_HEADLESS", "1") == "1"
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
    "claim_ref": "TODO_CLAIM_REF_ELEMENT",       # element that shows the claim reference no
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
                context = await browser.new_context()
                page = await context.new_page()
                page.set_default_timeout(20_000)
                await page.goto(LOGIN_URL, wait_until="domcontentloaded")

                # 2. LOGIN WITH PASSWORD
                await click_first_visible(page, ["LOGIN WITH PASSWORD"])

                # 3. Entity number (+ Proceed if shown)
                entity = page.locator(
                    "input[type='text']:visible, input[type='number']:visible, "
                    "input:not([type='password']):not([type='hidden']):not([type='checkbox']):not([type='radio']):visible"
                ).first
                await entity.wait_for(state="visible")
                await entity.fill(entity_no)
                await click_first_visible(page, ["Proceed"])

                # 4. User type <select>, by label (exact, then partial)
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

                # 5. Password
                await page.locator("input[type='password']").first.fill(password)

                # 6. Submit
                clicked = await click_first_visible(page, ["Login", "Submit", "Proceed", "Sign in"])
                if not clicked:
                    await page.keyboard.press("Enter")

                # 7. Wait to leave /login (gives time for manual OTP/CAPTCHA if headed)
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
                await browser.close()


load_dotenv(BASE / ".env")
EXTRACT_MODEL = os.getenv("EXTRACT_MODEL", "claude-sonnet-5-5")
FIELDS = ("customer_name", "invoice_no", "tyre_serial_no", "purchase_date")
MEDIA_TYPES = {
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif",
}


class ExtractionError(Exception):
    pass


async def extract_invoice(path: str) -> dict:
    """Extract claim fields from a PDF/image invoice using Claude."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        raise ExtractionError("ANTHROPIC_API_KEY is not set. Add it to .env and restart the server.")
    media_type = MEDIA_TYPES.get(Path(path).suffix.lower())
    if not media_type:
        raise ExtractionError("Unsupported file type. Upload a PDF, PNG, JPG, WEBP or GIF.")
    data = base64.standard_b64encode(Path(path).read_bytes()).decode()
    block = (
        {"type": "document", "source": {"type": "base64", "media_type": media_type, "data": data}}
        if media_type == "application/pdf"
        else {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
    )
    prompt = (
        "This is a tyre purchase invoice. Extract these fields and reply with ONLY a JSON object, no prose:\n"
        '{"customer_name": str, "invoice_no": str, "tyre_serial_no": str, "purchase_date": "YYYY-MM-DD"}\n'
        "tyre_serial_no is the tyre's serial/DOT number (if several tyres, join them with commas). "
        "Use null for any field not present in the invoice. Do not guess."
    )
    client = AsyncAnthropic(api_key=key)
    try:
        resp = await client.messages.create(
            model=EXTRACT_MODEL,
            max_tokens=1024,
            messages=[{"role": "user", "content": [block, {"type": "text", "text": prompt}]}],
        )
    except Exception as e:
        raise ExtractionError(f"Claude API error: {e}")
    text = "".join(b.text for b in resp.content if b.type == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ExtractionError(f"Could not parse extraction result: {text[:200]}")
    try:
        raw = json.loads(m.group(0))
    except json.JSONDecodeError:
        raise ExtractionError(f"Invalid JSON from model: {text[:200]}")
    return {k: (str(raw[k]).strip() if raw.get(k) not in (None, "") else None) for k in FIELDS}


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
        fields = await extract_invoice(path)
        return {"status": "SUCCESS", **fields, "missing": [k for k, v in fields.items() if not v]}
    except ExtractionError as e:
        return {"status": "ERROR", "message": str(e)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.post("/api/warranty/submit")
async def submit(
    invoice_file: UploadFile = File(...),
    customer_name: Optional[str] = Form(None),
    invoice_no: Optional[str] = Form(None),
    serial_no: Optional[str] = Form(None),
    purchase_date: Optional[str] = Form(None),
):
    if not AUTH_FILE.exists():
        return {"status": "AUTH_EXPIRED", "message": "No session. Log in first."}
    if not SELECTORS_CONFIGURED:
        return {
            "status": "NOT_CONFIGURED",
            "message": "Fill in the TODO_ selectors in mediator.py (use form_fields.json from inspect_claim.py).",
        }

    tmp_dir = tempfile.mkdtemp(prefix="warranty_")
    try:
        tmp_path = await save_upload(invoice_file, tmp_dir)

        # Auto-extract any fields the caller didn't provide
        if not all([customer_name, invoice_no, serial_no, purchase_date]):
            try:
                ex = await extract_invoice(tmp_path)
            except ExtractionError as e:
                return {"status": "ERROR", "message": str(e)}
            customer_name = customer_name or ex["customer_name"]
            invoice_no = invoice_no or ex["invoice_no"]
            serial_no = serial_no or ex["tyre_serial_no"]
            purchase_date = purchase_date or ex["purchase_date"]
            missing = [n for n, v in [("customer_name", customer_name), ("invoice_no", invoice_no),
                                      ("tyre_serial_no", serial_no), ("purchase_date", purchase_date)] if not v]
            if missing:
                return {"status": "ERROR", "message": f"Could not extract: {', '.join(missing)}. Fill them in manually."}

        async with lock:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=CLAIM_HEADLESS)
                try:
                    context = await browser.new_context(storage_state=str(AUTH_FILE))
                    page = await context.new_page()
                    await page.goto(PORTAL_URL, wait_until="networkidle")

                    expired = {"status": "AUTH_EXPIRED", "message": "Session expired. Log in again."}
                    if on_login_page(page) or await page.locator("input[type=password]").count() > 0:
                        return expired

                    await page.click(SEL["nav_warranty_claim"])
                    await page.wait_for_load_state("networkidle")
                    if on_login_page(page):
                        return expired

                    await page.fill(SEL["customer_name"], customer_name)
                    await page.fill(SEL["invoice_no"], invoice_no)
                    await page.fill(SEL["serial_no"], serial_no)
                    await page.fill(SEL["purchase_date"], purchase_date)
                    await page.set_input_files(SEL["invoice_file"], tmp_path)
                    await page.click(SEL["submit"])

                    await page.wait_for_selector(SEL["claim_ref"], timeout=30_000)
                    claim_ref = (await page.inner_text(SEL["claim_ref"])).strip()
                    return {"status": "SUCCESS", "claim_ref": claim_ref}
                except PWTimeout as e:
                    return {"status": "ERROR", "message": f"Timeout: {e}"}
                except Exception as e:
                    return {"status": "ERROR", "message": str(e)}
                finally:
                    await browser.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
