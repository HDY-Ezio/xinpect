#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""煋鉴日报 —— 每天早上/晚上把「今天有没有真人来」推到老板邮箱。

## 为什么有这个文件（2026-12-04）

老板原话：「我现在就是看不到你的任何的一个反馈……我不知道你到底做了什么事情。」

上一版日报有两个致命问题：
  1. 报的全是「我干了什么」（nginx 访问量、博客篇数），没有一个「人来没来」的数；
  2. 只写在本地日志里，老板收不到。等于没做。

所以这个脚本只有两个职责，多一件都不干：
  1. 调 funnel_report 拿六个数字（到站 / 到try / 试扫 / 注册 / 付费 / 来源）；
  2. 把它塞进一封邮件，发到老板邮箱。发给他的那一刻才算「有反馈」。

## 铁律

- 数字只从 funnel_report 来，不在这里重算，避免两处口径分叉。
- 没动静就写「今天没有真人动作」，不许写「平稳」「正常」「稳步推进」。
- 出异常（报表跑不出来、站点 500）第一行就报警，不要埋在正文里。

## 用法

    python3 daily_digest.py            # 发今天的
    python3 daily_digest.py --dry      # 只打印不发
"""

import os
import smtplib
import ssl
import sys
import urllib.request
from datetime import date, datetime, timedelta
from email.mime.text import MIMEText
from email.utils import formataddr

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import funnel_report as fr  # noqa: E402

SITE = 'https://xinpect.xingwangzhineng.com'
TO = os.environ.get('DIGEST_TO', 'hdyabcd@163.com')


def load_env():
    """读监控那套 SMTP（163）。website.env 的事务通道也备着。

    为什么优先 monitor.env：监控告警走的是 163 直连，历史上一直通；
    website.env 是 exmail，发件域是产品域，日报属于内部通知，不该混进去。
    """
    for p in ('/etc/xinpect/monitor.env', '/etc/xinpect/website.env'):
        if not os.path.exists(p):
            continue
        with open(p, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                v = v.strip().strip('"').strip("'")
                os.environ.setdefault(k.strip(), v)


def site_ok(path, timeout=8):
    try:
        req = urllib.request.Request(SITE + path, headers={'User-Agent': 'xinpect-digest/1.0'})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, len(r.read())
    except Exception as e:
        return 0, str(e)[:80]


def latest_post():
    """取最新一篇：按 front matter 的 date 排，不按文件 mtime。

    踩过的坑（2026-12-04）：按 mtime 排出来是 11-04 那篇 OWASP Benchmark，
    因为 rsync 部署会保文件原时间戳，mtime 跟「哪天写的」不是一回事。
    """
    import glob
    posts = []
    for p in glob.glob('/opt/xinpect-website/content/blog/*.md'):
        title, d = '', ''
        try:
            with open(p, 'r', encoding='utf-8') as f:
                for line in f:
                    if line.startswith('title:'):
                        title = line.split(':', 1)[1].strip().strip('"\'')
                    elif line.startswith('date:'):
                        d = line.split(':', 1)[1].strip().strip('"\'')
                    if title and d:
                        break
        except OSError:
            continue
        posts.append((d, title or os.path.basename(p)))
    if not posts:
        return None, None
    posts.sort()
    return posts[-1][1], posts[-1][0]


def build(conn):
    today = date.today()
    s = fr.day_stats(conn, today)

    # 近 7 天（含今天），让老板看见趋势而不是孤点
    week = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        week.append((d, fr.day_stats(conn, d)))

    # 昨天对比，用来判断今天是不是真的没动
    y = fr.day_stats(conn, today - timedelta(days=1))

    # ---- 第一行结论：只写人的动作 ----
    uv, uv_m = s['uv_real'], s['uv_machine']
    acts = []
    if s['reg']:
        acts.append('新注册 %d 人（%s）' % (s['reg'], '、'.join(s['new_comers'])))
    if s['paid_n']:
        acts.append('新付费 %d 笔 %.0f 元' % (s['paid_n'], s['paid_amt']))
    if s['try_submit']:
        acts.append('%d 个人真的贴了代码试扫' % s['try_submit'])
    if acts:
        headline = '今天有动静：' + '；'.join(acts)
        urgent = bool(s['reg'] or s['paid_n'])
    else:
        if uv and not s['try_page']:
            headline = '今天来了 %d 个真人，一个都没走进 /try。' % uv
        elif uv:
            headline = ('今天来了 %d 个真人，%d 个进了 /try，但没有一个真的贴代码。'
                        % (uv, s['try_page']))
        else:
            headline = '今天没有真人到站。'
        urgent = False

    L = []
    L.append(headline)
    L.append('')
    L.append('【今天 %s】' % today.strftime('%m-%d'))
    L.append('  真人 %d 人 ｜ 到 /try %d 人 ｜ 试扫 %d 人 ｜ 注册 %d 人 ｜ 付费 %d 笔 ｜ 扫单 %d'
             % (uv, s['try_page'], s['try_submit'], s['reg'], s['paid_n'], s['scans']))
    if uv_m:
        L.append('  （另有 %d 个机器访问已剔除：单页零深度 / 同会话多 IP / 秒级连翻。）' % uv_m)
    L.append('  昨天：真人 %d ｜ 到 /try %d ｜ 试扫 %d ｜ 注册 %d'
             % (y['uv_real'], y['try_page'], y['try_submit'], y['reg']))
    L.append('')

    L.append('【近 7 天】')
    L.append('  日期    真人  到/try  试扫  注册  付费')
    for d, w in week:
        L.append('  %s  %4d  %6d  %4d  %4d  %4d'
                 % (d.strftime('%m-%d'), w['uv_real'], w['try_page'], w['try_submit'], w['reg'], w['paid_n']))
    wm = sum(w['uv_machine'] for _, w in week)
    wr = sum(w['uv_real'] for _, w in week)
    L.append('  七天合计真人 %d，另有 %d 个机器访问已剔除。' % (wr, wm))
    L.append('')

    # 来源：文章到底能不能带人，看这里
    src = {}
    for d, w in week:
        for c, _s, uv in w['sources']:
            src[c] = src.get(c, 0) + uv
    if src:
        L.append('【来源（带 utm 的访问）】')
        for c, n in sorted(src.items(), key=lambda x: -x[1]):
            L.append('  %-44s %d 人' % (c, n))
    else:
        L.append('【来源】近 7 天没有任何带 utm 的访问 —— 说明文章里的链接还没人点过。')
    L.append('')

    # 站点状态
    c1, n1 = site_ok('/')
    c2, n2 = site_ok('/try')
    if c1 == 200 and c2 == 200:
        L.append('【站点】正常（首页 %d、/try %d）' % (c1, c2))
    else:
        L.append('【⚠ 站点异常】首页 %s、/try %s —— 现在就查' % (c1, c2))
        urgent = True

    t, d = latest_post()
    if t:
        L.append('【最新一篇】%s（%s）' % (t, d))

    # 冷邮件：发了多少、回了多少。2026-12-04 之前台账只有「发成功没有」，
    # 没有「回没回」—— 发了 19 封，有人回也不知道，等于把信扔进河里。
    try:
        row = conn.execute(
            'SELECT count(*), COALESCE(sum(ok),0), COALESCE(sum(replied),0) '
            'FROM cold_outreach').fetchone()
        if row and row[0]:
            L.append('【冷邮件】一共 %d 个地址、发成功 %d 封、回复 %d 封'
                     % (row[0], row[1], row[2]))
    except Exception:
        pass

    # 报表要能自己证明「没把自己数成客户」。剔了多少条必须写出来，
    # 不能悄悄抹掉 —— 否则下次有人说数字对不上，查无可查。
    try:
        n_int = conn.execute(
            "SELECT count(*) FROM visitor_events WHERE is_internal=1 "
            "AND date(created_at)=? ", (today.isoformat(),)).fetchone()[0]
    except Exception:
        n_int = 0
    L.append('【已剔除自检流量】今天 %d 条（我们的验证脚本、监控、站长本机浏览）' % n_int)

    L.append('')
    L.append('——')
    L.append('这份只报人的动作。数字来自生产库，口径见 funnel_report.py。')

    subject = '煋鉴日报 %s｜%s' % (today.strftime('%m-%d'), headline[:28])
    if urgent:
        subject = '【有活人】' + subject
    return subject, '\n'.join(L)


def send(subject, body):
    load_env()
    host = os.environ.get('SMTP_HOST', 'smtp.163.com')
    port = int(os.environ.get('SMTP_PORT', '465'))
    user = os.environ.get('SMTP_USER', '')
    pwd = os.environ.get('SMTP_PASSWORD', '')
    name = os.environ.get('SMTP_FROM_NAME', '煋鉴')
    if not user or not pwd:
        print('SMTP 没配好，发不出去')
        return 2

    msg = MIMEText(body, 'plain', 'utf-8')
    msg['Subject'] = subject
    msg['From'] = formataddr((name, user))
    msg['To'] = TO
    ctx = ssl.create_default_context()
    with smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) as s:
        s.login(user, pwd)
        s.sendmail(user, [TO], msg.as_string())
    print('已发送 -> %s' % TO)
    return 0


def main(argv):
    import sqlite3
    conn = sqlite3.connect(fr.DB, timeout=5)
    try:
        subject, body = build(conn)
    finally:
        conn.close()
    print(subject)
    print('-' * 50)
    print(body)
    if '--dry' in argv:
        return 0
    return send(subject, body)


if __name__ == '__main__':
    sys.exit(main(sys.argv))
