"""Playwright E2E suite for 巴菲特 — One Person, One Chat Box minimalist Advisor mode."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

OUT_DIR = Path(os.environ.get("PRO_SCREENSHOT_DIR", "/tmp"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": 1440, "height": 960})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept())

    # 1. Default landing on '/' opens pure One Person, One Chat Box screen
    page.goto("http://127.0.0.1:8876/")
    page.wait_for_load_state("networkidle")
    assert page.evaluate("document.body.classList.contains('adv-chat-mode')")
    assert page.locator("#advShell").is_visible()
    assert not page.locator("header").is_visible()
    assert page.locator(".adv-prompt-pill").count() >= 4
    page.screenshot(path=str(OUT_DIR / "taozhu-pure-desktop.png"), full_page=False)

    # 2. Send stress-test question and inspect structured reply
    page.locator("#advInput").fill("如果美股大跌 25%，我的净资产和主要持仓会怎样？")
    page.locator("#advSendBtn").click()
    page.wait_for_selector(".adv-card", timeout=10000)
    page.wait_for_function("() => document.getElementById('advSendBtn').textContent.trim() === '↑'", timeout=10000)
    assert page.locator(".adv-card-headline").is_visible()
    assert page.locator(".adv-followup-btn").count() >= 2
    page.screenshot(path=str(OUT_DIR / "taozhu-pure-chat.png"), full_page=False)

    # 3. Click symbol chip -> opens Slide-Over Symbol Drawer right over chat
    page.locator(".adv-card [data-adv-sym]").first.click()
    page.wait_for_selector("#proDrawer.open")
    page.wait_for_timeout(260)
    page.keyboard.press("Escape")
    page.wait_for_function("() => !document.getElementById('proDrawer').classList.contains('open')")

    # 4. Ask for single-symbol review + test 1-click handoff to Decision Plan
    page.locator("#advInput").fill("帮我复核 AAPL.US")
    page.locator("#advSendBtn").click()
    page.wait_for_function("() => document.querySelectorAll('.adv-card').length >= 2 && document.getElementById('advSendBtn').textContent.trim() === '↑'", timeout=10000)
    page.locator("[data-card-plan]").last.click()
    assert not page.evaluate("document.body.classList.contains('adv-chat-mode')")
    assert page.locator("#decision").is_visible()
    assert page.locator("#decisionSymbol").input_value() == "AAPL.US"
    assert not page.locator("#circle").is_checked()

    # 5. Return to 巴菲特 via top toggle + open slide-over menu to verify history
    page.locator("#advModeAdvisor").click()
    assert page.evaluate("document.body.classList.contains('adv-chat-mode')")
    page.locator("#advMenuBtn").click()
    assert page.locator("#advSidebar.open").is_visible()
    assert page.locator(".adv-chat-item").count() >= 1
    page.keyboard.press("Escape")

    # 6. Mobile 390px pure welcome + chat zero-overflow verification
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(120)
    overflow = page.evaluate("document.documentElement.scrollWidth - innerWidth")
    assert overflow <= 0, f"Mobile horizontal overflow: {overflow}px"
    page.locator("#advTopNew").click()
    page.wait_for_timeout(100)
    page.screenshot(path=str(OUT_DIR / "taozhu-pure-mobile.png"), full_page=False)

    assert not errors, errors
    browser.close()
print("PASS: 巴菲特 pure one-person one-chat-box welcome, streaming card, drawer, decision handoff, menu history, 390px mobile zero-overflow")
