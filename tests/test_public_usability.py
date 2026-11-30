#!/usr/bin/env python3
"""公开页体验基线守卫：把外部标准变成每轮真跑的客观检查。

为什么要有这一层（2026-11-30）
------------------------------
新用户第一次登录就能发现我们熟视无睹的问题。不是他更懂审美，是我们缺少
一把不依赖个人体感的尺子。本守卫采用 WCAG 2.2 AA 的可量化部分和基本
可访问性要求，直接匿名打开线上页面，在桌面 1280px / 手机 375px 各量一遍。

检查项：
- 文档标题、html lang、图片替代文本
- 可见控件有没有可访问名（placeholder 不算名字）
- 文本对比度：正文 ≥ 4.5:1，大字/粗体大字 ≥ 3:1
- 可点目标：至少 24×24 CSS px；实现 WCAG 2.5.8 的间距例外，
  不把「虽然小但彼此离得开」的链接误判成违规
- 真按 Tab，键盘焦点必须可见
- 375px 窄屏不允许整页横向溢出
- HTTP 非 200、页面 JS 异常都判红

算不准的一律进 manual，不猜背景色：背景图/渐变、祖先 opacity、原生小控件
留给 docs/ux-checklist.md 的人工走查。人工项多不等于自动项可以漏。

用法：
    /opt/xinpect-e2e/venv/bin/python tests/test_public_usability.py
    /opt/xinpect-e2e/venv/bin/python tests/test_public_usability.py --self-test

退出码：0 通过 / 1 失败。--self-test 用本地坏 HTML 验证每条判据都能判红，
再用好 HTML 验证不会误报；成功返回 0。
"""
import json
import os
import sys
import time
from collections import Counter

BASE = os.environ.get('UX_BASE', 'https://xinpect.xingwangzhineng.com')
PAGES = ['/', '/pricing', '/try', '/login', '/register', '/help',
         '/sample-report', '/pages/product.html', '/pages/about.html']
OUT = os.environ.get('UX_OUT', os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'reports', 'public_usability.json'))

_PW = '/home/ubuntu/.cache/ms-playwright'
if os.path.isdir(_PW):
    os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', _PW)

JS = r'''
() => {
  const out = {violations: [], manual: []};
  const V = (rule, el, detail, text) => out.violations.push({
    rule, selector: short(el), detail, text: (text || '').trim().slice(0, 80)
  });
  const M = (rule, el, detail) => out.manual.push({rule, selector: short(el), detail});
  function short(el) {
    if (!el || !el.tagName) return '(none)';
    let s = el.tagName.toLowerCase();
    if (el.id) return s + '#' + el.id;
    const cls = (el.getAttribute('class') || '').trim().split(/\s+/).filter(Boolean).slice(0, 2);
    if (cls.length) s += '.' + cls.join('.');
    return s;
  }
  function cs(el) { return getComputedStyle(el); }
  function visible(el) {
    if (!el.getClientRects().length) return false;
    const s = cs(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0.05;
  }
  function gamma(v) {
    v = Math.max(0, Math.min(1, v));
    const x = v > 0.0031308 ? 1.055 * Math.pow(v, 1 / 2.4) - 0.055 : 12.92 * v;
    return Math.max(0, Math.min(255, Math.round(x * 255)));
  }
  function oklch(L, C, H) {
    const h = H * Math.PI / 180, a = C * Math.cos(h), b = C * Math.sin(h);
    const l = Math.pow(L + 0.3963377774 * a + 0.2158037573 * b, 3);
    const m = Math.pow(L - 0.1055613458 * a - 0.0638541728 * b, 3);
    const s = Math.pow(L - 0.0894841775 * a - 1.2914855480 * b, 3);
    return {r: gamma(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
            g: gamma(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
            b: gamma(-0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s), a: 1};
  }
  function parseColor(str) {
    if (!str) return null;
    let m = str.match(/^oklch\(\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)/i);
    if (m) return oklch(Number(m[1]), Number(m[2]), Number(m[3]));
    m = str.match(/rgba?\(([^)]+)\)/i);
    if (!m) return null;
    const p = m[1].split(/[ ,\/]+/).filter(Boolean).map(Number);
    if (p.length < 3 || p.slice(0, 3).some(Number.isNaN)) return null;
    return {r: p[0], g: p[1], b: p[2], a: p.length > 3 && !Number.isNaN(p[3]) ? p[3] : 1};
  }
  function composite(fg, bg) {
    return {r: fg.r * fg.a + bg.r * (1 - fg.a), g: fg.g * fg.a + bg.g * (1 - fg.a),
            b: fg.b * fg.a + bg.b * (1 - fg.a), a: 1};
  }
  function lum(c) {
    const f = x => { x /= 255; return x <= 0.04045 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
  }
  function ratio(a, b) {
    const x = lum(a), y = lum(b);
    return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
  }
  function background(el) {
    const layers = [];
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const s = cs(cur);
      if (s.backgroundImage && s.backgroundImage !== 'none') return {manual: '背景图/渐变，需人工判断'};
      const c = parseColor(s.backgroundColor);
      if (c && c.a > 0) {
        layers.push(c);
        if (c.a >= 0.999) break;
      }
      if (cur === document.documentElement) break;
      cur = cur.parentElement;
    }
    let bg = {r: 255, g: 255, b: 255, a: 1};
    for (let i = layers.length - 1; i >= 0; i--) bg = composite(layers[i], bg);
    return {color: bg};
  }
  function hasOpacity(el) {
    let cur = el;
    while (cur && cur.nodeType === 1) {
      if (parseFloat(cs(cur).opacity || '1') < 0.999) return true;
      cur = cur.parentElement;
    }
    return false;
  }
  function disabled(el) { return !!el.closest('[disabled],[aria-disabled="true"]'); }
  function accessibleName(el) {
    const tag = el.tagName.toLowerCase();
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return true;
    const by = el.getAttribute('aria-labelledby');
    if (by && by.split(/\s+/).some(id => { const n = document.getElementById(id); return n && n.textContent.trim(); })) return true;
    if ((el.getAttribute('title') || '').trim()) return true;
    if (tag === 'input') {
      const type = (el.getAttribute('type') || 'text').toLowerCase();
      if (type === 'hidden') return true;
      if (['submit', 'button', 'reset'].includes(type) && (el.value || '').trim()) return true;
      return !!(el.labels && el.labels.length);
    }
    if (tag === 'select' || tag === 'textarea') return !!(el.labels && el.labels.length);
    if ((el.innerText || el.textContent || '').trim()) return true;
    const img = el.querySelector('img[alt]');
    if (img && (img.getAttribute('alt') || '').trim()) return true;
    const st = el.querySelector('svg title');
    return !!(st && st.textContent.trim());
  }

  if (!document.title.trim()) V('document-title', document.documentElement, '页面没有标题');
  if (!(document.documentElement.getAttribute('lang') || '').trim()) V('html-lang', document.documentElement, 'html 没有 lang');

  document.querySelectorAll('img').forEach(el => {
    if (!visible(el)) return;
    if (el.getAttribute('alt') === null) V('img-alt', el, 'img 缺少 alt（装饰图也应写 alt=""）', el.src || '');
  });

  const controls = Array.from(document.querySelectorAll('a[href],button,input,select,textarea,[role="button"]'))
    .filter(el => visible(el) && !disabled(el));
  const undersized = [];
  controls.forEach(el => {
    if ((el.getAttribute('type') || '').toLowerCase() === 'hidden') return;
    if (!accessibleName(el)) V('control-name', el, '控件没有可访问名（文本/label/aria-label）');

    const s = cs(el);
    const r = el.getBoundingClientRect();
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (['checkbox', 'radio'].includes(type)) { M('target-size', el, '原生小控件，需结合 label 热区人工判断'); return; }
    if (tag === 'a' && s.display === 'inline') return;  // WCAG 行内链接例外
    if (r.width < 24 || r.height < 24) {
      undersized.push({el, r, text: el.innerText || el.value || ''});
    }
  });
  // WCAG 2.5.8 间距例外：不足 24 的目标，只要以它为中心的 24px 圆
  // 不碰到其他目标、也不碰到其他小目标的 24px 圆，就不算违规。
  function circleHitsRect(c, r) {
    const x = Math.max(r.left, Math.min(c.x, r.right));
    const y = Math.max(r.top, Math.min(c.y, r.bottom));
    return Math.hypot(c.x - x, c.y - y) < 12 - 0.01;
  }
  const controlRects = controls.map(el => ({el, r: el.getBoundingClientRect()}));
  undersized.forEach(({el, r, text}) => {
    const c = {x: r.left + r.width / 2, y: r.top + r.height / 2};
    const hit = controlRects.find(other => other.el !== el && circleHitsRect(c, other.r));
    if (hit) {
      V('target-size', el, `可点区域 ${r.width.toFixed(1)}×${r.height.toFixed(1)} CSS px，且 24px 热区与 ${short(hit.el)} 相交`, text);
    } else {
      out.spacing_pass = (out.spacing_pass || 0) + 1;
    }
  });

  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const seen = new Set();
  let node;
  while ((node = walker.nextNode())) {
    const text = (node.nodeValue || '').trim();
    if (!text) continue;
    const el = node.parentElement;
    if (!el || seen.has(el)) continue;
    seen.add(el);
    const tag = el.tagName.toLowerCase();
    if (['script', 'style', 'noscript', 'svg', 'title', 'template'].includes(tag)) continue;
    if (el.closest('[aria-hidden="true"]')) continue;  // 装饰内容本来就不读给辅助技术
    if (!visible(el) || disabled(el)) continue;
    if (hasOpacity(el)) { M('text-contrast', el, '祖先有 opacity，自动测量不可靠'); continue; }
    const s = cs(el);
    const fg0 = parseColor(s.color);
    const bg = background(el);
    if (!fg0) { M('text-contrast', el, '无法解析文字颜色：' + s.color); continue; }
    if (bg.manual) { M('text-contrast', el, bg.manual); continue; }
    const fg = fg0.a < 0.999 ? composite(fg0, bg.color) : fg0;
    const size = parseFloat(s.fontSize);
    const weight = parseInt(s.fontWeight, 10) || 400;
    const large = size >= 24 || (size >= 18.66 && weight >= 700);
    const need = large ? 3 : 4.5;
    const got = ratio(fg, bg.color);
    if (got + 1e-9 < need) {
      V('text-contrast', el, `对比度 ${got.toFixed(2)}:1，要求 ${need}:1（${size}px/${weight}）`, text);
    }
  }

  const dw = document.documentElement;
  if (dw.scrollWidth > window.innerWidth + 1) {
    const wide = [];
    document.querySelectorAll('body *').forEach(el => {
      if (!visible(el) || wide.length >= 6) return;
      const r = el.getBoundingClientRect();
      if (r.right > window.innerWidth + 1) wide.push(short(el) + ' right=' + r.right.toFixed(0));
    });
    V('horizontal-overflow', dw, `页面宽 ${dw.scrollWidth}px > 视口 ${window.innerWidth}px；${wide.join(' | ')}`);
  }
  return out;
}
'''


FOCUS_JS = '''() => {
  const el = document.activeElement;
  if (!el || el === document.body || !el.getClientRects().length) return null;
  const s = getComputedStyle(el);
  const outline = s.outlineStyle !== 'none' && parseFloat(s.outlineWidth || '0') > 0;
  const shadow = s.boxShadow && s.boxShadow !== 'none';
  return {sel: el.tagName.toLowerCase() + (el.id ? '#' + el.id : ''),
          ok: outline || shadow,
          detail: `outline=${s.outlineStyle}/${s.outlineWidth} shadow=${s.boxShadow}`};
}'''


def measure(page):
    """在同一个已加载页面上跑所有判据，线上测量和本地造坏共用。"""
    data = page.evaluate(JS)
    focus_bad = []
    for _ in range(20):
        page.keyboard.press('Tab')
        info = page.evaluate(FOCUS_JS)
        if info and not info['ok']:
            focus_bad.append(info)
    data['violations'].extend(
        {'rule': 'focus-visible', 'selector': x['sel'], 'detail': x['detail'], 'text': ''}
        for x in focus_bad[:10])
    return data


def run():
    from playwright.sync_api import sync_playwright
    result = {'base': BASE, 'time': time.strftime('%F %T'), 'pages': {}}
    failures = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for path in PAGES:
            for label, width, height in [('desktop', 1280, 900), ('mobile', 375, 812)]:
                page = browser.new_page(viewport={'width': width, 'height': height})
                errors = []
                page.on('pageerror', lambda exc: errors.append(str(exc)))
                key = '%s [%s]' % (path, label)
                try:
                    resp = page.goto(BASE + path, wait_until='domcontentloaded', timeout=30000)
                    page.wait_for_timeout(1200)
                    data = measure(page)
                    data['http'] = resp.status if resp else None
                    data['js_errors'] = errors
                    result['pages'][key] = data
                    counts = Counter(v['rule'] for v in data['violations'])
                    print('%-28s HTTP=%s violations=%s manual=%d js=%d' %
                          (key, data['http'], dict(counts), len(data['manual']), len(errors)), flush=True)
                    if data['http'] != 200:
                        failures.append(key + ' HTTP=' + str(data['http']))
                    failures.extend(key + ' JS: ' + e for e in errors)
                    failures.extend('%s %s %s %s' %
                                    (key, v['rule'], v['selector'], v['detail'])
                                    for v in data['violations'])
                except Exception as exc:
                    result['pages'][key] = {'error': str(exc)}
                    failures.append(key + ' ERROR ' + str(exc))
                    print('%s ERROR %s' % (key, exc), flush=True)
                finally:
                    page.close()
        browser.close()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w', encoding='utf-8') as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print('报告：' + OUT)
    if failures:
        print('❌ 公开页体验基线失败，共 %d 条：' % len(failures))
        for line in failures[:60]:
            print('  - ' + line)
        return 1
    manual = sum(len(p.get('manual', [])) for p in result['pages'].values())
    print('✅ 公开页体验基线通过：%d 个页面×两种视口，0 条客观违规；另记录人工复核 %d 条'
          % (len(PAGES), manual))
    return 0


BAD_HTML = '''<!doctype html><html><head><title></title><style>
a:focus,a:focus-visible{outline:none!important;box-shadow:none!important}
</style></head><body style="background:#fff">
<img src="missing.png">
<input type="email" placeholder="邮箱">
<button style="width:20px;height:20px;padding:0"></button><button style="width:20px;height:20px;padding:0">x</button>
<p style="color:#8A9AB0;font-size:13px">这段文字的对比度不够</p>
<p style="color:oklch(0.8 0 0);font-size:13px">oklch 浅字也必须抓得到</p>
<div style="width:600px">窄屏横向溢出</div>
<a href="#x">焦点被抹掉的链接</a>
</body></html>'''

GOOD_HTML = '''<!doctype html><html lang="zh-CN"><head><title>合格页面</title></head>
<body style="background:#fff;color:#111">
<img src="missing.png" alt="示意图">
<label for="mail">邮箱</label><input id="mail" type="email">
<button style="width:48px;height:48px">确定</button>
<p style="font-size:13px">清楚的正文</p>
<a href="#x" style="display:inline-block;padding:12px">正常链接</a>
</body></html>'''


def self_test():
    """坏页面必须被抓，好页面必须干净；不访问线上。"""
    from playwright.sync_api import sync_playwright
    required = {'document-title', 'html-lang', 'img-alt', 'control-name',
                'text-contrast', 'target-size', 'horizontal-overflow', 'focus-visible'}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={'width': 375, 'height': 812})
        page.set_content(BAD_HTML)
        bad = measure(page)
        got = {v['rule'] for v in bad['violations']}
        missing = required - got
        if missing:
            print('❌ 造坏自检：坏页面有判据没触发：%s（实际 %s）' % (sorted(missing), sorted(got)))
            browser.close()
            return 1
        page.set_content(GOOD_HTML)
        good = measure(page)
        if good['violations']:
            print('❌ 造坏自检：合格页面被误报：%r' % good['violations'][:5])
            browser.close()
            return 1
        browser.close()
    print('✅ 造坏自检通过：8 类坏例全部判红，合格页面 0 误报')
    return 0


def main(argv):
    if '--self-test' in argv:
        return self_test()
    return run()


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
