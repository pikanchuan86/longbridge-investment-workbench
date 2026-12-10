"""把数据 JSON + 点评 JSON 套进 HTML 模板，用本机 Playwright Chromium 截成长图 PNG。"""
import html
import os

from jinja2 import Environment, FileSystemLoader, select_autoescape

HERE = os.path.dirname(os.path.abspath(__file__))
TPL_DIR = os.path.join(HERE, "templates")


def env():
    e = Environment(loader=FileSystemLoader(TPL_DIR), autoescape=select_autoescape(["html"]))
    e.filters["sign"] = lambda x, n=2: "—" if x is None else ("%+.*f" % (n, x))
    e.filters["num"] = lambda x, n=2: "—" if x is None else ("%.*f" % (n, x))
    e.filters["tone"] = lambda x: "na" if x is None else ("up" if x > 0 else ("down" if x < 0 else "flat"))
    return e


def render_html(template, ctx):
    return env().get_template(template).render(**ctx)


def watermark_svg(text):
    t = html.escape(text)
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' width='360' height='220'>"
           "<text x='20' y='140' transform='rotate(-24 180 110)' font-size='22' "
           "font-family='PingFang SC, sans-serif' fill='rgba(120,120,130,0.06)' font-weight='600'>%s</text>"
           "</svg>") % t
    import urllib.parse
    return "data:image/svg+xml;utf8," + urllib.parse.quote(svg)


CHECK_JS = r"""
() => {
  const page = document.querySelector('.page');
  const out = [];
  const txt = page.innerText;
  for (const bad of ['None', 'NaN', 'undefined', 'null', 'Infinity']) {
    if (new RegExp('(^|[^A-Za-z])' + bad + '([^A-Za-z]|$)').test(txt)) out.push('页面出现 ' + bad);
  }
  const pw = page.getBoundingClientRect().right;
  page.querySelectorAll('.card, .fc, .item, .lv, .px, .sc, .sc3, .ly, .stat, td, th').forEach(el => {
    if (el.scrollWidth > el.clientWidth + 2) out.push('横向溢出: ' + el.innerText.slice(0, 24).replace(/\s+/g, ' '));
    if (el.getBoundingClientRect().right > pw + 1) out.push('超出页面右边: ' + el.innerText.slice(0, 24).replace(/\s+/g, ' '));
    if (!el.innerText.trim() && !el.querySelector('img,svg')) out.push('空白块: ' + el.className);
  });
  return {height: page.getBoundingClientRect().height, problems: [...new Set(out)].slice(0, 12)};
}
"""


def screenshot_many(jobs, width=860, scale=2):
    """jobs: [(html_text, out_png, html_path_or_None)]。开一个浏览器依次截完，返回每张图的版面问题列表。"""
    from playwright.sync_api import sync_playwright
    results = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(viewport={"width": width, "height": 1200}, device_scale_factor=scale)
        for html_text, out_png, html_path in jobs:
            os.makedirs(os.path.dirname(out_png), exist_ok=True)
            if html_path:
                with open(html_path, "w", encoding="utf-8") as fh:
                    fh.write(html_text)
            pg.set_viewport_size({"width": width, "height": 1200})
            pg.set_content(html_text, wait_until="load")
            pg.evaluate("document.fonts.ready.then(() => true)")
            chk = pg.evaluate(CHECK_JS)
            pg.set_viewport_size({"width": width, "height": int(chk["height"]) + 2})
            pg.locator(".page").screenshot(path=out_png)
            probs = list(chk["problems"])
            if chk["height"] > 6000:
                probs.append("图太长: %d px" % chk["height"])
            results.append(probs)
        b.close()
    return results


def screenshot(html_text, out_png, width=860, scale=2, html_path=None):
    """单张出图（兼容旧调用）。返回版面问题列表。"""
    return screenshot_many([(html_text, out_png, html_path)], width, scale)[0]
