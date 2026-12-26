# -*- coding: utf-8 -*-
"""守卫：多片扫描任务必须有独立心跳线程。

生产故障 api_scan_1798277730142_6（2026-12-26）：
445 个文件 / 154,244 行切 79 片，只跑到「第 1/79 片」就停了，17:38:31 被判死，
错误原文「扫描中断：心跳停止超过 180 秒，执行它的进程已不在」，447 积分退回。

根因：心跳线程 _start_progress_ticker 只在「单片」时启动（旧代码
`if len(_chunks_bg) <= 1:` / `if len(_chunks_q) <= 1:`）。多片任务的心跳
只在每片开头由 _update_scan_progress 写一次，而单片引擎允许跑 300~900 秒
（modules/scanner.py 的 dynamic_timeout），中间无人续 last_heartbeat_at，
超过 _HEARTBEAT_SILENCE_SECONDS=180 就被 _reap_stale_scans 误判死。

本文件钉住：
1. 排队出队路径（_start_queued_scan）多片任务真的会启动心跳线程（行为验证）
2. 异步路径（_start_async_scan._bg_scan）启动心跳不看分片数（源码守卫）
3. 两处都只有一个启动点，收尾的 stop 在 finally 里（不会重复起线程/泄漏）

不依赖 pytest fixture：pytest 与直跑两个分支都要能过。
"""
import os
import sys
import threading
from pathlib import Path

SITE = Path(__file__).resolve().parent.parent
if str(SITE) not in sys.path:
    sys.path.insert(0, str(SITE))


def _ensure_env():
    """modules 包初始化要求 XINPECT_SECRET；测试自带兜底，保证能单独跑。"""
    if os.environ.get('XINPECT_SECRET'):
        return
    try:
        with open('/etc/xinpect/website.env', encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, _, val = line.partition('=')
                os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))
    except (FileNotFoundError, PermissionError):
        pass


_ensure_env()
from modules import api as api_mod  # noqa: E402

API_SRC = (SITE / 'modules' / 'api.py').read_text(encoding='utf-8')


class _FakeCursor:
    rowcount = 1

    def fetchone(self):
        return (1,)      # 同账号并发的 dup 检查：1 条（不触发退回队列）


class _FakeDB:
    """只记录 SQL，不落库：本用例关心的是「心跳线程有没有被启动」。"""

    def __init__(self):
        self.sql = []

    def execute(self, sql, params=()):
        self.sql.append(sql)
        return _FakeCursor()

    def commit(self):
        pass


def test_queued_scan_starts_heartbeat():
    """排队出队任务必须启动心跳线程（与片数无关），否则单片跑满 180 秒就被判死。"""
    calls = []

    def fake_ticker(scan_id, total_lines=0, total_bytes=0, **kw):
        ev = threading.Event()
        calls.append((scan_id, total_lines, total_bytes, ev))
        return ev

    origin = (api_mod._start_progress_ticker, api_mod._load_queue_payload,
              api_mod._load_user_thresholds, api_mod._execute_scan_in_chunks,
              api_mod.calculate_scan_cost, api_mod.calculate_score,
              api_mod.grade_of, api_mod._discard_queue_payload,
              api_mod._CHUNK_STORE_ENABLED)
    api_mod._start_progress_ticker = fake_ticker
    api_mod._load_queue_payload = lambda sid: {
        'code_files': {'a.py': 'x = 1\n'}, 'language': 'python'}
    api_mod._load_user_thresholds = lambda db, uid: None
    api_mod._execute_scan_in_chunks = lambda *a, **kw: ([], {'issues': []})
    api_mod.calculate_scan_cost = lambda *a, **kw: 0
    api_mod.calculate_score = lambda *a, **kw: 100
    api_mod.grade_of = lambda *a, **kw: 'A'
    api_mod._discard_queue_payload = lambda sid: None
    api_mod._CHUNK_STORE_ENABLED = False   # 本用例只关心心跳线程接线（回滚路径）
    try:
        ok = api_mod._start_queued_scan(
            _FakeDB(),
            {'scan_id': 'api_scan_q_guard_79', 'user_id': 15,
             'language': 'python', 'total_lines': 100})
        assert ok is True
    finally:
        (api_mod._start_progress_ticker, api_mod._load_queue_payload,
         api_mod._load_user_thresholds, api_mod._execute_scan_in_chunks,
         api_mod.calculate_scan_cost, api_mod.calculate_score,
         api_mod.grade_of, api_mod._discard_queue_payload,
         api_mod._CHUNK_STORE_ENABLED) = origin

    assert len(calls) == 1, '多片任务没有启动心跳线程（调用 %d 次）' % len(calls)
    assert calls[0][0] == 'api_scan_q_guard_79'
    assert calls[0][3].is_set(), '任务结束后心跳线程没有被 stop，线程会泄漏'


def _bg_scan_src():
    """截取 _start_async_scan 内部的 _bg_scan 函数体。"""
    start = API_SRC.index('    def _bg_scan():')
    end = API_SRC.index('    def _bg_scan_with_ctx():', start)
    return API_SRC[start:end]


def test_async_multi_chunk_starts_heartbeat():
    """异步路径的心跳线程不许再按分片数分支（`if len(_chunks_bg) <= 1`）。

    现在有两条并列分支：片级持久化（enforce）与回滚模式（legacy），
    各自都要启动心跳，且都不看分片数。
    """
    body = _bg_scan_src()
    assert '_start_progress_ticker(' in body, '异步扫描不再启动心跳线程'
    assert body.count('_start_progress_ticker(') == 2, \
        '异步路径应在「片级持久化 / 回滚」两条分支各启动一次心跳'
    assert '_chunks_bg' not in body, '异步路径又按分片数决定是否起心跳线程'
    assert 'if len(_chunks' not in body, '异步路径的心跳线程又被分片数条件挡住'


def test_no_chunk_count_guard_left():
    """全文件不允许再出现「片数 <= 1 才起心跳」这类判据。"""
    assert 'if len(_chunks_bg) <= 1' not in API_SRC
    assert 'if len(_chunks_q) <= 1' not in API_SRC
    # def 1 处 + 排队 2 处（片级/回滚）+ 异步 2 处（片级/回滚）+ 续跑 1 处
    assert API_SRC.count('_start_progress_ticker(') == 6, \
        '心跳线程启动点数量异常（应为 1 个定义 + 5 个调用）'


def test_ticker_stop_in_finally():
    """三条路径收尾都必须 stop 心跳线程，否则线程泄漏。"""
    stops = API_SRC.count('_ticker_stop.set()') + API_SRC.count('ticker.set()')
    assert stops == 3, '心跳线程的 stop 不在三条路径的 finally 里（实际 %d 处）' % stops


if __name__ == '__main__':
    fns = [(k, v) for k, v in sorted(globals().items()) if k.startswith('test_')]
    bad = 0
    for name, fn in fns:
        try:
            fn()
            print('  ok   %s' % name)
        except AssertionError as e:
            bad += 1
            print('  FAIL %s: %s' % (name, e))
    print('%d 条用例，失败 %d 条' % (len(fns), bad))
    raise SystemExit(1 if bad else 0)
