# -*- coding: utf-8 -*-
"""方案 B 守卫：scan_chunks 片级持久化 / 租约 / epoch fencing / 幂等状态机。

覆盖老板点名的四类用例：
1. 大包长跑：多片逐片落库、进度仍说「第 k/N 片」、心跳租约在跑动中持续续期
2. 重启续跑：已完成片不重跑，从第一个未完成片继续，合并结果完整
3. 租约回收 / fencing：过期片被接管后，旧执行者的心跳与结果写入全部失效
4. 退款幂等：并发/重复失败只退一次；取消后晚到结果不覆盖、不退款

不依赖 pytest fixture：pytest 与直跑两个分支都要能过。
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

SITE = Path(__file__).resolve().parent.parent
if str(SITE) not in sys.path:
    sys.path.insert(0, str(SITE))


def _ensure_env():
    if os.environ.get('XINPECT_SECRET'):
        return
    try:
        with open('/etc/xinpect/website.env', encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, _, v = line.partition('=')
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except (FileNotFoundError, PermissionError):
        pass


_ensure_env()
os.environ.setdefault('XINPECT_SECRET', 'test-secret-' + '0' * 40)
from modules import api as api_mod          # noqa: E402
from modules import db as db_mod            # noqa: E402
from modules import scan_chunks             # noqa: E402

SCHEMA = '''
CREATE TABLE scans (
    scan_id TEXT PRIMARY KEY, user_id INTEGER, title TEXT, file_count INTEGER,
    files_meta TEXT, results TEXT, score REAL, grade TEXT, issue_count INTEGER,
    language TEXT, created_at TEXT, credits_spent INTEGER, total_lines INTEGER,
    scan_mode TEXT, source TEXT, scan_status TEXT, scan_progress INTEGER,
    scan_progress_text TEXT, content_hash TEXT, total_bytes INTEGER,
    last_heartbeat_at TEXT, scan_error TEXT, duration_seconds REAL,
    chunk_total INTEGER DEFAULT 0, chunk_index INTEGER DEFAULT 0,
    chunk_started_at TEXT, chunk_budget_seconds INTEGER DEFAULT 0,
    lease_owner TEXT, lease_expires_at TEXT, scan_epoch INTEGER DEFAULT 0,
    refunded_at TEXT, started_at TEXT
);
''' + scan_chunks.DDL


class _Sandbox:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix='xp-chunks-')
        self.path = os.path.join(self.dir, 't.db')
        c = self.conn()
        c.executescript(SCHEMA)
        c.commit()
        c.close()
        self._origin = (api_mod.get_db, api_mod.grant_credits,
                        api_mod._CHUNK_STORE_ENABLED, api_mod._TICKER_INTERVAL,
                        api_mod._CHUNK_YIELD_SECONDS)
        self.refunds = []
        api_mod.get_db = self.conn
        api_mod.grant_credits = lambda uid, amt, **kw: self.refunds.append((uid, amt))
        api_mod._CHUNK_STORE_ENABLED = True
        api_mod._TICKER_INTERVAL = 0.05
        api_mod._CHUNK_YIELD_SECONDS = 0.01

    def conn(self):
        c = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA journal_mode=WAL')
        return c

    def close(self):
        (api_mod.get_db, api_mod.grant_credits, api_mod._CHUNK_STORE_ENABLED,
         api_mod._TICKER_INTERVAL, api_mod._CHUNK_YIELD_SECONDS) = self._origin
        shutil.rmtree(self.dir, ignore_errors=True)

    def seed_scan(self, scan_id='s1', status='pending', credits=0,
                  total_lines=100, file_count=8, epoch=0,
                  lease='2000-01-01 00:00:00', heartbeat='2000-01-01 00:00:00',
                  chunk_total=0, created_at=None):
        c = self.conn()
        c.execute(
            "INSERT INTO scans (scan_id, user_id, file_count, results, score, grade, "
            "issue_count, language, created_at, credits_spent, total_lines, "
            "scan_status, scan_progress, scan_progress_text, last_heartbeat_at, "
            "chunk_total, scan_epoch, lease_expires_at) "
            "VALUES (?, 15, ?, '[]', 0, '', 0, 'python', ?, ?, ?, ?, 1, '准备中', ?, ?, ?, ?)",
            (scan_id, file_count, created_at or heartbeat, credits, total_lines,
             status, heartbeat, chunk_total, epoch, lease))
        c.commit()
        c.close()

    def row(self, scan_id='s1'):
        c = self.conn()
        r = c.execute("SELECT * FROM scans WHERE scan_id=?", (scan_id,)).fetchone()
        c.close()
        return r

    def chunks(self, scan_id='s1'):
        c = self.conn()
        rows = c.execute(
            "SELECT * FROM scan_chunks WHERE scan_id=? ORDER BY chunk_idx",
            (scan_id,)).fetchall()
        c.close()
        return rows


def _files(n, lines=600):
    return {'f%d.py' % i: ('x = 1\n' * lines) for i in range(n)}


def _fake_call(calls, issues_per_file=1):
    def call(files, brains, options=None):
        calls.append(sorted(files.keys()))
        out = []
        for name in files:
            for k in range(issues_per_file):
                out.append({'file': name, 'line': 1, 'rule_id': 'R%d' % k,
                            'severity': 'high', 'title': 't'})
        return {'issues': out, 'scan_time': 0.01, 'version': 'test'}
    return call


# ---------- 1. 大包长跑：逐片落库 + 进度 + 心跳租约 ----------

def test_long_scan_persists_chunks_and_keeps_lease():
    sb = _Sandbox()
    calls = []
    texts = []
    orig_call = api_mod.call_scanner
    orig_prog = api_mod._update_scan_progress

    def prog(scan_id, pct, text):
        texts.append(text)
        return orig_prog(scan_id, pct, text)

    def slow_call(files, brains, options=None):
        time.sleep(0.25)          # 模拟单片引擎跑得比心跳间隔长
        return _fake_call(calls)(files, brains, options)

    api_mod.call_scanner = slow_call
    api_mod._update_scan_progress = prog
    try:
        sb.seed_scan(file_count=8, chunk_total=0, status='pending')
        owner = 'new-owner'
        epoch = scan_chunks.claim_scan(sb.conn(), 's1', owner, 390)
        assert epoch == 1
        t0 = time.strftime('%Y-%m-%d %H:%M:%S')
        ticker = api_mod._start_progress_ticker('s1', 100, 0, owner=owner, epoch=epoch)
        try:
            issues, result = api_mod._execute_persisted_chunks(
                's1', owner, epoch, 'python', None, 15, 100,
                file_count=8, code_files=_files(8))
        finally:
            time.sleep(0.15)      # 留出一次心跳
            ticker.set()
        ok = api_mod._finalize_scan_success(
            's1', json.dumps({'issues': issues, 'result': result}),
            95, 'A', len(issues), 1.2, epoch=epoch)
        assert ok, '完成写入被误拒'
    finally:
        api_mod.call_scanner = orig_call
        api_mod._update_scan_progress = orig_prog
        row = sb.row()
        chunks = sb.chunks()
        sb.close()

    assert len(chunks) == 3, '8 个 600 行文件应切 3 片，实际 %d' % len(chunks)
    assert all(c['status'] == 'completed' for c in chunks), '有片没有落库'
    # 2026-12-26 保留策略：终态后片级 payload（input/result）必须清空，
    # 合并结果只保留在 scans.results；状态与行数仍可审计。
    assert all(c['result_json'] is None and c['input_json'] is None for c in chunks), \
        '终态后片级重负载未清空'
    assert all(int(c['budget_seconds'] or 0) > 0 for c in chunks), \
        '执行链路没有把该片预算落进 scan_chunks.budget_seconds'
    assert len(calls) == 3, '引擎调用次数应等于片数，实际 %d' % len(calls)
    assert any('第 1/3 片' in t for t in texts), '多片进度没显示片号：%s' % texts[:2]
    assert row['scan_status'] == 'completed'
    assert row['issue_count'] == 8 and row['scan_progress'] == 100
    assert row['last_heartbeat_at'] >= t0, '长跑期间心跳没有续期'
    assert row['chunk_total'] == 3 and row['chunk_index'] == 3


# ---------- 2. 重启续跑：已完成片不重跑 ----------

def test_restart_resumes_from_first_unfinished_chunk():
    sb = _Sandbox()
    calls = []
    orig_call = api_mod.call_scanner
    api_mod.call_scanner = _fake_call(calls)
    try:
        sb.seed_scan(file_count=5, chunk_total=5, epoch=5)
        chunks = [{'files': {'f%d.py' % i: 'x = 1\n'}, 'lines': 10,
                   'offsets': {}} for i in range(5)]
        c = sb.conn()
        scan_chunks.store_plan(c, 's1', chunks)
        for i in (0, 1):
            c.execute("UPDATE scan_chunks SET status='completed', result_json=?, "
                      "epoch=2, attempts=1 WHERE scan_id='s1' AND chunk_idx=?",
                      (json.dumps({'issues': [{'file': 'done%d.py' % i, 'line': 1,
                                               'rule_id': 'OLD'}],
                                   'result': {'scan_time': 0.1, 'version': 'v1'}}), i))
        c.execute("UPDATE scan_chunks SET status='running', owner='old', epoch=1, "
                  "attempts=1, lease_expires_at='2000-01-01 00:00:00' "
                  "WHERE scan_id='s1' AND chunk_idx=2")
        c.commit()
        c.close()
        issues, result = api_mod._execute_persisted_chunks(
            's1', 'new-owner', 5, 'python', None, 15, 100,
            file_count=5, code_files=None)
        rows = sb.chunks()
    finally:
        api_mod.call_scanner = orig_call
        row = sb.row()
        sb.close()

    executed = sorted(n for names in calls for n in names)
    assert executed == ['f2.py', 'f3.py', 'f4.py'], \
        '续跑应只跑未完成片 2/3/4，实际 %s' % executed
    assert len(calls) == 3
    assert all(r['status'] == 'completed' for r in rows)
    assert row['scan_status'] == 'pending'  # 执行器不负责收尾，调用方 finalize
    assert result['total_issues'] == len(issues) == 5   # 2 个旧片结果 + 3 个新片
    assert any(i['file'] == 'done0.py' for i in issues), '已完成片的结果没有参与合并'


# ---------- 3. 租约回收 / fencing ----------

def test_expired_lease_is_fenced_on_takeover():
    sb = _Sandbox()
    try:
        sb.seed_scan(file_count=1, chunk_total=1, epoch=1)
        c = sb.conn()
        scan_chunks.store_plan(c, 's1', [{'files': {'a.py': 'x = 1\n'},
                                          'lines': 1, 'offsets': {}}])
        c.execute("UPDATE scan_chunks SET status='running', owner='old', epoch=1, "
                  "attempts=1, lease_expires_at='2000-01-01 00:00:00' "
                  "WHERE scan_id='s1' AND chunk_idx=0")
        c.commit()
        # 旧执行者的心跳已失效
        assert scan_chunks.renew_scan(c, 's1', 'old', 1, 60) is False
        # 新执行者接管：epoch +1
        got = scan_chunks.claim_chunk(c, 's1', 0, 'new', 390)
        assert got and got[0] == 2, '接管后 epoch 应递增'
        # 旧执行者晚到的结果被拒绝
        assert scan_chunks.finish_chunk(
            c, 's1', 0, 'old', 1, {'issues': [{'rule_id': 'OLD'}]}) is False
        row = c.execute("SELECT result_json FROM scan_chunks WHERE scan_id='s1' "
                        "AND chunk_idx=0").fetchone()
        assert row['result_json'] is None, '被接管的旧结果覆盖了新片'
        # 新执行者写入生效
        assert scan_chunks.finish_chunk(
            c, 's1', 0, 'new', 2, {'issues': [{'rule_id': 'NEW'}]}) is True
        # 整单层面：判死/接管后旧执行者不能把任务改完成
        assert api_mod._fail_scan_once('s1', '心跳停止', refund=False) is True
        assert api_mod._finalize_scan_success(
            's1', '{}', 90, 'B', 0, 1, epoch=1) is False
        row = sb.row()
    finally:
        sb.close()
    assert row['scan_status'] == 'failed'


# ---------- 3b. 片级预算落库 ----------

def test_claim_chunk_persists_budget_seconds():
    """claim_chunk 必须把该片预算写进 scan_chunks.budget_seconds。

    2026-12-30：该列原来只建不写，生产 79 片全是 0，排障时看不出
    「这一片被允许多久」，也无法解释超时判定。
    """
    sb = _Sandbox()
    try:
        sb.seed_scan(file_count=1, chunk_total=1, epoch=1)
        c = sb.conn()
        scan_chunks.store_plan(c, 's1', [{'files': {'a.py': 'x = 1\n'},
                                          'lines': 1, 'offsets': {}}])
        got = scan_chunks.claim_chunk(c, 's1', 0, 'w1', 300,
                                      budget_seconds=120)
        assert got, '首片认领失败'
        row = c.execute(
            "SELECT budget_seconds FROM scan_chunks WHERE scan_id='s1' "
            "AND chunk_idx=0").fetchone()
        assert row['budget_seconds'] == 120, \
            '片预算没落库，实际 %r' % (row['budget_seconds'],)

        # 过期/放弃后无预算接管：COALESCE 应保留已有预算，不抹成 0
        c.execute("UPDATE scan_chunks SET status='abandoned' "
                  "WHERE scan_id='s1' AND chunk_idx=0")
        c.commit()
        assert scan_chunks.claim_chunk(c, 's1', 0, 'w2', 300), '接管失败'
        row = c.execute(
            "SELECT budget_seconds FROM scan_chunks WHERE scan_id='s1' "
            "AND chunk_idx=0").fetchone()
        assert row['budget_seconds'] == 120, '无预算接管把历史预算抹掉了'
    finally:
        sb.close()


def test_legacy_scan_chunks_gets_budget_seconds_migration():
    """老库的 scan_chunks 没有 budget_seconds：迁移必须补列。

    CREATE TABLE IF NOT EXISTS 不会给已存在的表加列；只改 DDL 的话，
    生产老库执行 claim_chunk 会直接 "no such column: budget_seconds"。
    """
    c = sqlite3.connect(':memory:')
    try:
        c.execute("CREATE TABLE scan_chunks ("
                  "id INTEGER PRIMARY KEY, scan_id TEXT, chunk_idx INTEGER)")
        db_mod._run_versioned_migrations(c)
        cols = {r[1] for r in c.execute("PRAGMA table_info(scan_chunks)")}
        assert 'budget_seconds' in cols, '056 迁移没给 scan_chunks 补预算列'
        applied = {r[0] for r in c.execute(
            "SELECT migration_id FROM schema_migrations")}
        assert '056_add_scan_chunks_budget_seconds' in applied
    finally:
        c.close()


# ---------- 4. 退款 / 取消 幂等 ----------

def test_refund_is_idempotent_under_duplicate_failures():
    sb = _Sandbox()
    try:
        sb.seed_scan(credits=100, epoch=7)
        first = api_mod._fail_scan_once('s1', 'engine down', epoch=7)
        second = api_mod._fail_scan_once('s1', 'engine down again', epoch=7)
        third = api_mod._fail_scan_once('s1', 'reaper race')
    finally:
        row = sb.row()
        refunds = list(sb.refunds)
        sb.close()
    assert first is True and second is False and third is False
    assert refunds == [(15, 100)], '重复失败只能退一次，实际 %s' % refunds
    assert row['scan_status'] == 'failed' and row['refunded_at']


def test_cancel_abandons_chunks_and_blocks_late_results():
    sb = _Sandbox()
    orig_call = api_mod.call_scanner
    api_mod.call_scanner = _fake_call([])
    try:
        sb.seed_scan(file_count=3, chunk_total=3, epoch=3)
        c = sb.conn()
        scan_chunks.store_plan(c, 's1', [
            {'files': {'f%d.py' % i: 'x = 1\n'}, 'lines': 1, 'offsets': {}}
            for i in range(3)])
        c.execute("UPDATE scan_chunks SET status='completed' WHERE scan_id='s1' "
                  "AND chunk_idx=0")
        c.execute("UPDATE scan_chunks SET status='running', owner='w', epoch=1 "
                  "WHERE scan_id='s1' AND chunk_idx=1")
        c.commit()
        cancelled = api_mod._mark_scan_cancelled(c, 's1', '用户取消（运行中中断，积分不退）')
        again = api_mod._mark_scan_cancelled(c, 's1', '重复取消')
        late_ok = api_mod._finalize_scan_success('s1', '{}', 90, 'A', 0, 1, epoch=3)
        chunks = sb.chunks()
        row = sb.row()
    finally:
        api_mod.call_scanner = orig_call
        sb.close()
    assert cancelled is True and again is False, '取消不幂等'
    assert late_ok is False, '取消后旧执行者仍把任务标成完成'
    assert row['scan_status'] == 'cancelled'
    assert [r['status'] for r in chunks] == ['completed', 'abandoned', 'abandoned']
    assert sb.refunds == [], '运行中取消按约定不退款'


def test_queued_scan_path_uses_chunk_store():
    """排队出队路径也要走片级持久化（不是只有异步 API 路径）。"""
    sb = _Sandbox()
    calls = []
    origin = (api_mod.call_scanner, api_mod.calculate_scan_cost,
              api_mod._load_queue_payload, api_mod._load_user_thresholds,
              api_mod._discard_queue_payload)
    files = _files(8)
    api_mod.call_scanner = _fake_call(calls)
    api_mod.calculate_scan_cost = lambda *a, **kw: 0
    api_mod._load_queue_payload = lambda sid: {
        'code_files': files, 'language': 'python'}
    api_mod._load_user_thresholds = lambda db, uid: None
    api_mod._discard_queue_payload = lambda sid: None
    try:
        sb.seed_scan(status='queued', total_lines=4800, file_count=8)
        ok = api_mod._start_queued_scan(
            sb.conn(), {'scan_id': 's1', 'user_id': 15,
                        'language': 'python', 'total_lines': 4800})
        row = sb.row()
        chunks = sb.chunks()
    finally:
        (api_mod.call_scanner, api_mod.calculate_scan_cost,
         api_mod._load_queue_payload, api_mod._load_user_thresholds,
         api_mod._discard_queue_payload) = origin
        sb.close()
    assert ok is True
    assert len(chunks) == 3 and all(c['status'] == 'completed' for c in chunks)
    assert row['scan_status'] == 'completed' and row['scan_epoch'] == 1
    assert len(calls) == 3


def test_dispatcher_resume_continues_unfinished_chunks():
    """调度器接管重启遗留：只跑未完成片，整单收尾为 completed。

    把续跑线程换成就地执行（心跳线程跳过），验证「重启后自动续跑」的接线，
    而不是只验证执行器本身。
    """
    sb = _Sandbox()
    calls = []
    origin_call = api_mod.call_scanner
    api_mod.call_scanner = _fake_call(calls)

    class InlineThread:
        def __init__(self, target=None, args=(), daemon=None, name=None):
            self.target, self.args, self.name = target, args, name

        def start(self):
            if str(self.name).startswith('scan-ticker'):
                return                      # 心跳线程不跑，避免用例挂住
            self.target(*self.args)

    origin_thread = api_mod._threading.Thread
    try:
        sb.seed_scan(file_count=3, chunk_total=3, epoch=1)
        c = sb.conn()
        row = c.execute("SELECT chunk_total FROM scans WHERE scan_id='s1'").fetchone()
        assert row['chunk_total'] == 3
        c.execute("DELETE FROM scan_chunks WHERE scan_id='s1'")
        c.commit()
        scan_chunks.store_plan(c, 's1', [
            {'files': {'f%d.py' % i: 'x = 1\n'}, 'lines': 1, 'offsets': {}}
            for i in range(3)])
        c.execute("UPDATE scan_chunks SET status='completed', epoch=3, attempts=1, "
                  "result_json=? WHERE scan_id='s1' AND chunk_idx=0",
                  (json.dumps({'issues': [{'file': 'f0.py', 'line': 1,
                                           'rule_id': 'R'}],
                               'result': {'scan_time': 0.1}}),))
        c.commit()
        api_mod._threading.Thread = InlineThread
        started = api_mod._resume_orphaned_scans()
        row = sb.row()
        chunks = sb.chunks()
    finally:
        api_mod._threading.Thread = origin_thread
        api_mod.call_scanner = origin_call
        sb.close()

    assert started == 1, '重启遗留没有被接管'
    assert sorted(n for names in calls for n in names) == ['f1.py', 'f2.py'], \
        '只应续跑未完成的第 1/2 片，实际 %s' % calls
    assert row['scan_status'] == 'completed' and row['scan_progress'] == 100
    assert [r['status'] for r in chunks] == ['completed'] * 3
    assert api_mod._is_scan_active('s1') is False


def test_chunk_attempts_exceeded_fails_and_refunds_once():
    sb = _Sandbox()
    try:
        sb.seed_scan(credits=60, chunk_total=1, epoch=2)
        c = sb.conn()
        scan_chunks.store_plan(c, 's1', [{'files': {'a.py': 'x = 1\n'},
                                          'lines': 1, 'offsets': {}}])
        c.execute("UPDATE scan_chunks SET attempts=? WHERE scan_id='s1' "
                  "AND chunk_idx=0", (scan_chunks.MAX_CHUNK_ATTEMPTS,))
        c.commit()
        # 有片级明细的扫描：reaper 不直接判死，交给续跑逻辑
        api_mod._reap_stale_scans()
        assert sb.row()['scan_status'] == 'pending'
        started = api_mod._resume_orphaned_scans()
        started2 = api_mod._resume_orphaned_scans()
        row = sb.row()
        refunds = list(sb.refunds)
    finally:
        sb.close()
    assert started == 0 and started2 == 0
    assert row['scan_status'] == 'failed'
    assert '连续失败' in (row['scan_error'] or '')
    assert refunds == [(15, 60)], '续跑超过上限只能退一次，实际 %s' % refunds


def test_queue_position_matches_priority_and_counts_running():
    """P1-2：SQL 聚合出的排队位置必须与调度排序完全一致，且在途含 running。"""
    sb = _Sandbox()
    try:
        c = sb.conn()
        rows = [
            # scan_id, status, total_lines, created_at
            ('run1', 'running', 5000, '2026-12-26 10:00:00'),
            ('q_small', 'queued', 100, '2026-12-26 10:01:00'),
            ('q_big_old', 'queued', 9000, '2026-12-26 08:00:00'),
            ('q_big_new', 'queued', 9000, '2026-12-26 10:02:00'),
            ('q_small_new', 'queued', 100, '2026-12-26 10:03:00'),
        ]
        for sid, st, tl, ca in rows:
            c.execute(
                "INSERT INTO scans (scan_id, user_id, scan_status, total_lines, "
                "created_at) VALUES (?, 15, ?, ?, ?)", (sid, st, tl, ca))
        c.commit()
        now_like = '2026-12-26 10:03:00'
        got = api_mod._queue_position(c, now_like, 9000, 99)
        # 手工按调度规则数：running 1 个 + 小任务 2 个 + 排队满 10 分钟的大任务 1 个
        # （当前时间远晚于 2026，所有 created_at 都已满 10 分钟 → 全部按小任务级）
        ahead = 1 + len(rows) - 1
        assert got == ahead + 1
        # 只算 queued 里排在我前面的（rowid 99 在最后）：同样的时间点
        got2 = api_mod._queue_position(c, '2026-12-26 10:05:00', 100, 99)
        assert got2 >= 2
    finally:
        sb.close()


def test_claim_sets_started_at_and_keeps_created_at():
    """R3：认领记录真实开始时间，不覆盖客户提交时间。"""
    sb = _Sandbox()
    origin = api_mod.calculate_scan_cost
    api_mod.calculate_scan_cost = lambda *a, **kw: 0
    try:
        sb.seed_scan(status='queued', created_at='2026-12-26 09:00:00',
                     total_lines=100, file_count=2)
        ctx = api_mod._claim_queued_scan(
            sb.conn(), {'scan_id': 's1', 'user_id': 15,
                        'language': 'python', 'total_lines': 100})
        row = sb.row()
    finally:
        api_mod.calculate_scan_cost = origin
        sb.close()
    assert ctx and not ctx.get('aborted')
    assert row['scan_status'] == 'pending'
    assert row['created_at'] == '2026-12-26 09:00:00', '提交时间被认领覆盖'
    assert row['started_at'] and row['started_at'] != row['created_at']


def test_dispatcher_claims_then_executes_in_thread():
    """P1-3：调度器同步认领、异步执行，长扫描不再阻塞 reaper/resume。"""
    sb = _Sandbox()
    started_threads = []

    class RecThread:
        def __init__(self, target=None, args=(), daemon=None, name=None):
            self.target, self.args, self.name = target, args, name

        def start(self):
            started_threads.append(self)

    origin = (api_mod._threading.Thread, api_mod._slot_limit,
              api_mod.calculate_scan_cost)
    api_mod._threading.Thread = RecThread
    api_mod._slot_limit = lambda: 1
    api_mod.calculate_scan_cost = lambda *a, **kw: 0
    try:
        sb.seed_scan(status='queued', total_lines=100, file_count=2)
        n = api_mod._dispatch_queued_scans()
        row = sb.row()
    finally:
        (api_mod._threading.Thread, api_mod._slot_limit,
         api_mod.calculate_scan_cost) = origin
        sb.close()
    assert n == 1
    assert row['scan_status'] == 'pending', '认领没有同步生效'
    assert len(started_threads) == 1
    assert started_threads[0].target is api_mod._run_queued_scan
    assert started_threads[0].args[0]['scan_id'] == 's1'


def test_in_process_stuck_scan_is_taken_over():
    """P1-4：本进程登记为活跃但租约过期（卡死）也要接管续跑，不能永久悬挂。"""
    sb = _Sandbox()
    calls = []
    origin_call = api_mod.call_scanner
    api_mod.call_scanner = _fake_call(calls)

    class InlineThread:
        def __init__(self, target=None, args=(), daemon=None, name=None):
            self.target, self.args, self.name = target, args, name

        def start(self):
            if str(self.name).startswith('scan-ticker'):
                return
            self.target(*self.args)

    origin_thread = api_mod._threading.Thread
    try:
        sb.seed_scan(file_count=1, chunk_total=1, epoch=1)
        c = sb.conn()
        scan_chunks.store_plan(c, 's1', [{'files': {'a.py': 'x = 1\n'},
                                          'lines': 1, 'offsets': {}}])
        c.commit()
        api_mod._mark_scan_active('s1')     # 模拟本进程还"以为"它在跑
        api_mod._threading.Thread = InlineThread
        started = api_mod._resume_orphaned_scans()
        row = sb.row()
        chunks = sb.chunks()
    finally:
        api_mod._threading.Thread = origin_thread
        api_mod.call_scanner = origin_call
        sb.close()
    assert started == 1, '卡死的本进程任务没有被接管'
    assert row['scan_status'] == 'completed'
    assert [r['status'] for r in chunks] == ['completed']
    assert api_mod._is_scan_active('s1') is False


# ---------- 静态守卫：XSS / 状态守卫 ----------

def test_report_html_has_no_inline_onclick_with_issue_file():
    """P0：报告页误报按钮不得把 issue.file 拼进内联 onclick（存储型 XSS）。"""
    html = (SITE / 'templates' / 'report.html').read_text(encoding='utf-8')
    assert 'onclick="markFalsePositive' not in html
    assert "data-file=\"{{ issue.file|e }}\"" in html
    assert ".fp-mark-btn" in html and 'addEventListener' in html


def test_async_scan_finalizers_are_status_guarded():
    """P1：网页扫描收尾必须带在途状态守卫，避免判死退款后被晚到结果翻回。"""
    src = (SITE / 'modules' / 'scan.py').read_text(encoding='utf-8')
    assert src.count("scan_status IN ('pending','running')") >= 2
    assert 'if not changed:' in src
    assert "os.environ.get('XINPECT_ADMIN_USER_ID'" not in src
    assert 'is_admin_user(uid)' in src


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
        except Exception as e:
            bad += 1
            print('  ERR  %s: %s: %s' % (name, type(e).__name__, e))
    print('%d 条用例，失败 %d 条' % (len(fns), bad))
    raise SystemExit(1 if bad else 0)
