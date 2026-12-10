#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""守卫：两个历史入口必须跳官网，且后台路径不许被误伤。

为什么需要（2026-12-10 实测）
------------------------------
用户反馈「一进官网就是会员登录界面」。核完发现官网主域名一直是产品介绍页，
真正坏的是两个历史入口：

  pay.xingwangzhineng.com  匿名首屏只有一张登录卡片（整页可见文本 52 字），
                           且套餐渲染有缺陷 —— 接口返回的会员卡没有 credits
                           字段，渲染代码读它抛 TypeError，被兜底接住后吐出
                           已废弃的 trial/basic/pro/flagship 四档（¥10/50/100/300）。
                           这四档在服务端 PLAN_CONFIG 已置空，点「选择套餐」
                           会被拒为「套餐不存在」。等于显示假价格且付不了款。

  154.8.211.17             匿名首屏只有登录卡片，且页面上的季卡 249 / 年卡 799 /
                           加量包 3·11·22 在门房 LEGACY_PLAN_CONFIG 里根本不存在
                           （现行是 269 / 899 / 2·9·16）。

处置：两个入口的根路径 302 跳官网，其余路径原样保留。

当天补的洞
----------
首轮只改了 location = / 与 = /index.html。starwang 里还有一个
    location /pay { proxy_pass http://127.0.0.1:8765/; }
前缀匹配 + proxy_pass 末尾带 /，会把 /pay 剥成门房的 /，拿到的还是那个坏页面
（实测 46638 字节、3 个 type=password）。已收成两条精确匹配跳官网定价页。
全量日志里 /pay/api 命中 0 次，/pay 的 24 次全是本机或爬虫，官网零引用。

同时治本：门房 pay_new.html 的 renderFallbackPackages 里写死了四档假价格。
兜底里不许放业务数字 —— 报错了至少没人会付款，显示假价格更糟。
现在兜底只说「没拿到」，不展示任何金额；renderPackages 按 type 分流，
不再无条件读会员卡上不存在的 credits 字段。

判据分三层，缺一层都会假绿
--------------------------
静态层 A：nginx 配置里必须有 location = / 且 return 302 到官网。
          只判静态会漏掉「配置写了但没 reload」—— 那时线上仍在吐登录墙。

静态层 B：starwang 里不许再有 location /pay 前缀块代理门房根；
          必须有 location = /pay 与 = /pay/ 跳官网定价页。
          只判运行时而不判静态，会漏掉「线上碰巧对、配置里没有这条规则」——
          下次谁改 nginx 就悄悄退回登录墙，且没有任何东西会拦住。

静态层 C：pay_new.html 的 renderFallbackPackages 函数体里不许出现
          price: / credits: 这类业务数字。判据只写「禁止什么」，且用
          正则形态而不是具体金额，避免判据自己的字面量成为被禁的东西。

运行时层：真打 HTTP，断言该跳的路径返回 302 且 Location 指向官网；
          跳转目标页的 HTML 里不许有 type="password"（登录表单）；
          后台路径必须仍然不是 3xx（微信回调、套餐接口、/api/health）。

自检（--self-test）：造 5 个坏例，必须全部判红；返回 0 表示自检通过。
"""
import io
import os
import re
import sys
import urllib.error
import urllib.request

SITES_ENABLED = "/etc/nginx/sites-enabled"
PAY_CONF = os.path.join(SITES_ENABLED, "xinpect-subdomain")
IP_CONF = os.path.join(SITES_ENABLED, "starwang")
PAY_PAGE = "/opt/xinpect-pay/pay_new.html"

OFFICIAL = "https://xinpect.xingwangzhineng.com"

# 必须跳官网的入口（路径, 期望目标前缀）
MUST_REDIRECT = [
    ("https://pay.xingwangzhineng.com/", OFFICIAL + "/pricing"),
    ("http://pay.xingwangzhineng.com/", OFFICIAL + "/pricing"),
    ("http://154.8.211.17/", OFFICIAL + "/"),
    ("http://154.8.211.17/index.html", OFFICIAL + "/"),
    # /pay 曾是前缀匹配，剥前缀后打到门房根，吐的还是坏页面
    ("http://154.8.211.17/pay", OFFICIAL + "/pricing"),
    ("http://154.8.211.17/pay/", OFFICIAL + "/pricing"),
]

# 绝不能被改道的后台路径：被跳走就等于把支付回调或接口打死了。
# /pay 不在这里 —— 它是那个坏页面的入口，首轮把它错列进来是本守卫自己的错。
MUST_NOT_REDIRECT = [
    "https://pay.xingwangzhineng.com/api/pay/wechat/notify",
    "https://pay.xingwangzhineng.com/api/credits/packages",
    "https://pay.xingwangzhineng.com/api/health",
    "http://154.8.211.17/api/pay/health",
    "http://154.8.211.17/api/credits/packages",
    "http://154.8.211.17/api/health",
]

# 静态层 A：每个配置文件里 location = / 必须紧跟 return 302 到官网
REQUIRED_RULES = [
    (PAY_CONF, OFFICIAL + "/pricing", 2),   # HTTP + HTTPS 两块，缺一块明文入口就漏
    (IP_CONF, OFFICIAL + "/", 2),           # = / 与 = /index.html
]

# 静态层 B：IP 入口必须有的 /pay 精确匹配
REQUIRED_PAY_EXACT = [
    ("/pay", OFFICIAL + "/pricing"),
    ("/pay/", OFFICIAL + "/pricing"),
]

# 静态层 C：兜底函数体里禁止出现的业务数字形态
FALLBACK_FORBIDDEN = re.compile(r"\b(?:price|credits)\s*:\s*\d")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _head_or_get(url, follow=False):
    """返回 (status, location_header_or_None, body_text_or_'')。"""
    opener = urllib.request.build_opener()
    if not follow:
        opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "xinpect-entry-guard/1.0"})
    try:
        with opener.open(req, timeout=20) as r:
            return r.getcode(), r.headers.get("Location"), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location"), e.read().decode("utf-8", "replace")
    except Exception as e:                                    # noqa: BLE001
        return None, None, "REQUEST_FAILED: %s" % e


def check_static(conf_paths=None, ip_conf=None):
    """静态层 A + B：配置里必须有跳官网的精确匹配，且不许有 /pay 前缀代理。"""
    conf_paths = conf_paths or REQUIRED_RULES
    ip_conf = ip_conf or IP_CONF
    errs = []
    for path, target, want_n in conf_paths:
        if not os.path.exists(path):
            errs.append("配置文件不存在: %s" % path)
            continue
        text = io.open(path, encoding="utf-8").read()
        # 逐条 location = / 块取出，判它自己的 return 目标
        blocks = re.findall(r"location\s+=\s+/\s*\{([^}]*)\}", text)
        blocks += re.findall(r"location\s+=\s+/index\.html\s*\{([^}]*)\}", text)
        hits = [b for b in blocks if re.search(r"return\s+302\s+%s" % re.escape(target), b)]
        if len(hits) < want_n:
            errs.append(
                "%s 里跳 %s 的精确匹配只有 %d 条，要求 %d 条"
                "（少了就是有入口仍在吐登录墙或假价格）" % (path, target, len(hits), want_n))

    # 静态层 B：/pay 洞
    if os.path.exists(ip_conf):
        text = io.open(ip_conf, encoding="utf-8").read()
        # 前缀匹配块：location /pay { ... }（不是 = /pay）
        prefix_blocks = re.findall(r"location\s+/pay\s*\{([^}]*)\}", text)
        for b in prefix_blocks:
            if "8765" in b:
                errs.append(
                    "%s 里还有 location /pay 前缀块代理门房 8765 —— "
                    "/pay 会被剥成门房根，吐回登录墙与假价格" % ip_conf)
        for arg, target in REQUIRED_PAY_EXACT:
            blocks = re.findall(r"location\s+=\s+%s\s*\{([^}]*)\}" % re.escape(arg), text)
            if not any(re.search(r"return\s+302\s+%s" % re.escape(target), b) for b in blocks):
                errs.append("%s 缺 location = %s 跳 %s" % (ip_conf, arg, target))
    else:
        errs.append("配置文件不存在: %s" % ip_conf)
    return errs


def _fallback_body(text):
    """取出 renderFallbackPackages 的函数体（到行首闭合大括号为止）。"""
    m = re.search(r"function\s+renderFallbackPackages\s*\(\s*\)\s*\{", text)
    if not m:
        return None
    rest = text[m.end():]
    end = re.search(r"\n\}", rest)
    return rest[:end.start()] if end else rest


def check_fallback(page_path=None):
    """静态层 C：兜底里不许放业务数字。"""
    page_path = page_path or PAY_PAGE
    if not os.path.exists(page_path):
        return ["门房页面不存在: %s" % page_path]
    text = io.open(page_path, encoding="utf-8").read()
    body = _fallback_body(text)
    if body is None:
        return ["%s 里找不到 renderFallbackPackages —— 兜底被删了还是改名了？" % page_path]
    hit = FALLBACK_FORBIDDEN.search(body)
    if hit:
        return ["%s 的兜底里还有业务数字（%r）—— 兜底不许替服务端报价"
                % (page_path, hit.group(0))]
    return []


def check_live():
    """运行时层：真打 HTTP。"""
    errs = []
    for url, target in MUST_REDIRECT:
        code, loc, _ = _head_or_get(url)
        if code != 302:
            errs.append("%s 应返回 302，实际 %s（%s）" % (url, code, loc))
            continue
        if not loc or not loc.startswith(target):
            errs.append("%s 跳到了 %r，应跳 %s" % (url, loc, target))

    for url in MUST_NOT_REDIRECT:
        code, loc, _ = _head_or_get(url)
        if code is None:
            errs.append("%s 请求失败：%s" % (url, loc))
            continue
        if code in (301, 302, 303, 307, 308):
            errs.append("%s 被改道到 %s —— 后台路径被打死了" % (url, loc))

    # 跳转目标页不许再有登录表单（这才是用户真正抱怨的那件事）
    for url, target in MUST_REDIRECT[:1] + MUST_REDIRECT[2:3]:
        code, _, body = _head_or_get(url, follow=True)
        if code != 200:
            errs.append("%s 跟随跳转后不是 200（%s），访客拿不到产品介绍" % (url, code))
            continue
        if 'type="password"' in body or "type='password'" in body:
            errs.append("%s 跳转目标页仍含密码输入框 —— 登录墙没拆掉" % url)
        if len(body) < 2000:
            errs.append("%s 跳转目标页只有 %d 字节，不像产品介绍页" % (url, len(body)))
    return errs


def check():
    errs = check_static()
    errs += check_fallback()
    errs += check_live()
    return errs


# ───────────────────────── 自检 ─────────────────────────
def self_test():
    """造 5 个坏例，必须全部判红。返回 0 = 自检通过。"""
    good_pay = """
server {
    listen 80;
    server_name pay.xingwangzhineng.com;
    location = / {
        return 302 https://xinpect.xingwangzhineng.com/pricing;
    }
    location / { proxy_pass http://127.0.0.1:8765/; }
}
server {
    listen 443 ssl;
    server_name pay.xingwangzhineng.com;
    location = / {
        return 302 https://xinpect.xingwangzhineng.com/pricing;
    }
    location / { proxy_pass http://127.0.0.1:8765/; }
}
"""
    good_ip = """
server {
    listen 80 default_server;
    server_name 154.8.211.17 _;
    location = / {
        return 302 https://xinpect.xingwangzhineng.com/;
    }
    location = /index.html {
        return 302 https://xinpect.xingwangzhineng.com/;
    }
    location = /pay {
        return 302 https://xinpect.xingwangzhineng.com/pricing;
    }
    location = /pay/ {
        return 302 https://xinpect.xingwangzhineng.com/pricing;
    }
    location / { try_files $uri $uri/ /index.html; }
}
"""
    good_page = """
function renderFallbackPackages() {
    packagesData = [];
    const grid = document.getElementById('packageGrid');
    grid.innerHTML = '<div>套餐暂时取不到</div>';
}
"""
    cases = {
        "pay 只改了一个块（明文入口仍吐登录墙）":
            (good_pay.replace("    location = / {\n"
                              "        return 302 https://xinpect.xingwangzhineng.com/pricing;\n"
                              "    }\n", "", 1),
             good_ip, good_page),
        "IP 入口少了 /index.html 这条":
            (good_pay,
             good_ip.replace("    location = /index.html {\n"
                             "        return 302 https://xinpect.xingwangzhineng.com/;\n"
                             "    }\n", ""),
             good_page),
        "跳转目标不是官网（跳到别处）":
            (good_pay.replace("https://xinpect.xingwangzhineng.com/pricing",
                              "https://example.com/pricing"),
             good_ip, good_page),
        "/pay 前缀块回来了（洞重新打开）":
            (good_pay,
             good_ip.replace("    location = /pay {\n"
                             "        return 302 https://xinpect.xingwangzhineng.com/pricing;\n"
                             "    }\n"
                             "    location = /pay/ {\n"
                             "        return 302 https://xinpect.xingwangzhineng.com/pricing;\n"
                             "    }\n",
                             "    location /pay {\n"
                             "        proxy_pass http://127.0.0.1:8765/;\n"
                             "    }\n"),
             good_page),
        "兜底里又写死了价格":
            (good_pay, good_ip,
             good_page.replace("    packagesData = [];",
                               "    const packages = [{ name: 'x', price: 10, credits: 1000 }];\n"
                               "    packagesData = packages;")),
    }
    fails = []
    import tempfile
    for name, (pay_text, ip_text, page_text) in cases.items():
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "xinpect-subdomain")
            i = os.path.join(td, "starwang")
            g = os.path.join(td, "pay_new.html")
            io.open(p, "w", encoding="utf-8").write(pay_text)
            io.open(i, "w", encoding="utf-8").write(ip_text)
            io.open(g, "w", encoding="utf-8").write(page_text)
            errs = check_static([(p, OFFICIAL + "/pricing", 2),
                                 (i, OFFICIAL + "/", 2)], ip_conf=i)
            errs += check_fallback(g)
            if not errs:
                fails.append("坏例没被判红: %s" % name)
            else:
                print("  判红 OK  %s" % name)
    # 好例必须全绿
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "xinpect-subdomain")
        i = os.path.join(td, "starwang")
        g = os.path.join(td, "pay_new.html")
        io.open(p, "w", encoding="utf-8").write(good_pay)
        io.open(i, "w", encoding="utf-8").write(good_ip)
        io.open(g, "w", encoding="utf-8").write(good_page)
        errs = check_static([(p, OFFICIAL + "/pricing", 2),
                             (i, OFFICIAL + "/", 2)], ip_conf=i)
        errs += check_fallback(g)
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


def main():
    if "--self-test" in sys.argv:
        return self_test()
    errs = check_static()
    if errs:
        print("❌ 静态层判红：")
        for e in errs:
            print("   -", e)
    else:
        print("✅ 静态层：两个入口的精确匹配都在，/pay 洞已堵")
    ferrs = check_fallback()
    if ferrs:
        print("❌ 兜底层判红：")
        for e in ferrs:
            print("   -", e)
    else:
        print("✅ 兜底层：门房页面兜底不含任何业务数字")
    lerrs = check_live()
    if lerrs:
        print("❌ 运行时层判红：")
        for e in lerrs:
            print("   -", e)
    else:
        print("✅ 运行时层：该跳的都跳官网且无登录表单，后台路径未被误伤")
    return 1 if (errs or ferrs or lerrs) else 0


if __name__ == "__main__":
    sys.exit(main())
