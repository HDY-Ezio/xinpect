# -*- coding: utf-8 -*-
"""2026-12-28 后端批次守卫。

覆盖四件事：
  1. 调度器在 gunicorn 多 worker 下只能有一个进程真正运行（flock）；
  2. gunicorn 入口必须通过 on_starting / post_fork 补齐建表与后台服务；
  3. audit_logs 是独立表，上传/手工审计都能落库；
  4. monitor_collector 有 TTL 缓存，采集结果不被调用方改坏。

跑法：
    pytest tests/test_backend_batch_20261228.py -q
    python3 tests/test_backend_batch_20261228.py
"""
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

os.environ.setdefault('XINPECT_SECRET', 'b' * 40)

import modules.api as api  # noqa: E402
import modules.audit as audit  # noqa: E402
import modules.db as db_mod  # noqa: E402
import modules.monitor_collector as mc  # noqa: E402
from modules.db import init_db  # noqa: E402


@contextlib.contextmanager
def _temp_db():
    """把站点库指到临时文件，跑完还原；避免污染其它用例。"""
    old = db_mod.DB_PATH
    path = os.path.join(tempfile.mkdtemp(prefix='xp-batch-'), 'site.db')
    db_mod.DB_PATH = path
    audit._ready_paths.clear()
    try:
        init_db()
        yield path
    finally:
        db_mod.DB_PATH = old
        audit._ready_paths.clear()


# ============================================================
# 1. 调度器 flock 单例
# ============================================================

def test_dispatcher_lock_rejects_second_holder():
    """另一个进程持锁时，本进程必须拿不到锁（不启动调度器）。"""
    lock_path = os.path.join(tempfile.mkdtemp(prefix='xp-lock-'), 'dispatcher.lock')
    old_path = api._DISPATCHER_LOCK_PATH
    old_fd = api._dispatcher_lock_fd
    api._DISPATCHER_LOCK_PATH = lock_path
    api._dispatcher_lock_fd = None
    child = None
    try:
        code = (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('locked', flush=True)\n"
            "time.sleep(30)\n"
        )
        child = subprocess.Popen([sys.executable, '-c', code, lock_path],
                                 stdout=subprocess.PIPE, text=True)
        assert child.stdout.readline().strip() == 'locked', '子进程没拿到锁'
        assert api._acquire_dispatcher_lock() is False, \
            '锁已被占用，本进程仍然获得了调度器锁'
        child.terminate()
        child.wait(timeout=5)
        child = None
        assert api._acquire_dispatcher_lock() is True, '锁释放后本进程应能接管'
    finally:
        if child is not None:
            child.kill()
        if api._dispatcher_lock_fd is not None:
            os.close(api._dispatcher_lock_fd)
        api._dispatcher_lock_fd = old_fd
        api._DISPATCHER_LOCK_PATH = old_path


def test_dispatcher_start_is_guarded_by_flock():
    src = (BASE / 'modules' / 'api.py').read_text(encoding='utf-8')
    body = src.split('def start_queue_dispatcher():', 1)[-1]
    assert '_acquire_dispatcher_lock(' in body, \
        'start_queue_dispatcher 没有走 flock 守卫'
    assert 'return False' in body, '拿不到锁时应明确返回 False'


# ============================================================
# 2. gunicorn 入口补齐启动流程
# ============================================================

def test_gunicorn_config_wires_runtime_hooks():
    cfg = (BASE / 'docker-deploy' / 'gunicorn.conf.py').read_text(encoding='utf-8')
    assert 'def on_starting' in cfg and 'init_runtime' in cfg, \
        'gunicorn 没在 fork 前建表/校验'
    assert 'def post_fork' in cfg and 'start_runtime_services' in cfg, \
        'gunicorn worker 没启动后台服务'

    entry = (BASE / 'docker-deploy' / 'entrypoint.sh').read_text(encoding='utf-8')
    assert '--config' in entry and 'gunicorn.conf.py' in entry, \
        'entrypoint 没加载 gunicorn 配置'

    dockerfile = (BASE / 'docker-deploy' / 'Dockerfile').read_text(encoding='utf-8')
    assert 'gunicorn.conf.py' in dockerfile, '镜像没有把 gunicorn 配置复制进去'


def test_app_exposes_runtime_hooks():
    import app as entry
    assert callable(entry.init_runtime)
    assert callable(entry.start_runtime_services)


# ============================================================
# 3. audit_logs 独立表
# ============================================================

def test_audit_logs_table_created_by_init_db():
    with _temp_db() as path:
        conn = sqlite3.connect(path)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_logs)")}
        finally:
            conn.close()
        assert 'audit_logs' in tables
        assert {'event', 'actor_type', 'actor_id', 'target_type', 'target_id',
                'result', 'ip', 'user_agent', 'detail', 'created_at'} <= cols


def test_record_audit_writes_row_independently():
    with _temp_db() as path:
        ok = audit.record_audit(
            'unit_test_event', actor_type='system', actor_id=42,
            target_type='demo', target_id='d-1', result='ok',
            ip='127.0.0.1', user_agent='pytest', detail={'k': 'v'})
        assert ok is True
        conn = sqlite3.connect(path)
        try:
            row = conn.execute(
                "SELECT event, actor_type, actor_id, target_id, result, detail "
                "FROM audit_logs WHERE event='unit_test_event'").fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row[0] == 'unit_test_event' and row[1] == 'system'
        assert row[2] == 42 and row[3] == 'd-1' and row[4] == 'ok'
        assert json.loads(row[5]) == {'k': 'v'}


def test_audit_write_failure_does_not_raise():
    """审计写失败只告警：调用方业务不能被审计拖垮。"""
    old = db_mod.DB_PATH
    db_mod.DB_PATH = '/proc/definitely-not-writable/xinpect.db'
    audit._ready_paths.clear()
    try:
        assert audit.record_audit('boom', target_id='x') is False
    finally:
        db_mod.DB_PATH = old
        audit._ready_paths.clear()


# ============================================================
# 4. monitor_collector 缓存
# ============================================================

def test_monitor_collect_all_uses_cache_and_returns_copy():
    calls = []
    originals = (mc.read_rules, mc.read_scanner, mc.read_menfang,
                 mc.read_services, mc.CACHE_TTL_SECONDS)
    try:
        mc.read_rules = lambda: (calls.append('rules'), {'total': 1})[1]
        mc.read_scanner = lambda url, label: (calls.append('scanner'),
                                              {'status': 'ok'})[1]
        mc.read_menfang = lambda: (calls.append('menfang'), {'status': 'ok'})[1]
        mc.read_services = lambda: (calls.append('services'), [])[1]
        mc.CACHE_TTL_SECONDS = 60
        mc.clear_cache()

        first = mc.collect_all()
        n = len(calls)
        assert n == 5, '首次采集应各调一次（绿/蓝扫描器各一次）：%s' % calls

        second = mc.collect_all()
        assert len(calls) == n, 'TTL 内不应重复采集'
        assert second['rules']['total'] == 1

        # 调用方改返回值不能污染缓存
        first['rules']['total'] = 999
        assert mc.collect_all()['rules']['total'] == 1

        mc.collect_all(force=True)
        assert len(calls) == n + 5, 'force=True 应跳过缓存'
    finally:
        (mc.read_rules, mc.read_scanner, mc.read_menfang,
         mc.read_services, mc.CACHE_TTL_SECONDS) = originals
        mc.clear_cache()


def test_monitor_cache_ttl_zero_disables_cache():
    calls = []
    originals = (mc.read_rules, mc.read_scanner, mc.read_menfang,
                 mc.read_services, mc.CACHE_TTL_SECONDS)
    try:
        mc.read_rules = lambda: (calls.append('rules'), {'total': 1})[1]
        mc.read_scanner = lambda url, label: (calls.append('scanner'),
                                              {'status': 'ok'})[1]
        mc.read_menfang = lambda: (calls.append('menfang'), {'status': 'ok'})[1]
        mc.read_services = lambda: (calls.append('services'), [])[1]
        mc.CACHE_TTL_SECONDS = 0
        mc.clear_cache()
        mc.collect_all()
        n = len(calls)
        mc.collect_all()
        assert len(calls) == n + 5, 'TTL=0 应每次都重采'
    finally:
        (mc.read_rules, mc.read_scanner, mc.read_menfang,
         mc.read_services, mc.CACHE_TTL_SECONDS) = originals
        mc.clear_cache()


if __name__ == '__main__':
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print('PASS', name)
            except Exception as e:
                failures += 1
                print('FAIL', name, '->', e)
    sys.exit(1 if failures else 0)
