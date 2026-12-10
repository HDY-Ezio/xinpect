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

# 「一目了然是抓取器」的 vid 子查询。判据与出处见
# modules/visitor_scope.py 的 suspect_vids_sql() / REAL_VISITOR_STRICT：
# 全站只产生过 1 次页面访问、那页不是首页、且没有 referer。
# 2026-12-04 加这一档的起因：当天 20 个「访客」里 14 个是这种形状，
# UA 全是 `iPhone OS 13_2_3`（2019 年的系统），IP 横跨云厂商多个段。
# 这不是优化口径，是「不报一个掺了机器的数」。
#
# 窗口必须是「同一天」：第一版写成 `-1 day` 滚动窗口，跑 --days 7 时子查询
# 只看最近 24 小时，前面几天的 vid 全查不到，于是 7 天报表里只剔掉 1 个，
# 而当天单独跑剔掉 14 个 —— 同一个判据两个数。改成按 date 对齐。
SUSPECT_VID_SUB = (
    "SELECT vid FROM visitor_events WHERE kind='page' AND date(created_at)=? "
    "GROUP BY vid HAVING count(*) <= 1 "
    "AND sum(CASE WHEN path <> '/' AND COALESCE(referer,'')='' THEN 1 ELSE 0 END) = 1"
)


def q(conn, sql, args=()):
    return conn.execute(sql, args).fetchall()


def one(conn, sql, args=()):
    r = conn.execute(sql, args).fetchone()
    return r[0] if r else 0


def day_stats(conn, d):
    """单日四个环节 + 来源拆分。"""
    day = d.isoformat()
    st = {}
    st['uv'] = one(conn, f"""
        SELECT count(DISTINCT vid) FROM visitor_events
        WHERE {REAL_VISITOR} AND kind='page' AND date(created_at)=?""", (day,))

    # 严格口径：剔除「单页 + 无 referer + 非首页」的抓取器。按同一天判。
    st['uv_machine'] = one(conn, f"""
        SELECT count(DISTINCT vid) FROM visitor_events
        WHERE {REAL_VISITOR} AND kind='page' AND date(created_at)=?
          AND vid IN ({SUSPECT_VID_SUB})""", (day, day))
    st['uv_real'] = st['uv'] - st['uv_machine']
    st['try_page'] = one(conn, f"""
        SELECT count(DISTINCT vid) FROM visitor_events
        WHERE {REAL_VISITOR} AND kind='page' AND path='/try' AND date(created_at)=?""", (day,))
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

    # 来源：按 utm_campaign 分，只看真人页面访问
    rows = q(conn, f"""
        SELECT json_extract(detail,'$.utm_campaign') AS c,
               json_extract(detail,'$.utm_source') AS s,
               count(DISTINCT vid) AS uv
        FROM visitor_events
        WHERE {REAL_VISITOR} AND kind='page' AND detail IS NOT NULL
          AND json_extract(detail,'$.utm_campaign') IS NOT NULL
          AND date(created_at)=?
        GROUP BY c, s ORDER BY uv DESC""", (day,))
    st['sources'] = rows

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
        lines.append('（「到站」只算真人。同期另有 %d 个「单页 + 无来源 + 非首页」的抓取器，'
                     '已剔除，判据见 visitor_scope.suspect_vids_sql）' % tot['uv_machine'])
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
                print('（另有 %d 个抓取器已剔除：单页 + 无来源 + 非首页）' % s['uv_machine'])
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
