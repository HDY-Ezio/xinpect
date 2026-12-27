#!/usr/bin/env python3
"""
煋鉴关键业务链路监控（服务器端独立版）
检查3条关键链路 + 前端错误聚合
异常时发送邮件告警，全部正常静默。
"""

import json
import os
import smtplib
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from email.mime.text import MIMEText

# 配置
DB_PATH = '/opt/xinpect-website/xinpect.db'
STATE_FILE = '/opt/xinpect-website/critical_path_state.json'
ADMIN_EMAIL = 'hdyabcd@163.com'

# 凭据只从仓库外读（2026-11-23）：授权码原先写死在这里，随代码进了公开仓库。
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'monitoring'))
from secrets_env import load as _load_secrets  # noqa: E402

_SECRETS = _load_secrets()
SMTP_SERVER = _SECRETS.get('SMTP_HOST') or 'smtp.163.com'
SMTP_PORT = int(_SECRETS.get('SMTP_PORT') or 465)
SMTP_USER = _SECRETS.get('SMTP_USER', '')
SMTP_PASS = _SECRETS.get('SMTP_PASSWORD', '')
# 2026-12-18：告警暂停开关——改代码期间只压「自检类」告警邮件，真故障照发（见 monitoring/alert_pause.py）
from alert_pause import read_pause as _read_alert_pause  # noqa: E402

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {'last_check_time': '', 'pending': [], 'last_digest_at': ''}

def save_state(state):
    with open(STATE_FILE, 'w') as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def _log(msg):
    """所有日志都带时间戳。

    以前每行只有内容没有时间：2026-11-14 那条 11:30 的告警，事后想确认
    「到底几点响的、邮件几点发出去的」，只能翻系统日志拼。一行时间戳就够的事。
    """
    print('%s %s' % (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), msg), flush=True)


def send_alert(subject, body):
    """发送一封告警/汇总邮件。成功返回 True，失败返回 False（失败时调用方保留 pending 重试）。"""
    try:
        msg = MIMEText(body, 'plain', 'utf-8')
        msg['Subject'] = subject
        msg['From'] = SMTP_USER
        msg['To'] = ADMIN_EMAIL
        if not SMTP_USER or not SMTP_PASS:
            _log('[ALERT-SKIP] 凭据未配置，告警邮件未发送: ' + subject)
            return False

        with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=30) as server:  # 2026-10-23 修复：加超时防SMTP挂死
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        _log(f'[SENT] {subject}')
        return True
    except Exception as e:
        _log(f'[ERROR] 发送告警邮件失败: {e}')
        return False

def check_systemd_service(service_name):
    """检查 systemd 服务状态"""
    try:
        result = subprocess.run(
            ['systemctl', 'is-active', service_name],
            capture_output=True, text=True, timeout=5
        )
        return result.stdout.strip()
    except Exception:
        return 'unknown'

def check_port(port):
    """检查端口是否监听"""
    try:
        result = subprocess.run(
            ['ss', '-tlnp'],
            capture_output=True, text=True, timeout=5
        )
        return f':{port} ' in result.stdout
    except Exception:
        return False

def check_http(url, timeout=5):
    """检查 HTTP 端点"""
    try:
        result = subprocess.run(
            ['curl', '-s', '-o', '/dev/null', '-w', '%{http_code}', '--max-time', str(timeout), url],
            capture_output=True, text=True, timeout=timeout+2
        )
        return result.stdout.strip()
    except Exception:
        return '000'


# 官网健康检查的耐心（秒）。必须「健康接口自己的预算 + 余量」之后才放弃：
# 健康接口内部探引擎最多 1.2 秒，页面本身几十毫秒，10 秒足够拿到真实答案。
# 2026-11-14 11:30 与 11:45 两次 P0 误报就是耐心给少了：健康接口探引擎花 5 秒，
# 这里 curl 也只等 5 秒，两边同时到期 → 报「官网挂了 HTTP 000」，
# 而同一秒官网的新日志里每个页面都是 200。
WEBSITE_HEALTH_TIMEOUT = 10
WEBSITE_HEALTH_RETRY_TIMEOUT = 20


def check_http_detailed(url, first_timeout=WEBSITE_HEALTH_TIMEOUT,
                        retry_timeout=WEBSITE_HEALTH_RETRY_TIMEOUT):
    """探测端点，返回每次尝试的 {code, elapsed, body}；000 必须再探一次。

    000 不等于「网站挂了」——curl 超时、连不上，返回的都是 000。
    这两种情况只能靠再探一次分开：真挂了两枪都打不响，只是慢第二枪就过了。
    只探一次就把「忙」写成「死」，正是误报的来源。
    """
    attempts = []
    for budget in (first_timeout, retry_timeout):
        t0 = time.time()
        body, code = '', '000'
        try:
            r = subprocess.run(
                ['curl', '-s', '-w', '\n%{http_code}', '--max-time', str(budget), url],
                capture_output=True, text=True, timeout=budget + 2
            )
            raw = (r.stdout or '').rstrip('\n')
            body, _, tail = raw.rpartition('\n')
            code = tail.strip() or '000'
        except Exception:
            pass
        attempts.append({'code': code, 'elapsed': round(time.time() - t0, 2), 'body': body})
        if code != '000':
            break
    return attempts


def describe_health(attempts, label='官网'):
    """把探测结果翻译成一句能照着干活的话。"""
    last = attempts[-1]
    if last['code'] == '000':
        spent = ' / '.join('%ss' % a['elapsed'] for a in attempts)
        return '%s连续 %d 次打不通（各等 %s，不是慢，是没响应）' % (
            label, len(attempts), spent)
    detail = ''
    try:
        data = json.loads(last['body'])
        bits = []
        if data.get('status'):
            bits.append('status=%s' % data['status'])
        scanner = data.get('scanner') or {}
        if scanner.get('status'):
            bits.append('引擎=%s' % scanner['status'])
        bits.append('在途任务=%s' % data.get('active_scans', 0))
        detail = '（%s，耗时 %ss）' % ('，'.join(bits), last['elapsed'])
    except (ValueError, TypeError):
        # 503/502 时有些中间层返回的是 HTML 或纯文本，JSON 解析不出来。
        # 这时候必须把 body 前 120 字带上——否则告警只说「HTTP 503」，
        # 值班的人还得登机器再复现一遍才知道是谁在拒绝。
        raw = (last.get('body') or '').strip().replace('\n', ' ')
        if raw:
            detail = '（响应体前 120 字：%s）' % raw[:120]
    return '%s HTTP %s%s' % (label, last['code'], detail)


def check_http_json(url, timeout=5):
    """检查 HTTP 端点并返回解析后的 JSON（异常返回 None）"""
    try:
        result = subprocess.run(
            ['curl', '-s', '--max-time', str(timeout), url],
            capture_output=True, text=True, timeout=timeout+2
        )
        return json.loads(result.stdout)
    except Exception:
        return None

def check_db_query(query, expected_value=None):
    """执行数据库查询"""
    try:
        db = sqlite3.connect(DB_PATH, timeout=5)
        cursor = db.execute(query)
        result = cursor.fetchone()
        db.close()
        if expected_value is not None:
            return result[0] == expected_value if result else False
        return result[0] if result else None
    except Exception as e:
        _log(f'[DB ERROR] {query[:50]}... : {e}')
        return None

# ── 外网可用性（用户视角，2026-12-18）────────────────────────────────────
# 上面的健康检查全走 127.0.0.1：nginx 挂了、证书过期、域名接错时本机探针全绿，
# 用户却打不开页面 —— 这类「用户没法用、我还不知道」必须由外网真连一次兜住。
# 服务器本机 DNS 解析不到自家域名，用公网 IP + SNI 直连（等同 curl --resolve）。
PUBLIC_HOST = 'xinpect.xingwangzhineng.com'
PUBLIC_IP = '154.8.211.17'
PUBLIC_PORT = 443
PUBLIC_CERT_WARN_DAYS = 14


def probe_public_site(host=PUBLIC_HOST, ip=PUBLIC_IP, port=PUBLIC_PORT,
                      timeout=8, now=None):
    """HTTPS 直连公网入口（校验证书 + 看首页是否 200）。只探测，不下结论。"""
    import socket
    import ssl
    now = time.time() if now is None else now
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((ip, port), timeout=timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                cert = tls.getpeercert() or {}
                days = None
                if cert.get('notAfter'):
                    days = int((ssl.cert_time_to_seconds(cert['notAfter']) - now) // 86400)
                req = 'HEAD / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n' % host
                tls.sendall(req.encode('ascii'))
                first = tls.recv(256).decode('latin-1', 'ignore').split('\r\n')[0]
                parts = first.split(' ')
                code = parts[1] if len(parts) >= 2 else ''
                if code == '200':
                    return {'ok': True, 'http': code, 'cert_days': days, 'error': ''}
                return {'ok': False, 'http': code, 'cert_days': days,
                        'error': '首页返回非 200: %s' % (first[:80] or '空响应')}
    except Exception as e:
        return {'ok': False, 'http': '', 'cert_days': None,
                'error': '%s: %s' % (type(e).__name__, str(e)[:80])}


def public_site_alerts(probe, warn_days=PUBLIC_CERT_WARN_DAYS):
    """把外网探测结果翻成告警（空 = 正常）。纯函数，便于离线测。"""
    out = []
    if not probe or not probe.get('ok'):
        out.append('外网官网不可用（用户打不开）: %s' % (
            (probe or {}).get('error') or 'HTTP %s' % (probe or {}).get('http')))
        return out
    days = probe.get('cert_days')
    if days is not None and days < warn_days:
        out.append('外网官网 HTTPS 证书 %d 天后过期（%s）' % (
            days, '已过期' if days < 0 else '尽快续签'))
    return out


# ── 告警汇总（2026-12-18 初版 / 2026-12-21 改为只在有变化时发）───────────────
# 检查仍然 15 分钟一轮；把多轮结果合并成一封汇总。
# 起因一（12-18）：should_alert 的 10 分钟去重比 15 分钟检查间隔还短，每轮都
# 当成新告警，一条长期异常一天 96 封。
# 起因二（12-21）：改成「一小时最多一封」后，同一条长期没恢复的告警仍每小时
# 复读一遍 —— 12-20 19:45 起一条挂了 25 小时的全站自检失败把邮箱刷了 25 封。
# 现在按「状态变化」发：新增告警、恢复各发一封（一小时地板防抖）；同一项一直
# 没恢复只按低频提醒 —— P0 每 6 小时、其余每 24 小时一次。
DIGEST_MIN_INTERVAL_SECONDS = 3600
REMIND_P0_SECONDS = 6 * 3600
REMIND_DEFAULT_SECONDS = 24 * 3600
_LEVEL_KEYS_P0 = ('服务异常', '端口', '健康检查失败', '数据库', '支付', '积分', '扫描引擎', '门房', '外网官网')
_LEVEL_KEYS_P2 = ('前端', '路由', '备份')
# 改代码期间「必然红」的自检类告警前缀：暂停只压这一类；
# 其余（服务/端口/健康/支付/数据库/备份/外网）都是影响用户使用的真故障，暂停也照发。
_DEVEL_ALERT_PREFIXES = ('全站自检',)


def _alert_key(text):
    """同一条告警的判断依据：取首行（明细行会随轮次变化，不参与判重）。"""
    lines = [ln.strip() for ln in (text or '').splitlines() if ln.strip()]
    return (lines[0] if lines else '')[:120]


def _alert_kind(text):
    """'devel' = 自检类噪声（改代码期间必然红，暂停时压住）；'fault' = 真故障（永不压）。"""
    if _alert_key(text).startswith(_DEVEL_ALERT_PREFIXES):
        return 'devel'
    return 'fault'


def _alert_level(text):
    """告警分级：服务不可用/端口/健康/数据库/支付/积分=P0；前端路由/备份=P2；其余=P1。"""
    t = text or ''
    if any(k in t for k in _LEVEL_KEYS_P0):
        return 'P0'
    if any(k in t for k in _LEVEL_KEYS_P2):
        return 'P2'
    return 'P1'


def _parse_dt(s):
    if not s:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S'):
        try:
            return datetime.strptime(s, fmt)
        except (ValueError, TypeError):
            continue
    return None


def collect_pending(state, alerts, now):
    """把本轮检查结果并入待发队列，返回新的 pending 列表。

    - 同一条告警（按首行判）多轮出现只占一项，count 记出现次数；
    - 本轮没再出现的标 active=False（期间已恢复），汇总里如实写；
    - 从没通知过、自己就好了的项直接丢弃（没发过信，不用发恢复信）；
    - 只入队不发信，发不发由 digest_due 说。通知过的项发完信仍留在队列里
      （带 notified_at），用来算提醒间隔，不能发完就忘。
    """
    by_key = {p['key']: p for p in (state.get('pending') or []) if p.get('key')}
    now_s = now.strftime('%Y-%m-%d %H:%M:%S')
    seen = set()
    for a in alerts or []:
        k = _alert_key(a)
        seen.add(k)
        p = by_key.get(k)
        if p:
            p['text'] = a
            p['last_seen'] = now_s
            p['count'] = int(p.get('count') or 1) + 1
            p['active'] = True
            p['resolved_at'] = ''
        else:
            by_key[k] = {
                'key': k, 'text': a, 'level': _alert_level(a),
                'kind': _alert_kind(a),
                'first_seen': now_s, 'last_seen': now_s, 'count': 1,
                'active': True, 'resolved_at': '', 'notified_at': '',
            }
    for k, p in by_key.items():
        if k not in seen and p.get('active', True):
            p['active'] = False
            p['resolved_at'] = now_s
    for p in by_key.values():
        p['level'] = _alert_level(p.get('text', ''))
        p['kind'] = _alert_kind(p.get('text', ''))
    # 从未通知过就已恢复的项静默丢弃，避免越攒越多
    return [p for p in by_key.values()
            if p.get('active', True) or p.get('notified_at')]


def _remind_seconds(p):
    return REMIND_P0_SECONDS if p.get('level') == 'P0' else REMIND_DEFAULT_SECONDS


def _needs_mail(pending, now):
    """这批待发项里有没有『该发信』的变化：新告警 / 已恢复 / 到点提醒。"""
    for p in pending or []:
        active = p.get('active', True)
        notified = _parse_dt(p.get('notified_at'))
        if active:
            if notified is None:
                return True
            if (now - notified).total_seconds() >= _remind_seconds(p):
                return True
        elif notified is not None:
            return True
    return False


def digest_due(state, now, pending=None):
    """现在该不该发一封汇总。

    两个条件同时成立才发：
    1) 这批项里有变化 —— 新告警（没通知过）、已恢复（通知过现在没了）、
       或同一项持续没恢复但到了提醒间隔（P0 6 小时、其余 24 小时）；
    2) 距上一封满 1 小时（地板，防抖动时连发）。
    没有待发项则永远不发。
    """
    items = state.get('pending') if pending is None else pending
    if not items:
        return False
    if not _needs_mail(items, now):
        return False
    last = _parse_dt(state.get('last_digest_at'))
    if last is None:
        return True
    return (now - last).total_seconds() >= DIGEST_MIN_INTERVAL_SECONDS


def build_digest(pending, now, paused=False):
    """拼一封汇总邮件的 (subject, body)。只拼装，不发信。

    paused=True：暂停期间专发「真故障」的汇总，标题与正文都标明
    「自检类告警仍压着」，避免被当成全部告警都已恢复。
    """
    active = [p for p in pending if p.get('active')]
    resolved = [p for p in pending if not p.get('active')]
    p0 = sum(1 for p in active if p.get('level') == 'P0')
    tag = '[煋鉴真故障·暂停中]' if paused else '[煋鉴告警汇总]'
    if active:
        subject = '%s %d 项未恢复' % (tag, len(active))
        subject += '（含 P0 %d 项）' % p0 if p0 else '（最高 %s）' % (
            'P1' if any(p.get('level') == 'P1' for p in active) else 'P2')
    else:
        subject = '%s 期间真故障均已恢复' % tag

    body = '煋鉴关键链路监控 · 告警汇总\n\n'
    body += '汇总时间: %s\n' % now.strftime('%Y-%m-%d %H:%M:%S')
    if paused:
        body += '注意: 开发自检类告警暂停中（不影响用户使用的通知暂压着，恢复后汇总）；本封只含影响用户使用的真故障。\n'
    body += '\n'

    def _item(p, idx):
        lines = (p.get('text') or '').strip().splitlines() or ['']
        s = '%d. [%s] %s\n' % (idx, p.get('level', 'P1'), lines[0])
        s += '   首次 %s / 最近 %s / 本时段出现 %d 次\n' % (
            p.get('first_seen', ''), p.get('last_seen', ''), int(p.get('count') or 1))
        for ln in lines[1:]:
            s += '   ' + ln.strip() + '\n'
        return s

    idx = 0
    if active:
        body += '一、仍未恢复（%d 项）\n' % len(active)
        for p in active:
            idx += 1
            body += _item(p, idx) + '\n'
    if resolved:
        body += '二、期间已恢复（%d 项）\n' % len(resolved)
        for p in resolved:
            idx += 1
            body += _item(p, idx) + '\n'
    body += '\n（新增/恢复会马上汇总；同一项一直没恢复时 P0 每 6 小时、其余每 24 小时提醒一次）\n'
    return subject, body


def flush_digest(state, now, sender=None, only_kind=None):
    """到点就发一封汇总（only_kind 时只发该种类、其余留在队列）。

    返回 'empty'（无可发）/ 'wait'（没到发信时机）/ 'failed'（发送失败）/
    'sent'（已发）。发送失败不动 notified_at、不动队列、不更新 last_digest_at，
    下一轮会重试 —— 不能因为 SMTP 抽风把告警丢掉。

    发成功后：本次汇总里「已恢复」的项出队；仍没恢复的项留在队列里并记下
    notified_at，下次只有到提醒间隔才会再提，不会每轮当新告警重发。
    """
    sender = sender or send_alert
    all_pending = state.get('pending') or []
    pending = ([p for p in all_pending if p.get('kind') == only_kind]
               if only_kind else all_pending)
    if not pending:
        return 'empty'
    if not digest_due(state, now, pending):
        return 'wait'
    subject, body = build_digest(pending, now, paused=bool(only_kind))
    if not sender(subject, body):
        return 'failed'
    now_s = now.strftime('%Y-%m-%d %H:%M:%S')
    for p in pending:
        p['notified_at'] = now_s
    if only_kind:
        state['pending'] = [
            p for p in all_pending
            if p.get('kind') != only_kind or p.get('active', True)]
    else:
        state['pending'] = [p for p in all_pending if p.get('active', True)]
    state['last_digest_at'] = now_s
    return 'sent'


def digest_gate(state, now, pause_info=None, sender=None):
    """暂停期间只压自检类告警；影响用户使用的真故障照常发。

    - 暂停中 + 队列里没有真故障：返回 'paused'（队列照攒，恢复后汇总）
    - 暂停中 + 有真故障：只把 fault 项发一封（devel 留队），受同一套
      变化/提醒间隔与一小时地板约束（不是每小时复读）
    - 未暂停：原样 flush_digest 全部
    pause_info 传 read_pause() 的 info（暂停中才有值）。
    """
    if pause_info:
        has_fault = any(p.get('kind') == 'fault' for p in (state.get('pending') or []))
        if not has_fault:
            return 'paused'
        r = flush_digest(state, now, sender=sender, only_kind='fault')
        return 'paused' if r == 'empty' else r
    return flush_digest(state, now, sender=sender)



def should_run_daily(state, key, min_interval_hours=20):
    """按天执行的重检查（PRAGMA integrity_check 这类）。

    2026-12-27：完整性检查原来是每 15 分钟一次全库 PRAGMA。生产库 4GB+ 时
    一次要几十秒，占满磁盘 IO，正好和扫描器抢资源——监控自己成了故障源。
    改成每天一次：上次跑完不足 min_interval_hours 就跳过，跑完把时间写回 state。
    """
    last = (state.get('last_daily') or {}).get(key)
    if last:
        try:
            if (datetime.now() - datetime.fromisoformat(last)).total_seconds() \
                    < min_interval_hours * 3600:
                return False
        except Exception:
            pass
    return True


def mark_daily_done(state, key):
    state.setdefault('last_daily', {})[key] = datetime.now().isoformat()

QA_RESULT_FILE = '/opt/xinpect-website/tests/reports/last_result.json'
QA_RESULT_MAX_AGE = 8 * 3600
QA_LOG_FILE = '/opt/xinpect-website/tests/reports/extended_tests.log'
QA_LOG_WINDOW_BYTES = 8 * 1024 * 1024
# 每轮套件开头往 extended_tests.log 打的一条轮次分隔（scripts/run_qa_suite.sh 写）
QA_RUN_BEGIN_MARK = '===== QA RUN BEGIN '
# 只取判红行；自检的坏例输出带 [自检] 前缀，那些是「坏例生效」的证据，不算失败。
QA_DETAIL_LINES = 12
QA_DETAIL_MARKERS = ('❌', 'FAIL:', 'FAILED ', 'AssertionError', '判据失守')


def qa_failure_detail(bad_segments, log_path=QA_LOG_FILE, limit=QA_DETAIL_LINES):
    """从 QA 日志「本轮」部分抓判红行，附进告警正文。抓不到就返回空串，不编。

    只做搬运：判红的是守卫，这里不重新判断对错。
    自检的坏例输出带 [自检] 前缀 —— 那是「坏例生效」的证据，不是失败，跳过。

    只认最后一轮：套件每轮开头写一条 QA_RUN_BEGIN 标记。旧写法抓尾部 2MB，
    跨了前几轮，前几轮早就修掉的判红行仍被搬进告警正文（12-21 告警里
    冒出三天前的 UI 门禁报错），读的人只能当成狼来了。
    """
    try:
        sz = os.path.getsize(log_path)
        with open(log_path, 'rb') as f:
            if sz > QA_LOG_WINDOW_BYTES:
                f.seek(sz - QA_LOG_WINDOW_BYTES)
            text = f.read().decode('utf-8', 'ignore')
    except Exception:
        return ''
    idx = text.rfind(QA_RUN_BEGIN_MARK)
    if idx == -1:
        return ''
    nl = text.find('\n', idx)
    text = text[nl + 1:] if nl != -1 else ''
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith('[自检]'):
            continue
        # 坏例生效行不是失败：自检造坏成功时打的就是
        #   ok  判红：预算用完不再拦  →  AssertionError: FAIL: ...
        # 抓进来等于把「我造坏成功了」当成「出事了」报出去。
        if s[:2] in ('ok', 'OK') and '判红' in s:
            continue
        if '→  AssertionError' in s or '→ AssertionError' in s:
            continue
        if any(m in s for m in QA_DETAIL_MARKERS):
            out.append('    · ' + s[:200])
    if not out:
        return ''
    # 日志尾部 2MB 跨了最近两三轮 QA，同一句失败会重复出现。
    # 去重但保留最后一次出现的顺序 —— 重复的条目会让读的人以为问题有两份。
    seen = set()
    uniq = []
    for line in reversed(out):
        key = line[6:].strip()
        if key in seen:
            continue
        seen.add(key)
        uniq.append(line)
    out = list(reversed(uniq))
    tail = out[-limit:]
    more = len(out) - len(tail)
    body = '\n'.join(tail)
    if more > 0:
        body += '\n    …还有 %d 条' % more
    return body


def check_selfcheck_result(path=QA_RESULT_FILE, now=None):
    """全站自检的最近结论。返回告警清单（空 = 正常）。

    为什么算「关键链路」：自检里挂的是付费履约、切片并发、续费累加、退款回写
    这些真会亏钱或坑客户的东西。红着没人看，等于没检查。
    """
    now = time.time() if now is None else now
    try:
        if not os.path.exists(path):
            return ['全站自检从没留下结论（last_result.json 不存在）']
        with open(path) as f:
            d = json.load(f)
        age = now - float(d.get('epoch') or os.path.getmtime(path))
        if age > QA_RESULT_MAX_AGE:
            return ['全站自检已 %.1f 小时没有新结论（应每 6 小时一次）' % (age / 3600)]
        if not d.get('ok'):
            bad = sorted(k for k, v in (d.get('rc') or {}).items() if v)
            head = '全站自检失败：%s' % ('、'.join(bad) + ' 段不通过' if bad else '原因未知')
            detail = qa_failure_detail(bad)
            if detail:
                return [head + '\n' + detail]
            return [head + '\n（明细抓不到，请看 tests/reports/extended_tests.log 尾部）']
        return []
    except Exception as e:
        return ['全站自检结论读不出来（%s）' % str(e)[:60]]


COS_BACKUP_RECORD = '/opt/xinpect-website/tests/reports/last_cos_backup.json'
RESTORE_RECORD = '/opt/xinpect-website/tests/reports/last_restore_check.json'
COS_BACKUP_MAX_AGE = 26 * 3600
RESTORE_MAX_AGE = 8 * 24 * 3600


def check_offsite_backup(backup_record=COS_BACKUP_RECORD,
                         restore_record=RESTORE_RECORD, now=None):
    """云上那份备份还在不在、能不能还原。返回告警清单（空 = 正常）。

    这里只看本机记录，不发网络请求 —— 监控每 15 分钟一次，不该被外网抖动拖住。
    真的「云上还在不在」由 QA 守卫每天几次去问云（tests/test_offsite_backup.py）。
    """
    now = time.time() if now is None else now
    out = []

    try:
        if not os.path.exists(backup_record):
            out.append('云上备份从没成功过（没有上传记录）')
        else:
            with open(backup_record) as f:
                d = json.load(f)
            age = now - float(d.get('epoch') or 0)
            if age > COS_BACKUP_MAX_AGE:
                out.append('云上备份已 %.1f 小时没更新（应每天一次）' % (age / 3600))
            local = d.get('local_file') or ''
            if not local or not os.path.exists(local):
                out.append('云上备份对应的本地文件不见了: %s' % local)
            elif os.path.getsize(local) != d.get('size'):
                out.append('云上备份记录的大小与本地文件对不上')
    except Exception as e:
        out.append('云上备份记录读不出来（%s）' % str(e)[:60])

    try:
        if not os.path.exists(restore_record):
            out.append('云上备份还没做过恢复演练（无法证明能还原）')
        else:
            with open(restore_record) as f:
                d = json.load(f)
            age = now - float(d.get('epoch') or 0)
            if age > RESTORE_MAX_AGE:
                out.append('云上备份已 %.1f 天没做恢复演练（应每周一次）' % (age / 86400))
            elif not d.get('ok'):
                out.append('上次云上恢复演练没通过: %s' % '；'.join(d.get('detail') or [])[:120])
    except Exception as e:
        out.append('恢复演练记录读不出来（%s）' % str(e)[:60])

    return out


def main():
    state = load_state()
    alerts = []
    
    # 1. 扫描链路（绿版 8620 + 蓝版 8622，两个通道都要盯）
    scanner_status = check_systemd_service('xinpect-scanner-green.service')
    port_8620_ok = check_port(8620)
    scanner_attempts = check_http_detailed('http://127.0.0.1:8620/health')
    scan_errors = check_db_query(
        "SELECT COUNT(*) FROM error_logs WHERE method='REPORT' AND error_type LIKE '%scan%' AND timestamp >= datetime('now', '-30 minutes')"
    ) or 0

    if scanner_status != 'active':
        alerts.append(f'扫描引擎服务异常: {scanner_status}')
    if not port_8620_ok:
        alerts.append('扫描引擎端口 8620 未监听')
    # 2026-12-27：原来这里写着 `not in ['200','000']`，把 000 当成「没有该端点」
    # 直接放过。可 000 恰恰是 curl 超时/连不上的返回值——引擎死了反而不告警。
    # 现在 000 与其它非 200 一样算故障，且必须带第二次探测的结论。
    if scanner_attempts[-1]['code'] != '200':
        alerts.append('扫描引擎健康检查失败: '
                      + describe_health(scanner_attempts, '扫描引擎'))
    if scan_errors > 0:
        alerts.append(f'扫描相关错误: {scan_errors} 条（5分钟内）')

    # 1b. 蓝版扫描器（8622）。此前完全不覆盖：蓝版挂着时发布门禁/基准跑批
    # 会静默失败，值班看监控却是全绿。
    scanner_blue_status = check_systemd_service('xinpect-scanner-blue.service')
    port_8622_ok = check_port(8622)
    scanner_blue_attempts = check_http_detailed('http://127.0.0.1:8622/health')
    if scanner_blue_status != 'active':
        alerts.append(f'蓝版扫描器服务异常: {scanner_blue_status}')
    if not port_8622_ok:
        alerts.append('蓝版扫描器端口 8622 未监听')
    if scanner_blue_attempts[-1]['code'] != '200':
        alerts.append('蓝版扫描器健康检查失败: '
                      + describe_health(scanner_blue_attempts, '蓝版扫描器'))
    
    # 2. 付费链路
    website_status = check_systemd_service('xinpect-website.service')
    # 2026-12-06：改用 /health/live（只判官网自己活着，恒 200）。
    # 原来调 /health，它会探下游扫描器 —— 扫描器一忙官网就 503，巡检记「官网挂了」。
    # 实测 245 次 /health 503 就是这么来的（每 6 小时 1 次，正是巡检频率）。
    # 扫描器状态第 285-298 行已经单独查过（systemd + 端口 + /health），这里不重复探。
    website_attempts = check_http_detailed('http://127.0.0.1:8621/health/live')
    website_health = website_attempts[-1]['code']
    pay_errors = check_db_query(
        "SELECT COUNT(*) FROM error_logs WHERE method='REPORT' AND (error_type LIKE '%pay%' OR error_type LIKE '%credit%' OR endpoint LIKE '%pay%') AND timestamp >= datetime('now', '-30 minutes')"
    ) or 0
    
    if website_status != 'active':
        alerts.append(f'官网服务异常: {website_status}')
    if website_health != '200':
        alerts.append('官网健康检查失败: ' + describe_health(website_attempts))
    if pay_errors > 0:
        alerts.append(f'支付相关错误: {pay_errors} 条（5分钟内）')
    
    # 3. 积分链路
    credits_ok = check_db_query('SELECT 1 FROM user_credits LIMIT 1', 1)
    credit_errors = check_db_query(
        "SELECT COUNT(*) FROM error_logs WHERE method='REPORT' AND (error_type LIKE '%credit%' OR error_type LIKE '%transaction%') AND timestamp >= datetime('now', '-30 minutes')"
    ) or 0
    
    if not credits_ok:
        alerts.append('积分系统数据库异常')
    if credit_errors > 0:
        alerts.append(f'积分相关错误: {credit_errors} 条（5分钟内）')
    
    # 4. 前端错误聚合
    try:
        db = sqlite3.connect(DB_PATH, timeout=5)
        # click_no_response是启发式检测误报率高，阈值提高到5
        cursor = db.execute(
            """SELECT endpoint, error_type, COUNT(*) as cnt FROM error_logs 
               WHERE method='REPORT' AND timestamp >= datetime('now', '-30 minutes')
               GROUP BY endpoint, error_type
               HAVING (error_type = 'click_no_response' AND COUNT(*) >= 5)
                   OR (error_type != 'click_no_response' AND COUNT(*) >= 2)"""
        )
        frontend_errors = cursor.fetchall()
        db.close()
        
        for endpoint, error_type, count in frontend_errors:
            alerts.append(f'🔥 前端错误聚合: {endpoint} ({error_type}) x{count}')
    except Exception as e:
        _log(f'[ERROR] 查询前端错误聚合失败: {e}')
    
    # 5. 前端路由主动健康检查
    try:
        import urllib.request
        critical_routes = [
            ("/", "首页"),
            ("/pricing", "定价页"),
            ("/login", "登录页"),
        ]
        for path, name in critical_routes:
            try:
                req = urllib.request.Request(f"http://127.0.0.1:8621{path}", method="GET")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status != 200:
                        alerts.append(f"前端路由异常: {name}({path}) HTTP {resp.status}")
            except urllib.error.HTTPError as e:
                if e.code >= 500:
                    alerts.append(f"前端路由错误: {name}({path}) HTTP {e.code}")
            except Exception as e:
                alerts.append(f"前端路由不可达: {name}({path}) {str(e)[:60]}")
    except Exception as e:
        _log(f"[ERROR] 前端路由检查失败: {e}")
    
    # 6. 数据库完整性检查（每日一次）
    # 每 15 分钟跑一次 PRAGMA integrity_check 会把 4GB 库的磁盘 IO 打满，
    # 与扫描器互相拖慢；这里按天节流，状态存在 last_daily.integrity_check。
    if should_run_daily(state, 'integrity_check'):
        try:
            db = sqlite3.connect(DB_PATH, timeout=5)
            result = db.execute("PRAGMA integrity_check").fetchone()
            db.close()
            mark_daily_done(state, 'integrity_check')
            if result[0] != 'ok':
                alerts.append(f'⚠️ 数据库完整性异常: {result[0]}')
        except Exception as e:
            alerts.append(f'⚠️ 数据库连接失败: {str(e)[:80]}')
    else:
        _log('[SKIP] 完整性检查今日已做过')
    
    # 7. 备份有效性检查（每天检查一次最新备份是否存在且非空）
    import glob as glob_mod
    try:
        backup_dir = '/opt/xinpect-website/backups/database'
        backups = sorted(glob_mod.glob(os.path.join(backup_dir, '*.db.gz')))
        if not backups:
            # 也检查直接sql文件
            backups = sorted(glob_mod.glob(os.path.join(backup_dir, '*.db')))
        if backups:
            latest = backups[-1]
            size = os.path.getsize(latest)
            if size < 1000:  # 小于1KB可能是空备份
                alerts.append(f'⚠️ 数据库备份异常: {os.path.basename(latest)} 仅{size}字节')
        else:
            alerts.append('⚠️ 未找到数据库备份文件')
    except Exception as e:
        _log(f'[WARN] 备份检查失败: {e}')
    
    # 8. 门房支付链路（独立于官网，此前监控盲区 → 支付断4天无人发现）
    menfang_status = check_systemd_service('xinpect-pay.service')
    menfang_port_ok = check_port(8765)
    menfang_health = check_http_json('http://127.0.0.1:8765/api/health')
    menfang_pay_health = check_http_json('http://127.0.0.1:8765/api/pay/health')

    if menfang_status != 'active':
        alerts.append(f'门房服务异常: {menfang_status}')
    if not menfang_port_ok:
        alerts.append('门房端口 8765 未监听')
    if menfang_health is None:
        alerts.append('门房健康检查不可达: /api/health')
    elif menfang_health.get('status') != 'ok':
        alerts.append(f"门房健康状态异常: {menfang_health.get('status')}")
    elif not menfang_health.get('wechat_pay_configured'):
        alerts.append('门房微信支付配置失效: wechat_pay_configured=false（私钥/证书异常）')
    if menfang_pay_health is None:
        alerts.append('门房支付模块不可达: /api/pay/health')
    elif menfang_pay_health.get('status') not in ('ok',):
        alerts.append(f"门房支付数据库异常: {menfang_pay_health.get('status')}")

    # 9. 全站自检的最近结论（自检红了没人看，等于没检查）
    alerts.extend(check_selfcheck_result())
    alerts.extend(check_offsite_backup())
    # 10. 外网可用性（用户视角）：本机探针全绿而 nginx/证书/域名出问题时用户打不开
    alerts.extend(public_site_alerts(probe_public_site()))

    # 更新状态；旧 last_alerts 字段已由 pending 队列取代，顺手清掉
    now_dt = datetime.now()
    state.pop('last_alerts', None)
    state['last_check_time'] = now_dt.isoformat()
    pending = collect_pending(state, alerts, now_dt)
    state['pending'] = pending
    paused, pause_info = _read_alert_pause()
    result = digest_gate(state, now_dt, pause_info if paused else None)

    left = state.get('pending') or []
    if result == 'sent':
        if paused:
            _log('[SENT-FAULT] 暂停期间真故障已发（队列另剩 %d 项自检告警压着，恢复后汇总）' % len(left))
        else:
            _log('[DIGEST] 已发汇总（新增/恢复立即，未恢复的按 P0 6h、其余 24h 再提醒）')
    elif result == 'failed':
        _log('[ERROR] 汇总发送失败，保留 %d 项待下轮重试' % len(left))
    elif result == 'paused':
        n_active = sum(1 for p in left if p.get('active'))
        _log('[PAUSED] 告警已暂停（%s，至 %s）：待汇总 %d 项（未恢复 %d），恢复后再发' % (
            pause_info.get('owner') or '-', pause_info.get('expires_at') or '-',
            len(left), n_active))
    elif result == 'wait':
        n_active = sum(1 for p in left if p.get('active'))
        _log('[QUEUE] 待汇总 %d 项（未恢复 %d），无新变化/未到提醒间隔' % (len(left), n_active))
    else:
        _log('[OK] ALL CLEAR - 所有链路正常')

    save_state(state)

if __name__ == '__main__':
    main()
