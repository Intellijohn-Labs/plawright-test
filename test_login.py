import os
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()
ENTITY_NO = os.getenv("BS_ENTITY_NO")
USER_TYPE = os.getenv("BS_USER_TYPE", "Owner / 10000837")
PASSWORD = os.getenv("BS_PASSWORD")

with sync_playwright() as p:
	browser = p.chromium.launch(headless=False, slow_mo=300)
	context = browser.new_context()
	page = context.new_page()

	print("1. Opening Bridgestone login page...")
	page.goto("https://ebridge2.bridgestone.co.in/login", wait_until="networkidle")

	print("2. Selecting LOGIN WITH PASSWORD...")
	page.get_by_text("LOGIN WITH PASSWORD").click()

	print("3. Entering Entity Number...")
	entity_input = page.locator("input[type='text'], input[placeholder*='Entity']").first
	entity_input.fill(ENTITY_NO)
	entity_input.press("Tab")  # Trigger dropdown load if needed

	print("4. Clicking Proceed (if visible)...")
	proceed_btn = page.get_by_role("button", name="Proceed")
	if proceed_btn.count() > 0 and proceed_btn.first.is_visible():
		proceed_btn.first.click()

	print(f"5. Selecting User Type: {USER_TYPE}...")
	user_type_select = page.locator("select").first
	user_type_select.wait_for(state="visible", timeout=10000)
	user_type_select.select_option(label=USER_TYPE)

	print("6. Entering Password...")
	pwd_input = page.locator("input[type='password']").first
	pwd_input.wait_for(state="visible", timeout=10000)
	pwd_input.fill(PASSWORD)

	# Print all visible buttons so we know exact text if it fails
	buttons = page.locator("button").all()
	print("Visible buttons:", [b.inner_text().strip() for b in buttons if b.is_visible()])

	print("7. Clicking Login / Submit button...")
	# Try clicking visible submit/login/proceed button, fallback to pressing Enter
	submitted = False
	for label in ["Login", "Sign In", "Proceed", "Submit"]:
		btn = page.get_by_role("button", name=label, exact=False)
		if btn.count() > 0 and btn.first.is_visible() and btn.first.is_enabled():
			print(f"   -> Clicking button: {btn.first.inner_text().strip()}")
			btn.first.click()
			submitted = True
			break

	if not submitted:
		print("   -> Pressing Enter in password field...")
		pwd_input.press("Enter")

	# Wait for navigation away from /login
	try:
		page.wait_for_url(lambda url: "login" not in url.lower(), timeout=15000)
	except Exception:
		pass

	page.wait_for_load_state("networkidle", timeout=15000)
	print(f"Current URL after login: {page.url}")

	if "login" not in page.url.lower():
		context.storage_state(path="bridgestone_auth.json")
		print("SUCCESS! Logged in and session saved.")

		print("8. Navigating to WARRANTY menu...")
		page.get_by_text("WARRANTY", exact=True).click()
		page.wait_for_timeout(2000)
		print(f"Warranty page URL: {page.url}")
	else:
		print("Still on login page. Please check the 'Visible buttons' printed above.")

	input("Browser close cheyyan ENTER press cheyyuka...")
	browser.close()
