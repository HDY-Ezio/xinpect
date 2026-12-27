# -*- coding: utf-8 -*-
"""结果可信度批次（2026-12-27）守卫用例。

覆盖 6 项：
  1. 稳定指纹 + 聚合去重（grouped / raw 两种视图）
  2. 基线增量（baseline_scan_id / baseline_git_sha，默认关闭）
  3. finding_feedback 三分类（团队隔离、幂等）
  4. risk_profile（每千行严重性加权 + 规模归一化 + 分位档）
  5. 报告首屏（Top 必修 + 根因分组 + 原始条目可展开）
  6. benchmark messaging 不再硬编码「误报率低于10%」

跑法：
    pytest tests/test_findings_trust.py -q
    python3 tests/test_findings_trust.py
"""
import json
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

# 隔离库：必须在 import app 之前指定，避免写进站点库
_TMP = tempfile.mkdtemp(prefix='xp-trust-')
os.environ['XINPECT_DB_PATH'] = os.path.join(_TMP, 'site.db')
os.environ.setdefault('XINPECT_SECRET', 'x' * 40)

from modules import findings, scoring  # noqa: E402
from modules.db import init_db  # noqa: E402

init_db()

from modules import db as _db_mod  # noqa: E402


def _site_db():
    """当前进程实际生效的站点库路径（每次现取，不能固化）。

    同一个 pytest 进程里，别的用例会临时改写 `modules.db.DB_PATH`
    （例如 tests/test_product_policy_batch.py 在 import 时换到自己的隔离库，
    跑完再还原）。如果在 import 时把它抄成常量，就会出现「用例写进库 A、
    app 读库 B」，报告页直接 404。所以这里统一走模块属性。
    """
    return _db_mod.DB_PATH


def _issue(rule='E2-SQL-001', file='app.py', line=10, title='SQL 注入',
           desc='用户输入直接拼进 SQL 语句', sev='high', **kw):
    d = {'rule_id': rule, 'file': file, 'line': line, 'title': title,
         'description': desc, 'severity': sev, 'brain_id': '2',
         'code_snippet': 'db.execute("select * from t where id=" + uid)'}
    d.update(kw)
    return d


# ============================================================
# 1. 指纹与聚合
# ============================================================

def test_fingerprint_stable_across_noisy_changes():
    a = _issue(line=10, desc='第 10 行的拼接；耗时 3ms')
    b = _issue(line=10, desc='第 27 行的拼接；耗时 918ms')
    assert findings.fingerprint(a) == findings.fingerprint(b), \
        '描述里的行号/耗时变化不该改变指纹'

    c = _issue(line=99)
    assert findings.fingerprint(a) != findings.fingerprint(c), \
        '不同行必须是不同发现项'

    d = _issue(rule='E2-CMD-001')
    assert findings.fingerprint(a) != findings.fingerprint(d), \
        '不同规则必须分开'


def test_fingerprint_handles_dirty_issue():
    assert findings.fingerprint(None) == ''
    assert findings.fingerprint({'line': 'abc'}) != ''
    assert isinstance(findings.fingerprint({'file': 'a.py'}), str)


def test_aggregate_dedupes_and_groups_by_root_cause():
    issues = [
        _issue(line=10), _issue(line=10),          # 完全重复
        _issue(line=20), _issue(line=30),          # 同规则同标题不同行
        _issue(rule='E5-LOG-002', title='日志泄露', sev='low'),
    ]
    agg = findings.aggregate(issues)
    assert agg['total'] == 5
    assert agg['unique'] == 4, '重复条目应合并为 1 条'
    assert agg['duplicates'] == 1

    groups = agg['groups_by_root_cause']
    sql_group = [g for g in groups if g['rule_id'] == 'E2-SQL-001'][0]
    # count 按「出现次数」计（含被合并的重复条目），file_count 按文件计
    assert sql_group['count'] == 4, '同根因应聚合 4 次出现'
    assert sql_group['file_count'] == 1
    assert groups[0]['severity'] == 'high', '高危组必须排在低危前面'


def test_top_findings_prefers_worst_severity():
    issues = [_issue(sev='low', rule='A', line=1),
              _issue(sev='critical', rule='B', line=2),
              _issue(sev='high', rule='C', line=3)]
    top = findings.top_findings(issues, 2)
    assert [t['severity'] for t in top] == ['critical', 'high']


# ============================================================
# 2. 基线增量
# ============================================================

def test_diff_classifies_new_fixed_existing():
    prev = [_issue(line=10), _issue(line=20)]
    cur = [_issue(line=20), _issue(line=30)]
    d = findings.diff(prev, cur)
    assert d['counts']['new'] == 1
    assert d['counts']['fixed'] == 1
    assert d['counts']['existing'] == 1
    assert d['new'][0]['line'] == 30
    assert d['fixed'][0]['line'] == 10


def _insert_scan(conn, scan_id, user_id, issues, commit_sha=None):
    conn.execute(
        "INSERT INTO scans (scan_id, user_id, title, results, ci_commit_sha) "
        "VALUES (?, ?, 't', ?, ?)",
        (scan_id, user_id, json.dumps({'issues': issues}, ensure_ascii=False), commit_sha))
    conn.commit()


def test_build_incremental_default_off_and_scan_id_baseline():
    conn = sqlite3.connect(_site_db())
    try:
        _insert_scan(conn, 'base1', 501, [_issue(line=10), _issue(line=20)])
        cur = [_issue(line=20), _issue(line=99)]

        assert findings.build_incremental(conn, 501, cur) is None, \
            '未请求基线时必须返回 None（默认行为不变）'

        inc = findings.build_incremental(conn, 501, cur, baseline_scan_id='base1')
        assert inc['enabled'] and inc['baseline_scan_id'] == 'base1'
        assert inc['counts'] == {**inc['counts'], 'new': 1, 'fixed': 1, 'existing': 1}

        # 别人的扫描不能当基线
        miss = findings.build_incremental(conn, 502, cur, baseline_scan_id='base1')
        assert miss['error'] == 'baseline_not_found'
    finally:
        conn.close()


def test_build_incremental_by_git_sha():
    conn = sqlite3.connect(_site_db())
    try:
        _insert_scan(conn, 'sha_base', 503, [_issue(line=10)], commit_sha='abc1234')
        inc = findings.build_incremental(conn, 503, [_issue(line=10)],
                                         baseline_git_sha='abc1234')
        assert inc['baseline_scan_id'] == 'sha_base'
        assert inc['counts']['existing'] == 1
        assert inc['counts']['new'] == 0
    finally:
        conn.close()


# ============================================================
# 3. 三分类反馈
# ============================================================

def test_feedback_is_idempotent_and_team_scoped():
    conn = sqlite3.connect(_site_db())
    try:
        findings.ensure_tables(conn)
        fp = findings.fingerprint(_issue(line=10))
        ok, action = findings.store_feedback(
            conn, 'fb_scan', fp, 'false_positive', reason='框架已转义',
            team_id=7, user_id=601, issue=_issue(line=10))
        assert ok and action == 'created'
        ok, action = findings.store_feedback(
            conn, 'fb_scan', fp, 'false_positive', reason='复核确认',
            team_id=7, user_id=601)
        assert ok and action == 'updated', '重复提交必须幂等更新'
        rows = conn.execute(
            "SELECT COUNT(*), MAX(reason) FROM finding_feedback "
            "WHERE scan_id='fb_scan' AND fingerprint=?", (fp,)).fetchone()
        assert rows[0] == 1, '重复写入不能新增行'
        assert rows[1] == '复核确认'

        assert findings.list_feedback(conn, 'fb_scan', 7)[fp]['status'] == 'false_positive'
        assert findings.list_feedback(conn, 'fb_scan', 8) == {}, '跨团队不可见'

        # 状态变更走同一行
        findings.store_feedback(conn, 'fb_scan', fp, 'fixed', team_id=7, user_id=601)
        assert findings.list_feedback(conn, 'fb_scan', 7)[fp]['status'] == 'fixed'

        bad, why = findings.store_feedback(conn, 'fb_scan', fp, 'maybe')
        assert not bad and why == 'bad_status'
    finally:
        conn.close()


# ============================================================
# 4. risk_profile
# ============================================================

def test_risk_profile_weights_and_normalization():
    one_critical = scoring.compute_risk_profile(
        [_issue(sev='critical')], total_lines=1000, file_count=1)
    assert one_critical['weighted'] == scoring.RISK_SEVERITY_WEIGHTS['critical']
    assert one_critical['kloc'] == 1.0
    assert one_critical['risk_per_kloc'] == one_critical['weighted']
    assert 0 < one_critical['risk_index'] <= 100

    # 同一批问题放大 10 倍代码量 → 密度下降
    same_in_big = scoring.compute_risk_profile(
        [_issue(sev='critical')], total_lines=10000, file_count=1)
    assert same_in_big['risk_per_kloc'] < one_critical['risk_per_kloc']
    assert same_in_big['risk_grade'] == 'C'


def test_risk_profile_grade_bands_and_floor():
    assert scoring.risk_grade_of(0) == 'A'
    assert scoring.risk_grade_of(2) == 'B'
    assert scoring.risk_grade_of(10) == 'D'
    assert scoring.risk_grade_of(100) == 'E'
    # 50 行以下不放大：kloc 下限 0.1
    tiny = scoring.compute_risk_profile([_issue(sev='low')], total_lines=10)
    assert tiny['kloc'] == scoring.RISK_MIN_KLOC


def test_risk_profile_keeps_old_score_untouched():
    issues = [_issue(sev='critical'), _issue(sev='low', rule='X', line=5)]
    before = scoring.calculate_score(issues, scoring.ALL_BRAIN_IDS)
    scoring.compute_risk_profile(issues, total_lines=2000)
    after = scoring.calculate_score(issues, scoring.ALL_BRAIN_IDS)
    assert before == after, 'risk_profile 不能影响 score'


# ============================================================
# 5. 报告首屏
# ============================================================

def test_report_page_shows_top_and_groups():
    from app import app

    conn = sqlite3.connect(_site_db())
    # 用免费维度（brain 1）的 issue：匿名访问报告页时非免费维度会被隐藏，
    # 那样测到的是「免费版遮罩」而不是首屏聚合本身。
    issues = [
        _issue(rule='E1-CMD-001', line=10, sev='critical', title='命令注入', brain_id='1'),
        _issue(rule='E1-CMD-001', line=20, sev='critical', title='命令注入', brain_id='1'),
        _issue(rule='E1-NAM-001', line=1, sev='low', title='命名不规范', brain_id='1'),
    ]
    conn.execute(
        "INSERT INTO scans (scan_id, user_id, title, file_count, results, score, "
        "grade, issue_count, language, scan_status, created_at) "
        "VALUES ('report_trust', NULL, '信任度测试', 1, ?, 60, 'C', 3, 'python', "
        "'completed', datetime('now','localtime'))",
        (json.dumps({'issues': issues}, ensure_ascii=False),))
    conn.commit()
    conn.close()

    client = app.test_client()
    resp = client.get('/report/report_trust')
    assert resp.status_code == 200, '报告页应可访问'
    html = resp.get_data(as_text=True)
    assert 'Top ' in html and '必修' in html, '缺少 Top 必修区'
    assert '按根因分组' in html, '缺少分组视图'
    assert 'data-fp=' in html, '缺少反馈按钮所需的指纹'
    assert 'data-ff="false_positive"' in html, '缺少三分类反馈按钮'
    # 原始条目仍然逐条保留（可展开）
    assert html.count('issue-item') >= 3


# ============================================================
# 6. benchmark messaging
# ============================================================

def test_benchmark_messaging_not_hardcoded():
    src = open(os.path.join(BASE, 'modules', 'api.py'), encoding='utf-8').read()
    # 只检查「是否还拿这个字符串当返回值」，注释里提到历史文案是允许的
    assert 'd["messaging"] = "每条告警都站得住脚' not in src, \
        '硬编码的误报率承诺必须移除'
    assert 'XINPECT_BENCH_MESSAGING' in src, '对外口径应可配置'
    assert 'messaging_source' in src, '必须标明文案来源（配置/占位）'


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
