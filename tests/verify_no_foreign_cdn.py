#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""守卫：页面不许依赖境外 CDN。

为什么需要（2026-12-11 实测）：
  会员中心基础模板 templates/dashboard/base.html 引用
  https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css，
  另有 5 个模板引用 cdn.jsdelivr.net 的 chart.js。
  服务器实测三次访问 cdnjs：200 / 200 / 000（Connection reset by peer）。
  后果不是「图标慢一点」，而是：
    1. 浏览器控制台报 net::ERR_CONNECTION_RESET —— 开票端到端守卫因此判红；
    2. 断连时会员中心所有图标整片消失，页面看起来像坏了；
    3. 页面渲染被一个拿不到的样式表卡住。
  项目里字体早已本地化（static/fonts/*.local.css），这条守卫把同一套做法
  钉在所有境外静态资源上。

判据（3 条）：
  1. 静态层：templates/ 与 static/ 里不许出现境外 CDN 域名。
  2. 存在层：被本地化的资源必须真的在磁盘上，且不是 0 字节。
  3. 运行时层：本地 vendor 路径必须 HTTP 200 且 content-type 正确。

自检（--self-test）：造 5 个坏例，必须全部判红；返回 0 表示自检通过。
"""
import io
import os
import re
import sys

APP = "/opt/xinpect-website"
SCAN_DIRS = ["templates", "static"]
SCAN_EXT = (".html", ".htm", ".js", ".css", ".py")

# 境外静态资源域名。判据只写「禁止什么」，不写「必须包含什么」——
# 写死白名单的话，以后换 CDN 守卫就成了帮凶。
BLOCKED_HOSTS = [
    "cdnjs.cloudflare.com",
    "cdn.jsdelivr.net",
    "unpkg.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "ajax.googleapis.com",
    "maxcdn.bootstrapcdn.com",
    "stackpath.bootstrapcdn.com",
]

# 本地化后必须存在的文件（相对 APP）
REQUIRED_LOCAL = [
    "static/vendor/fontawesome/css/all.min.css",
    "static/vendor/fontawesome/webfonts/fa-solid-900.woff2",
    "static/vendor/fontawesome/webfonts/fa-regular-400.woff2",
    "static/vendor/fontawesome/webfonts/fa-brands-400.woff2",
    "static/vendor/fontawesome/webfonts/fa-v4compatibility.woff2",
    "static/vendor/chartjs/chart.umd.min.js",
]

# 运行时必须能取到的路径（相对官网根）
REQUIRED_URLS = [
    "/static/vendor/fontawesome/css/all.min.css",
    "/static/vendor/fontawesome/webfonts/fa-solid-900.woff2",
    "/static/vendor/chartjs/chart.umd.min.js",
]

BASE = "https://xinpect.xingwangzhineng.com"


def _iter_files(root):
    for d in SCAN_DIRS:
        base = os.path.join(root, d)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            # vendor 目录本身放的是下载来的第三方文件，里面的注释/许可证
            # 会带原始 URL，那是文件内容不是引用，不扫。
            dirnames[:] = [x for x in dirnames if x != "vendor"]
            for fn in filenames:
                if fn.endswith(SCAN_EXT):
                    yield os.path.join(dirpath, fn)


def check_static(root=APP):
    """静态层：扫出所有境外 CDN 引用。"""
    errs = []
    for path in _iter_files(root):
        try:
            t = io.open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        for host in BLOCKED_HOSTS:
            if host in t:
                rel = os.path.relpath(path, root)
                line = 0
                for i, l in enumerate(t.splitlines(), 1):
                    if host in l:
                        line = i
                        break
                errs.append("%s:%d 引用境外 CDN %s" % (rel, line, host))
    return errs


def check_files(root=APP):
    """存在层：本地化资源必须真在磁盘上、非 0 字节。"""
    errs = []
    for rel in REQUIRED_LOCAL:
        p = os.path.join(root, rel)
        if not os.path.isfile(p):
            errs.append("本地资源缺失：%s" % rel)
            continue
        if os.path.getsize(p) == 0:
            errs.append("本地资源是 0 字节（下载断了）：%s" % rel)
    return errs


def check_live(base=BASE):
    """运行时层：本地 vendor 路径必须真能取到。"""
    import urllib.error
    import urllib.request
    errs = []
    for u in REQUIRED_URLS:
        url = base + u
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                code = r.getcode()
                ctype = r.headers.get("Content-Type", "")
                size = len(r.read())
        except urllib.error.HTTPError as e:
            code, ctype, size = e.code, "", 0
        except Exception as e:                                # noqa: BLE001
            errs.append("%s 请求失败：%s" % (u, e))
            continue
        if code != 200:
            errs.append("%s 应 200，实际 %s" % (u, code))
            continue
        if size < 1000:
            errs.append("%s 只有 %d 字节，不像真资源" % (u, size))
        want = "css" if u.endswith(".css") else (
            "woff2" if u.endswith(".woff2") else "javascript")
        if want not in ctype.lower():
            errs.append("%s content-type 是 %r，应含 %s" % (u, ctype, want))
    return errs


def check(root=APP, base=BASE, live=True):
    errs = check_static(root)
    errs += check_files(root)
    if live:
        errs += check_live(base)
    return errs


def self_test():
    import tempfile
    good_css = "/* local */\n" + "x" * 2000
    good_js = "/* local */\n" + "x" * 2000
    good_woff = "wOF2" + "x" * 2000

    def build(td, extra_html=None):
        for rel in REQUIRED_LOCAL:
            p = os.path.join(td, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if rel.endswith(".css"):
                io.open(p, "w", encoding="utf-8").write(good_css)
            elif rel.endswith(".woff2"):
                io.open(p, "wb").write(good_woff.encode())
            else:
                io.open(p, "w", encoding="utf-8").write(good_js)
        tdir = os.path.join(td, "templates")
        os.makedirs(tdir, exist_ok=True)
        io.open(os.path.join(tdir, "base.html"), "w", encoding="utf-8").write(
            '<link rel="stylesheet" href="/static/vendor/fontawesome/css/all.min.css">\n')
        if extra_html is not None:
            io.open(os.path.join(tdir, "bad.html"), "w", encoding="utf-8").write(extra_html)

    cases = {
        "模板引用 cdnjs": '<link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">',
        "模板引用 jsdelivr": '<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>',
        "模板引用 google fonts": '<link href="https://fonts.googleapis.com/css2?family=Inter">',
    }
    fails = []
    for name, html in cases.items():
        with tempfile.TemporaryDirectory() as td:
            build(td, extra_html=html)
            errs = check(td, live=False)
            hit = [e for e in errs if "境外 CDN" in e]
            if not hit:
                fails.append("坏例没被判红: %s" % name)
            else:
                print("  判红 OK  %s" % name)

    # 坏例：本地资源缺失
    with tempfile.TemporaryDirectory() as td:
        build(td)
        os.remove(os.path.join(td, "static/vendor/fontawesome/css/all.min.css"))
        errs = check(td, live=False)
        if not [e for e in errs if "缺失" in e]:
            fails.append("坏例没被判红: 本地资源缺失")
        else:
            print("  判红 OK  本地资源缺失")

    # 坏例：本地资源 0 字节（下载断了）
    with tempfile.TemporaryDirectory() as td:
        build(td)
        io.open(os.path.join(td, "static/vendor/chartjs/chart.umd.min.js"),
                "w", encoding="utf-8").write("")
        errs = check(td, live=False)
        if not [e for e in errs if "0 字节" in e]:
            fails.append("坏例没被判红: 本地资源 0 字节")
        else:
            print("  判红 OK  本地资源 0 字节")

    # 好例必须全绿
    with tempfile.TemporaryDirectory() as td:
        build(td)
        errs = check(td, live=False)
        if errs:
            fails.append("好例被判红: %s" % errs)
        else:
            print("  好例全绿 OK")

    if fails:
        for f in fails:
            print("SELF_TEST FAIL:", f)
        return 1
    print("SELF_TEST PASS：5 个坏例全红 + 好例全绿")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    errs = check()
    if errs:
        print("❌ 境外 CDN 依赖守卫判红：")
        for e in errs:
            print("  -", e)
        sys.exit(1)
    print("✅ 静态层无境外 CDN 引用、本地资源齐备、运行时可取")
    sys.exit(0)
