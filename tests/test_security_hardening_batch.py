# -*- coding: utf-8 -*-
"""安全 / 完整性批次（2026-12-27）守卫用例。

覆盖 7 项：
  7.  app.py 重复 onboarding/referral 路由已删除 + 路由清单唯一
  8.  API Key 通道限流（429 + Retry-After，滑动窗口真的生效）
  9.  /api/v1/results/upload 大小/schema 校验、来源标记、服务端复算评分
  10. error_logs 脱敏 + 保留期清理
  11. team_settings 邮箱改成 data-* + 事件委托；邀请邮箱格式校验
  12. 试扫进度 job_id 归属校验
  13. critical_path_monitor：000 处理、8622 覆盖、integrity 每日、503 body 解析

跑法：
    pytest tests/test_security_hardening_batch.py -q
    python3 tests/test_security_hardening_batch.py
"""
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

_TMP = tempfile.mkdtemp(prefix='xp-sec-')
os.environ['XINPECT_DB_PATH'] = os.path.join(_TMP, 'site.db')
os.environ.setdefault('XINPECT_SECRET', 'y' * 40)

from app import app  # noqa: E402
from modules import api as api_mod  # noqa: E402
from modules import free_try, redaction, result_retention, team  # noqa: E402
from modules.db import init_db  # noqa: E402

init_db()

from modules import db as _db_mod  # noqa: E402


def _site_db():
    """当前进程实际生效的站点库路径（每次现取，不能固化）。

    别的用例会临时改写 `modules.db.DB_PATH`（见 tests/test_product_policy_batch.py），
    固化成常量会让「写库」和「app 读库」指向两个文件，API Key 校验必然 401。
    """
    return _db_mod.DB_PATH


def _client():
    # 不要打开 app.config['TESTING']：反正也要用同一份配置。
    return app.test_client()


def _make_key(raw='xk_test_key_for_security_batch'):
    conn = sqlite3.connect(_site_db())
    try:
        conn.execute("INSERT OR IGNORE INTO users (id, email, password_hash, is_vip) "
                     "VALUES (7001, 'sec@example.com', 'x', 1)")
        conn.execute("INSERT OR IGNORE INTO api_keys (id, user_id, api_key, name, is_active) "
                     "VALUES (7001, 7001, ?, 'k', 1)", (raw,))
        conn.commit()
    finally:
        conn.close()
    return raw


# ============================================================
# 7. 路由唯一
# ============================================================

def test_no_duplicate_route_rules():
    seen = {}
    for rule in app.url_map.iter_rules():
        for method in (rule.methods or set()) - {'HEAD', 'OPTIONS'}:
            seen.setdefault((str(rule), method), []).append(rule.endpoint)
    dup = {k: v for k, v in seen.items() if len(set(v)) > 1}
    assert not dup, '存在重复注册的路由（先注册的会静默生效）：%s' % list(dup)[:5]


def test_onboarding_endpoint_owned_by_auth_py():
    endpoints = {r.rule: r.endpoint for r in app.url_map.iter_rules()}
    for path in ('/api/user/onboarding/status', '/api/user/onboarding/complete',
                 '/api/referral/info'):
        ep = endpoints.get(path)
        assert ep, '缺少路由 %s' % path
        assert ep in ('onboarding_status', 'onboarding_complete', 'api_referral_info'), \
            '%s 仍由 app.py 的旧实现接管（%s）' % (path, ep)
    src = open(os.path.join(BASE, 'app.py'), encoding='utf-8').read()
    assert 'def get_onboarding_status' not in src
    assert 'def complete_onboarding' not in src
    assert 'def get_referral_info' not in src


# ============================================================
# 8. 限流
# ============================================================

def test_rate_limit_window_and_retry_after():
    old_max, old_win = api_mod.RATE_LIMIT_MAX, api_mod.RATE_LIMIT_WINDOW
    api_mod.RATE_LIMIT_MAX, api_mod.RATE_LIMIT_WINDOW = 2, 60
    api_mod._rate_limit_store.clear()
    try:
        subject = api_mod._rate_limit_subject('xk_probe_key')
        assert subject.startswith('k:'), '限流键应是 key 指纹，不是明文'
        assert 'xk_probe_key' not in subject
        assert api_mod._check_rate_limit(subject)[0] is True
        assert api_mod._check_rate_limit(subject)[0] is True
        allowed, remain, retry = api_mod._check_rate_limit(subject)
        assert allowed is False and remain == 0 and retry > 0

        with app.test_request_context('/api/v1/scan'):
            resp, code = api_mod._rate_limited_response(retry)
        assert code == 429
        assert resp.headers.get('Retry-After') == str(retry)
        body = json.loads(resp.get_data(as_text=True))
        assert body['code'] == 'rate_limited'
    finally:
        api_mod.RATE_LIMIT_MAX, api_mod.RATE_LIMIT_WINDOW = old_max, old_win
        api_mod._rate_limit_store.clear()


def test_rate_limit_is_wired_into_scan_endpoint():
    src = open(os.path.join(BASE, 'modules', 'api.py'), encoding='utf-8').read()
    assert src.count('_check_rate_limit(_rate_limit_subject(') >= 2, \
        '扫码与上传两条通道都要真的调用限流（此前是死代码）'


# ============================================================
# 9. 上传校验
# ============================================================

def test_upload_rejects_bad_schema():
    key = _make_key()
    c = _client()
    api_mod._rate_limit_store.clear()

    r = c.post('/api/v1/results/upload', headers={'X-API-Key': key},
               json={'results': 'not-an-object'})
    assert r.status_code == 400, r.status_code

    r = c.post('/api/v1/results/upload', headers={'X-API-Key': key},
               json={'results': {'issues': 'nope'}})
    assert r.status_code == 400

    r = c.post('/api/v1/results/upload', headers={'X-API-Key': key},
               json={'results': {'issues': ['not-a-dict']}})
    assert r.status_code == 400


def test_upload_rejects_oversize_and_too_many_issues():
    key = _make_key()
    c = _client()
    old_bytes = os.environ.get('XINPECT_UPLOAD_MAX_BYTES')
    os.environ['XINPECT_UPLOAD_MAX_BYTES'] = '200'
    try:
        api_mod._rate_limit_store.clear()
        big = 'x' * 5000
        r = c.post('/api/v1/results/upload', headers={'X-API-Key': key},
                   json={'results': {'issues': [], 'padding': big}})
        assert r.status_code == 413, r.status_code
        assert json.loads(r.get_data(as_text=True))['code'] == 'payload_too_large'
    finally:
        if old_bytes is None:
            os.environ.pop('XINPECT_UPLOAD_MAX_BYTES', None)
        else:
            os.environ['XINPECT_UPLOAD_MAX_BYTES'] = old_bytes

    old_max = os.environ.get('XINPECT_UPLOAD_MAX_ISSUES')
    os.environ['XINPECT_UPLOAD_MAX_ISSUES'] = '2'
    try:
        api_mod._rate_limit_store.clear()
        issues = [{'rule_id': 'R%d' % i, 'file': 'a.py', 'line': i,
                   'severity': 'low'} for i in range(3)]
        r = c.post('/api/v1/results/upload', headers={'X-API-Key': key},
                   json={'results': {'issues': issues}})
        assert r.status_code == 413
        assert json.loads(r.get_data(as_text=True))['code'] == 'too_many_issues'
    finally:
        if old_max is None:
            os.environ.pop('XINPECT_UPLOAD_MAX_ISSUES', None)
        else:
            os.environ['XINPECT_UPLOAD_MAX_ISSUES'] = old_max


def test_upload_server_recomputes_score_and_marks_source():
    key = _make_key()
    c = _client()
    api_mod._rate_limit_store.clear()
    payload = {
        'source': 'some-random-client',
        'results': {
            # 客户端自称满分：不许采信
            'score': 100, 'grade': 'S',
            'total_lines': 500,
            'files': ['a.py'],
            'issues': [{'rule_id': 'E2-SQL-001', 'file': 'a.py', 'line': 12,
                        'severity': 'critical', 'title': 'SQL 注入',
                        'description': '拼接 SQL', 'brain_id': '2'}],
        },
    }
    r = c.post('/api/v1/results/upload', headers={'X-API-Key': key}, json=payload)
    assert r.status_code == 200, r.get_data(as_text=True)
    body = json.loads(r.get_data(as_text=True))
    assert body['score'] < 100, '客户端自报 100 分不能被采信'
    assert body['client_score_ignored'] is True
    assert body['source'] == 'cli', '未知来源应归一为 cli'

    conn = sqlite3.connect(_site_db())
    try:
        row = conn.execute(
            "SELECT source, score, results FROM scans WHERE scan_id=?",
            (body['scan_id'],)).fetchone()
        audit_row = conn.execute(
            "SELECT event, actor_id, result, detail FROM audit_logs "
            "WHERE target_type='scan' AND target_id=?",
            (body['scan_id'],)).fetchone()
    finally:
        conn.close()
    assert row[0] == 'cli'
    assert row[1] == body['score']
    meta = json.loads(row[2])['upload_meta']
    assert meta['client_score'] == 100 and meta['server_score'] == body['score']
    # 独立审计表：上传动作必须留痕，且不再只依赖 results.upload_meta
    assert audit_row is not None, '上传没有写 audit_logs'
    assert audit_row[0] == 'scan_result_upload'
    assert audit_row[1] == 7001
    assert audit_row[2] == 'ok'
    audit_detail = json.loads(audit_row[3])
    assert audit_detail['server_score'] == body['score']
    assert audit_detail['client_score'] == 100


# ============================================================
# 10. 脱敏 + error_logs 保留期
# ============================================================

def test_redaction_masks_secrets_and_pii():
    text = ('login failed password=hunter2 token=abcd1234 '
            'email=alice@example.com tax_number=91310000MA1K3XYZ8N')
    out = redaction.redact_text(text)
    assert 'hunter2' not in out
    assert 'abcd1234' not in out
    assert 'alice@example.com' not in out, '邮箱必须打码'
    assert '91310000MA1K3XYZ8N' not in out, '税号不能明文落日志'
    assert '***' in out

    payload = {'password': 'p', 'user': {'api_key': 'k', 'note': 'ok'},
               'list': [{'token': 't'}]}
    masked = redaction.redact_obj(payload)
    assert masked['password'] == '***'
    assert masked['user']['api_key'] == '***'
    assert masked['user']['note'] == 'ok'
    assert masked['list'][0]['token'] == '***'

    assert '***' in redaction.mask_email('bob@corp.com')
    # 系统自有域名保留原样，便于排查
    assert redaction.mask_email('ops@xinpect.com') == 'ops@xinpect.com'


def test_error_log_retention_deletes_only_resolved_old_rows():
    path = os.path.join(_TMP, 'logs.db')
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE error_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                     "timestamp TEXT, resolved INTEGER DEFAULT 0)")
        conn.execute("INSERT INTO error_logs (timestamp, resolved) "
                     "VALUES (datetime('now','-200 days'), 1)")   # 该删
        conn.execute("INSERT INTO error_logs (timestamp, resolved) "
                     "VALUES (datetime('now','-200 days'), 0)")   # 未解决，保留
        conn.execute("INSERT INTO error_logs (timestamp, resolved) "
                     "VALUES (datetime('now','-1 days'), 1)")     # 太新，保留
        conn.commit()
    finally:
        conn.close()

    dry = result_retention.purge_error_logs(path, days=90, dry_run=True)
    assert dry['candidates'] == 1 and dry['deleted'] == 0

    done = result_retention.purge_error_logs(path, days=90)
    assert done['deleted'] == 1

    conn = sqlite3.connect(path)
    try:
        left = conn.execute("SELECT count(*) FROM error_logs").fetchone()[0]
    finally:
        conn.close()
    assert left == 2, '未解决与近期记录必须保留'


# ============================================================
# 11. team_settings 邮箱 + 邀请校验
# ============================================================

def test_team_settings_email_not_inlined_in_onclick():
    html = open(os.path.join(BASE, 'templates', 'dashboard', 'team_settings.html'),
                encoding='utf-8').read()
    assert "removeMember({{ m.user_id }}, '{{ m.email }}')" not in html, \
        '邮箱仍被拼进 inline onclick（存储型 XSS）'
    assert 'data-action="remove-member"' in html
    assert 'data-email="{{ m.email }}"' in html
    assert "closest('[data-action=\"remove-member\"]')" in html, '缺少事件委托'


def test_invite_email_validation():
    assert team._EMAIL_RE.match('member@example.com')
    assert team._EMAIL_RE.match('a.b+tag@sub.example.co')
    for bad in ('abc', 'a@b', 'x\'<script>@e.com', '@example.com',
                'user@-bad.com', 'user@example..com'):
        assert not team._EMAIL_RE.match(bad), '应拒绝：%r' % bad
    src = open(os.path.join(BASE, 'modules', 'team.py'), encoding='utf-8').read()
    assert '_EMAIL_RE.match(invitee_email)' in src, '邀请接口必须真的校验邮箱'


# ============================================================
# 12. 试扫进度归属
# ============================================================

def test_try_progress_job_bound_to_vid():
    free_try._JOB_OWNERS.clear()
    jid = 'try-abc-1'
    assert free_try.register_progress_job(jid, 'vid-A') == jid
    assert free_try.progress_job_owner(jid) == 'vid-A'
    # 别人拿同一个 id 注册不生效（避免抢注）
    assert free_try.register_progress_job(jid, 'vid-B') == ''
    assert free_try.progress_job_owner(jid) == 'vid-A'
    # 未登记 / 非法字符
    assert free_try.progress_job_owner('try-never-registered') is None
    assert free_try.register_progress_job('bad id!', 'vid-A') == ''

    # 接口层：未登记 → unknown（不转发事件），他人 → 403
    c = _client()
    r = c.get('/api/try-scan/progress/try-never-registered')
    assert r.status_code == 200
    assert json.loads(r.get_data(as_text=True))['status'] == 'unknown'

    c2 = _client()
    c2.set_cookie('xp_vid', 'vid-B', domain='localhost')
    r2 = c2.get('/api/try-scan/progress/' + jid)
    assert r2.status_code == 403, '他人 job_id 必须 403'


# ============================================================
# 13. 监控
# ============================================================

def _load_monitor():
    path = os.path.join(BASE, 'critical_path_monitor.py')
    spec = importlib.util.spec_from_file_location('cpm', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_api_scan_status_exposes_scan_error():
    """/api/v1/scan/status 必须把库里的 scan_error 带出来。

    staging 复现：scans.scan_error 有值，但响应只有 error（且错误为空时连 error
    都没有），前端/探针读 scan_error 永远是 undefined。两个键都保留。
    """
    key = _make_key()
    conn = sqlite3.connect(_site_db())
    try:
        conn.execute(
            "INSERT OR REPLACE INTO scans "
            "(scan_id, user_id, scan_status, scan_error, score, grade, issue_count, "
            " results, credits_spent, created_at, started_at, duration_seconds, file_count) "
            "VALUES (?, ?, 'failed', ?, 0, 'F', 0, NULL, 3, ?, ?, 1.5, 0)",
            ('s_err_status', 7001, '引擎执行超时', '2026-12-30 10:00:00',
             '2026-12-30 10:00:01'))
        conn.commit()
    finally:
        conn.close()

    r = _client().get('/api/v1/scan/status/s_err_status',
                      headers={'X-API-Key': key})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    body = r.get_json()
    assert 'scan_error' in body, '响应缺少 scan_error 字段'
    assert body['scan_error'] == '引擎执行超时'
    assert body.get('error') == '引擎执行超时', '旧 error 键兼容被破坏'


def test_api_scan_status_has_scan_error_key_even_when_empty():
    key = _make_key()
    conn = sqlite3.connect(_site_db())
    try:
        conn.execute(
            "INSERT OR REPLACE INTO scans "
            "(scan_id, user_id, scan_status, scan_error, score, grade, issue_count, "
            " results, credits_spent, created_at, started_at, duration_seconds, file_count) "
            "VALUES (?, ?, 'pending', NULL, 0, 'F', 0, NULL, 0, ?, NULL, NULL, 0)",
            ('s_err_empty', 7001, '2026-12-30 10:00:00'))
        conn.commit()
    finally:
        conn.close()

    r = _client().get('/api/v1/scan/status/s_err_empty',
                      headers={'X-API-Key': key})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    body = r.get_json()
    assert 'scan_error' in body, '无错误时也必须保留 scan_error 键'
    assert body['scan_error'] is None
    assert 'error' not in body or not body['error']


def test_monitor_zero_code_is_failure_and_body_is_parsed():
    mod = _load_monitor()
    # 000（超时/连不上）必须能说清是「打不通」，不能当成没有端点
    msg = mod.describe_health([{'code': '000', 'elapsed': 10, 'body': ''},
                               {'code': '000', 'elapsed': 20, 'body': ''}])
    assert '打不通' in msg and '2 次' in msg, '000 必须描述为连续打不通'

    # 503 + 非 JSON body：必须把 body 摘要带出来
    msg503 = mod.describe_health([{'code': '503', 'elapsed': 0.3,
                                   'body': 'upstream connect error'}])
    assert '503' in msg503 and 'upstream connect error' in msg503

    src = open(os.path.join(BASE, 'critical_path_monitor.py'), encoding='utf-8').read()
    assert "scanner_health not in ['200', '000']" not in src, '000 不能再被当成正常'
    assert 'xinpect-scanner-blue.service' in src and '8622' in src, '蓝版 8622 未覆盖'


def test_monitor_integrity_check_is_daily():
    mod = _load_monitor()
    state = {}
    assert mod.should_run_daily(state, 'integrity_check') is True
    mod.mark_daily_done(state, 'integrity_check')
    assert mod.should_run_daily(state, 'integrity_check') is False, \
        '同一天内不应重复跑全库 PRAGMA'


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
