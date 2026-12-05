#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""守卫：nginx 两个 server 块（HTTP :80 / HTTPS :443）的口径不许漂。

为什么需要（2026-12-06 审计实测）：
  防扫描正则 `location ~ /(wp-admin|wp-login|\\.git|\\.env|...) { return 444; }`
  原来只装在 HTTP :80 块，而 HTTP 块的 `/` 是 301 跳 HTTPS —— 真实流量全在 443。
  也就是说：唯一拦住扫描器的规则，装在几乎没有流量的入口上。
  同一份配置里两个块各写各的，没有守卫就一定会漂（这条在记忆里已经犯过多次）。

判据（4 条）：
  1. 两个块都必须有防扫描正则，且正则字面量完全一致。
  2. HTTPS 块的 location 集合必须是 HTTP 块的超集（HTTP 缺的会落到 `/` 被 301，
     行为正确；HTTPS 缺的是真缺口）。
  3. 不许有 .pre_* / .bak* 之类的备份文件躺在 sites-enabled 里
     —— nginx 会把目录下所有文件当配置加载，造成 server_name 冲突被忽略。
     2026-12-06 我自己就踩了这个坑，nginx -t 报 6 条 conflicting server name。

自检（--self-test）：造 4 个坏例，必须全部判红；返回 0 表示自检通过。
"""
import io
import os
import re
import sys
import tempfile

SITES_ENABLED = "/etc/nginx/sites-enabled"
TARGET = "xinpect-subdomain"
BOT_RE = re.compile(
    r"location\s+~\s+/\((?P<alts>[^)]*)\)\s*\{\s*return\s+444;",
    re.S)

# [2026-12-06 审计整改] HTTP :80 块已收敛成「只有 ACME + 全量 308 跳 HTTPS」。
# 原来这里登记了 9 条明文代理 location，逐条核过后全部删除（实测，非推测）：
#   /api/pay/wechat/notify —— 真实 notify_url 是 https://pay.xingwangzhineng.com/...
#     （门房 server.py:147），走 pay 域名的 443 块，根本不走 xinpect 的明文 80。
#     原先登记的依赖方 scan_channel_health_check.py 未被任何 cron/systemd/QA 调度，
#     且它自己另外两条检查本来就是红的（免费扫描链路 410、微信回调无 body 500）
#     —— 拿一个自己红着的脚本当保留理由不成立。
#   /api/internal/scan、/api/scan/remote、/pay/、/pdf-pro/api/ ——
#     实测 HTTP 与 HTTPS 两侧状态码完全一致（401/405/404），明文侧无独立价值。
#   = /api/scan、/api/scan/health、/api/scan/order、/api/scan/report ——
#     两侧同为 410，删掉后落到 / 跳 HTTPS，行为不变。
# 现在只剩 ACME 必须留明文（Let's Encrypt 约定）。
KNOWN_HTTP_ONLY = {
    "/.well-known/acme-challenge/",
}

# 跳转码必须是 308 不是 301：被跳的路径全是 POST 接口，
# 301 会把 POST 降级成 GET 并丢请求体。308 保留方法与 body。
REQUIRE_REDIRECT = "308"


def parse_blocks(text):
    """返回 [{'listen': [...], 'locs': [...], 'bot': str|None}]"""
    lines = text.splitlines()
    blocks, cur, depth = [], None, 0
    for l in lines:
        s = l.strip()
        if cur is None:
            if s == "server {":
                cur = {"listen": [], "locs": [], "bot": None, "raw": []}
                depth = 1
            continue
        cur["raw"].append(l)
        depth += l.count("{") - l.count("}")
        if s.startswith("listen"):
            cur["listen"].append(s)
        m = re.match(r"location\s+(=\s+)?(\S+)", s)
        if m:
            cur["locs"].append(((m.group(1) or "").strip() + " " + m.group(2)).strip())
        mb = BOT_RE.search(l)
        if mb:
            cur["bot"] = mb.group("alts")
        if depth <= 0:
            # 正则跨行（location / { / return 444; / } 分四行写），必须对整块搜
            if cur["bot"] is None:
                mb = BOT_RE.search("\n".join(cur["raw"]))
                if mb:
                    cur["bot"] = mb.group("alts")
            blocks.append(cur)
            cur = None
    return blocks


def check(sites_enabled=SITES_ENABLED, target=TARGET):
    errs = []
    path = os.path.join(sites_enabled, target)
    if not os.path.exists(path):
        return ["配置文件不存在: %s" % path], [], []
    text = io.open(path, encoding="utf-8").read()
    blocks = parse_blocks(text)

    http = [b for b in blocks if any("80" in x and "443" not in x for x in b["listen"])]
    https = [b for b in blocks if any("443" in x for x in b["listen"])]
    if not http or not https:
        return ["解析不到 HTTP 或 HTTPS 块（HTTP=%d HTTPS=%d）" % (len(http), len(https))], [], []

    # 判据 4：HTTP 块的跳转必须是 308（POST 接口不能被 301 降级成 GET）
    http_raw = "\n".join(http[0]["raw"])
    m = re.search(r"return\s+(\d{3})\s+https://\$host\$request_uri", http_raw)
    if not m:
        errs.append("HTTP 块找不到跳 HTTPS 的 return 语句")
    elif m.group(1) != REQUIRE_REDIRECT:
        errs.append("HTTP 块跳转码是 %s，必须是 %s：301 会把 POST 降级成 GET 并丢请求体"
                    % (m.group(1), REQUIRE_REDIRECT))

    # 判据 3：sites-enabled 里不许有备份文件
    for f in sorted(os.listdir(sites_enabled)):
        if re.search(r"\.(pre_|bak|old|orig|save)", f) or f.endswith("~"):
            errs.append("sites-enabled 里有备份文件，nginx 会当配置加载: %s" % f)

    # 判据 1：两个块都要有防扫描正则，且字面量一致
    bots = {"HTTP": http[0]["bot"], "HTTPS": https[0]["bot"]}
    for name, v in bots.items():
        if not v:
            errs.append("%s 块缺防扫描正则（wp-admin|.git|.env ... return 444）" % name)
    if bots["HTTP"] and bots["HTTPS"] and bots["HTTP"] != bots["HTTPS"]:
        errs.append("两个块的防扫描正则不一致:\n  HTTP : %s\n  HTTPS: %s"
                    % (bots["HTTP"], bots["HTTPS"]))

    # 判据 2：HTTPS 的 location 必须是 HTTP 的超集
    hs, hs2 = set(https[0]["locs"]), set(http[0]["locs"])
    missing = sorted(hs - hs2)
    real_gap = [m for m in missing if m not in KNOWN_HTTP_ONLY]
    warns = []
    if real_gap:
        # HTTP 侧缺这些 location 会落到 `/` 被 301 跳 HTTPS，行为正确 —— 只提示不判红
        warns.append("HTTPS 有而 HTTP 没有的 location（HTTP 侧会 301 跳 HTTPS，行为正确）: %s"
                     % real_gap)

    extra = sorted(hs2 - hs)
    extra_unknown = [e for e in extra if e not in KNOWN_HTTP_ONLY]
    if extra_unknown:
        errs.append("HTTP 块上有未登记的明文 location，绕过了 301 跳 HTTPS: %s\n"
                    "  若是有意保留，加进 KNOWN_HTTP_ONLY 并写清依赖方"
                    % extra_unknown)
    return errs, sorted(e for e in extra if e in KNOWN_HTTP_ONLY), warns


def self_test():
    """造 4 个坏例，必须全部判红。返回 0 = 自检通过。"""
    # 好例必须用「真实配置的多行写法」，否则自检是在验一个生产里不存在的形状
    good = """
server {
    location ~ /(wp-admin|wp-login|\\.git|\\.env) {
        return 444;
    }
    listen 80;
    server_name x.example;
    location /.well-known/acme-challenge/ { root /var/www; }
    location /api/scan { proxy_pass http://127.0.0.1:8620; }
    location / { return 308 https://$host$request_uri; }
}
server {
    location ~ /(wp-admin|wp-login|\\.git|\\.env) {
        return 444;
    }
    listen 443 ssl;
    server_name x.example;
    location /api/scan { proxy_pass http://127.0.0.1:8620; }
    location / { proxy_pass http://127.0.0.1:8621; }
}
"""
    cases = {
        "HTTPS 块缺防扫描正则": good.replace(
            "server {\n    location ~ /(wp-admin|wp-login|\\.git|\\.env) {\n"
            "        return 444;\n    }\n    listen 443 ssl;",
            "server {\n    listen 443 ssl;"),
        "两个块正则不一致": good.replace(
            "location ~ /(wp-admin|wp-login|\\.git|\\.env) {\n"
            "        return 444;\n    }\n    listen 443 ssl;",
            "location ~ /(wp-admin) {\n        return 444;\n    }\n    listen 443 ssl;"),
        "sites-enabled 里有备份文件": good,
        "跳转码用了 301": good.replace("return 308", "return 301"),
    }
    fails = []
    for name, text in cases.items():
        with tempfile.TemporaryDirectory() as td:
            io.open(os.path.join(td, TARGET), "w", encoding="utf-8").write(text)
            if name == "sites-enabled 里有备份文件":
                io.open(os.path.join(td, TARGET + ".pre_audit"), "w",
                        encoding="utf-8").write(text)
            errs, _, _ = check(td, TARGET)
            if not errs:
                fails.append("坏例没被判红: %s" % name)
            else:
                print("  判红 OK  %s" % name)
    # 好例必须全绿
    with tempfile.TemporaryDirectory() as td:
        io.open(os.path.join(td, TARGET), "w", encoding="utf-8").write(good)
        errs, _, _ = check(td, TARGET)
        if errs:
            fails.append("好例被判红: %s" % errs)
        else:
            print("  好例全绿 OK")
    if fails:
        for f in fails:
            print("SELF_TEST FAIL:", f)
        return 1
    print("SELF_TEST PASS：4 个坏例全红 + 好例全绿")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    errs, known, warns = check()
    if warns:
        print("ℹ️  提示（不判红）：")
        for w in warns:
            print("   -", w)
    if known:
        print("ℹ️  HTTP 块上已登记的明文 location（有意保留）：")
        for k in known:
            print("   -", k)
    if errs:
        print("❌ nginx 两个 server 块口径漂移：")
        for e in errs:
            print("  -", e)
        sys.exit(1)
    print("✅ nginx 两个 server 块口径一致")
    sys.exit(0)
