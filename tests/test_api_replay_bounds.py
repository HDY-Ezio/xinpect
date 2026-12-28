# -*- coding: utf-8 -*-
"""复用小包/大包边界守卫（2026-12-28）。

事故：6.45MB / 445 文件的重复提交命中 replay，_simulate_scan_duration
按首次 10882s 睡 2.4~2.9h，POST 线程被占死，nginx 60s 先回 504。

覆盖：
1. 表演耗时封顶 _REPLAY_MAX_SECONDS（45s）
2. 大包（>1MB 或 >200 文件）不复用已完成结果
3. 大包重复提交仍在跑时，保留幂等短路且不扣费
4. 6.45MB 提交在 60s 内被受理（不需要真跑引擎）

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

from modules import api, scoring  # noqa: E402
import app as appmod  # noqa: E402  （蓝图在 app.py 注册）

_APP = appmod.app

_KEY = 'xk_' + 'a' * 32
_BIG_FILES = None
_BIG_HASH = None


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


def _big_payload():
    """445 个文件、约 6.45MB（每文件一行长内容，避免触发 20 万行上限）。"""
    global _BIG_FILES, _BIG_HASH
    if _BIG_FILES is None:
        line = '#' + 'a' * 14500
        _BIG_FILES = {'f%03d.py' % i: line for i in range(445)}
        _BIG_HASH = api._scan_fingerprint(_BIG_FILES, 'auto')
    return _BIG_FILES


def _insert_scan(uid, scan_id, status, content_hash, duration, results='{"issues":[],"result":{"issues":[]}}'):
    c = _conn()
    c.execute(
        "INSERT INTO scans (scan_id, user_id, title, file_count, files_meta, results, "
        "score, grade, issue_count, language, created_at, credits_spent, total_lines, "
        "scan_mode, source, scan_status, content_hash, total_bytes, duration_seconds) "
        "VALUES (?, ?, 't', 1, '[]', ?, 90, 'A', 0, 'auto', ?, 0, 1, 'full', 'api', ?, ?, 1, ?)",
        (scan_id, uid, results, datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
         status, content_hash, duration))
    c.commit()
    c.close()


def test_replay_target_is_capped_at_45s():
    for first in (10882, 3600, 300, 46):
        assert api._replay_target_seconds(first, 133830) <= api._REPLAY_MAX_SECONDS + 1e-6


def test_replay_target_keeps_small_task_semantics():
    assert api._replay_target_seconds(1, 10) <= 1.0
    est = api._replay_target_seconds(0, 600)
    assert 3.0 <= est <= 25.0


def test_simulate_sleeps_at_most_45s(monkeypatch):
    slept = []
    monkeypatch.setattr(api.time, 'sleep', lambda s: slept.append(s))
    target = api._simulate_scan_duration(10882, 133830)
    assert target <= api._REPLAY_MAX_SECONDS + 1e-6
    assert slept and slept[0] <= api._REPLAY_MAX_SECONDS + 1e-6


def test_replay_eligible_thresholds():
    assert api._replay_eligible({'a.py': 'x' * 1000}) is True
    assert api._replay_eligible({'f%03d.py' % i: 'x' * 1000 for i in range(201)}) is False
    assert api._replay_eligible({'a.py': 'x' * (api._REPLAY_MAX_BYTES + 1)}) is False
    assert api._replay_eligible(_big_payload()) is False


def test_big_pack_skips_completed_replay_and_is_accepted_fast(monkeypatch):
    uid = _make_user()
    files = _big_payload()
    # 先放一条「已完成、首次耗时 10882s」的同内容记录：旧逻辑会睡 2.4~2.9h
    _insert_scan(uid, 'api_scan_old_big', 'completed', _BIG_HASH, 10882)

    calls = []

    def _fake_start(*a, **kw):
        calls.append(a)
        return jsonify({'status': 'processing', 'scan_id': 'api_scan_new_big'}), 200

    monkeypatch.setattr(api, '_start_async_scan', _fake_start)

    t0 = time.time()
    with _APP.test_client() as client:
        resp = client.post('/api/v1/scan',
                           json={'code_files': files, 'language': 'auto'},
                           headers={'X-API-Key': _KEY})
    elapsed = time.time() - t0

    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    body = resp.get_json()
    assert body.get('status') == 'processing'
    assert not body.get('idempotent_replay')
    assert calls, '445/6.45MB 应进入真实扫描提交，而不是 replay'
    assert elapsed < 60, '6.45MB 提交耗时 %.1fs，超过 60s 受理线' % elapsed


def test_big_pack_inflight_duplicate_short_circuits_without_charge():
    uid = _make_user()
    files = _big_payload()
    _insert_scan(uid, 'api_scan_inflight_big', 'pending', _BIG_HASH, 0)

    with _APP.app_context():
        before = scoring.get_user_credits(uid)
    body = None
    with _APP.test_client() as client:
        resp = client.post('/api/v1/scan',
                           json={'code_files': files, 'language': 'auto'},
                           headers={'X-API-Key': _KEY})
        body = resp.get_json()
    assert resp.status_code == 200
    assert body.get('idempotent_replay') is True
    assert body.get('scan_id') == 'api_scan_inflight_big'
    with _APP.app_context():
        assert scoring.get_user_credits(uid) == before
