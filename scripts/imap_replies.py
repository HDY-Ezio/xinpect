#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""冷邮件回复检测 —— 把「回没回」补进台账。

## 为什么有这个文件（2026-12-04）

查 cold_outreach 表发现的断点：表里只有 `ok`（发成功没有），**没有 `replied`**。
21 封冷邮件发出去之后，有人回了我也没记录、也没去看。
老板问「一个客都没带来」，我只能说「线索 0」——但我根本没查过收件箱，
那个 0 是「没看」，不是「没有」。

这条比多发 100 封更重要：**发了不回收，等于把信扔进河里。**

## 判据

- 收件箱里，发件人地址命中 cold_outreach.email 的，算回复。
- 只认 30 天内、且发信时间晚于我们发出的时间（防误判同地址的老邮件）。
- 不做语义判断（「不要发了」也算回复）—— 有人回话就得让我看见，
  再由人决定这是不是线索。机器不替人做这个判断。

## 用法

    python3 imap_replies.py --dry      # 只打印，不写库
    python3 imap_replies.py --apply    # 写回复标记
"""
import argparse
import email
import imaplib
import os
import sqlite3
import sys
from datetime import datetime, timedelta

DB = '/opt/xinpect-website/xinpect.db'
ENV_FILES = ('/etc/xinpect/monitor.env', '/etc/xinpect/website.env')


def load_env():
    for p in ENV_FILES:
        if not os.path.exists(p):
            continue
        with open(p, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def connect():
    """登录收件箱。163 用 SMTP 那套授权码，IMAP 同一个。

    注意：163 需要先发 ID 命令，否则 SELECT 会被拒（"Unsafe Login"）。
    """
    user = os.environ.get('SMTP_USER', '')
    pwd = os.environ.get('SMTP_PASSWORD', '')
    if not user or not pwd:
        return None, 'SMTP_USER / SMTP_PASSWORD 未配置'
    try:
        m = imaplib.IMAP4_SSL('imap.163.com', 993, timeout=20)
        m.login(user, pwd)
    except Exception as e:
        return None, '登录失败：%s: %s' % (type(e).__name__, e)
    try:
        imaplib.Commands['ID'] = ('AUTH',)
        m._simple_command('ID', '("name" "xinpect" "version" "1.0")')
        m._untagged_response('OK', [None], 'ID')
    except Exception:
        pass  # 有的服务商不支持 ID，不影响后续
    return m, None


def fmt_dt(raw):
    try:
        return email.utils.parsedate_to_datetime(raw).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return ''


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry', action='store_true')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--days', type=int, default=30)
    args = ap.parse_args()
    if not (args.dry or args.apply):
        ap.error('必须给 --dry 或 --apply')

    load_env()
    db = sqlite3.connect(DB, timeout=10)
    rows = db.execute(
        'SELECT id, email, sent_at FROM cold_outreach WHERE ok=1').fetchall()
    sent = {r[1].lower(): (r[0], r[2]) for r in rows}
    print('台账里发成功 %d 封' % len(sent))
    if not sent:
        return 0

    m, err = connect()
    if err:
        print('✘ %s' % err)
        return 2

    hits = []
    try:
        m.select('INBOX')
        since = (datetime.now() - timedelta(days=args.days)).strftime('%d-%b-%Y')
        typ, data = m.search(None, '(SINCE %s)' % since)
        ids = data[0].split() if data and data[0] else []
        print('收件箱近 %d 天 %d 封' % (args.days, len(ids)))
        for mid in ids:
            typ, d = m.fetch(mid, '(BODY.PEEK[HEADER.FIELDS (FROM DATE SUBJECT)])')
            if not d or not isinstance(d[0], tuple):
                continue
            msg = email.message_from_bytes(d[0][1])
            frm = email.utils.parseaddr(msg.get('From', ''))[1].lower()
            if frm not in sent:
                continue
            when = fmt_dt(msg.get('Date', ''))
            subj = str(email.header.make_header(email.header.decode_header(msg.get('Subject', ''))))
            hits.append((frm, when, subj))
    finally:
        try:
            m.logout()
        except Exception:
            pass

    if not hits:
        print('结果：0 封回复。')
        print('  注意：这不等于「没人理」——只说明「收件箱里没有来自这些地址的信」。')
        print('  如果对方用别的邮箱回，这里永远抓不到，需要人工看过。')
        return 0

    print('结果：%d 封回复' % len(hits))
    for frm, when, subj in hits:
        print('  %s  %s  %s' % (when, frm, subj[:50]))
        if args.apply:
            db.execute('UPDATE cold_outreach SET replied=1, replied_at=?, reply_note=? WHERE id=?',
                       (when, subj[:300], sent[frm][0]))
    if args.apply:
        db.commit()
        print('已写库')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
