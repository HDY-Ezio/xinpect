# -*- coding: utf-8 -*-
"""告警汇总频率守卫：只在有变化时发信，同一项没恢复不再每小时复读。

钉住两件事：
- 2026-12-18：旧 should_alert 的 10 分钟去重比 15 分钟检查间隔还短，一条长期
  异常一天 96 封、收件箱攒了 2000 多封 → 改成汇总。
- 2026-12-21：汇总「一小时最多一封」后，同一条挂了 25 小时的全站自检失败仍每
  小时复读 25 封 → 改成按状态变化发：新增/恢复立即，持续未恢复只低频提醒。

这里只用纯函数验（collect_pending / digest_due / build_digest / flush_digest），
不碰 SMTP、不碰真实 state 文件：
1. 首次发现立刻发一封
2. 同一项持续未恢复：不再每小时重复；P0 每 6 小时、其余每 24 小时提醒一次
3. 通知过之后恢复：发一封「期间已恢复」收尾，之后安静
4. 新告警/恢复受一小时地板保护：15/30/45 分钟不发，满一小时才合并成一封
5. 同一条告警（首行相同、明细在变）只占一项、count 累加、保留最新明细
6. 从没通知过就自己好了的项静默丢弃（没发过信，不需要恢复信）
7. 没有待发项时永远不发（安静的时候不能制造噪音）
8. 发送失败不记通知时间、不离队，下轮重试（SMTP 抽风不能把告警弄丢）
9. 主题带级别（含 P0 要点出来）
"""
import datetime as dt
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import critical_path_monitor as cpm  # noqa: E402

T0 = dt.datetime(2026, 12, 18, 2, 0, 0)
MIN = dt.timedelta(minutes=1)
HOUR = dt.timedelta(hours=1)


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


def test_same_alert_not_repeated_hourly():
    """同一项 24 小时没恢复：旧逻辑发 24 封，现在只发首次 + 满 24 小时一次提醒。"""
    st = _state()
    times = []
    alert = '全站自检失败：cost、repo 段不通过\n    · 明细'
    now = T0
    for _ in range(96):  # 24 小时，每 15 分钟一轮（最后一轮 T0+23:45）
        r = _run_round(st, [alert], now,
                       sender=lambda s, b, t=now: times.append(t) or True)
        assert r in ('sent', 'wait'), r
        now += 15 * MIN
    assert len(times) == 1, [str(t) for t in times]
    # 满 24 小时才再提醒一次
    t24 = T0 + 24 * HOUR
    r = _run_round(st, [alert], t24, sender=lambda s, b: times.append(t24) or True)
    assert r == 'sent', r
    assert len(times) == 2
    assert st['pending'][0]['notified_at'] == '2026-12-19 02:00:00'


def test_p0_reminds_every_6h():
    """P0 持续未恢复每 6 小时提醒一次（其余 24 小时，另有测试）。"""
    st = _state()
    times = []
    alert = '官网服务异常: failed'
    for i in range(97):  # T0 .. T0+24:00，每 15 分钟一轮
        now = T0 + i * 15 * MIN
        r = _run_round(st, [alert], now,
                       sender=lambda s, b, t=now: times.append(t) or True)
        assert r in ('sent', 'wait'), r
    hs = sorted({round((t - T0).total_seconds() / 3600) for t in times})
    assert hs == [0, 6, 12, 18, 24], [str(t) for t in times]


def test_new_alert_floor_one_hour_and_merges():
    st = _state()
    sent = []
    r = _run_round(st, ['磁盘告警: 91% 使用'], T0,
                   sender=lambda s, b: sent.append((s, b)) or True)
    assert r == 'sent'
    # 15 分钟后第二条新告警：受一小时地板保护先压着，不连续轰炸
    for mins in (15, 30, 45):
        r = _run_round(st, ['磁盘告警: 91% 使用', '内存告警: 93%'],
                       T0 + mins * MIN,
                       sender=lambda s, b: sent.append((s, b)) or True)
        assert r == 'wait', (mins, r)
    assert len(sent) == 1
    r = _run_round(st, ['磁盘告警: 91% 使用', '内存告警: 93%'], T0 + 60 * MIN,
                   sender=lambda s, b: sent.append((s, b)) or True)
    assert r == 'sent', r
    assert len(sent) == 2
    assert '内存告警' in sent[1][1] and '磁盘告警' in sent[1][1]


def test_recovery_sends_one_wrapup_then_quiet():
    st = _state()
    sent = []
    alert = '全站自检失败：cost 段不通过'
    r = _run_round(st, [alert], T0,
                   sender=lambda s, b: sent.append((s, b)) or True)
    assert r == 'sent'
    # 15 分钟后恢复：一小时地板内先不发
    r = _run_round(st, [], T0 + 15 * MIN,
                   sender=lambda s, b: sent.append((s, b)) or True)
    assert r == 'wait', r
    t = T0 + 60 * MIN
    r = _run_round(st, [], t, sender=lambda s, b: sent.append((s, b)) or True)
    assert r == 'sent', r
    body = sent[-1][1]
    assert '期间已恢复' in body and alert in body
    assert '仍未恢复' not in body, body
    # 恢复信发完队列清空，之后不再发
    assert st['pending'] == [], st['pending']
    for k in range(1, 30):
        r = _run_round(st, [], t + k * HOUR, sender=lambda s, b: False)
        assert r == 'empty', r


def test_self_healed_before_notify_is_dropped():
    st = _state()
    st['pending'] = cpm.collect_pending(st, ['偶发告警'], T0)
    assert len(st['pending']) == 1
    st['pending'] = cpm.collect_pending(st, [], T0 + 15 * MIN)
    assert st['pending'] == []
    assert cpm.flush_digest(st, T0 + 15 * MIN, sender=lambda s, b: True) == 'empty'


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
    assert st['pending'][0]['notified_at'] == '', '发送失败竟然记了已通知，下轮会被当成没变化'
    assert st['last_digest_at'] == '', '发送失败不应推进发信时间'
    # 下一轮（15 分钟后）还在队列里，到点可以重试
    r2 = _run_round(st, ['磁盘告警: 91% 使用'], T0 + 15 * MIN,
                    sender=lambda s, b: True)
    assert r2 == 'sent', r2
    assert st['pending'][0]['notified_at'] == '2026-12-18 02:15:00'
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
