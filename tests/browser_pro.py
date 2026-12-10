"""Playwright E2E suite for the Pro Decision Cockpit layer (run with tests/serve_fixture.py)."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

OUT_DIR = Path(os.environ.get("PRO_SCREENSHOT_DIR", "/tmp"))
OUT_DIR.mkdir(parents=True, exist_ok=True)

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": 1440, "height": 1080})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: d.accept())
    page.goto("http://127.0.0.1:8876/?view=cockpit")
    page.wait_for_load_state("networkidle")

    # 1. Briefing & Allocation Strip rendered
    assert page.locator("#proBriefTitle").inner_text().strip() != "正在汇总今日投资简报…"
    assert page.locator("#proAllocBar .pro-alloc-seg").count() >= 1
    page.locator('#proAllocModes button[data-alloc="broker"]').click()
    assert page.locator("#proAllocLegend .pro-alloc-chip").count() >= 1
    page.locator('#proAllocModes button[data-alloc="symbol"]').click()

    # 2. Positions search, filter & sort
    initial_count = page.locator("#positions tr[data-pro-idx]").count()
    assert initial_count >= 2
    page.locator("#proPosSearch").fill("MSFT")
    assert page.locator("#positions tr[data-pro-idx]:not([hidden])").count() == 1
    page.locator("#proPosSearch").fill("")
    assert page.locator("#positions tr[data-pro-idx]:not([hidden])").count() == initial_count
    page.locator('#proPosFilters button[data-pf="option"]').click()
    assert page.locator("#positions tr[data-pro-idx]:not([hidden])").count() == 1
    page.locator('#proPosFilters button[data-pf="all"]').click()
    assert page.locator("#positions tr[data-pro-idx]:not([hidden])").count() == initial_count
    page.locator("#proPosSort").select_option("mv_desc")

    # 3. Interactive NAV & Drawdown toggle + crosshair hover
    page.locator('#proNavModeToggle button[data-nav-mode="dd"]').click()
    assert "polyline" in page.locator("#navChart").inner_html()
    page.locator('#proNavModeToggle button[data-nav-mode="nav"]').click()
    box = page.locator("#navChart").bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5)
    assert page.locator("#proNavTooltip").is_visible()
    page.mouse.move(10, 10)

    # Screenshot 1: Desktop Light Mode Account Cockpit (scrolled cleanly to top)
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.wait_for_timeout(100)
    page.screenshot(path=str(OUT_DIR / "pro-desktop-light.png"), full_page=False)

    # 4. Slide-Over Symbol Command Drawer
    page.locator('[data-open-drawer="AAPL.US"]').click()
    page.wait_for_selector("#proDrawer.open")
    page.wait_for_timeout(320)
    assert page.locator("#proDrawerTitle").inner_text().strip() == "AAPL.US"
    page.screenshot(path=str(OUT_DIR / "pro-drawer.png"), full_page=False)
    page.keyboard.press("Escape")
    page.wait_for_function("() => !document.getElementById('proDrawer').classList.contains('open')")

    # 5. Risk Tab — Interactive Stress Simulator
    page.locator('.tab[data-tab="risk"]').click()
    before_kpi = page.locator("#proStressKpis").inner_text()
    page.locator('#proStressPresets button[data-shock="30"]').click()
    page.wait_for_timeout(220)
    assert page.locator("#proStressReadout").inner_text().strip() == "-30%"
    after_kpi = page.locator("#proStressKpis").inner_text()
    assert before_kpi != after_kpi
    page.screenshot(path=str(OUT_DIR / "pro-risk-sim.png"), full_page=False)

    # 6. Options Tab — Interactive Option Payoff Lab (visible even when OPRA unavailable)
    page.locator('.tab[data-tab="options"]').click()
    assert page.locator("#proPayoffCard").is_visible()
    page.locator('#proPayoffPresets button[data-strat="straddle"]').click()
    assert "双向回本振幅" in page.locator("#proPayoffKpis").inner_text()
    pbox = page.locator("#proPayoffSvg").bounding_box()
    page.mouse.move(pbox["x"] + pbox["width"] * 0.65, pbox["y"] + pbox["height"] * 0.5)
    assert page.locator("#proPayoffTooltip").is_visible()
    page.screenshot(path=str(OUT_DIR / "pro-options-payoff.png"), full_page=False)

    # 7. Dark Mode + Cmd+K Command Palette
    page.locator('.tab[data-tab="account"]').click()
    page.evaluate("window.scrollTo(0, 0)")
    page.locator("#proThemeToggle").click()
    page.wait_for_timeout(120)
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    page.screenshot(path=str(OUT_DIR / "pro-desktop-dark.png"), full_page=False)
    page.locator("#proCmdTrigger").click()
    page.wait_for_selector("#proPaletteBackdrop.open")
    page.locator("#proPaletteInput").fill("压力")
    assert page.locator("#proPaletteList .pro-palette-item").count() >= 1
    page.screenshot(path=str(OUT_DIR / "pro-palette-dark.png"), full_page=False)
    page.keyboard.press("Escape")
    # Switch back to light for mobile shot
    page.locator("#proThemeToggle").click()

    # 8. Mobile 390px zero-overflow verification across all 8 tabs
    page.set_viewport_size({"width": 390, "height": 844})
    for name in ("account", "risk", "market", "stocks", "options", "decision", "quality", "research"):
        page.locator(f'.tab[data-tab="{name}"]').click()
        overflow = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        assert overflow <= 0, f"Mobile horizontal overflow on {name}: {overflow}px"
    page.locator('.tab[data-tab="account"]').click()
    page.screenshot(path=str(OUT_DIR / "pro-mobile-light.png"), full_page=False)

    assert not errors, errors
    browser.close()
print("PASS: pro cockpit briefing, allocation, sort/filter, crosshair NAV/drawdown, drawer, stress sim, option payoff lab, dark mode, Cmd+K, 390px mobile zero-overflow")
