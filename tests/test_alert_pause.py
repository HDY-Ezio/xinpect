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
8. 24 小时仿真：暂停 2 小时期间零封，恢复后第一轮只发一封首报，不每小时复读
9. 暂停只压「全站自检」类噪声；真故障（官网/支付/数据库/外网）暂停期间照发，
   仍受同一套「有变化才发 / 到点提醒」约束，且不与自检噪声混在一封里
10. 外网可用性探测的判定（不可用/证书将过期 → 告警；正常 → 静默）
11. 命令行 start/end/status 往返与别人不能解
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
        # 仍没恢复的项留在队列里并记下已通知时间（下次要到提醒间隔才会再提）
        assert len(st['pending']) == 1
        assert st['pending'][0]['notified_at'] == '2026-12-18 11:01:00'


def test_24h_simulation_pause_two_hours_then_single_resume_digest():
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
        # 暂停的 2 小时一封不发；恢复后立刻发首报一封，之后同一项不重复复读
        # （24 小时提醒间隔在仿真窗口之外，所以整个 24 小时只有这一封）
        assert len(sent_times) == 1, [str(t) for t in sent_times]
        assert sent_times[0] == T0 + 2 * HOUR, sent_times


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


# ── 2026-12-18 第二轮：暂停只压自检噪声，真故障照发 ──────────────────────

FAULT = '官网服务异常: failed'


def test_alert_kind_separates_selfcheck_from_fault():
    assert cpm._alert_kind(ALERT) == 'devel'
    for fault in (FAULT, '扫描引擎端口 8620 未监听', '门房服务异常: inactive',
                  '支付相关错误: 3 条（5分钟内）', '数据库连接失败: timeout',
                  '外网官网不可用（用户打不开）: timeout'):
        assert cpm._alert_kind(fault) == 'fault', fault


def test_paused_real_fault_still_sent_while_noise_held():
    """暂停中：真故障照发一封（标明暂停中），自检噪声留在队列不发。"""
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        ap.start_pause('workbuddy-xinpect', '改代码', ttl_min=60,
                       path=p, now=T0.timestamp())
        st, sent = _state(), []
        paused, info = ap.read_pause(now=T0.timestamp(), path=p)
        r = _round(st, [ALERT, FAULT], T0, info, sent)
        assert r == 'sent', r
        assert len(sent) == 1
        subj, body = sent[0]
        assert '暂停中' in subj, subj
        assert FAULT in body
        assert '全站自检失败' not in body, '暂停期间把自检噪声也一起发出来了'
        by_kind = {x['kind']: x for x in st['pending']}
        assert sorted(by_kind) == ['devel', 'fault'], st['pending']
        assert by_kind['fault']['notified_at'] == '2026-12-18 10:00:00'
        assert by_kind['devel']['notified_at'] == '', '暂停期间自检噪声被记成已通知了'
        # 后续 45 分钟真故障仍在但未到 P0 提醒间隔（6h）：不再发；噪声继续累加
        for i in (1, 2, 3):
            t = T0 + i * 15 * MIN
            r = _round(st, [ALERT, FAULT], t, info, sent)
            assert r == 'wait', r
        assert len(sent) == 1
        counts = {x['kind']: x['count'] for x in st['pending']}
        assert counts == {'devel': 4, 'fault': 4}, counts


def test_paused_fault_not_hourly_and_noise_released_after_pause():
    """暂停 2 小时：真故障只发首报、不每小时复读；恢复后把自检噪声带进汇总。"""
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, 'alert_pause.json')
        os.environ['XINPECT_ALERT_PAUSE_AUDIT'] = os.path.join(d, 'audit.log')
        ap.start_pause('workbuddy-xinpect', '改代码', ttl_min=120,
                       path=p, now=T0.timestamp())
        st, sent = _state(), []
        now = T0
        for _ in range(12):  # 3 小时，每 15 分钟一轮（前 2 小时暂停，后 1 小时已恢复）
            paused, info = ap.read_pause(now=now.timestamp(), path=p)
            st['pending'] = cpm.collect_pending(st, [ALERT, FAULT], now)
            r = cpm.digest_gate(
                st, now, info if paused else None,
                sender=lambda s, b: sent.append((now, s, b)) or True)
            assert r in ('paused', 'sent', 'wait'), r
            now += 15 * MIN
        # 只有两封：暂停中真故障首报 1 封 + 恢复后合并汇总 1 封
        assert len(sent) == 2, [str(t) for t, _, _ in sent]
        # 暂停期内的首报里不许带自检噪声
        t0, s0, b0 = sent[0]
        assert t0 == T0 and '暂停中' in s0, (t0, s0)
        assert '全站自检失败' not in b0 and FAULT in b0
        # 恢复后的汇总把攒着的自检噪声带出来（同时仍列未恢复的真故障）
        t1, s1, b1 = sent[1]
        assert t1 == T0 + 2 * HOUR and '暂停中' not in s1, (t1, s1)
        assert '全站自检失败' in b1 and FAULT in b1


def test_public_site_probe_verdicts():
    assert cpm.public_site_alerts(
        {'ok': True, 'http': '200', 'cert_days': 80, 'error': ''}) == []
    warn = cpm.public_site_alerts(
        {'ok': True, 'http': '200', 'cert_days': 5, 'error': ''})
    assert len(warn) == 1 and '证书' in warn[0] and '5 天' in warn[0]
    down = cpm.public_site_alerts(
        {'ok': False, 'http': '', 'cert_days': None,
         'error': 'SSLCertVerificationError: certificate has expired'})
    assert len(down) == 1 and '外网官网不可用' in down[0]
    assert cpm._alert_level(down[0]) == 'P0'
    assert cpm._alert_kind(down[0]) == 'fault'


if __name__ == '__main__':
    names = sorted(k for k in dict(globals()) if k.startswith('test_'))
    for n in names:
        globals()[n]()
        print('ok', n)
    print('%d/%d passed' % (len(names), len(names)))
