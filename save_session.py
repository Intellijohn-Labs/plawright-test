from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()
    page.goto("https://ebridge2.bridgestone.co.in/login")

    print("Log in manually in the browser (username, password, OTP/CAPTCHA).")
    input("Press Enter after login...")

    context.storage_state(path="bridgestone_auth.json")
    print("Saved session to bridgestone_auth.json")
    browser.close()
