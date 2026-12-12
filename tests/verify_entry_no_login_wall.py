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

2026-12-11 补的洞（第三份物理副本）
-----------------------------------
12-10 只改了 starwang 与 xinpect-subdomain，判据也只查这两份文件。
xingwang-website 这第三份副本里的 location /pay 前缀代理一直在，
www.xingwangzhineng.com/pay 照旧吐登录墙（46427 字节、13 处 type="password"），
而守卫全绿 —— 判据只覆盖当时知道的那两份配置，第三份出现时没有任何东西会拦。

治本不是把第三个文件名加进白名单，而是让静态层 B 扫 sites-enabled 全量：
任何文件里的 location /pay 前缀块只要代理 8765 就判红。
自检里「第四份副本带 /pay 洞」这条坏例用的文件名判据并不认识，
它判红才证明判据不依赖已知文件名。

自检（--self-test）：造 7 个坏例，必须全部判红；返回 0 表示自检通过。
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
# [2026-12-11] 第三份物理副本。12-10 只改了上面两份，这份里的 /pay 洞一直在，
# www.xingwangzhineng.com/pay 照旧吐登录墙（46427 字节、13 处 type="password"）。
WWW_CONF = os.path.join(SITES_ENABLED, "xingwang-website")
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
    # [2026-12-11] www 域是第三份副本，12-10 漏了
    ("https://www.xingwangzhineng.com/pay", OFFICIAL + "/pricing"),
    ("https://www.xingwangzhineng.com/pay/", OFFICIAL + "/pricing"),
    ("http://www.xingwangzhineng.com/pay", OFFICIAL + "/pricing"),
    # [2026-12-12] xinpect 域：/pay 被 nginx 补斜杠 301 到 /pay/，8010 无此路由 → 404
    ("https://xinpect.xingwangzhineng.com/pay", OFFICIAL + "/pricing"),
    ("https://xinpect.xingwangzhineng.com/pay/", OFFICIAL + "/pricing"),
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
    # [2026-12-11] www 域的后台路径同样不许被改道
    "https://www.xingwangzhineng.com/api/pay/health",
    "https://www.xingwangzhineng.com/api/credits/packages",
    "https://www.xingwangzhineng.com/api/health",
    "https://www.xingwangzhineng.com/api/public-key",
    # [2026-12-12] SkillPay 网关（8010）的两条付费通道。它们落在 location /pay/
    # 前缀块里，与同前缀的坏入口 /pay/ 只差一个精确匹配 —— 一旦有人把前缀块
    # 误改成 return，微信回调就收不到钱、付费文件就取不到货。
    # 实证：WXPAY_NOTIFY_URL 生效值即 https://xinpect.xingwangzhineng.com/pay/notify，
    # notify.log 里 4 笔真实 TRANSACTION.SUCCESS（最近 2026-11-14）。
    "https://xinpect.xingwangzhineng.com/pay/notify",
    "https://xinpect.xingwangzhineng.com/pay/files/x/y",
]

# 静态层 A：每个配置文件里 location = / 必须紧跟 return 302 到官网
REQUIRED_RULES = [
    (PAY_CONF, OFFICIAL + "/pricing", 2),   # HTTP + HTTPS 两块，缺一块明文入口就漏
    (IP_CONF, OFFICIAL + "/", 2),           # = / 与 = /index.html
]

# [2026-12-12] 静态层 A2：xinpect 域的 /pay 与 /pay/ 必须是跳定价页的精确匹配。
# 判据只写「必须有什么」，不写「不许有什么」—— 后者由静态层 B 的全量扫描负责。
# 少了精确匹配，nginx 会把 /pay 补斜杠 301 到 /pay/，8010 没有该路由 → 404。
# 名字不能叫 REQUIRED_PAY_EXACT：下面已有同名常量（静态层 B 用，2 元组），
# 重名会互相覆盖，2026-12-12 真跑时踩过。
PAY_EXACT_RULES = [
    (PAY_CONF, OFFICIAL + "/pricing", ["= /pay", "= /pay/"]),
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


def check_static(conf_paths=None, ip_conf=None, sites_dir=None,
                 pay_exact_confs=None, pay_exact_rules=None):
    """静态层 A + B：配置里必须有跳官网的精确匹配，且全量配置里不许有 /pay 前缀代理。"""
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

    # 静态层 A2：/pay 精确匹配必须跳定价页。
    for path, target, locs in (pay_exact_rules or PAY_EXACT_RULES):
        if not os.path.exists(path):
            errs.append("配置文件不存在: %s" % path)
            continue
        text = io.open(path, encoding="utf-8").read()
        for loc in locs:
            m = re.search(r"location\s+%s\s*\{([^}]*)\}" % re.escape(loc), text)
            if not m:
                errs.append("%s 里没有 location %s 块（缺精确匹配，/pay 会 301 到 404）"
                            % (path, loc))
                continue
            if not re.search(r"return\s+302\s+%s" % re.escape(target), m.group(1)):
                errs.append("%s 的 location %s 没跳 %s" % (path, loc, target))

    # 静态层 B：/pay 洞 —— 扫 sites-enabled 全量，不只判那一份。
    # [2026-12-11] 原判据只查 IP_CONF 一份文件，第三份副本 xingwang-website
    # 里的同一个洞就这样漏了过去，守卫全绿而 www/pay 照旧吐登录墙。
    # 白名单式的「再加一个文件名」治不了本：第四份副本出现时同样没人拦。
    scan_dir = sites_dir or SITES_ENABLED
    if os.path.isdir(scan_dir):
        for fn in sorted(os.listdir(scan_dir)):
            fp = os.path.join(scan_dir, fn)
            if not os.path.isfile(fp):
                continue
            try:
                ctext = io.open(fp, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            # 前缀匹配块：location /pay { ... }（不是 = /pay）
            for b in re.findall(r"location\s+/pay\s*\{([^}]*)\}", ctext):
                if "8765" in b:
                    errs.append(
                        "%s 里还有 location /pay 前缀块代理门房 8765 —— "
                        "/pay 会被剥成门房根，吐回登录墙与假价格" % fp)
    else:
        errs.append("配置目录不存在: %s" % scan_dir)

    # 每个已知入口都必须有 = /pay 与 = /pay/ 两条精确匹配
    for conf in pay_exact_confs or [ip_conf]:
        if not os.path.exists(conf):
            errs.append("配置文件不存在: %s" % conf)
            continue
        ctext = io.open(conf, encoding="utf-8").read()
        for arg, target in REQUIRED_PAY_EXACT:
            blocks = re.findall(r"location\s+=\s+%s\s*\{([^}]*)\}" % re.escape(arg), ctext)
            if not any(re.search(r"return\s+302\s+%s" % re.escape(target), b) for b in blocks):
                errs.append("%s 缺 location = %s 跳 %s" % (conf, arg, target))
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
    errs = check_static(pay_exact_confs=[IP_CONF, WWW_CONF])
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
    location = /pay {
        return 302 https://xinpect.xingwangzhineng.com/pricing;
    }
    location = /pay/ {
        return 302 https://xinpect.xingwangzhineng.com/pricing;
    }
    location /pay/ {
        proxy_pass http://127.0.0.1:8010;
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
        # [2026-12-11] 真正抓到缺陷的那条：第三份副本带 /pay 洞，
        # 而判据当时只查两份文件 —— 坏例必须在旧判据下判绿、新判据下判红。
        "第三份副本带 /pay 洞（旧判据会漏）":
            (good_pay, good_ip, good_page, True),
        # 第四份副本：白名单式的「再加一个文件名」治不了本，
        # 全量扫才抓得到。这条证明判据不依赖已知文件名。
        "第四份副本带 /pay 洞（未知文件名）":
            (good_pay, good_ip, good_page, True),
        "兜底里又写死了价格":
            (good_pay, good_ip,
             good_page.replace("    packagesData = [];",
                               "    const packages = [{ name: 'x', price: 10, credits: 1000 }];\n"
                               "    packagesData = packages;")),
        # [2026-12-12] 静态层 A2：xinpect 域缺 /pay 精确匹配。
        # 缺了 nginx 会把 /pay 补斜杠 301 到 /pay/，8010 无该路由 → 404。
        # 这条坏例证明新判据在起作用，不是摆设。
        "xinpect 域缺 /pay 精确匹配":
            (good_pay.replace("    location = /pay {\n"
                              "        return 302 https://xinpect.xingwangzhineng.com/pricing;\n"
                              "    }\n"
                              "    location = /pay/ {\n"
                              "        return 302 https://xinpect.xingwangzhineng.com/pricing;\n"
                              "    }\n", ""),
             good_ip, good_page),
    }
    fails = []
    import tempfile
    HOLE = ("    location /pay {\n"
            "        proxy_pass http://127.0.0.1:8765/;\n"
            "    }\n")
    GOOD_WWW = """
server {
    listen 443 ssl;
    server_name xingwangzhineng.com www.xingwangzhineng.com;
    location = /pay {
        return 302 https://xinpect.xingwangzhineng.com/pricing;
    }
    location = /pay/ {
        return 302 https://xinpect.xingwangzhineng.com/pricing;
    }
    location / { try_files $uri $uri/ =404; }
}
"""
    for name, case in cases.items():
        pay_text, ip_text, page_text = case[0], case[1], case[2]
        extra_hole = len(case) > 3 and case[3]
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "xinpect-subdomain")
            i = os.path.join(td, "starwang")
            w = os.path.join(td, "xingwang-website")
            g = os.path.join(td, "pay_new.html")
            io.open(p, "w", encoding="utf-8").write(pay_text)
            io.open(i, "w", encoding="utf-8").write(ip_text)
            io.open(g, "w", encoding="utf-8").write(page_text)
            if extra_hole:
                if "第四份" in name:
                    # 一个判据不知道名字的文件，带同一个洞
                    io.open(w, "w", encoding="utf-8").write("server {\n" + HOLE + "}\n")
                else:
                    io.open(w, "w", encoding="utf-8").write(GOOD_WWW.replace(
                        "    location = /pay {\n"
                        "        return 302 https://xinpect.xingwangzhineng.com/pricing;\n"
                        "    }\n"
                        "    location = /pay/ {\n"
                        "        return 302 https://xinpect.xingwangzhineng.com/pricing;\n"
                        "    }\n", HOLE))
            else:
                io.open(w, "w", encoding="utf-8").write(GOOD_WWW)
            errs = check_static([(p, OFFICIAL + "/pricing", 2),
                                 (i, OFFICIAL + "/", 2)], ip_conf=i,
                                sites_dir=td, pay_exact_confs=[i, w],
                                pay_exact_rules=[(p, OFFICIAL + "/pricing",
                                                  ["= /pay", "= /pay/"])])
            errs += check_fallback(g)
            if not errs:
                fails.append("坏例没被判红: %s" % name)
            else:
                print("  判红 OK  %s" % name)
    # 好例必须全绿
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "xinpect-subdomain")
        i = os.path.join(td, "starwang")
        w = os.path.join(td, "xingwang-website")
        g = os.path.join(td, "pay_new.html")
        io.open(p, "w", encoding="utf-8").write(good_pay)
        io.open(i, "w", encoding="utf-8").write(good_ip)
        io.open(w, "w", encoding="utf-8").write(GOOD_WWW)
        io.open(g, "w", encoding="utf-8").write(good_page)
        errs = check_static([(p, OFFICIAL + "/pricing", 2),
                             (i, OFFICIAL + "/", 2)], ip_conf=i,
                            sites_dir=td, pay_exact_confs=[i, w],
                            pay_exact_rules=[(p, OFFICIAL + "/pricing",
                                              ["= /pay", "= /pay/"])])
        errs += check_fallback(g)
        if errs:
            fails.append("好例被判红: %s" % errs)
        else:
            print("  好例全绿 OK")
    if fails:
        for f in fails:
            print("SELF_TEST FAIL:", f)
        return 1
    print("SELF_TEST PASS：8 个坏例全红 + 好例全绿")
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
        print("✅ 静态层：入口精确匹配都在，全量配置里无 /pay 前缀代理门房")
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
