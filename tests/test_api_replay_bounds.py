# -*- coding: utf-8 -*-
"""整包同内容缓存的边界守卫（2026-12-30 第一阶段提速重写）。

历史背景（2026-12-28 事故）：6.45MB / 445 文件的重复提交命中 replay，
_simulate_scan_duration 按首次 10882s 睡 2.4~2.9h，POST 线程被占死，
nginx 60s 先回 504，扫描记录还没落库。

现在的口径（用户拍板）：任何大小命中已完成的同内容扫描都直接回缓存结果，
标注 cached=true，**不 sleep、不扣费**；force_rescan 跳过缓存。
事故的根因（replay 睡觉）已经从设计上删除，本文件钉住：

1. 大包命中缓存：不 sleep、不扣费、几秒内返回
2. 结果版本不一致（cache_version 不同）不命中：不会拿旧规则的结论顶新规则
3. force_rescan 跳过缓存，走真实扫描提交
4. 大包重复提交仍在跑时，保留幂等短路且不扣费

跑法：
    pytest tests/test_api_replay_bounds.py -q
"""
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

_TMP = tempfile.mkdtemp(prefix='xp-replay-')
_DB = os.path.join(_TMP, 'site.db')
os.environ['XINPECT_DB_PATH'] = _DB
os.environ.setdefault('XINPECT_SECRET', 'x' * 40)

from modules import db as dbmod  # noqa: E402
from modules.db import init_db  # noqa: E402

# 同进程里别的用例可能改过 DB_PATH，这里显式钉到隔离库
dbmod.DB_PATH = _DB
init_db()

from flask import jsonify  # noqa: E402

from modules import api, scoring, scan_cache  # noqa: E402
import app as appmod  # noqa: E402  （蓝图在 app.py 注册）

_APP = appmod.app

_KEY = 'xk_' + 'a' * 32


@pytest.fixture(autouse=True)
def _pin_db():
    """同进程里别的用例会改写 DB_PATH，每个用例都钉回本文件的隔离库。"""
    prev = dbmod.DB_PATH
    dbmod.DB_PATH = _DB
    yield
    dbmod.DB_PATH = prev


def _conn():
    c = sqlite3.connect(_DB)
    c.row_factory = sqlite3.Row
    return c


def _make_user():
    c = _conn()
    row = c.execute("SELECT id FROM users WHERE email='replay@test.local'").fetchone()
    if row:
        return int(row['id'])
    cur = c.execute(
        "INSERT INTO users (email, password_hash, is_vip) VALUES (?, ?, 1)",
        ('replay@test.local', 'x'))
    uid = int(cur.lastrowid)
    c.execute(
        "INSERT INTO api_keys (user_id, api_key, name, is_active) VALUES (?, ?, ?, 1)",
        (uid, _KEY, 'replay-test'))
    c.commit()
    c.close()
    with _APP.app_context():
        scoring.grant_credits(uid, 1000000, ref_type='test', ref_id='replay-init')
    return uid


_BIG_CACHE = {}


def _big_payload(tag='hit'):
    """445 个文件、约 6.45MB（每文件一行长内容，避免触发 20 万行上限）。

    每个用例用不同 tag 造内容，避免用例之间互相命中缓存。
    """
    if tag not in _BIG_CACHE:
        line = '#%s' % tag + 'a' * 14500
        files = {'f%03d.py' % i: line for i in range(445)}
        _BIG_CACHE[tag] = (files, api._scan_fingerprint(files, 'auto'))
    return _BIG_CACHE[tag]


def _insert_scan(uid, scan_id, status, content_hash, duration,
                 results='{"issues":[],"result":{"issues":[]}}',
                 cache_version=None):
    c = _conn()
    c.execute(
        "INSERT INTO scans (scan_id, user_id, title, file_count, files_meta, results, "
        "score, grade, issue_count, language, created_at, credits_spent, total_lines, "
        "scan_mode, source, scan_status, content_hash, total_bytes, duration_seconds, "
        "cache_version) "
        "VALUES (?, ?, 't', 1, '[]', ?, 90, 'A', 0, 'auto', ?, 0, 1, 'full', 'api', "
        "?, ?, 1, ?, ?)",
        (scan_id, uid, results, datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
         status, content_hash, duration, cache_version))
    c.commit()
    c.close()


def _post(client, files, body_extra=None):
    body = {'code_files': files, 'language': 'auto'}
    body.update(body_extra or {})
    return client.post('/api/v1/scan', json=body, headers={'X-API-Key': _KEY})


def test_big_pack_cache_hit_is_instant_and_free(monkeypatch):
    """大包（>1MB / >200 文件）命中已完成同内容缓存：不 sleep、不扣费、几秒返回。"""
    uid = _make_user()
    files, big_hash = _big_payload('hit')
    _insert_scan(uid, 'api_scan_old_big', 'completed', big_hash, 10882,
                 cache_version=scan_cache.cache_version())

    slept = []
    monkeypatch.setattr(api.time, 'sleep', lambda s: slept.append(s))

    with _APP.app_context():
        before = scoring.get_user_credits(uid)

    t0 = time.time()
    with _APP.test_client() as client:
        resp = _post(client, files)
    elapsed = time.time() - t0

    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    body = resp.get_json()
    assert body.get('cached') is True, body
    assert body.get('credits_used') == 0, body
    assert body.get('replayed_from') == 'api_scan_old_big', body
    assert not slept, '缓存命中不允许 sleep（2026-12-28 事故根因）：%s' % slept[:3]
    assert elapsed < 30, '大包缓存命中耗时 %.1fs，超过受理线' % elapsed
    with _APP.app_context():
        assert scoring.get_user_credits(uid) == before, '缓存命中扣了积分'


def test_cache_version_mismatch_does_not_hit(monkeypatch):
    """版本不一致的旧结果不许命中：必须重新提交真实扫描。"""
    uid = _make_user()
    files, big_hash = _big_payload('stale')
    _insert_scan(uid, 'api_scan_stale_version', 'completed', big_hash, 60,
                 cache_version='v0|old-rules|5.0.0|-')

    calls = []

    def _fake_start(*a, **kw):
        calls.append(a)
        return jsonify({'status': 'processing', 'scan_id': 'api_scan_new'}), 200

    monkeypatch.setattr(api, '_start_async_scan', _fake_start)

    with _APP.test_client() as client:
        resp = _post(client, files)

    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    body = resp.get_json()
    assert not body.get('cached')
    assert calls, '版本不一致却命中了缓存，拿旧规则结论顶新规则'


def test_force_rescan_skips_cache(monkeypatch):
    """force_rescan=true 跳过整包缓存，走真实扫描提交。"""
    uid = _make_user()
    files, big_hash = _big_payload('force')
    _insert_scan(uid, 'api_scan_force_old', 'completed', big_hash, 60,
                 cache_version=scan_cache.cache_version())

    calls = []

    def _fake_start(*a, **kw):
        calls.append(kw)
        return jsonify({'status': 'processing', 'scan_id': 'api_scan_forced'}), 200

    monkeypatch.setattr(api, '_start_async_scan', _fake_start)

    with _APP.test_client() as client:
        resp = _post(client, files, {'force_rescan': True})

    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    body = resp.get_json()
    assert not body.get('cached'), body
    assert calls and calls[0].get('file_cache_version') == '', \
        'force_rescan 必须同时关掉文件级缓存：%r' % (calls,)


def test_big_pack_inflight_duplicate_short_circuits_without_charge():
    uid = _make_user()
    files, big_hash = _big_payload('inflight')
    _insert_scan(uid, 'api_scan_inflight_big', 'pending', big_hash, 0,
                 cache_version=scan_cache.cache_version())

    with _APP.app_context():
        before = scoring.get_user_credits(uid)
    with _APP.test_client() as client:
        resp = _post(client, files)
        body = resp.get_json()
    assert resp.status_code == 200
    assert body.get('idempotent_replay') is True
    assert body.get('scan_id') == 'api_scan_inflight_big'
    with _APP.app_context():
        assert scoring.get_user_credits(uid) == before
