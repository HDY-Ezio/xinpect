# -*- coding: utf-8 -*-
"""告警汇总频率守卫：同一类异常一小时最多一封，且一封里说清是哪几项。

钉住 2026-12-18 的事：旧 should_alert 的「10 分钟去重」比 15 分钟检查间隔还短，
等于每轮都把同一条持续异常当新告警发一封 —— 一天 96 封，收件箱攒了 2000 多封。

这里只用纯函数验（collect_pending / digest_due / build_digest / flush_digest），
不碰 SMTP、不碰真实 state 文件：
1. 首次发现立刻到点（不压着）
2. 发过一封后 15/30/45 分钟不达点，满 60 分钟才达点（一小时最多一封）
3. 连续 24 小时同一条异常 → 发信次数 = 24，且任意两封间隔 ≥ 3600 秒
4. 同一条告警（首行相同、明细在变）只占一项、count 累加、保留最新明细
5. 本轮没再出现的标「期间已恢复」，不冒充仍存在
6. 没有待发项时永远不发（安静的时候不能制造噪音）
7. 发送失败不清队列，下轮重试（SMTP 抽风不能把告警弄丢）
8. 主题带级别（含 P0 要点出来）
"""
import datetime as dt
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import critical_path_monitor as cpm  # noqa: E402

T0 = dt.datetime(2026, 12, 18, 2, 0, 0)
MIN = dt.timedelta(minutes=1)


def _state():
    return {'last_check_time': '', 'pending': [], 'last_digest_at': ''}


def _run_round(state, alerts, now, sender=None):
    """照 main 的顺序走一轮：入队 -> 到点就发。返回 flush_digest 的结果。"""
    if sender is None:
        sender = lambda s, b: True   # 测试里不碰真 SMTP
    state['pending'] = cpm.collect_pending(state, alerts, now)
    return cpm.flush_digest(state, now, sender=sender)


def test_first_alert_sends_immediately():
    st = _state()
    sent = []
    r = _run_round(st, ['官网服务异常: failed'], T0, sender=lambda s, b: sent.append((s, b)) or True)
    assert r == 'sent', r
    assert len(sent) == 1
    assert sent[0][0].startswith('[煋鉴告警汇总]')
    assert '官网服务异常' in sent[0][1]


def test_after_send_not_due_until_full_hour():
    st = _state()
    _run_round(st, ['扫描引擎端口 8620 未监听'], T0)
    for mins in (15, 30, 45):
        t = T0 + mins * MIN
        r = _run_round(st, ['扫描引擎端口 8620 未监听'], t)
        assert r == 'wait', (mins, r)
    t60 = T0 + 60 * MIN
    r = _run_round(st, ['扫描引擎端口 8620 未监听'], t60)
    assert r == 'sent', r


def test_same_alert_24h_sends_at_most_24():
    st = _state()
    times = []
    now = T0
    for _ in range(96):  # 每 15 分钟一轮，共 24 小时
        r = _run_round(st, ['全站自检失败：cost、repo 段不通过\n    · 明细 a'], now,
                       sender=lambda s, b: times.append(now) or True)
        assert r in ('sent', 'wait'), r
        now += 15 * MIN
    assert 24 <= len(times) <= 25, len(times)
    for a, b in zip(times, times[1:]):
        assert (b - a).total_seconds() >= 3600, (a, b)


def test_same_alert_collapses_counts_and_keeps_latest_detail():
    st = _state()
    st['pending'] = cpm.collect_pending(st, ['全站自检失败：cost 段不通过\n    · 明细 v1'], T0)
    st['pending'] = cpm.collect_pending(st, ['全站自检失败：cost 段不通过\n    · 明细 v2'], T0 + 15 * MIN)
    st['pending'] = cpm.collect_pending(st, ['全站自检失败：cost 段不通过\n    · 明细 v3'], T0 + 30 * MIN)
    assert len(st['pending']) == 1, st['pending']
    p = st['pending'][0]
    assert p['count'] == 3
    assert '明细 v3' in p['text']
    assert p['first_seen'] == '2026-12-18 02:00:00'
    assert p['last_seen'] == '2026-12-18 02:30:00'


def test_two_alerts_one_digest():
    st = _state()
    sent = []
    r = _run_round(st, ['官网服务异常: failed', '磁盘告警: 91% 使用'], T0,
                   sender=lambda s, b: sent.append((s, b)) or True)
    assert r == 'sent'
    assert len(sent) == 1
    body = sent[0][1]
    assert '仍未恢复（2 项）' in body
    assert '官网服务异常' in body and '磁盘告警' in body
    assert '出现 1 次' in body


def test_resolved_is_reported_as_resolved():
    st = _state()
    # 第一轮只有 b 出现前的「已发过一封」状态，避免 T0 就发出去
    st['last_digest_at'] = T0.strftime('%Y-%m-%d %H:%M:%S')
    st['pending'] = cpm.collect_pending(st, ['a 告警', 'b 告警'], T0 + 15 * MIN)
    st['pending'] = cpm.collect_pending(st, ['a 告警'], T0 + 30 * MIN)
    sent = []
    r = cpm.flush_digest(st, T0 + 60 * MIN, sender=lambda s, b: sent.append((s, b)) or True)
    assert r == 'sent', r
    body = sent[0][1]
    active_sec = body.split('二、期间已恢复')[0]
    resolved_sec = body.split('二、期间已恢复')[1]
    assert 'a 告警' in active_sec, body
    assert 'b 告警' in resolved_sec, body
    assert '仍未恢复（1 项）' in body and '期间已恢复（1 项）' in body


def test_quiet_never_sends():
    st = _state()
    for mins in (0, 15, 60, 600):
        assert cpm.digest_due(st, T0 + mins * MIN) is False
        r = _run_round(st, [], T0 + mins * MIN)
        assert r == 'empty', r


def test_failed_send_keeps_queue_and_retries():
    st = _state()
    r = _run_round(st, ['磁盘告警: 91% 使用'], T0, sender=lambda s, b: False)
    assert r == 'failed', r
    assert len(st['pending']) == 1, '发送失败把待发队列清掉了'
    assert st['last_digest_at'] == '', '发送失败不应推进发信时间'
    # 下一轮（15 分钟后）还在队列里，到点可以重试
    r2 = _run_round(st, ['磁盘告警: 91% 使用'], T0 + 15 * MIN,
                    sender=lambda s, b: True)
    assert r2 == 'sent', r2
    assert st['last_digest_at'] == '2026-12-18 02:15:00'


def test_subject_calls_out_p0():
    st = _state()
    st['pending'] = cpm.collect_pending(st, ['官网服务异常: failed', '前端路由异常: /login'], T0)
    subject, _ = cpm.build_digest(st['pending'], T0)
    assert '含 P0 1 项' in subject, subject

    st2 = _state()
    st2['pending'] = cpm.collect_pending(st2, ['前端路由异常: /login'], T0)
    subject2, _ = cpm.build_digest(st2['pending'], T0)
    assert '含 P0' not in subject2 and 'P2' in subject2, subject2


if __name__ == '__main__':
    names = sorted(k for k in dict(globals()) if k.startswith('test_'))
    for n in names:
        globals()[n]()
        print('ok', n)
    print('%d/%d passed' % (len(names), len(names)))
