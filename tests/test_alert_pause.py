# -*- coding: utf-8 -*-
"""告警暂停开关守卫：改代码前暂停、改完恢复，忘了恢复也不会把告警永久关掉。

钉住 2026-12-18 的事：一边改代码、全站自检/指纹守卫一边判红，告警邮件一边发。

这里只用纯函数 + 临时暂停文件验（不碰真 SMTP、不碰生产状态）：
1. 没有暂停记录 = 告警开着
2. start 写入后暂停生效，owner/reason/到期时间正确
3. 到期自动恢复（不依赖谁手动 end），过期残留文件顺手清掉
4. 别人持有暂停时不能 end、不能 start（除非 force）
5. 损坏的暂停文件视为未暂停（不能把告警关死）
6. ttl 上限 720 分钟、非法 ttl 拒绝
7. 暂停期间 digest_gate 不发信、队列照攒；恢复后第一轮立刻发一封，不丢告警
8. 24 小时仿真：暂停 2 小时期间零封，恢复后每小时最多一封
9. 命令行 start/end/status 往返与别人不能解
"""
import datetime as dt
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, 'monitoring'))

import alert_pause as ap  # noqa: E402
import critical_path_monitor as cpm  # noqa: E402

T0 = dt.datetime(2026, 12, 18, 10, 0, 0)
MIN = dt.timedelta(minutes=1)
HOUR = dt.timedelta(hours=1)
ALERT = '全站自检失败：cost、repo 段不通过\n    · 明细'


def _state():
    return {'last_check_time': '', 'pending': [], 'last_digest_at': ''}


def _round(st, alerts, now, pause_info, sent):
    st['pending'] = cpm.collect_pending(st, alerts, now)
    return cpm.digest_gate(
        st, now, pause_info, sender=lambda s, b: sent.append((s, b)) or True)


def test_no_file_means_alert_on():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        paused, info = ap.read_pause(now=T0.timestamp(), path=p)
        assert paused is False and info is None
        assert '告警开启' in ap.status_text(now=T0.timestamp(), path=p)


def test_start_pauses_with_owner_reason_expiry():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        info = ap.start_pause('workbuddy-xinpect', '改侧边栏', ttl_min=120,
                              path=p, now=T0.timestamp())
        assert info['expires_ts'] == T0.timestamp() + 7200
        paused, cur = ap.read_pause(now=T0.timestamp() + 60, path=p)
        assert paused is True
        assert cur['owner'] == 'workbuddy-xinpect'
        assert cur['reason'] == '改侧边栏'
        assert '告警已暂停' in ap.status_text(now=T0.timestamp() + 60, path=p)


def test_expires_automatically_and_cleans_leftover():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        ap.start_pause('workbuddy-xinpect', '改代码', ttl_min=30,
                       path=p, now=T0.timestamp())
        assert ap.is_paused(now=T0.timestamp() + 29 * 60, path=p) is True
        assert ap.is_paused(now=T0.timestamp() + 30 * 60 + 1, path=p) is False
        changed, _ = ap.end_pause(owner='workbuddy-xinpect', path=p,
                                  now=T0.timestamp() + 30 * 60 + 1)
        assert changed is True and not os.path.exists(p)


def test_other_owner_cannot_release_or_steal():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        ap.start_pause('alice', 'a', ttl_min=60, path=p, now=T0.timestamp())
        for fn in (lambda: ap.end_pause('bob', path=p, now=T0.timestamp() + 60),
                   lambda: ap.start_pause('bob', 'b', ttl_min=60, path=p,
                                          now=T0.timestamp() + 60)):
            try:
                fn()
                raise AssertionError('别人持有暂停也能被 bob 改掉')
            except PermissionError:
                pass
        assert ap.is_paused(now=T0.timestamp() + 60, path=p) is True
        changed, _ = ap.end_pause('bob', path=p, now=T0.timestamp() + 60, force=True)
        assert changed is True and not os.path.exists(p)


def test_corrupt_file_counts_as_not_paused():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        with open(p, 'w', encoding='utf-8') as f:
            f.write('{not json')
        assert ap.is_paused(now=T0.timestamp(), path=p) is False
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        ap.start_pause('o', 'x', ttl_min=10, path=p, now=T0.timestamp())
        assert ap.is_paused(now=T0.timestamp() + 1, path=p) is True


def test_ttl_is_clamped_and_validated():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        info = ap.start_pause('o', '', ttl_min=99999, path=p, now=T0.timestamp())
        assert info['ttl_min'] == ap.MAX_TTL_MIN == 720
        for bad in (0, -5):
            try:
                ap.start_pause('o', '', ttl_min=bad, path=p, now=T0.timestamp())
                raise AssertionError('非法 ttl 被接受: %r' % bad)
            except ValueError:
                pass


def test_paused_holds_queue_then_resumes_with_one_digest():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        ap.start_pause('workbuddy-xinpect', '改代码', ttl_min=60,
                       path=p, now=T0.timestamp())
        st, sent = _state(), []
        for i in range(3):  # 暂停期间 3 轮（45 分钟，早就过了发信间隔）
            now = T0 + i * 15 * MIN
            paused, info = ap.read_pause(now=now.timestamp(), path=p)
            r = _round(st, [ALERT], now, info if paused else None, sent)
            assert r == 'paused', r
        assert sent == [], '暂停期间发出了告警邮件'
        assert len(st['pending']) == 1 and st['pending'][0]['count'] == 3
        assert st['last_digest_at'] == '', '暂停不应推进发信时间'
        # 到期自动恢复：第一轮立刻把攒着的合成一封发出来
        now = T0 + 61 * MIN
        paused, info = ap.read_pause(now=now.timestamp(), path=p)
        assert paused is False
        r = _round(st, [ALERT], now, info if paused else None, sent)
        assert r == 'sent', r
        assert len(sent) == 1 and '全站自检失败' in sent[0][1]
        assert st['pending'] == []


def test_24h_simulation_pause_two_hours_then_hourly_cap():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        ap.start_pause('workbuddy-xinpect', '改代码', ttl_min=120,
                       path=p, now=T0.timestamp())
        st, sent_times = _state(), []
        now = T0
        for _ in range(96):  # 24 小时，每 15 分钟一轮
            paused, info = ap.read_pause(now=now.timestamp(), path=p)
            st['pending'] = cpm.collect_pending(st, [ALERT], now)
            r = cpm.digest_gate(
                st, now, info if paused else None,
                sender=lambda s, b: sent_times.append(now) or True)
            assert r in ('paused', 'sent', 'wait'), r
            now += 15 * MIN
        # 暂停的 2 小时（8 轮）一封不发
        assert sent_times, '恢复后一封都没发'
        assert all(t >= T0 + 2 * HOUR for t in sent_times), sent_times
        # 之后 22 小时每小时最多一封
        assert 21 <= len(sent_times) <= 23, len(sent_times)
        for a, b in zip(sent_times, sent_times[1:]):
            assert (b - a).total_seconds() >= 3600, (a, b)


def test_cli_start_end_status_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        old = {k: os.environ.get(k) for k in
               ('XINPECT_ALERT_PAUSE_FILE', 'XINPECT_ALERT_PAUSE_AUDIT')}
        os.environ['XINPECT_ALERT_PAUSE_FILE'] = p
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        try:
            assert ap.main(['start', '--owner', 'o', '--ttl', '30']) == 0
            assert ap.is_paused(path=p) is True
            assert ap.main(['end', '--owner', 'other']) == 2  # 别人不能解
            assert ap.is_paused(path=p) is True
            assert ap.main(['end', '--owner', 'o']) == 0
            assert ap.is_paused(path=p) is False
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == '__main__':
    names = sorted(k for k in dict(globals()) if k.startswith('test_'))
    for n in names:
        globals()[n]()
        print('ok', n)
    print('%d/%d passed' % (len(names), len(names)))
