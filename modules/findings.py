"""Xinpect - 发现项（finding）的稳定指纹、聚合去重、基线增量与反馈分类。

这一层只做「同一份代码在两次扫描之间怎么对齐」，不碰评分与判决：
    fingerprint(issue)      稳定指纹：文件 + 行 + 规则 + 规范化标题/描述
    aggregate(issues)       去重 + 按规则/文件/根因分组（grouped / raw 两种视图）
    diff(prev, cur)         基线对比：new / fixed / existing
    store/list_feedback()   三分类反馈（confirmed / false_positive / fixed），团队隔离、幂等

为什么需要它：同一个问题在两次扫描里的 rule_id/file/line 完全相同，但标题里
常带行号、变量名、时长这类每次都变的片段，直接按整条 JSON 比较会把「没变」
算成「新增」。指纹只取稳定部分组成，用来回答客户唯一关心的问题——「这次比
上次多了什么、修掉了什么」。
"""
import hashlib
import json
import re
import sqlite3
from datetime import datetime

# ============================================================
# 指纹
# ============================================================

_WS_RE = re.compile(r'\s+')
# 描述里的行号、计数、耗时、id 每次都会变；统一压成 #，否则指纹抖动
_NUM_RE = re.compile(r'\d+')
_PUNCT_RE = re.compile(r'[`\'"“”‘’()（）\[\]{}<>《》,，.。;；:：!！?？\\/|*~^]+')

FINGERPRINT_LEN = 16


def normalize_text(text, limit=160):
    """规范化标题/描述：去空白差异、去标点、数字压成 #。"""
    if not text:
        return ''
    s = str(text).strip().lower()
    s = _WS_RE.sub(' ', s)
    s = _NUM_RE.sub('#', s)
    s = _PUNCT_RE.sub(' ', s)
    s = _WS_RE.sub(' ', s).strip()
    return s[:limit]


def normalize_file(path):
    """统一文件路径分隔符，去掉 ./ 前缀（同一次扫描里两种写法要能对上）。"""
    if not path:
        return ''
    s = str(path).replace('\\', '/').strip().lower()
    while s.startswith('./'):
        s = s[2:]
    return s


def fingerprint(issue):
    """稳定指纹（16 位 hex）。

    组成：文件 + 行 + 规则 + 规范化标题 + 规范化描述。
    异常输入不抛错：报告页拿到半截脏数据也要能渲染，指纹算不出来就返回空串，
    下游按「无法对齐」处理（不会误判成新增）。
    """
    if not isinstance(issue, dict):
        return ''
    rule = issue.get('rule_id') or issue.get('check_id') or issue.get('rule') or ''
    try:
        line = int(issue.get('line') or 0)
    except (TypeError, ValueError):
        line = 0
    parts = [
        normalize_file(issue.get('file') or issue.get('file_path') or ''),
        str(line),
        normalize_text(rule, 80),
        normalize_text(issue.get('title'), 120),
        normalize_text(issue.get('description') or issue.get('message'), 160),
    ]
    raw = '|'.join(parts)
    return hashlib.sha1(raw.encode('utf-8')).hexdigest()[:FINGERPRINT_LEN]


def with_fingerprints(issues):
    """返回新列表：每条 issue 附加 _fingerprint（不改原对象）。"""
    out = []
    for issue in issues or []:
        if not isinstance(issue, dict):
            continue
        item = dict(issue)
        fp = issue.get('_fingerprint') or fingerprint(issue)
        if fp:
            item['_fingerprint'] = fp
        out.append(item)
    return out


# ============================================================
# 聚合 / 分组
# ============================================================

_SEV_ORDER = {'critical': 5, 'blocker': 5, 'high': 4, 'medium': 3, 'low': 2, 'info': 1}


def severity_rank(sev):
    return _SEV_ORDER.get(str(sev or '').strip().lower(), 0)


def dedupe(issues):
    """按指纹去重，保留首条并记 occurrences。返回 (unique_list, duplicates)。"""
    seen = {}
    order = []
    for issue in with_fingerprints(issues):
        fp = issue.get('_fingerprint') or ''
        if not fp:
            order.append(issue)
            continue
        if fp in seen:
            seen[fp]['occurrences'] = seen[fp].get('occurrences', 1) + 1
            continue
        issue['occurrences'] = 1
        seen[fp] = issue
        order.append(issue)
    dup = sum(max(0, i.get('occurrences', 1) - 1) for i in order)
    return order, dup


def root_cause_key(issue):
    """根因：同一条规则 + 同一句规范化标题，视为同一个问题在多个位置复现。"""
    rule = issue.get('rule_id') or issue.get('check_id') or ''
    return '%s::%s' % (normalize_text(rule, 80), normalize_text(issue.get('title'), 120))


def group_findings(issues, by='root_cause'):
    """把 issue 分组。by: root_cause | rule | file。返回按「最严重 + 数量」排序的组列表。"""
    groups = {}
    for issue in with_fingerprints(issues):
        if by == 'rule':
            key = normalize_text(issue.get('rule_id') or issue.get('check_id') or '')
        elif by == 'file':
            key = normalize_file(issue.get('file') or '')
        else:
            key = root_cause_key(issue)
        if not key:
            key = 'unknown'
        g = groups.setdefault(key, {
            'key': key,
            'rule_id': issue.get('rule_id') or issue.get('check_id') or '',
            'title': issue.get('title') or '',
            'severity': issue.get('severity') or '',
            'count': 0,
            'files': {},
            'fingerprints': [],
            'sample': [],
        })
        g['count'] += int(issue.get('occurrences', 1) or 1)
        fname = issue.get('file') or ''
        g['files'][fname] = g['files'].get(fname, 0) + int(issue.get('occurrences', 1) or 1)
        if len(g['sample']) < 5:
            g['sample'].append({
                'file': fname,
                'line': issue.get('line') or 0,
                'fingerprint': issue.get('_fingerprint') or '',
                'description': (issue.get('description') or '')[:200],
            })
        if issue.get('_fingerprint'):
            g['fingerprints'].append(issue['_fingerprint'])
        if severity_rank(issue.get('severity')) > severity_rank(g['severity']):
            g['severity'] = issue.get('severity')
            # 组标题跟着最严重的那条走，避免「严重」组挂着一条 info 的标题
            g['title'] = issue.get('title') or g['title']

    out = []
    for g in groups.values():
        g['file_count'] = len([f for f in g['files'] if f])
        g['files'] = sorted(
            ({'file': f, 'count': c} for f, c in g['files'].items()),
            key=lambda x: (-x['count'], x['file']))
        out.append(g)
    out.sort(key=lambda g: (-severity_rank(g['severity']), -g['count']))
    return out


def aggregate(issues):
    """聚合视图：总数、去重后数量、重复条数、三种分组、Top N。"""
    all_items = with_fingerprints(issues)
    unique, dup = dedupe(all_items)
    return {
        'total': len(all_items),
        'unique': len(unique),
        'duplicates': dup,
        'groups_by_root_cause': group_findings(unique, 'root_cause'),
        'groups_by_rule': group_findings(unique, 'rule'),
        'groups_by_file': group_findings(unique, 'file'),
        'top': top_findings(unique, 10),
        'items': unique,
    }


def top_findings(issues, limit=10):
    """Top N 必修：阻断/严重优先，其次高危，同级按出现次数。"""
    items = with_fingerprints(issues)
    items.sort(key=lambda i: (-severity_rank(i.get('severity')),
                              -int(i.get('occurrences', 1) or 1),
                              normalize_file(i.get('file')),
                              int(i.get('line') or 0)))
    return items[:limit]


# ============================================================
# 基线 / 增量
# ============================================================

def diff(previous_issues, current_issues):
    """按指纹比较两次扫描：返回 new / fixed / existing 三组明细。"""
    prev_map = {}
    for issue in with_fingerprints(previous_issues):
        fp = issue.get('_fingerprint')
        if fp:
            prev_map.setdefault(fp, issue)
    cur_map = {}
    for issue in with_fingerprints(current_issues):
        fp = issue.get('_fingerprint')
        if fp:
            cur_map.setdefault(fp, issue)

    new_fps = [fp for fp in cur_map if fp not in prev_map]
    fixed_fps = [fp for fp in prev_map if fp not in cur_map]
    existing_fps = [fp for fp in cur_map if fp in prev_map]

    def _brief(item):
        return {
            'fingerprint': item.get('_fingerprint') or '',
            'rule_id': item.get('rule_id') or '',
            'title': item.get('title') or '',
            'file': item.get('file') or '',
            'line': item.get('line') or 0,
            'severity': item.get('severity') or '',
        }

    return {
        'new': [_brief(cur_map[fp]) for fp in new_fps],
        'fixed': [_brief(prev_map[fp]) for fp in fixed_fps],
        'existing': [_brief(cur_map[fp]) for fp in existing_fps],
        'counts': {
            'new': len(new_fps),
            'fixed': len(fixed_fps),
            'existing': len(existing_fps),
            'current': len(cur_map),
            'previous': len(prev_map),
        },
    }


def _issues_of_scan(db, scan_id):
    """从 scans.results 里取 issues；脏数据一律当空（报告不能因脏数据崩）。"""
    if not scan_id:
        return []
    row = db.execute("SELECT results FROM scans WHERE scan_id=?", (scan_id,)).fetchone()
    if not row:
        return []
    raw = row[0]
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else None
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    issues = data.get('issues')
    return issues if isinstance(issues, list) else []


def find_baseline_scan(db, user_id, baseline_scan_id=None, baseline_git_sha=None):
    """定位基线扫描：优先 scan_id；否则找同一用户最近一次同 commit 的扫描。

    只认当前用户自己的扫描 —— 别人的报告不能拿来当基线（越权读）。
    """
    if baseline_scan_id:
        row = db.execute(
            "SELECT scan_id FROM scans WHERE scan_id=? AND user_id=?",
            (baseline_scan_id, user_id)).fetchone()
        return row[0] if row else None
    if baseline_git_sha:
        try:
            row = db.execute(
                "SELECT scan_id FROM scans WHERE user_id=? AND ci_commit_sha=? "
                "ORDER BY created_at DESC LIMIT 1",
                (user_id, baseline_git_sha)).fetchone()
        except sqlite3.OperationalError:
            return None
        return row[0] if row else None
    return None


def build_incremental(db, user_id, current_issues,
                      baseline_scan_id=None, baseline_git_sha=None):
    """构建增量视图。未指定基线时返回 None（默认关闭，不改现有体验）。"""
    if not baseline_scan_id and not baseline_git_sha:
        return None
    resolved = find_baseline_scan(db, user_id, baseline_scan_id, baseline_git_sha)
    if not resolved:
        return {
            'enabled': True,
            'baseline_scan_id': None,
            'requested': baseline_scan_id or baseline_git_sha,
            'error': 'baseline_not_found',
            'counts': {'new': 0, 'fixed': 0, 'existing': 0,
                       'current': len(current_issues or []), 'previous': 0},
            'new': [], 'fixed': [], 'existing': [],
        }
    result = diff(_issues_of_scan(db, resolved), current_issues)
    result['enabled'] = True
    result['baseline_scan_id'] = resolved
    return result


# ============================================================
# 三分类反馈（confirmed / false_positive / fixed）
# ============================================================

FEEDBACK_STATUSES = ('confirmed', 'false_positive', 'fixed')

# 团队隔离：team_id=0 表示个人身份。同一团队内共享，跨团队不可见。
FEEDBACK_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS finding_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id INTEGER NOT NULL DEFAULT 0,
    user_id INTEGER NOT NULL,
    scan_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    rule_id TEXT,
    file_path TEXT,
    line_number INTEGER DEFAULT 0,
    status TEXT NOT NULL,
    reason TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime'))
)
"""


def ensure_tables(conn):
    """幂等建表 + 索引。只加表，不动既有结构。"""
    conn.execute(FEEDBACK_TABLE_SQL)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_finding_feedback_uniq "
        "ON finding_feedback(scan_id, fingerprint)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_finding_feedback_scope "
        "ON finding_feedback(team_id, scan_id, status)")
    conn.commit()


def store_feedback(db, scan_id, fingerprint, status, reason='', team_id=0,
                   user_id=0, issue=None):
    """写入/更新一条反馈（幂等）。返回 (ok, action)。"""
    if not scan_id or not fingerprint:
        return False, 'missing'
    if status not in FEEDBACK_STATUSES:
        return False, 'bad_status'
    ensure_tables(db)
    issue = issue or {}
    row = db.execute(
        "SELECT id, status FROM finding_feedback WHERE scan_id=? AND fingerprint=?",
        (scan_id, fingerprint)).fetchone()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if row:
        # 同状态重复提交只更新原因/时间，不新增行（幂等）
        db.execute(
            "UPDATE finding_feedback SET status=?, reason=?, updated_at=?, "
            "team_id=?, user_id=? WHERE id=?",
            (status, (reason or '')[:500], now, team_id or 0, user_id or 0, row[0]))
        db.commit()
        return True, 'updated'
    db.execute(
        "INSERT OR IGNORE INTO finding_feedback "
        "(team_id, user_id, scan_id, fingerprint, rule_id, file_path, line_number, "
        " status, reason, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (team_id or 0, user_id or 0, scan_id, fingerprint,
         issue.get('rule_id') or '', (issue.get('file') or '')[:500],
         int(issue.get('line') or 0), status, (reason or '')[:500], now, now))
    db.commit()
    return True, 'created'


def list_feedback(db, scan_id, team_id=0):
    """读取某次扫描在当前团队作用域下的反馈，返回 {fingerprint: {...}}。"""
    try:
        rows = db.execute(
            "SELECT fingerprint, status, reason, user_id, updated_at "
            "FROM finding_feedback WHERE scan_id=? AND team_id=?",
            (scan_id, team_id or 0)).fetchall()
    except sqlite3.OperationalError:
        return {}
    out = {}
    for r in rows:
        out[r[0]] = {
            'status': r[1], 'reason': r[2] or '',
            'user_id': r[3], 'updated_at': r[4],
        }
    return out
