#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""侧边栏三件事的真浏览器验收：滑动指示器 / 折叠 / 折叠态浮出子菜单。

为什么必须真点（而不是查 CSS 里有没有那几行）：
  守卫查 CSS 只能证明「规则写了」，证明不了「浏览器算出来是这个样子」。
  上一轮 /try 和开票页都栽在同一处：文件里全对，浏览器一点就错。

隔离：临时空库 + 随机端口 + 独立数据目录，不碰生产。

判据（任何一条不成立都算红）：
  ① 指示器竖条位置 = 选中项 offsetTop（误差 ≤ 2px），高度 = 选中项高度
  ② 点折叠按钮后侧栏宽度 ≤ 70px，内容区宽度同步变大
  ②b 折叠态菜单图标落在侧栏中线上（误差 ≤ 2px）
  ②c 悬停折叠按钮浮出文字提示，折叠态说「展开侧栏」、展开态说「收起侧栏」
  ②d 折叠态悬停菜单图标，浮出该项自己的名字（只验一级项，子菜单项在面板里本就有字）
  ③ 折叠态悬停分组图标，子菜单浮出且可见（visibility/opacity 都到位）
  ③b 浮出面板顶部报出分组名，不是一串没来由的子项
  ④ 再点一次，宽度回到 240px
  ⑤ 刷新后仍是折叠态（localStorage 记得住）
  ⑥ 390 宽下侧栏仍走抽屉（transform 负值 + fixed），JS 不主动加折叠类
  ⑦ 强加折叠类后窄屏侧栏宽度不变（折叠样式被 media query 关住，没漏过去）
  ⑧ 全程无 JS 异常 / console error / 5xx

用法：
    /opt/xinpect-e2e/venv/bin/python tests/test_sidebar_interactions_e2e.py
    /opt/xinpect-e2e/venv/bin/python tests/test_sidebar_interactions_e2e.py --selftest
退出码：0 通过 / 1 失败 / 2 环境缺失
"""
import gc
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

SITE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVE = os.path.join(SITE, 'tests', 'e2e_serve.py')
SYS_PY = '/usr/bin/python3'
ENV_FILE = '/etc/xinpect/website.env'

_PW_BROWSERS = '/home/ubuntu/.cache/ms-playwright'
if os.path.isdir(_PW_BROWSERS) and not os.environ.get('PLAYWRIGHT_BROWSERS_PATH'):
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = _PW_BROWSERS

U1, P1 = 'e2e-sidebar@test.local', 'Sidebar#2026xp'

SEED_TMPL = '''
import sqlite3, sys
from werkzeug.security import generate_password_hash
conn = sqlite3.connect(sys.argv[1])
conn.row_factory = sqlite3.Row
conn.execute(
    "INSERT INTO users (email, password_hash, onboarding_completed, first_login_at)"
    " VALUES (?, ?, 1, datetime('now','localtime'))",
    ("__U1__", generate_password_hash("__P1__")))
conn.commit()
conn.close()
'''


def _free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _load_env_file(env):
    if not os.path.exists(ENV_FILE):
        return
    try:
        with open(ENV_FILE, 'r', encoding='utf-8', errors='replace') as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, val = line.split('=', 1)
                key = key.strip()
                if key and key not in env:
                    env[key] = val.strip().strip('"').strip("'")
    except OSError:
        pass


def _wait_ready(base, proc, log_path, timeout=90):
    last = ''
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            out = ''
            try:
                with open(log_path, encoding='utf-8', errors='replace') as fh:
                    out = fh.read()[-2000:]
            except Exception:
                pass
            raise RuntimeError('隔离实例提前退出 rc=%s\n%s' % (proc.returncode, out))
        try:
            with urllib.request.urlopen(base + '/login', timeout=3) as resp:
                if resp.status == 200:
                    return True
        except Exception as exc:
            last = '%s' % exc
        time.sleep(0.4)
    raise RuntimeError('%ds 内实例没起来（最后一次错误：%s）' % (timeout, last))


def _login(page, base, email, pw):
    page.goto(base + '/login', wait_until='domcontentloaded')
    page.fill('input[name=email]', email)
    page.fill('input[name=password]', pw)
    page.click('button[type=submit]')
    page.wait_for_load_state('domcontentloaded')
    if '/login' in page.url:
        raise RuntimeError('登录没成功（停在 %s）' % page.url)


def _w(page, sel):
    return page.eval_on_selector(sel, 'el => el.getBoundingClientRect().width')


def _bbox(page, sel):
    return page.eval_on_selector(sel, 'el => el.getBoundingClientRect().toJSON()')


# 造坏自检：每条坏例独立备份、独立还原。
# 曾经踩过的坑——首次还原就把备份 os.remove 掉，后面所有坏例的还原全部空转，
# 于是它们靠前一条的残留「假 PASS」。所以这里把原文存进内存，每条 finally 里整份写回。
BAD_CASES = [
    ('指示器竖向偏 40px', 'templates/dashboard/base.html',
     '.menu-indicator {\n    position: absolute;\n    left: 6px;',
     '.menu-indicator {\n    position: absolute;\n    margin-top: 40px;\n    left: 6px;',
     '①'),
    ('折叠宽度没生效', 'templates/dashboard/base.html',
     '.dashboard.is-nav-collapsed .dashboard-sidebar { width: 64px; }',
     '.dashboard.is-nav-collapsed .dashboard-sidebar { width: 240px; }',
     '②'),
    ('内容区不跟着变宽', 'static/css/style.css',
     '.dashboard-content {\n    flex: 1;',
     '.dashboard-content {\n    flex: 0 0 1100px;',
     '②'),
    ('浮出面板不显示', 'templates/dashboard/base.html',
     '        opacity: 1;\n        visibility: visible;\n        transform: translateX(0);',
     '        opacity: 0;\n        visibility: hidden;\n        transform: translateX(0);',
     '③'),
    ('折叠样式漏到窄屏', 'templates/dashboard/base.html',
     '@media (min-width: 901px) {',
     '@media (min-width: 0px) {',
     '⑦'),
    ('不记折叠状态', 'templates/dashboard/base.html',
     "        try { localStorage.setItem(KEY, on ? '1' : '0'); } catch (e) {}",
     "        try { void 0; } catch (e) {}",
     '⑤'),
    ('悬停提示不显示', 'templates/dashboard/base.html',
     # 锚点必须带选择器前缀。只写 content: attr(data-tip); 会同时命中折叠按钮、
     # 菜单项 tooltip、分组面板标题三处（加新样式时撞的，脚本自己报了「命中 3 次」）。
     '.dashboard-collapse-btn::after {\n    content: attr(data-tip);',
     '.dashboard-collapse-btn::after {\n    content: "";',
     '②c'),
    ('折叠态图标没提示', 'templates/dashboard/base.html',
     '.dashboard.is-nav-collapsed .dashboard-menu-item[data-tip]::after {',
     '.dashboard.is-nav-collapsed .dashboard-menu-item[data-tip-off]::after {',
     '②d'),
    ('浮出面板不报分组名', 'templates/dashboard/base.html',
     '.dashboard.is-nav-collapsed .menu-group-items[data-tip]::before {',
     '.dashboard.is-nav-collapsed .menu-group-items[data-tip-off]::before {',
     '③b'),
]


def _chown_site(path):
    """把改过又写回的文件属主还给服务身份。

    两个 id 都必须显式取。曾经写成 os.chown(path, uid, uid)：
    xinpect-web 的 uid=999，而 gid 999 是 systemd-journal，于是每跑一次自检，
    它碰过的文件组就被改成 systemd-journal —— 还原函数自己成了破坏源，
    下一次元素一致性守卫 S8 才在别处报红。外面包着 except: pass，所以一直没吭声。
    """
    try:
        import pwd
        import grp
        uid = pwd.getpwnam('xinpect-web').pw_uid
        gid = grp.getgrnam('xinpect-web').gr_gid
        os.chown(path, uid, gid)
    except Exception as exc:
        # 不许静默：属主没还回去，_selftest 的收尾核对会判红，这里留一条可查的痕迹
        print('  ! 属主还原失败 %s：%s' % (path, exc), flush=True)


def _probe(base, db_path, shot_dir=None):
    """一次完整的六项检查。浏览器关闭放在 finally，任何异常都不能让它留在机器上。"""
    from playwright.sync_api import sync_playwright

    js_errors, console_errors, bad_responses = [], [], []

    def on_error(exc):
        js_errors.append('%s' % exc)

    def on_console(msg):
        if msg.type == 'error':
            console_errors.append(msg.text)

    def on_response(resp):
        if resp.status >= 500:
            bad_responses.append('%d %s' % (resp.status, resp.url))

    problems = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=['--no-sandbox'])
        try:
            page = browser.new_page(viewport={'width': 1400, 'height': 900})
            page.on('pageerror', on_error)
            page.on('console', on_console)
            page.on('response', on_response)
            page.on('dialog', lambda d: d.accept())

            _login(page, base, U1, P1)
            page.goto(base + '/dashboard', wait_until='commit', timeout=60000)
            page.wait_for_selector('.dashboard-menu-item.active', timeout=60000)
            # 清一次折叠记忆再从干净状态开测。
            # 不能用 add_init_script：那个每次导航都跑，⑤ 刷新记忆那一步会被它自己清掉，
            # 于是永远是「不记忆」——测试脚本自己造的假红。
            page.evaluate("() => { try { localStorage.removeItem('xinpect_nav_collapsed'); } catch (e) {} }")
            page.reload(wait_until='commit')
            page.wait_for_selector('.dashboard-menu-item.active', timeout=60000)
            page.wait_for_timeout(600)   # 等首帧定位 + 字体落位

            # ---------- ① 指示器位置 ----------
            geo = page.evaluate("""() => {
                const nav = document.querySelector('.dashboard-menu');
                const ind = document.getElementById('menuIndicator');
                const a = nav.querySelector('.dashboard-menu-item.active');
                if (!ind || !a) return null;
                const ir = ind.getBoundingClientRect();
                const ar = a.getBoundingClientRect();
                return {
                    dy: Math.abs(ir.top - ar.top),
                    dh: Math.abs(ir.height - ar.height),
                    opacity: parseFloat(getComputedStyle(ind).opacity),
                    activeText: a.innerText.trim().slice(0, 20)
                };
            }""")
            if not geo:
                problems.append('① 找不到指示器或选中项')
            else:
                if geo['dy'] > 2:
                    problems.append('① 指示器竖向偏了 %.1fpx（选中项 %s）' % (geo['dy'], geo['activeText']))
                if geo['dh'] > 2:
                    problems.append('① 指示器高度差 %.1fpx' % geo['dh'])
                if geo['opacity'] < 0.85:
                    problems.append('① 指示器没显示，opacity=%.2f' % geo['opacity'])

            w_before = _w(page, '.dashboard-sidebar')
            c_before = _w(page, '.dashboard-content')

            # ---------- ② 折叠 ----------
            page.click('#navCollapseBtn')
            page.wait_for_timeout(500)
            w_after = _w(page, '.dashboard-sidebar')
            c_after = _w(page, '.dashboard-content')
            if w_after > 70:
                problems.append('② 折叠后侧栏还有 %.0fpx（应 ≤70）' % w_after)
            if c_after <= c_before:
                problems.append('② 内容区没同步变宽（%.0f → %.0f）' % (c_before, c_after))

            # ②b 图标必须回到侧栏中线上。视频里「文字退场、图标重新对齐」的后半句就是这条：
            # 只把文字宽度压到 0 而不改 justify，图标会贴在左边，看起来像缩水版而不是折叠版。
            cm = page.evaluate("""() => {
                const sb = document.querySelector('.dashboard-sidebar').getBoundingClientRect();
                const ic = document.querySelector('.dashboard-menu-item .dashboard-menu-icon');
                if (!ic) return null;
                const r = ic.getBoundingClientRect();
                return {off: Math.abs((r.left + r.width / 2) - (sb.left + sb.width / 2)),
                        sbW: sb.width, iconW: r.width};
            }""")
            if cm is None:
                problems.append('②b 折叠态找不到菜单图标')
            else:
                print('  几何：栏宽 %.1fpx，图标宽 %.1fpx，图标中心偏差 %.2fpx'
                      % (cm['sbW'], cm['iconW'], cm['off']), flush=True)
                if cm['off'] > 2:
                    problems.append('②b 折叠后图标没对齐侧栏中线，偏 %.1fpx（栏宽 %.0fpx）'
                                    % (cm['off'], cm['sbW']))

            # ---------- ②c 悬停提示 ----------
            # 判的是伪元素真渲染出来的文字和真可见的透明度，不是「CSS 里有 attr() 这句」。
            # 两态文案都要查：提示写死成「收起侧栏」，收起来之后那句提示本身就是错的。
            def _tip():
                return page.evaluate("""() => {
                    const b = document.getElementById('navCollapseBtn');
                    if (!b) return null;
                    const cs = getComputedStyle(b, '::after');
                    return {text: (cs.content || '').replace(/^["']|["']$/g, ''),
                            op: parseFloat(cs.opacity) || 0};
                }""")

            page.hover('#navCollapseBtn')
            page.wait_for_timeout(340)
            _t = _tip()
            if not _t:
                problems.append('②c 找不到折叠按钮')
            else:
                print('  提示（折叠态）：%r opacity=%.2f' % (_t['text'], _t['op']), flush=True)
                if _t['op'] < 0.8:
                    problems.append('②c 悬停后提示没浮出来，opacity=%.2f' % _t['op'])
                if _t['text'] != '展开侧栏':
                    problems.append('②c 折叠态提示文案错了：%s（应为「展开侧栏」）'
                                    % (_t['text'] or '空'))

            # ---------- ②d 折叠态图标自报家门 ----------
            # 折叠后只剩图标，鼠标停上去必须能说清这是什么。判的是伪元素真渲染出来的
            # 文字 + 真可见，不是「data-tip 属性在不在」。
            page.hover('.dashboard-menu > .dashboard-menu-item')
            page.wait_for_timeout(340)
            _m = page.evaluate("""() => {
                const el = document.querySelector('.dashboard-menu > .dashboard-menu-item');
                if (!el) return null;
                const cs = getComputedStyle(el, '::after');
                return {text: (cs.content || '').replace(/^["']|["']$/g, ''),
                        op: parseFloat(cs.opacity) || 0};
            }""")
            if not _m:
                problems.append('②d 找不到一级菜单项')
            else:
                print('  一级项提示：%r opacity=%.2f' % (_m['text'], _m['op']), flush=True)
                if _m['op'] < 0.8:
                    problems.append('②d 折叠态 hover 菜单项没有提示，opacity=%.2f' % _m['op'])
                if _m['text'] != '概览':
                    problems.append('②d 菜单项提示文字不对：%s（应为「概览」）'
                                    % (_m['text'] or '空'))

            # ---------- ③ 浮出子菜单 ----------
            page.hover('.menu-group-header')
            page.wait_for_timeout(400)
            pop = page.evaluate("""() => {
                const g = document.querySelector('.menu-group');
                const it = g && g.querySelector('.menu-group-items');
                if (!it) return null;
                const cs = getComputedStyle(it);
                const r = it.getBoundingClientRect();
                return {vis: cs.visibility, op: parseFloat(cs.opacity),
                        w: r.width, right: r.right,
                        sidebarRight: document.querySelector('.dashboard-sidebar').getBoundingClientRect().right};
            }""")
            if not pop:
                problems.append('③ 找不到子菜单容器')
            else:
                if pop['vis'] != 'visible' or pop['op'] < 0.85:
                    problems.append('③ 悬停后子菜单没浮出（visibility=%s opacity=%.2f）' % (pop['vis'], pop['op']))
                if pop['w'] < 100:
                    problems.append('③ 浮出面板宽度只有 %.0fpx' % pop['w'])
                if pop['right'] <= pop['sidebarRight']:
                    problems.append('③ 浮出面板没跑到侧栏右侧外面')

            # ③b 浮出面板顶部要报分组名，否则只看到四个子项不知属于哪个分类
            _gt = page.evaluate("""() => {
                const it = document.querySelector('.menu-group-items');
                if (!it) return null;
                const cs = getComputedStyle(it, '::before');
                return {text: (cs.content || '').replace(/^["']|["']$/g, '')};
            }""")
            if _gt is None:
                problems.append('③b 找不到子菜单容器')
            else:
                print('  分组长名：%r' % (_gt['text'] or '空'), flush=True)
                if _gt['text'] != '开发集成':
                    problems.append('③b 浮出面板没报分组名：%s（应为「开发集成」）'
                                    % (_gt['text'] or '空'))

            if shot_dir:
                try:
                    os.makedirs(shot_dir, exist_ok=True)
                    page.screenshot(path=os.path.join(shot_dir, 'sidebar_collapsed_hover.png'))
                except Exception:
                    pass

            # ---------- ④ 展开回去 ----------
            page.mouse.move(700, 400)   # 移开鼠标，别让 hover 干扰
            page.wait_for_timeout(200)
            page.click('#navCollapseBtn')
            page.wait_for_timeout(500)
            w_restored = _w(page, '.dashboard-sidebar')
            if abs(w_restored - w_before) > 4:
                problems.append('④ 展开后宽度没回到 %.0fpx，实际 %.0fpx' % (w_before, w_restored))

            # ②c 后半：展开态的提示文案要跟着翻过来
            page.hover('#navCollapseBtn')
            page.wait_for_timeout(340)
            _t2 = _tip()
            if _t2:
                print('  提示（展开态）：%r' % _t2['text'], flush=True)
                if _t2['text'] != '收起侧栏':
                    problems.append('②c 展开态提示文案错了：%s（应为「收起侧栏」）'
                                    % (_t2['text'] or '空'))

            # ---------- ⑤ localStorage 记忆 ----------
            page.click('#navCollapseBtn')
            page.wait_for_timeout(450)
            page.reload(wait_until='commit')
            page.wait_for_selector('.dashboard-menu-item.active', timeout=60000)
            page.wait_for_timeout(700)
            w_reload = _w(page, '.dashboard-sidebar')
            remembered = page.evaluate("() => document.querySelector('.dashboard').classList.contains('is-nav-collapsed')")
            if not remembered or w_reload > 70:
                problems.append('⑤ 刷新后没记住折叠状态（class=%s 宽=%.0f）' % (remembered, w_reload))

            # ---------- ⑥ 窄屏抽屉不受影响 ----------
            m = browser.new_page(viewport={'width': 390, 'height': 844})
            m.on('pageerror', on_error)
            m.on('console', on_console)
            m.on('response', on_response)
            _login(m, base, U1, P1)
            m.goto(base + '/dashboard', wait_until='commit', timeout=60000)
            m.wait_for_selector('.dashboard-menu-item.active', timeout=60000)
            m.wait_for_timeout(500)
            mob = m.evaluate("""() => {
                const sb = document.querySelector('.dashboard-sidebar');
                const cs = getComputedStyle(sb);
                const r = sb.getBoundingClientRect();
                return {pos: cs.position, tf: cs.transform, w: r.width, left: r.left,
                        collapsed: document.querySelector('.dashboard').classList.contains('is-nav-collapsed')};
            }""")
            if mob['pos'] != 'fixed':
                problems.append('⑥ 窄屏侧栏不是 fixed（position=%s）' % mob['pos'])
            if mob['w'] > 300:
                problems.append('⑥ 窄屏侧栏宽度 %.0fpx，抽屉没收到屏幕外' % mob['w'])
            if mob['left'] >= 0:
                problems.append('⑥ 窄屏侧栏没收到屏幕外（left=%.0f）' % mob['left'])
            if mob['collapsed']:
                problems.append('⑥ 窄屏下 JS 仍然给了折叠类')

            # ⑦ 手动把折叠类怼上去，验证 CSS 那一层自己关得住。
            # 只查 ⑥ 是查不出「折叠样式漏到窄屏」的：JS 已经挡了一道，
            # 样式漏了也看不出来。必须绕过 JS 直接给类，看 CSS 认不认。
            m.evaluate("() => document.querySelector('.dashboard').classList.add('is-nav-collapsed')")
            m.wait_for_timeout(250)
            leaked = m.evaluate("""() => {
                const sb = document.querySelector('.dashboard-sidebar');
                const r = sb.getBoundingClientRect();
                return {w: r.width, left: r.left};
            }""")
            if leaked['w'] < 200:
                problems.append('⑦ 折叠样式漏到窄屏：强加折叠类后侧栏只剩 %.0fpx' % leaked['w'])

            if js_errors:
                problems.append('页面抛了 JS 异常：%s' % js_errors[0].splitlines()[0][:200])
            if console_errors:
                problems.append('控制台报错：%s' % console_errors[0][:200])
            if bad_responses:
                problems.append('有请求 5xx：%s' % bad_responses[0])
        finally:
            # 11 号那次收敛脚本就是漏了这一步：异常路径没关浏览器，
            # 两个 chromium 在机器上躺了 2 天 19 小时、吃掉 1.9GB。
            try:
                browser.close()
            except Exception:
                pass
    return problems


def _selftest(base, db_path):
    out = []
    for name, rel, old, new, expect in BAD_CASES:
        path = os.path.join(SITE, rel)
        try:
            with open(path, encoding='utf-8') as fh:
                raw = fh.read()
        except OSError as e:
            out.append('✗ 自检 %s：读不到 %s（%s）' % (name, rel, e))
            continue
        cnt = raw.count(old)
        if cnt != 1:
            # 锚点没命中或命中多次 = 这条自检本身失效，比不跑更危险
            out.append('✗ 自检 %s：锚点在 %s 里命中 %d 次（必须恰好 1 次），这条自检没生效'
                       % (name, rel, cnt))
            continue
        try:
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(raw.replace(old, new))
            try:
                got = _probe(base, db_path)
            except Exception as exc:
                out.append('✗ 自检 %s：坏例下脚本自己崩了（%s）' % (name, str(exc).splitlines()[0][:160]))
                continue
            if any(p.startswith(expect) for p in got):
                out.append('✓ 自检 %s → 判红（%s）' % (name, expect))
            else:
                out.append('✗ 自检 %s：期望 %s 判红，实际没红。实际报=%s'
                           % (name, expect, got[:2]))
        finally:
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(raw)
            _chown_site(path)
            gc.collect()
            time.sleep(1)

    # 自检本身要改文件再还原，所以必须当场核一遍「属主真还回去了」。
    # 这道核对是被自己的 bug 逼出来的：_chown_site 曾经写成 os.chown(path, uid, uid)，
    # xinpect-web 的 uid=999 而 gid 999 是 systemd-journal，于是每跑一次自检，
    # 它碰过的文件组就被改成 systemd-journal，下一次元素一致性守卫 S8 才在别处报红。
    # 还原函数自己成了破坏源，而它当时还包着 except: pass。
    try:
        import pwd
        import grp
        want_u = pwd.getpwnam('xinpect-web').pw_uid
        want_g = grp.getgrnam('xinpect-web').gr_gid
    except Exception as exc:
        out.append('✗ 自检收尾：拿不到服务身份的 uid/gid（%s）' % exc)
        return out
    for rel in sorted({c[1] for c in BAD_CASES}):
        p = os.path.join(SITE, rel)
        try:
            st = os.stat(p)
        except Exception as exc:
            out.append('✗ 自检收尾：核不了 %s 的属主（%s）' % (rel, exc))
            continue
        if st.st_uid != want_u or st.st_gid != want_g:
            out.append('✗ 自检收尾：%s 属主还原成 %d:%d，应为 %d:%d'
                       % (rel, st.st_uid, st.st_gid, want_u, want_g))
        elif (st.st_mode & 0o022):
            out.append('✗ 自检收尾：%s 权限被改宽了（%o）' % (rel, st.st_mode & 0o777))
    return out


def main(argv):
    shot_dir = None
    selftest = False
    for a in argv[1:]:
        if a.startswith('--shots='):
            shot_dir = a.split('=', 1)[1]
        elif a in ('--self-test', '--selftest'):
            selftest = True

    if not os.path.exists(SERVE):
        print('环境缺失：找不到 %s' % SERVE)
        return 2

    tmpdir = tempfile.mkdtemp(prefix='xp-sidebar-e2e-')
    db_path = os.path.join(tmpdir, 'test.db')
    port = _free_port()
    base = 'http://127.0.0.1:%d' % port

    env = dict(os.environ)
    _load_env_file(env)
    env['XINPECT_DB_PATH'] = db_path
    env['XP_E2E_PORT'] = str(port)
    env['XINPECT_UPLOAD_DIR'] = os.path.join(tmpdir, 'uploads')
    env['XINPECT_DATA_DIR'] = tmpdir
    env.setdefault('XINPECT_TESTING', '1')

    # stdout 必须落文件，不能接 PIPE。
    # 接 PIPE 又没人读，pipe 满 64KB 后 Flask 进程的 write 直接阻塞，
    # 表现是「第一轮跑得通、第二轮所有请求超时」——看上去像服务挂了，其实是它写不进日志。
    log_path = os.path.join(tmpdir, 'serve.log')
    logf = open(log_path, 'w', encoding='utf-8')
    proc = subprocess.Popen([SYS_PY, SERVE], env=env,
                            stdout=logf, stderr=subprocess.STDOUT,
                            cwd=SITE)
    try:
        _wait_ready(base, proc, log_path)
        code = (SEED_TMPL.replace('__U1__', U1).replace('__P1__', P1))
        seed_py = os.path.join(tmpdir, 'seed.py')
        with open(seed_py, 'w', encoding='utf-8') as fh:
            fh.write(code)
        subprocess.run([SYS_PY, seed_py, db_path], check=True)

        problems = _probe(base, db_path, shot_dir)
        if selftest:
            st = _selftest(base, db_path)
            for line in st:
                print('  ' + line, flush=True)
            # 退出码约定照抄 scripts/run_qa_suite.sh：坏例真的变红才叫自检成功，
            # 所以 ✓ 不算问题、只有 ✗ 才算。否则套件会把「自检通过」读成「守卫失败」。
            problems += [x for x in st if x.startswith('✗')]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        try:
            logf.close()
        except Exception:
            pass

    if problems:
        print('FAIL %d 项' % len(problems))
        for p in problems:
            print('  - ' + p)
        return 1
    print('PASS 侧边栏三件事全部成立（指示器/折叠/浮出/记忆/窄屏/无报错）')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
