"""Explicit browser suite; run with tests/serve_fixture.py, not unittest discovery."""
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]

with sync_playwright() as p:
    browser=p.chromium.launch(headless=True)
    page=browser.new_page(viewport={'width':1440,'height':1100})
    errors=[]
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.on('dialog',lambda dialog:dialog.accept())
    page.goto('http://127.0.0.1:8876/?view=cockpit')
    page.wait_for_load_state('networkidle')
    assert page.locator('#nav').inner_text()!='—'
    assert page.locator('#libraryState').inner_text().startswith('已有 1 份报告')
    page.locator('[data-review="AAPL.US"]').click()
    page.locator('#thesis').fill('AAPL original draft')
    page.locator('#referencePrice').fill('210.00')
    page.locator('[data-symbol="MSFT.US"]').click()
    assert 'AAPL original draft' not in page.locator('#thesis').input_value()
    assert page.locator('#referencePrice').input_value()!='210.00'
    page.locator('[data-symbol="AAPL.US"]').click()
    assert page.locator('#thesis').input_value()=='AAPL original draft'
    page.locator('.tab[data-tab="research"]').click()
    page.locator('[data-report]').click()
    page.wait_for_function("() => document.getElementById('cardSymbol').value === 'AAPL.US'")
    page.locator('#cardThesis').fill('fixture thesis')
    page.locator('#cardFalsification').fill('margin below threshold')
    page.locator('#cardMetrics').fill('quarterly margin; source: filing; threshold: 10%')
    page.locator('#cardDue').fill('2026-09-01')
    page.locator('#saveCard').click()
    page.wait_for_function("() => document.getElementById('cardStatus').textContent.includes('已保存')")
    page.locator('#cardToPlan').click()
    assert page.locator('#thesis').input_value()=='fixture thesis'
    assert not page.locator('#circle').is_checked()
    page.locator('#judge').click()
    page.wait_for_function("() => document.getElementById('verdict').textContent.includes('计划 #')")
    page.wait_for_function("() => document.getElementById('decisionRows').textContent.includes('关联研报')")
    page.locator('[data-plan-review]').click()
    page.locator('#reviewNotes').fill('fixture reviewed')
    page.locator('#saveReview').click()
    page.wait_for_function("() => document.getElementById('decisionRows').textContent.includes('fixture reviewed')")
    # Reload restores per-symbol drafts, not a different symbol's facts.
    page.reload();page.wait_for_load_state('networkidle')
    page.locator('[data-review="AAPL.US"]').click()
    assert page.locator('#thesis').input_value()=='fixture thesis'
    page.locator('.tab[data-tab="account"]').click()
    page.locator('.flow-import summary').click()
    page.locator('#flowCsv').fill('source_id,account_key,occurred_at,currency,amount,flow_type\nfixture1,longbridge,2026-09-02T00:00:00Z,USD,100,deposit')
    page.locator('#previewFlows').click()
    page.wait_for_function("() => !document.getElementById('commitFlows').disabled")
    page.locator('#commitFlows').click()
    page.wait_for_function("() => document.getElementById('flowResult').textContent.includes('imported')")
    assert '未导入' not in page.locator('#flowResult').inner_text()
    for name in ('risk','market','stocks','options','decision','quality','research','account'):
        page.locator('.tab[data-tab="'+name+'"]').click()
        assert page.locator('#'+name).is_visible()
    page.screenshot(path='/tmp/workbench-v4-desktop.png',full_page=True)
    page.set_viewport_size({'width':390,'height':844})
    for name in ('account','risk','stocks','options','decision','quality','research'):
        page.locator('.tab[data-tab="'+name+'"]').click()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'),name
    page.locator('.tab[data-tab="account"]').click()
    page.screenshot(path='/tmp/workbench-v4-mobile.png',full_page=True)
    assert not errors,errors
    browser.close()
print('PASS: browser tabs, symbol draft isolation, report/card/plan/review, CSV preview/import, reload persistence, desktop/mobile, no page errors')
