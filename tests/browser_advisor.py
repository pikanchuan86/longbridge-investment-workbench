"""Playwright E2E suite for the Jianlian-inspired Chat-First Investment Advisor Agent."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

OUT_DIR = Path(os.environ.get("PRO_SCREENSHOT_DIR", "/tmp"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": 1440, "height": 1000})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept())

    # 1. Default landing on '/' opens Chat-First Advisor mode
    page.goto("http://127.0.0.1:8876/")
    page.wait_for_load_state("networkidle")
    assert page.evaluate("document.body.classList.contains('adv-chat-mode')")
    assert page.locator("#advShell").is_visible()
    assert page.locator(".adv-starter").count() == 6
    page.screenshot(path=str(OUT_DIR / "adv-welcome-light.png"), full_page=False)

    # 2. Switch perspective & send stress-test question
    page.locator('.adv-persp-btn[data-persp="taleb"]').click()
    page.locator("#advInput").fill("如果美股大跌 25%，我的净资产和主要持仓会怎样？")
    page.locator("#advSendBtn").click()
    page.wait_for_selector(".adv-card", timeout=10000)
    page.wait_for_function("() => document.getElementById('advSendBtn').textContent.trim() === '发送'", timeout=10000)
    assert page.locator(".adv-tool-pill").count() >= 1
    assert page.locator(".adv-card-headline").is_visible()
    assert page.locator(".adv-followup-btn").count() >= 2
    page.screenshot(path=str(OUT_DIR / "adv-chat-light.png"), full_page=False)

    # 3. Click clickable symbol chip -> opens Slide-Over Symbol Drawer right over chat
    page.locator(".adv-card [data-adv-sym]").first.click()
    page.wait_for_selector("#proDrawer.open")
    page.wait_for_timeout(280)
    assert page.locator("#proDrawerAsk").is_visible()
    page.keyboard.press("Escape")
    page.wait_for_function("() => !document.getElementById('proDrawer').classList.contains('open')")

    # 4. Ask for single-symbol review + test 1-click handoff to Decision Plan (gates stay unchecked!)
    page.locator("#advInput").fill("帮我复核 AAPL.US")
    page.locator("#advSendBtn").click()
    page.wait_for_function("() => document.querySelectorAll('.adv-card').length >= 2 && document.getElementById('advSendBtn').textContent.trim() === '发送'", timeout=10000)
    page.locator("[data-card-plan]").last.click()
    assert not page.evaluate("document.body.classList.contains('adv-chat-mode')")
    assert page.locator("#decision").is_visible()
    assert page.locator("#decisionSymbol").input_value() == "AAPL.US"
    assert not page.locator("#circle").is_checked()

    # 5. Switch back to Advisor + Dark Mode screenshot
    page.locator("#advModeAdvisor").click()
    assert page.evaluate("document.body.classList.contains('adv-chat-mode')")
    assert page.locator(".adv-chat-item").count() >= 1
    page.locator("#proThemeToggle").click()
    page.wait_for_timeout(120)
    page.screenshot(path=str(OUT_DIR / "adv-chat-dark.png"), full_page=False)
    page.locator("#proThemeToggle").click()
    page.wait_for_timeout(120)

    # 6. Mobile 390px zero-overflow check in Advisor mode
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(120)
    overflow = page.evaluate("document.documentElement.scrollWidth - innerWidth")
    assert overflow <= 0, f"Mobile horizontal overflow in advisor mode: {overflow}px"
    page.screenshot(path=str(OUT_DIR / "adv-mobile-light.png"), full_page=False)

    assert not errors, errors
    browser.close()
print("PASS: chat-first advisor welcome, perspective switch, streaming card/tools/followups, symbol drawer, decision plan handoff, dark mode, 390px mobile zero-overflow")
