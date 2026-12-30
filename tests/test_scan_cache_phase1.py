# -*- coding: utf-8 -*-
"""第一阶段扫描提速守卫：整包同内容缓存 + 文件级结果缓存（增量）。

钉住用户拍板的五件事（不是「函数存在」，是行为）：
1. 整包同内容命中已完成扫描：直接回缓存、标注 cached、不 sleep、不扣费
2. 整包 force_rescan=true：跳过缓存，两层缓存都不吃
3. 文件级缓存：只改一个文件时，引擎只收到变了的文件；结果合并后计分不变
4. 规则/引擎版本变化：缓存整体失效，所有文件重新送检
5. 缓存不跨用户：另一个账号提交同样内容必须真扫

跑法：
    pytest tests/test_scan_cache_phase1.py -q
"""
import os
import sqlite3
import sys
import tempfile

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

_TMP = tempfile.mkdtemp(prefix='xp-cache-phase1-')
_DB = os.path.join(_TMP, 'site.db')
os.environ['XINPECT_DB_PATH'] = _DB
os.environ.setdefault('XINPECT_SECRET', 'y' * 40)

from modules import db as dbmod  # noqa: E402
from modules.db import init_db  # noqa: E402

dbmod.DB_PATH = _DB
init_db()

from modules import api, scoring, scan_cache  # noqa: E402
import app as appmod  # noqa: E402

_APP = appmod.app

_KEY_A = 'xk_' + 'a' * 32
_KEY_B = 'xk_' + 'b' * 32

_FILE_A = 'def handler_a(x):\n    return x + 1\n' + ''.join(
    '    # padding line %d\n' % i for i in range(30))
_FILE_B1 = 'def handler_b(x):\n    return x * 2\n' + ''.join(
    '    # padding line %d\n' % i for i in range(30))
_FILE_B2 = 'def handler_b(x):\n    return x * 3\n' + ''.join(
    '    # padding line %d\n' % i for i in range(30))


def _payload(tag, b_body=None):
    """每个用例用不同 tag 造内容，避免用例之间互相命中缓存。"""
    head = '# case %s\n' % tag
    return {'a.py': head + _FILE_A, 'b.py': head + (b_body or _FILE_B1)}


@pytest.fixture(autouse=True)
def _pin_db():
    prev = dbmod.DB_PATH
    dbmod.DB_PATH = _DB
    api._rate_limit_store.clear()
    yield
    dbmod.DB_PATH = prev
    api._rate_limit_store.clear()


def _conn():
    c = sqlite3.connect(_DB)
    c.row_factory = sqlite3.Row
    return c


def _make_user(email, api_key):
    c = _conn()
    row = c.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
    if row:
        uid = int(row['id'])
    else:
        cur = c.execute(
            "INSERT INTO users (email, password_hash, is_vip) VALUES (?, ?, 1)",
            (email, 'x'))
        uid = int(cur.lastrowid)
    has_key = c.execute(
        "SELECT 1 FROM api_keys WHERE api_key=?", (api_key,)).fetchone()
    if not has_key:
        c.execute(
            "INSERT INTO api_keys (user_id, api_key, name, is_active) "
            "VALUES (?, ?, ?, 1)", (uid, api_key, email))
    c.commit()
    c.close()
    with _APP.app_context():
        scoring.grant_credits(uid, 1000000, ref_type='test', ref_id='cache-init')
    return uid


def _engine(record):
    """假引擎：每个文件一条 high；记录每次收到的文件名。"""
    def call(files, brains, options=None):
        record.append(sorted(files.keys()))
        issues = [{
            'file': name, 'line': 1, 'rule_id': 'E2-SEC-001',
            'severity': 'high', 'title': '硬编码密钥', 'description': 'd',
            'brain_id': '2', 'check_id': 'E2-SEC-001',
        } for name in files]
        return {'issues': issues, 'style_issues': [], 'scan_time': 0.01,
                'version': 'fake-engine', 'engines': {}, 'total_issues': len(issues)}
    return call


def _post(client, files, api_key, extra=None):
    body = {'code_files': files, 'language': 'auto'}
    body.update(extra or {})
    return client.post('/api/v1/scan', json=body, headers={'X-API-Key': api_key})


def _credits(uid):
    with _APP.app_context():
        return scoring.get_user_credits(uid)


def _issues_key(resp):
    return sorted((i.get('file'), i.get('line'), i.get('check_id'))
                  for i in resp.get('issues') or [])


def test_whole_package_cache_hit_marks_cached_without_charge(monkeypatch):
    """同内容第二次提交：命中缓存、标注 cached、不 sleep、不扣费、结果一致。"""
    uid = _make_user('cache-a@test.local', _KEY_A)
    calls = []
    monkeypatch.setattr(api, 'call_scanner', _engine(calls))
    slept = []
    monkeypatch.setattr(api.time, 'sleep', lambda s: slept.append(s))

    files = _payload('whole')
    with _APP.test_client() as client:
        first = _post(client, files, _KEY_A).get_json()
        after_first = _credits(uid)
        second_resp = _post(client, files, _KEY_A)
        second = second_resp.get_json()

    assert second_resp.status_code == 200, second
    assert not first.get('cached'), first
    assert first['credits_used'] > 0, '首次扫描应当扣费：%r' % first
    assert second.get('cached') is True, second
    assert second.get('idempotent_replay') is True
    assert second.get('credits_used') == 0, second
    assert len(calls) == 1, '缓存命中后引擎不该再被调用：%r' % calls
    assert not slept, '缓存命中不允许 sleep：%r' % slept[:3]
    assert _credits(uid) == after_first, '缓存命中又扣了一次积分'
    assert second['score'] == first['score']
    assert _issues_key(second) == _issues_key(first)


def test_force_rescan_bypasses_whole_and_file_cache(monkeypatch):
    """force_rescan=true：整包缓存与文件级缓存都跳过，引擎重新收到全部文件。"""
    uid = _make_user('cache-a@test.local', _KEY_A)
    calls = []
    monkeypatch.setattr(api, 'call_scanner', _engine(calls))

    files = _payload('force')
    with _APP.test_client() as client:
        _post(client, files, _KEY_A)
        resp = _post(client, files, _KEY_A, {'force_rescan': True})
        body = resp.get_json()

    assert resp.status_code == 200, body
    assert not body.get('cached'), body
    assert body.get('credits_used') > 0, '强制重扫必须照常扣费：%r' % body
    assert len(calls) == 2, calls
    assert calls[-1] == ['a.py', 'b.py'], '强制重扫应把全部文件送检：%r' % calls
    assert _credits(uid) > 0


def test_partial_change_scans_only_new_file_and_keeps_score(monkeypatch):
    """只改一个文件：引擎只收到改动的文件，合并结果与原计分一致。"""
    uid_a = _make_user('cache-a@test.local', _KEY_A)
    _make_user('cache-b@test.local', _KEY_B)
    calls = []
    monkeypatch.setattr(api, 'call_scanner', _engine(calls))

    base = _payload('partial')
    changed = _payload('partial', b_body=_FILE_B2)

    with _APP.test_client() as client:
        # 1) A 先扫一遍基线，建立文件级缓存
        first = _post(client, base, _KEY_A).get_json()
        assert _issues_key(first), first
        # 2) B（另一个账号）扫改动后的内容：缓存不跨用户，必须整包真扫
        full = _post(client, changed, _KEY_B).get_json()
        assert calls[-1] == ['a.py', 'b.py'], '缓存跨用户了：%r' % calls
        assert full.get('file_cache', {}).get('hit_files') == 0, full.get('file_cache')
        # 3) A 扫改动后的内容：a.py 命中缓存，引擎只收到 b.py
        incr = _post(client, changed, _KEY_A).get_json()

    assert calls[-1] == ['b.py'], '增量扫描应只把改动文件送引擎：%r' % calls
    assert incr.get('file_cache', {}).get('hit_files') == 1, incr.get('file_cache')
    assert incr.get('file_cache', {}).get('scanned_files') == 1
    # 计分不变：增量结果与另一个人整包真扫的结果完全一致
    assert incr['score'] == full['score'], (incr['score'], full['score'])
    assert incr['total_issues'] == full['total_issues']
    assert _issues_key(incr) == _issues_key(full)
    assert uid_a


def test_rule_version_change_invalidates_caches(monkeypatch):
    """规则版本变了：整包缓存与文件级缓存都失效，全部文件重新送检。"""
    uid = _make_user('cache-a@test.local', _KEY_A)
    calls = []
    monkeypatch.setattr(api, 'call_scanner', _engine(calls))

    files = _payload('rulever')
    with _APP.test_client() as client:
        _post(client, files, _KEY_A)
        # 模拟规则集升级
        monkeypatch.setattr(scan_cache, 'RULE_VERSION',
                            scan_cache.RULE_VERSION + '-next')
        resp = _post(client, files, _KEY_A)
        body = resp.get_json()

    assert not body.get('cached'), '规则版本变了还命中整包缓存：%r' % body
    assert len(calls) == 2, calls
    assert calls[-1] == ['a.py', 'b.py'], '规则版本变了应重扫全部文件：%r' % calls
    assert uid


def test_engine_version_change_changes_cache_version(monkeypatch):
    """引擎自报版本参与 cache_version：版本一变，缓存版本串就变。"""
    monkeypatch.setattr(scan_cache, '_ENGINE_VERSION', {'value': 'engine-1'})
    v1 = scan_cache.cache_version()
    scan_cache.observe_engine_version('engine-2')
    v2 = scan_cache.cache_version()
    assert v1 != v2, (v1, v2)
    assert 'engine-1' in v1 and 'engine-2' in v2


def test_cache_is_not_shared_between_users(monkeypatch):
    """缓存不跨用户：同一份内容，另一个账号必须真扫。"""
    _make_user('cache-a@test.local', _KEY_A)
    _make_user('cache-b@test.local', _KEY_B)
    calls = []
    monkeypatch.setattr(api, 'call_scanner', _engine(calls))

    files = _payload('crossuser')
    with _APP.test_client() as client:
        _post(client, files, _KEY_A)
        body = _post(client, files, _KEY_B).get_json()

    assert not body.get('cached'), '整包缓存跨用户命中了：%r' % body
    assert len(calls) == 2, calls
    assert calls[-1] == ['a.py', 'b.py'], '文件级缓存跨用户命中了：%r' % calls


def test_file_cache_switch_off_scans_everything(monkeypatch):
    """SCAN_FILE_CACHE=off 是回滚开关：文件级缓存整体不生效（整包缓存不受影响）。"""
    _make_user('cache-a@test.local', _KEY_A)
    calls = []
    monkeypatch.setattr(api, 'call_scanner', _engine(calls))

    base = _payload('switchoff')
    changed = _payload('switchoff', b_body=_FILE_B2)
    with _APP.test_client() as client:
        _post(client, base, _KEY_A)
        monkeypatch.setenv('SCAN_FILE_CACHE', 'off')
        body = _post(client, changed, _KEY_A).get_json()

    assert calls[-1] == ['a.py', 'b.py'], '关掉缓存后仍跳过了文件：%r' % calls
    assert body.get('file_cache', {}).get('hit_files') == 0, body.get('file_cache')


def test_file_cache_rows_are_user_scoped(monkeypatch):
    """缓存表主键含 user_id：同内容同版本在不同用户下是两行。"""
    _make_user('cache-a@test.local', _KEY_A)
    _make_user('cache-b@test.local', _KEY_B)
    calls = []
    monkeypatch.setattr(api, 'call_scanner', _engine(calls))

    files = {'a.py': _payload('rowscope')['a.py']}
    with _APP.test_client() as client:
        _post(client, files, _KEY_A)
        _post(client, files, _KEY_B)

    c = _conn()
    rows = c.execute(
        "SELECT user_id, file_hash, cache_version FROM scan_file_cache "
        "WHERE file_hash=?",
        (scan_cache.file_digest('auto', files['a.py']),)).fetchall()
    c.close()
    assert len(rows) >= 2, '两个用户扫过同一份内容，缓存行却没有按用户隔离：%r' % rows
    assert len({int(r['user_id']) for r in rows}) >= 2
