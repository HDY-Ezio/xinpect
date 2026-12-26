# -*- coding: utf-8 -*-
"""产品口径批次（2026-12-26）守卫用例。

覆盖老板确认的 9 项：
1. 每日免费额度强制执行 + 匿名 IP+日期唯一键（NULL/remote_addr）
2. API Key 只展示遮罩，明文不落到仪表盘
3. 免登录试扫接入统一槽位，满槽直接 429
4. 压缩包累计解压 / 条目数上限，超限明确报错
5. scan_chunks 终态清 payload + retention 清孤儿行
6. queue_system 模块与入口启动彻底移除
7. 耗时口径：submitted_at 原始时间，elapsed 真实总时长
8. /api/report-error 按 IP+vid 限流、邮件异步、无默认收件人
9. 退款 ref_id 统一 scan_id，历史 key_id 不回填

不依赖 pytest fixture：pytest 与直跑都能执行。
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

SITE = Path(__file__).resolve().parent.parent
if str(SITE) not in sys.path:
    sys.path.insert(0, str(SITE))

# 独立空库：导入 app / modules 之前就指过去，避免碰生产库
_TMPDIR = tempfile.mkdtemp(prefix='xp-policy-')
os.environ['XINPECT_DB_PATH'] = os.path.join(_TMPDIR, 'site.db')
os.environ.setdefault('XINPECT_SECRET', 'test-secret-' + '0' * 40)
os.environ.pop('ALERT_EMAIL', None)

import app as app_mod                      # noqa: E402
from modules import api as api_mod         # noqa: E402
from modules import auth as auth_mod       # noqa: E402
from modules import db as db_mod           # noqa: E402
from modules import free_try               # noqa: E402
from modules import helpers as helpers_mod  # noqa: E402
from modules import scan as scan_mod       # noqa: E402
from modules import scan_chunks            # noqa: E402
from modules import scoring                # noqa: E402

# 同一 pytest 进程里可能已有别的测试先导入了 modules（constants 缓存了默认库路径），
# 这里显式把 DB 指到隔离库，避免用例把数据写进站点库、影响后续用例。
_ORIG_DB_PATH = db_mod.DB_PATH
db_mod.DB_PATH = os.path.join(_TMPDIR, 'site.db')
db_mod.init_db()


def teardown_module(module):
    """跑完把库路径还原，别把隔离库漏给同进程的其他测试。"""
    db_mod.DB_PATH = _ORIG_DB_PATH


def _today():
    return datetime.now().strftime('%Y-%m-%d')


def _ctx(headers=None, remote_addr=''):
    return app_mod.app.test_request_context(
        '/', headers=headers or {}, environ_base={'REMOTE_ADDR': remote_addr})


def _anon_ip(tag):
    """每个用例用唯一 IP，避免共享今天的匿名额度桶。"""
    return {'X-Real-IP': '198.51.100.%d' % tag}


# ============================================================
# 1. 每日免费额度
# ============================================================

def test_anonymous_daily_usage_accumulates_on_ip_key():
    """匿名行按 (date, ip) 唯一：两次调用必须落在同一行并累加。

    历史 bug：user_id 为 NULL 时 UNIQUE(date,user_id,ip) 不生效，
    ON CONFLICT 永远不触发，每次插入一行 count=1 → 额度永远用不完。
    """
    headers = _anon_ip(11)
    with _ctx(headers=headers):
        before = scoring.get_daily_usage()
        scoring.increment_daily_usage()
        scoring.increment_daily_usage()
        after = scoring.get_daily_usage()
    assert after - before == 2, '匿名额度没有累加：%s -> %s' % (before, after)

    conn = sqlite3.connect(db_mod.DB_PATH)
    try:
        rows = conn.execute(
            "SELECT count FROM daily_usage WHERE date=? AND ip=? AND user_id IS NULL",
            (_today(), '198.51.100.11')).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1, '同一 IP 同一天出现了 %d 行' % len(rows)
    assert rows[0][0] >= 2


def test_daily_usage_never_writes_null_ip():
    """remote_addr 缺失时不能写 NULL（否则唯一键失效）。"""
    with _ctx(remote_addr=''):
        scoring.increment_daily_usage()
    conn = sqlite3.connect(db_mod.DB_PATH)
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM daily_usage WHERE ip IS NULL OR ip=''").fetchone()[0]
    finally:
        conn.close()
    assert n == 0, '出现了 ip 为 NULL/空 的额度行'


def test_daily_limit_enforced_and_scan_returns_429():
    """超限时 /scan 必须 429（以前只调用 check_daily_limit 不看返回值）。"""
    old_limit = scoring.DAILY_LIMIT_FREE
    old_check = scan_mod.check_daily_limit
    scoring.DAILY_LIMIT_FREE = 1
    try:
        with _ctx(headers=_anon_ip(12)):
            scoring.increment_daily_usage()
            allowed, remaining = scoring.check_daily_limit()
        assert not allowed and remaining == 0, '额度用完仍被放行'

        scan_mod.check_daily_limit = lambda: (False, 0)
        client = app_mod.app.test_client()
        resp = client.post('/scan', headers={'X-Requested-With': 'XMLHttpRequest'},
                           data={})
    finally:
        scoring.DAILY_LIMIT_FREE = old_limit
        scan_mod.check_daily_limit = old_check

    assert resp.status_code == 429, '超限返回 %s' % resp.status_code
    body = resp.get_json()
    assert body.get('code') == 'daily_limit_reached'
    assert body.get('upgrade_url') == '/pricing'


# ============================================================
# 2. API Key 遮罩
# ============================================================

def test_api_key_dashboard_never_exposes_plaintext():
    conn = sqlite3.connect(db_mod.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "INSERT INTO api_keys (user_id, api_key, name, is_active) "
            "VALUES (?, ?, 'default', 1)", (9101, 'xk_plaintext_secret_value'))
        conn.commit()
        data = auth_mod._dashboard_api_keys_data({'id': 9101}, False, conn)
    finally:
        conn.close()

    assert 'user_api_key' not in data, '仍把完整密钥传给模板'
    dumped = json.dumps(data, ensure_ascii=False)
    assert 'plaintext' not in dumped, '返回值里出现了完整密钥'
    assert data['has_key'] is True
    assert data['masked_key'].endswith('***')
    template = (SITE / 'templates' / 'dashboard' / 'api_keys.html').read_text(encoding='utf-8')
    assert '{{ user_api_key }}' not in template, '模板还在渲染完整密钥'


# ============================================================
# 3. 试扫统一槽位
# ============================================================

def test_try_scan_slot_shares_global_counter():
    old_slot, old_active = api_mod._slot_limit, api_mod.active_scan_count
    old_try = free_try._TRY_ACTIVE
    free_try._TRY_ACTIVE = 0
    api_mod._slot_limit = lambda: 1
    try:
        api_mod.active_scan_count = lambda db=None: 1
        assert free_try._acquire_try_slot() is False, '主站在跑时试扫仍占槽'

        api_mod.active_scan_count = lambda db=None: 0
        assert free_try._acquire_try_slot() is True
        assert free_try._acquire_try_slot() is False, '试扫自己不计入槽位'
        free_try._release_try_slot()
        assert free_try._acquire_try_slot() is True
    finally:
        free_try._TRY_ACTIVE = old_try
        api_mod._slot_limit = old_slot
        api_mod.active_scan_count = old_active


# ============================================================
# 4. 压缩包上限
# ============================================================

class _FakeUpload:
    def __init__(self, filename, data):
        self.filename = filename
        self._data = data

    def read(self):
        return self._data


def _make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_archive_entry_limit_reports_clearly():
    old_entries = scan_mod.SCAN_ARCHIVE_MAX_ENTRIES
    scan_mod.SCAN_ARCHIVE_MAX_ENTRIES = 3
    try:
        payload = _make_zip({'f%d.py' % i: 'x = 1' for i in range(4)})
        try:
            scan_mod._extract_code_from_archive(_FakeUpload('bomb.zip', payload))
        except scan_mod.ArchiveLimitError as exc:
            assert '条目数' in str(exc)
        else:
            raise AssertionError('条目超限没有报错')
    finally:
        scan_mod.SCAN_ARCHIVE_MAX_ENTRIES = old_entries


def test_archive_bytes_limit_reports_clearly():
    old_bytes = scan_mod.SCAN_MAX_BYTES
    scan_mod.SCAN_MAX_BYTES = 200
    try:
        payload = _make_zip({'big.py': 'a' * 5000})
        try:
            scan_mod._extract_code_from_archive(_FakeUpload('big.zip', payload))
        except scan_mod.ArchiveLimitError as exc:
            assert '解压' in str(exc) or '上限' in str(exc)
        else:
            raise AssertionError('解压体积超限没有报错')
    finally:
        scan_mod.SCAN_MAX_BYTES = old_bytes


def test_archive_within_limits_still_works():
    payload = _make_zip({'a.py': 'print(1)'})
    out = scan_mod._extract_code_from_archive(_FakeUpload('ok.zip', payload))
    assert out.get('a.py') == 'print(1)'


# ============================================================
# 5. scan_chunks 保留策略
# ============================================================

def test_chunk_payloads_cleared_after_terminal_and_orphans_purged():
    conn = sqlite3.connect(db_mod.DB_PATH)
    conn.row_factory = sqlite3.Row
    sid = 'policy_chunk_scan'
    try:
        scan_chunks.ensure_tables(conn)
        conn.execute("INSERT INTO scans (scan_id, created_at) VALUES (?, ?)",
                     (sid, '2026-12-26 10:00:00'))
        conn.commit()
        scan_chunks.store_plan(conn, sid, [
            {'files': {'a.py': 'x=1'}, 'lines': 1, 'offsets': {}},
        ])
        owner = 'unit-test-owner'
        claimed = scan_chunks.claim_chunk(conn, sid, 0, owner, 60)
        assert claimed is not None
        epoch, _attempts = claimed
        assert scan_chunks.finish_chunk(
            conn, sid, 0, owner, epoch, {'issues': [], 'result': {'ok': True}})

        # 终态清理：payload 置空，状态/行数保留
        scan_chunks.clear_payloads(conn, sid)
        row = conn.execute(
            "SELECT input_json, result_json, status, lines FROM scan_chunks "
            "WHERE scan_id=? AND chunk_idx=0", (sid,)).fetchone()
        assert row['input_json'] is None and row['result_json'] is None
        assert row['status'] == 'completed' and row['lines'] == 1

        # 孤儿行：scans 里不存在的 scan_id
        conn.execute(
            "INSERT INTO scan_chunks (scan_id, chunk_idx, status) VALUES ('ghost', 0, 'pending')")
        conn.commit()
        assert scan_chunks.purge_orphans(conn, apply=False) >= 1
        scan_chunks.purge_orphans(conn, apply=True)
        left = conn.execute(
            "SELECT COUNT(*) FROM scan_chunks WHERE scan_id='ghost'").fetchone()[0]
        assert left == 0
    finally:
        # 别把在途/测试单留在库里影响后续用例（尤其槽位计数）
        conn.execute("DELETE FROM scan_chunks WHERE scan_id IN (?, 'ghost')", (sid,))
        conn.execute("DELETE FROM scans WHERE scan_id=?", (sid,))
        conn.commit()
        conn.close()


# ============================================================
# 6. queue_system 移除
# ============================================================

def test_queue_system_removed_everywhere():
    assert not (SITE / 'queue_system').exists(), 'queue_system 目录还在'
    app_src = (SITE / 'app.py').read_text(encoding='utf-8')
    assert 'queue_worker' not in app_src and 'queue_api' not in app_src
    assert 'start_worker_thread' not in app_src
    upload_src = (SITE / 'templates' / 'upload.html').read_text(encoding='utf-8')
    assert "fetch('/api/queue/" not in upload_src, '上传页仍在调用已删除的队列接口'
    assert 'submitToQueue' not in upload_src, '上传页还留着排队提交流程'


# ============================================================
# 7. 耗时口径
# ============================================================

def test_elapsed_is_queue_plus_execution_for_terminal():
    now = datetime.now()
    created = (now - timedelta(minutes=10)).strftime('%Y-%m-%d %H:%M:%S')
    started = (now - timedelta(minutes=4)).strftime('%Y-%m-%d %H:%M:%S')
    # 排队 6 分钟 + 执行 120 秒 = 480 秒
    got = helpers_mod.total_elapsed_seconds(created, started, 120, 'completed')
    assert abs(got - 480) <= 1, '终态总耗时=%s' % got


def test_elapsed_running_counts_queue_time():
    created = (datetime.now() - timedelta(minutes=10)).strftime('%Y-%m-%d %H:%M:%S')
    got = helpers_mod.total_elapsed_seconds(created, None, None, 'pending')
    assert 590 <= got <= 601, '执行中应包含排队时间：%s' % got


def test_claim_preserves_created_at_and_sets_started_at():
    conn = sqlite3.connect(db_mod.DB_PATH)
    conn.row_factory = sqlite3.Row
    sid = 'policy_claim_scan'
    try:
        created = '2026-12-26 09:00:00'
        conn.execute(
            "INSERT INTO scans (scan_id, user_id, scan_status, created_at, "
            "language, total_lines, credits_spent) VALUES (?, NULL, 'queued', ?, "
            "'python', 0, 0)", (sid, created))
        conn.commit()
        ctx = api_mod._claim_queued_scan(conn, conn.execute(
            "SELECT scan_id, user_id, language, total_lines FROM scans "
            "WHERE scan_id=?", (sid,)).fetchone())
        assert ctx is not None
        row = conn.execute(
            "SELECT created_at, started_at, scan_status FROM scans WHERE scan_id=?",
            (sid,)).fetchone()
        assert row['created_at'] == created, '认领覆盖了原始提交时间'
        assert row['started_at'], '认领没有记录真正开始时间'
        assert row['scan_status'] == 'pending'
    finally:
        conn.execute("DELETE FROM scans WHERE scan_id=?", (sid,))
        conn.commit()
        conn.close()


# ============================================================
# 8. report-error 限流 / 异步邮件 / 无默认收件人
# ============================================================

def test_report_error_rate_limited_by_ip_and_vid():
    old_max = app_mod.REPORT_ERROR_MAX_PER_WINDOW
    app_mod.REPORT_ERROR_MAX_PER_WINDOW = 3
    app_mod._report_error_hits.clear()
    try:
        client = app_mod.app.test_client()
        codes = []
        for _ in range(5):
            r = client.post('/api/report-error', json={'message': 'unit-test boom'})
            codes.append(r.status_code)
    finally:
        app_mod.REPORT_ERROR_MAX_PER_WINDOW = old_max
        app_mod._report_error_hits.clear()
    assert codes[:3] == [200, 200, 200], '前 3 次不该被拦：%s' % codes
    assert codes[3] == 429 and codes[4] == 429, '第 4 次起应 429：%s' % codes


def test_alert_email_has_no_default_recipient():
    os.environ.pop('ALERT_EMAIL', None)
    os.environ['SMTP_USER'] = 'sender@example.com'
    os.environ['SMTP_PASSWORD'] = 'secret'
    try:
        assert helpers_mod.send_alert_email('subject', 'body') is False
    finally:
        os.environ.pop('SMTP_USER', None)
        os.environ.pop('SMTP_PASSWORD', None)


# ============================================================
# 9. 退款 ref_id
# ============================================================

def test_refund_ref_id_is_scan_id_and_idempotent():
    conn = sqlite3.connect(db_mod.DB_PATH)
    conn.row_factory = sqlite3.Row
    uid = 9201
    try:
        conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES (?, ?, 'x')",
            (uid, 'policy9@example.com'))
        conn.commit()
    finally:
        conn.close()

    with app_mod.app.app_context():
        db = db_mod.get_db()
        assert api_mod._refund_once(db, uid, 'scan_policy_9', 10, '单元测试退款')
        db.commit()
        # 第二次同 scan_id 不再发放
        assert api_mod._refund_once(db, uid, 'scan_policy_9', 10, '单元测试退款')
        db.commit()
        rows = db.execute(
            "SELECT ref_id, ref_type FROM credit_transactions WHERE user_id=?",
            (uid,)).fetchall()

    assert len(rows) == 1, '退款重复发放：%s 条' % len(rows)
    assert rows[0]['ref_id'] == 'scan_policy_9'
    assert rows[0]['ref_type'] == 'refund'


if __name__ == '__main__':
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                print('PASS', name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print('FAIL', name, '->', exc)
    sys.exit(1 if failed else 0)
