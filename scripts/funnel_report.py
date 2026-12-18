#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""煋鉴转化漏斗报表 —— 只回答一个问题：有没有真人来，走到哪一步停下了。

## 为什么要有这个文件

2026-12-04 老板的原话：「我看不到你的任何反馈……我到现在没有看到任何煋鉴有一个
新的用户进来。所以我不知道你到底做了什么事情。」

查下来根因不是没干活，是**每天 21:00 那份「新媒体日报」报的全是「我干了什么」**
（nginx 总访问、博客几篇、站点是否 200），一个「人来没来」的数都没有。老板只能
靠问才知道进展，等于没做。

所以这张表的每一行都必须是**人的动作**，不是我们的动作：
到站 → 试扫 → 注册 → 付费。四个环节，人越走越少，一眼看出断在哪。

## 口径（与全站一致，不许另立）

- 真人访客：`is_bot=0 and is_internal=0`，且 `kind='page'`。爬虫和我们自己的脚本
  都不算人。判据定义在 modules/visitor_scope.py，这里只调用，不重写。
- 试扫：`try.submit` 事件，按 vid 去重（同一个人点十次算一个人）。
- 注册：排除测试号（`%test%` / `%example%` / `%test.local`）。11-29、11-30 那三个
  「新用户」全是测试号，不排掉就会报出「有人注册了」的假消息。
- 付费：`orders.status='paid'`，排除老板自己（hdyabcd@163.com）。19 笔订单里 16 笔
  是自测支付，混进来就是假营收。
- 来源：`detail` 里的 utm_campaign，从 2026-12-04 起才有。之前的历史数据没有来源，
  报表写「无来源数据」，不许倒推。

## 用法

    python3 funnel_report.py            # 昨天
    python3 funnel_report.py --today    # 今天（跑日报用）
    python3 funnel_report.py --days 7   # 近 7 天（跑周报用）
"""

import json
import sqlite3
import sys
from datetime import date, datetime, timedelta

DB = "/opt/xinpect-website/xinpect.db"

REAL_VISITOR = "is_bot=0 AND is_internal=0"
TEST_USER = ("email NOT LIKE '%test%' AND email NOT LIKE '%example%' "
             "AND email NOT LIKE '%test.local%'")
OWNER_EMAIL = 'hdyabcd@163.com'

# 真人判据见下面的 real_vids()：单页零深度 / 同会话多 IP / 秒级连翻，三条都剔。
# 2026-12-17 起因：12-11~12-17 每天 100+ 个「真人」逐条看动作深度，全是机器
# （940 个 vid 单页零深度，其中 538 个打首页；多页的是同秒多 IP 或 1 秒一页的抓取）。
# 2026-12-04 的「单页 + 非首页 + 无 referer」只挡住了老形状，机器改打首页就漏过。


def real_vids(conn, day):
    """当天算作真人的 vid 集合。

    判据（从 12-11~12-17 的 968 个「访客」里逐条看出来的形状）：
    0) 本机回环 127.0.0.1 / ::1 是我们自己的测试；老板自己账号（OWNER_EMAIL）的
       浏览也不算客户 —— 站长本机浏览是 12-13 唯一的「真人」，不剔就永远有 1。
    1) 单页零深度：当天只有 1 次页面访问、且没有任何 event → 机器。
    2) 同会话多 IP：同一 vid 当天出现在 2 个以上 IP → 代理池共用 cookie。
    3) 秒级连翻：≥2 次页面访问、但相邻两次间隔全都 < 8 秒 → 脚本抓取。
       对照：12-10 从百度来的那位真人，相邻间隔 2~67 秒、单一 IP、16 次页面。
    有任意 event（try.submit / try.ok / try.fail）的 vid 直接算人。
    """
    owner_ids = {r[0] for r in q(conn, "SELECT id FROM users WHERE email=?", (OWNER_EMAIL,))}
    rows = q(conn, f"""
        SELECT vid, created_at, ip, kind, user_id FROM visitor_events
        WHERE date(created_at)=? AND {REAL_VISITOR}
          AND ip NOT IN ('127.0.0.1', '::1')
        ORDER BY vid, created_at, id""", (day,))
    by = {}
    for vid, ts, ip, kind, uid in rows:
        by.setdefault(vid, []).append((ts, ip, kind, uid))
    real = set()
    for vid, ev in by.items():
        # 老板自己账号的浏览（含未登录时同一个 cookie 的页面）不算客户
        if any(uid in owner_ids for _, _, _, uid in ev if uid is not None):
            continue
        if any(k == 'event' for _, _, k, _ in ev):
            real.add(vid)
            continue
        pages = [(ts, ip) for ts, ip, k, _ in ev if k == 'page']
        if len(pages) <= 1:
            continue
        if len({ip for _, ip in pages}) > 1:
            continue
        gaps = [(datetime.fromisoformat(pages[i][0]) - datetime.fromisoformat(pages[i-1][0])).total_seconds()
                for i in range(1, len(pages))]
        if max(gaps) < 8:
            continue
        real.add(vid)
    return real


def q(conn, sql, args=()):
    return conn.execute(sql, args).fetchall()


def one(conn, sql, args=()):
    r = conn.execute(sql, args).fetchone()
    return r[0] if r else 0


def day_stats(conn, d):
    """单日四个环节 + 来源拆分。"""
    day = d.isoformat()
    st = {}
    page_vids = {r[0] for r in q(conn, f"""
        SELECT DISTINCT vid FROM visitor_events
        WHERE {REAL_VISITOR} AND kind='page' AND date(created_at)=?""", (day,))}
    st['uv'] = len(page_vids)
    real = real_vids(conn, day)
    st['uv_real'] = len(real & page_vids)
    st['uv_machine'] = st['uv'] - st['uv_real']
    try_vids = {r[0] for r in q(conn, f"""
        SELECT DISTINCT vid FROM visitor_events
        WHERE {REAL_VISITOR} AND kind='page' AND path='/try' AND date(created_at)=?""", (day,))}
    st['try_page'] = len(real & try_vids)
    st['try_submit'] = one(conn, f"""
        SELECT count(DISTINCT vid) FROM visitor_events
        WHERE {REAL_VISITOR} AND path='try.submit' AND date(created_at)=?""", (day,))
    st['try_ok'] = one(conn, f"""
        SELECT count(DISTINCT vid) FROM visitor_events
        WHERE {REAL_VISITOR} AND path='try.ok' AND date(created_at)=?""", (day,))
    st['reg'] = one(conn, f"""
        SELECT count(*) FROM users WHERE date(created_at)=? AND {TEST_USER}""", (day,))
    # [2026-12-10] q() 是 fetchall()，返回 [(email,), ...]。三个消费点各自解包，
    # 只有一个解对 —— daily_digest.py:120 直接 join 元组，只要当天有新人注册，
    # 21:00 的每日摘要就抛 TypeError 发不出邮件。在数据源处拍平，
    # 结构只在这一处定义，消费点不许再各自解包。
    st['new_comers'] = [r[0] for r in q(conn, f"""
        SELECT email FROM users WHERE date(created_at)=? AND {TEST_USER}""", (day,))]
    st['paid_n'] = one(conn, f"""
        SELECT count(*) FROM orders o JOIN users u ON u.id=o.user_id
        WHERE o.status='paid' AND date(o.paid_at)=? AND u.email<>?""", (day, OWNER_EMAIL))
    st['paid_amt'] = one(conn, f"""
        SELECT COALESCE(sum(o.amount),0) FROM orders o JOIN users u ON u.id=o.user_id
        WHERE o.status='paid' AND date(o.paid_at)=? AND u.email<>?""", (day, OWNER_EMAIL))
    st['scans'] = one(conn, """
        SELECT count(*) FROM scans WHERE date(created_at)=?""", (day,))

    # 来源：按 utm_campaign 分，只看真人页面访问（机器带着 utm 来也不计）
    rows = q(conn, f"""
        SELECT json_extract(detail,'$.utm_campaign') AS c,
               json_extract(detail,'$.utm_source') AS s,
               vid
        FROM visitor_events
        WHERE {REAL_VISITOR} AND kind='page' AND detail IS NOT NULL
          AND json_extract(detail,'$.utm_campaign') IS NOT NULL
          AND date(created_at)=?""", (day,))
    agg = {}
    for c, src, vid in rows:
        if vid in real:
            agg.setdefault((c, src), set()).add(vid)
    st['sources'] = sorted([(c, src, len(v)) for (c, src), v in agg.items()],
                           key=lambda x: -x[2])

    # 从文章来、并且已经登录/注册过的人（真正的闭环归因）
    st['from_article_registered'] = q(conn, f"""
        SELECT json_extract(detail,'$.utm_campaign') AS c, count(DISTINCT vid) AS n
        FROM visitor_events
        WHERE {REAL_VISITOR} AND detail IS NOT NULL AND user_id IS NOT NULL
          AND json_extract(detail,'$.utm_campaign') IS NOT NULL
          AND date(created_at)=?
        GROUP BY c ORDER BY n DESC""", (day,))
    return st


def render(conn, days, label):
    today = date.today()
    end = today if days in (1,) and label.startswith('今天') else today - timedelta(days=1)
    dates = [end - timedelta(days=i) for i in range(days)][::-1]

    lines = []
    lines.append('煋鉴漏斗 · %s' % label)
    lines.append('')
    lines.append('%-6s %6s %7s %8s %6s %6s %6s' % ('日期', '真人', '到/try', '试扫人', '注册', '付费', '扫单'))
    tot = dict(uv=0, uv_real=0, uv_machine=0, try_page=0, try_submit=0,
               reg=0, paid_n=0, paid_amt=0, scans=0)
    src_all = {}
    regs = []
    for d in dates:
        s = day_stats(conn, d)
        for k in tot:
            tot[k] += s[k]
        lines.append('%-6s %6d %7d %8d %6d %6d %6d' % (
            d.strftime('%m-%d'), s['uv_real'], s['try_page'], s['try_submit'],
            s['reg'], s['paid_n'], s['scans']))
        for c, src, uv in s['sources']:
            src_all[c] = src_all.get(c, 0) + uv
        for em in s['new_comers']:
            regs.append((d.strftime('%m-%d'), em))

    lines.append('%-6s %6d %7d %8d %6d %6d %6d' % (
        '合计', tot['uv_real'], tot['try_page'], tot['try_submit'], tot['reg'],
        tot['paid_n'], tot['scans']))
    if tot['uv_machine']:
        lines.append('（「到站」只算真人。同期另有 %d 个机器访问已剔除：'
                     '单页零深度 / 同会话多 IP / 秒级连翻，判据见 real_vids）' % tot['uv_machine'])
    lines.append('')

    # 一句话结论：只说事实
    if tot['reg'] == 0 and tot['try_submit'] == 0:
        verdict = '这段时间没有真人试扫，也没有新注册。'
    elif tot['reg'] == 0:
        verdict = '有 %d 个人试扫了，但没有一个注册。断在试扫之后。' % tot['try_submit']
    else:
        verdict = '来了 %d 个新注册，%d 个人试扫。' % (tot['reg'], tot['try_submit'])
    if tot['paid_n']:
        verdict += ' 新付费 %d 笔，%.0f 元。' % (tot['paid_n'], tot['paid_amt'])
    lines.append('结论：' + verdict)

    if src_all:
        lines.append('')
        lines.append('来源（按 utm_campaign，2026-12-04 起才记）：')
        for c, uv in sorted(src_all.items(), key=lambda x: -x[1]):
            lines.append('  %-42s %d 人' % (c, uv))
    else:
        lines.append('来源：这几天没有任何带 utm 的访问（文章外链可能还没起作用）。')

    if regs:
        lines.append('')
        lines.append('新注册的人：')
        for d, em in regs:
            lines.append('  %s  %s' % (d, em))
    return '\n'.join(lines)


def main(argv):
    if '--today' in argv:
        days, label = 1, '今天'
    elif '--days' in argv:
        i = argv.index('--days')
        days = int(argv[i + 1])
        label = '近 %d 天' % days
    elif '--week' in argv:
        days, label = 7, '近 7 天'
    else:
        days, label = 1, '昨天'

    # 必须用普通连接 + sudo 跑：库是 WAL 模式，只读 URI 打不开（会报
    # "attempt to write a readonly database"，因为它需要读 -wal 并建 -shm）。
    # 本脚本只跑 SELECT，不写任何东西。
    conn = sqlite3.connect(DB, timeout=5)
    try:
        # --today 单独走，因为 render 默认取「昨天」
        if label == '今天':
            s = day_stats(conn, date.today())
            print('煋鉴漏斗 · 今天（截至 %s）' % datetime.now().strftime('%H:%M'))
            print('')
            print('真人 %d 人 / 到 /try %d 人 / 试扫 %d 人 / 新注册 %d 人 / 新付费 %d 笔'
                  % (s['uv_real'], s['try_page'], s['try_submit'], s['reg'], s['paid_n']))
            if s['uv_machine']:
                print('（另有 %d 个机器访问已剔除）' % s['uv_machine'])
            if s['sources']:
                print('来源：' + '，'.join('%s %d 人' % (c, n) for c, _, n in s['sources']))
            if s['reg']:
                print('新注册：' + '，'.join(s['new_comers']))
                print('扫单：%d 单' % s['scans'])
            if s['paid_amt']:
                print('付费金额：%.0f 元' % s['paid_amt'])
            if s['uv_real'] == 0:
                print('今天还没有真人到站。')
            return 0
        print(render(conn, days, label))
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    sys.exit(main(sys.argv))
