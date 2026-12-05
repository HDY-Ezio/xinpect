#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
煋鉴 error_logs 自动清理脚本（2026-12-06 审计整改重写）

整改前的三个问题（实测）：
  1. 跑不成：以 ubuntu 身份跑，库属主是 xinpect-web → "attempt to write a readonly
     database"，静默失败 5 周（最后成功痕迹 11-29 之前）。
  2. 跑成也删不动：保留策略写 WHERE resolved = 1，而 resolved=1 的行数是 0
     —— 没有任何东西会把一条错误标成已解决，条件永不成立。
  3. 删了也不回收：没有 VACUUM，auto_vacuum=0，删完文件不缩。

现在的保留策略（按「这条记录还有没有用」分档，不按「已解决没」）：
  - 爬虫/扫描器噪音（404/401/403 且无登录用户、路径是已知扫描特征）…… 7 天
  - 我们自己的测试探针（/api/nonexistent-for-test 之类）………………… 7 天
  - click_no_response（启发式检测，误报率高）…………………………… 7 天
  - 其它 4xx（客户端错误）…………………………………………………… 30 天
  - 已解决（resolved=1）……………………………………………………… 30 天
  - 5xx（真正的服务端故障，要留够时间做复盘）………………………… 90 天

必须以 xinpect-web 身份运行：
  sudo -u xinpect-web python3 /opt/xinpect-website/scripts/cleanup_error_logs.py
cron 里已按此改好。

用法:
  python3 cleanup_error_logs.py            # 执行清理
  python3 cleanup_error_logs.py --dry-run  # 仅统计不删除
"""
import os
import sqlite3
import sys
from datetime import datetime

DB_PATH = "/opt/xinpect-website/xinpect.db"

# 已知扫描器/爬虫路径特征（nginx 里也拦了一批，这里兜住漏进来的）
_SCANNER_PATH_LIKE = (
    "/wp-admin%", "/wp-login%", "/phpmyadmin%", "/pma%", "/admin.php%",
    "/.env%", "/.git%", "/.svn%", "/.aws%", "/.ssh%", "/etc/passwd%",
    "/actuator%", "/config.php%", "/.DS_Store%", "/.aider%", "/.amplifyrc%",
    "/xmlrpc.php%", "/phpinfo%", "/shell%", "/eval%", "/.well-known/security%",
)
# 我们自己的测试探针（守卫自检、QA 造坏用例）
_SELFTEST_PATH_LIKE = (
    "/api/nonexistent-for-test%", "/xp-guard-definitely-404%",
    "/api/orders/ORD-%", "/__qa_%", "/_selftest%",
)

# (名称, WHERE 条件, 说明)
_POLICIES = [
    ("爬虫/扫描噪音",
     "response_status IN (404,401,403) AND user_id IS NULL "
     "AND timestamp < datetime('now','-7 days') AND ("
     + " OR ".join("endpoint LIKE '%s'" % p for p in _SCANNER_PATH_LIKE) + ")"),
    ("自家测试探针",
     "timestamp < datetime('now','-7 days') AND ("
     + " OR ".join("endpoint LIKE '%s'" % p for p in _SELFTEST_PATH_LIKE) + ")"),
    ("click_no_response",
     "error_type = 'click_no_response' AND timestamp < datetime('now','-7 days')"),
    ("其它4xx",
     "response_status BETWEEN 400 AND 499 "
     "AND timestamp < datetime('now','-30 days')"),
    ("已解决",
     "resolved = 1 AND timestamp < datetime('now','-30 days')"),
    ("5xx",
     "response_status >= 500 AND timestamp < datetime('now','-90 days')"),
]


def _fmt(n):
    return f"{n:,}"


def cleanup(dry_run=False):
    if not os.path.exists(DB_PATH):
        print(f"FATAL 库不存在: {DB_PATH}")
        return 2
    if not os.access(DB_PATH, os.W_OK):
        print(f"FATAL 库不可写（身份不对？当前 uid={os.getuid()}）: {DB_PATH}")
        print("      正确跑法：sudo -u xinpect-web python3 " + __file__)
        return 3

    db = sqlite3.connect(DB_PATH, timeout=30)
    print(f"=== error_logs 清理 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ===")
    if dry_run:
        print("（DRY RUN，不实际删除）")

    total = db.execute("SELECT COUNT(*) FROM error_logs").fetchone()[0]
    print(f"当前总数: {_fmt(total)}")

    # 删之前先留一份「删的是什么」的账，方便事后追
    plan = []
    for name, where in _POLICIES:
        try:
            c = db.execute(f"SELECT COUNT(*) FROM error_logs WHERE {where}").fetchone()[0]
        except sqlite3.Error as e:
            print(f"  跳过 {name}：条件执行失败 {e}")
            continue
        plan.append((name, where, c))
        print(f"  {name:<18} 可清 {_fmt(c)}")

    # 5xx 是唯一要盯的信号，单独提示一句
    n5xx = db.execute(
        "SELECT COUNT(*) FROM error_logs WHERE response_status >= 500").fetchone()[0]
    print(f"  （当前 5xx 共 {_fmt(n5xx)} 条，90 天内的一条都不会删）")

    deleted = 0
    if not dry_run:
        for name, where, c in plan:
            if c <= 0:
                continue
            cur = db.execute(f"DELETE FROM error_logs WHERE {where}")
            deleted += cur.rowcount
            print(f"  已删 {name:<18} {cur.rowcount}")
        db.commit()
        new_total = db.execute("SELECT COUNT(*) FROM error_logs").fetchone()[0]
        print(f"\n清理后: {_fmt(new_total)}（删除 {_fmt(total - new_total)} 条）")
    else:
        print(f"\n预计可清理 {_fmt(sum(c for _, _, c in plan))} 条"
              f"（去重后实际会更少，策略之间有重叠）")

    # 空间回收：只在真删过之后做，且必须能拿到锁
    if not dry_run and deleted > 0:
        try:
            before = os.path.getsize(DB_PATH)
            db.execute("PRAGMA incremental_vacuum")
            db.execute("PRAGMA optimize")
            db.commit()
            after = os.path.getsize(DB_PATH)
            print(f"空间: {before/1048576:.1f} MB -> {after/1048576:.1f} MB "
                  f"（回收 {(before-after)/1048576:.1f} MB）")
        except sqlite3.Error as e:
            print(f"  空间回收跳过（库被占用）: {e}")

    db.close()
    return 0


if __name__ == "__main__":
    try:
        rc = cleanup("--dry-run" in sys.argv)
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"FATAL 清理失败: {type(e).__name__}: {e}")
        rc = 1
    sys.exit(rc)
