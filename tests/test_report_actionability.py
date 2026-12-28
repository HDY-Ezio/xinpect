# -*- coding: utf-8 -*-
"""报告页可行动性（2026-12-28）前端渲染守卫。

只测模板/静态行为，不碰后端 API 语义：
  1. Jinja 能编译并真渲染（不是只写了分支）
  2. Top 必修卡：严重度/规则/文件行/复现次数/代码/修复建议/原始条目
  3. 分组区：根因/规则/文件三视图，计数、最高严重度、文件数、深链接
  4. 三分类反馈：状态持久化、未登录提示、data-* 事件委托（无内联 onclick）
  5. 增量扫描：有 incremental 才渲染，没有就整块隐藏
  6. risk_profile：risk_grade/risk_index/risk_per_kloc，旧 score/grade 仍在

跑法：
    pytest tests/test_report_actionability.py -q
    python3 tests/test_report_actionability.py
"""
import json
import os
import re
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

# 必须在 import app 之前指定隔离库，避免写进站点库
_TMP = tempfile.mkdtemp(prefix='xp-action-')
os.environ['XINPECT_DB_PATH'] = os.path.join(_TMP, 'site.db')
os.environ.setdefault('XINPECT_SECRET', 'x' * 40)

from flask import render_template  # noqa: E402

from app import app  # noqa: E402
from modules import db as _db_mod  # noqa: E402
from modules import findings  # noqa: E402
from modules.db import init_db  # noqa: E402

ATTR_RE = re.compile(r'([\w:-]+)="([^"]*)"')


def _site_db():
    """当前进程实际生效的库路径（别的用例可能临时换过，每次现取）。"""
    return _db_mod.DB_PATH


def _issue(rule, file, line, title, sev, **kw):
    d = {
        'rule_id': rule, 'file': file, 'line': line, 'title': title,
        'description': kw.get('desc', '用户输入直接拼进语句'),
        'severity': sev, 'brain_id': kw.get('brain', '1'),
        'code_snippet': kw.get('code', 'db.execute("select * from t where id=" + uid)'),
        'suggestion': kw.get('sug', '改用参数化查询'),
    }
    d.update(kw)
    return d


def _insert_scan(scan_id, issues, total_lines=1200, file_count=3,
                 user_id=None, baseline_ref=None):
    init_db()
    conn = sqlite3.connect(_site_db())
    try:
        conn.execute("DELETE FROM scans WHERE scan_id=?", (scan_id,))
        conn.execute(
            "INSERT INTO scans (scan_id, user_id, title, file_count, total_lines, "
            "results, score, grade, issue_count, language, scan_status, created_at, "
            "baseline_ref) "
            "VALUES (?, ?, '可行动性测试', ?, ?, ?, 60, 'C', ?, 'python', "
            "'completed', datetime('now','localtime'), ?)",
            (scan_id, user_id, file_count, total_lines,
             json.dumps({'issues': issues}, ensure_ascii=False), len(issues),
             baseline_ref))
        conn.commit()
    finally:
        conn.close()


def _scenario():
    """两条规则、三个文件、一条重复：用来验分组计数与最高严重度。"""
    return [
        _issue('E1-CMD-001', 'a.py', 10, '命令注入', 'critical'),
        _issue('E1-CMD-001', 'a.py', 10, '命令注入', 'critical'),   # 完全重复
        _issue('E1-CMD-001', 'a.py', 20, '命令注入', 'critical'),
        _issue('E1-LOG-001', 'b.py', 5, '日志泄露', 'medium'),
        _issue('E1-LOG-001', 'c.py', 7, '日志泄露', 'high'),
    ]


def _get(scan_id, vip=False, logged_in=False):
    """请求报告页。vip 用临时替换 is_vip_user 模拟，避免造整套会员数据。"""
    import modules.scan as scan_mod
    orig = scan_mod.is_vip_user
    scan_mod.is_vip_user = lambda: vip
    try:
        client = app.test_client()
        if logged_in:
            with client.session_transaction() as sess:
                sess['user_id'] = 1
        return client.get('/report/%s' % scan_id).get_data(as_text=True)
    finally:
        scan_mod.is_vip_user = orig


def _tags(html, cls):
    """取出带某个 class 的 <details> 起始标签，解析成属性字典。"""
    out = []
    pattern = r'<details[^>]*class="[^"]*\b%s\b[^"]*"[^>]*>' % re.escape(cls)
    for m in re.finditer(pattern, html):
        out.append(dict(ATTR_RE.findall(m.group(0))))
    return out


def _base_ctx():
    return dict(
        scan_id='00000000-0000-0000-0000-000000000000',
        report_title='渲染守卫', score=100, grade='S',
        conclusion={'headline': '测试', 'detail': ''},
        file_count=1, total_issues=0, created_at='2026-12-28 00:00',
        dimensions=[], tier_scores={}, tiers=[], visible_issues=[],
        visible_issues_count=0, style_issues=[], style_count=0,
        profile_groups=[], profile_count=0, suppressed_groups=[],
        suppressed_total=0, suppressed_stats={},
        severity_counts={}, bb_scores={}, is_vip=True, scan_mode='deep',
        is_fix_eligible=False, fix_roadmap=[], fix_progress=None,
        share_token='tok',
    )


# ============================================================
# 1. Jinja 解析 + 真渲染
# ============================================================

def test_template_compiles():
    app.jinja_env.get_template('report.html')


def test_report_renders_top_cards_with_evidence():
    _insert_scan('act_top', _scenario())
    html = _get('act_top', vip=True)

    assert 'data-top-finding' in html, '缺少 Top 必修卡标记'
    assert html.count('data-top-finding') == 4, 'Top 必修应先去重（5 条 → 4 条）'
    assert 'data-raw-entry' in html, '缺少「展开原始条目」'
    assert '复现 ×2' in html, '重复项没有显示复现次数'
    assert '规则 E1-CMD-001' in html, 'Top 卡缺规则号'
    assert 'a.py:10' in html, 'Top 卡缺文件行'
    assert '💡 修复建议' in html, 'Top 卡缺修复建议标题'
    assert '改用参数化查询' in html, 'VIP 报告里修复建议正文被漏掉'
    assert 'db.execute(' in html, 'VIP 报告里代码片段被漏掉'
    # 原始条目里要能看到指纹与修复建议字段
    assert '指纹' in html and '修复建议' in html
    # 没请求基线的普通扫描：增量块必须隐藏（默认行为不变）
    assert 'data-incremental-section' not in html


def test_top_card_locks_paid_content_for_free_users():
    _insert_scan('act_free', _scenario())
    html = _get('act_free', vip=False)
    assert '🔒 升级专业版查看修复建议' in html
    assert '改用参数化查询' not in html, '免费版泄漏了付费修复建议'


# ============================================================
# 2. 分组：根因 / 规则 / 文件
# ============================================================

def test_group_views_and_counts():
    _insert_scan('act_groups', _scenario())
    html = _get('act_groups')

    assert 'data-group-view="root_cause"' in html
    assert 'data-group-view="rule"' in html
    assert 'data-group-view="file"' in html
    assert 'data-group-pane="rule" hidden' in html
    assert 'data-group-pane="file" hidden' in html

    tags = _tags(html, 'ta-group-card')
    by_kind = {}
    for t in tags:
        by_kind.setdefault(t.get('data-group-kind'), []).append(t)

    assert len(by_kind.get('root_cause', [])) == 2, '根因组数不对'
    assert len(by_kind.get('rule', [])) == 2, '规则组数不对'
    assert len(by_kind.get('file', [])) == 3, '文件组数不对'

    rule = {t['data-group-key']: t for t in by_kind['rule']}
    assert rule['E1-CMD-001']['data-group-count'] == '3'
    assert rule['E1-CMD-001']['data-group-severity'] == 'critical'
    assert rule['E1-CMD-001']['data-group-files'] == '1'
    assert rule['E1-LOG-001']['data-group-count'] == '2'
    assert rule['E1-LOG-001']['data-group-files'] == '2'

    file_g = {t['data-group-key']: t for t in by_kind['file']}
    # 文件级最高严重度必须按该文件自己的条目算，不能被同根因组里更重的文件带高
    assert file_g['b.py']['data-group-severity'] == 'medium'
    assert file_g['c.py']['data-group-severity'] == 'high'
    assert file_g['a.py']['data-group-count'] == '3'
    assert file_g['a.py']['data-group-files'] == '1'

    # 深链接：每组一个锚点
    assert html.count('data-group-anchor=') == len(tags) >= 7


# ============================================================
# 3. 三分类反馈：状态持久化 + 未登录提示 + 无内联 onclick
# ============================================================

def test_feedback_state_persists_and_login_hint():
    issues = _scenario()
    _insert_scan('act_fb', issues)
    fp = findings.fingerprint(issues[0])
    conn = sqlite3.connect(_site_db())
    try:
        findings.store_feedback(conn, 'act_fb', fp, 'false_positive',
                                team_id=0, user_id=0, issue=issues[0])
    finally:
        conn.close()

    html = _get('act_fb')
    m = re.search(r'<span class="finding-feedback" data-fp="%s"[^>]*>' % re.escape(fp), html)
    assert m, '页面上找不到该指纹的反馈按钮组'
    box = m.group(0)
    assert 'data-current-status="false_positive"' in box, '状态没有回填到按钮组'
    assert 'data-requires-login="1"' in box, '未登录时没有标记需要登录'

    seg = html[m.start():html.find('</span>', m.start())]
    assert re.search(r'data-ff="false_positive"[^>]*aria-pressed="true"', seg), \
        '已标记「误报」的按钮没有高亮/可读状态'
    assert '已标记：误报' in seg, '缺少中文状态文案'
    assert '去登录' in html, '未登录时没有提示登录入口'


def test_feedback_buttons_enabled_when_logged_in():
    _insert_scan('act_fb_login', _scenario())
    html = _get('act_fb_login', logged_in=True)
    assert 'data-requires-login="1"' not in html
    assert 'disabled title="登录后可标记"' not in html


def test_new_sections_have_no_inline_onclick():
    _insert_scan('act_inline', _scenario())
    html = _get('act_inline')
    start = html.index('id="ta-grouped-view"')
    end = html.index('id="issues-list-section"')
    segment = html[start:end]
    assert 'onclick' not in segment, 'Top/分组区又出现了内联 onclick'
    assert 'data-ff="confirmed"' in segment
    assert 'data-group-view=' in segment
    assert 'data-findings-view="raw"' in segment


# ============================================================
# 4. risk_profile：三个数 + 不替代旧 score/grade
# ============================================================

def test_risk_profile_is_explained_and_keeps_old_score():
    _insert_scan('act_risk', _scenario())
    html = _get('act_risk')
    m = re.search(r'<div class="ta-risk-profile"[^>]*>', html)
    assert m, '缺少风险画像块'
    attrs = dict(ATTR_RE.findall(m.group(0)))
    assert attrs.get('data-risk-grade') in ('A', 'B', 'C', 'D', 'E', '—')
    assert float(attrs.get('data-risk-index', '')) >= 0
    assert float(attrs.get('data-risk-per-kloc', '')) >= 0
    assert '不替代健康分' in html
    assert '健康分' in html and '风险指数' in html and '每千行' in html


# ============================================================
# 5. 增量扫描：有则显示，无则隐藏
# ============================================================

def test_incremental_renders_only_when_field_present():
    inc = {
        'enabled': True, 'baseline_scan_id': 'abcdef1234567890',
        'counts': {'new': 2, 'fixed': 1, 'existing': 3},
        'new': [{'title': '新增问题', 'file': 'a.py', 'line': 1, 'severity': 'high'}],
        'fixed': [{'title': '已修问题', 'file': 'b.py', 'line': 2, 'severity': 'medium'}],
        'existing': [{'title': '老问题', 'file': 'c.py', 'line': 3, 'severity': 'low'}],
    }
    with app.test_request_context('/report/x'):
        html = render_template('report.html', **_base_ctx(), incremental=inc)
    assert 'data-incremental-section' in html
    assert 'data-inc-new="2"' in html
    assert 'data-inc-fixed="1"' in html
    assert 'data-inc-existing="3"' in html
    assert html.count('data-inc-filter=') == 4
    assert 'data-inc-status="new"' in html
    assert 'data-inc-status="fixed"' in html
    assert 'data-inc-status="existing"' in html
    assert 'onclick' not in html.split('data-incremental-section', 1)[1].split('<!-- 7 个规则引擎', 1)[0]

    with app.test_request_context('/report/x'):
        html2 = render_template('report.html', **_base_ctx())
    assert 'data-incremental-section' not in html2, '没有 incremental 时不该出现增量区'


def test_report_page_passes_incremental_from_baseline_ref():
    """report_page 要把 findings.build_incremental 的结果交给模板。

    生产口径：提交时指定基线，baseline_ref 已解析成基线 scan_id 落库；
    报告页按同一口径重建 new / fixed / existing，只多传一个模板变量。
    """
    base_issues = [
        _issue('E1-CMD-001', 'a.py', 10, '命令注入', 'critical'),
        _issue('E1-LOG-001', 'b.py', 5, '日志泄露', 'medium'),
    ]
    cur_issues = [
        _issue('E1-LOG-001', 'b.py', 5, '日志泄露', 'medium'),
        _issue('E1-NAM-001', 'c.py', 30, '命名不规范', 'low'),
    ]
    _insert_scan('act_base', base_issues, user_id=1)
    _insert_scan('act_cur', cur_issues, user_id=1, baseline_ref='act_base')

    html = _get('act_cur', logged_in=True)
    assert 'data-incremental-section' in html, '有基线时增量块没渲染'
    assert 'data-inc-new="1"' in html, '新增计数不对'
    assert 'data-inc-fixed="1"' in html, '已修复计数不对'
    assert 'data-inc-existing="1"' in html, '仍存在计数不对'
    assert 'data-inc-status="new"' in html
    assert 'data-inc-status="fixed"' in html
    assert 'data-inc-status="existing"' in html
    assert '命名不规范' in html and '命令注入' in html


# ============================================================
# 6. 窄屏与事件委托的静态约束
# ============================================================

def test_narrow_screen_styles_and_delegation_hooks():
    src = open(os.path.join(BASE, 'templates', 'report.html'), encoding='utf-8').read()
    style = src.split('{% block extra_css %}', 1)[1].split('{% endblock %}', 1)[0]
    assert '@media (max-width: 720px)' in style, '缺少窄屏适配'
    assert 'overflow-wrap:anywhere' in style, '长文件名/指纹没有换行保护'
    for cls in ('.ta-group-summary', '.ta-top-foot', '.ta-risk-metrics'):
        assert cls in style
    # 防重复点击 / 状态持久化的钩子必须在
    assert 'data-busy' in src
    assert 'data-current-status' in src
    assert 'history.replaceState' in src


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
