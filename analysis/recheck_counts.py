#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读复算：把一次扫描的 3482 / 2021 / 1461 / 1436 / 1443 逐层拆开。

用法（在仓库根目录跑；只读打开生产库副本，绝不写）：
    XINPECT_SECRET=... python3 analysis/recheck_counts.py /path/to/xinpect.db.copy <scan_id>

建议副本用 sqlite3 ".backup" 生成，而不是直接拷 .db（WAL 可能有未合并页）：
    sqlite3 /opt/xinpect-website/xinpect.db ".backup '/tmp/xp.db.copy'"

口径与生产代码一一对应：
    raw          = results.issues（API total_issues / fix_roadmap / tier_scores 的分母）
    excluded     = report_verdict.is_review_excluded（ai_false_positive 且 conf>=80）
    visible      = raw - excluded（报告页 must+should；API risk_profile 的输入）
    dedupe       = findings.dedupe 按指纹（页面「去重后」）
    uniq_fr      = unique(file, rule)，分别在 raw / visible 上算
    risk_profile = scoring.compute_risk_profile(visible)
"""
import json
import os
import sqlite3
import sys
import tempfile

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

# modules/__init__ 要求强密钥；这里给进程内兜底，不读生产配置。
os.environ.setdefault('XINPECT_SECRET', 'recheck-' + '0' * 40)
os.environ.setdefault('XINPECT_DB_PATH',
                      os.path.join(tempfile.gettempdir(), 'recheck-unused.db'))

from modules import findings, report_verdict, scoring  # noqa: E402


def _load_issues(db_path, scan_id):
    uri = 'file:%s?mode=ro&immutable=1' % db_path.replace('?', '%3f')
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            'SELECT results, total_lines, file_count, issue_count FROM scans WHERE scan_id=?',
            (scan_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        raise SystemExit('scan_id 不存在：%s' % scan_id)
    raw = row['results']
    data = json.loads(raw) if isinstance(raw, (str, bytes)) and raw else None
    if isinstance(data, dict):
        issues = data.get('issues')
        if not isinstance(issues, list):
            result = data.get('result')
            issues = result.get('issues') if isinstance(result, dict) else []
    elif isinstance(data, list):
        issues = data
    else:
        issues = []
    return [i for i in issues if isinstance(i, dict)], row


def _uniq_file_rule(issues):
    return len({(i.get('file') or '', i.get('rule_id') or i.get('check_id') or '')
                for i in issues})


def main():
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    db_path, scan_id = sys.argv[1], sys.argv[2]

    issues, row = _load_issues(db_path, scan_id)
    raw_n = len(issues)
    excluded = [i for i in issues if report_verdict.is_review_excluded(i)]
    visible = [i for i in issues if not report_verdict.is_review_excluded(i)]

    verdict = report_verdict.build(issues)
    vc = verdict['counts']
    agg = findings.aggregate(visible)
    rp = scoring.compute_risk_profile(
        visible,
        total_lines=(row['total_lines'] or 0),
        file_count=(row['file_count'] or 0),
    )
    rp_raw = scoring.compute_risk_profile(
        issues,
        total_lines=(row['total_lines'] or 0),
        file_count=(row['file_count'] or 0),
    )

    print('scan_id         =', scan_id)
    print('issue_count     =', row['issue_count'], '(库里记录)  results.issues =', raw_n)
    print('total_lines     =', row['total_lines'], ' file_count =', row['file_count'])
    print('-' * 68)
    print('raw             =', raw_n)
    print('excluded        =', len(excluded), '  (ai_false_positive & conf>=80)')
    print('visible         =', len(visible), ' = must(%d) + should(%d)'
          % (vc['must'], vc['should']))
    print('fingerprint     = unique %d / duplicates %d  (findings.aggregate(visible))'
          % (agg['unique'], agg['duplicates']))
    print('unique(file,rule) @raw     =', _uniq_file_rule(issues))
    print('unique(file,rule) @visible =', _uniq_file_rule(visible))
    print('-' * 68)
    print('risk_profile(visible).counts =', rp['counts'], ' sum =', sum(rp['counts'].values()))
    print('risk_profile(visible).weighted =', rp['weighted'],
          ' per_kloc =', rp['risk_per_kloc'], ' grade =', rp['risk_grade'])
    if 'input_issues' in rp:
        print('risk_profile.input_issues =', rp['input_issues'],
              ' filtered_out =', rp['filtered_out'])
    print('risk_profile(raw).counts     =', rp_raw['counts'], ' sum =', sum(rp_raw['counts'].values()))
    print('-' * 68)
    print('对账链：%d 原始 − %d 复核未采纳 = %d 可见 − %d 指纹完全重复 = %d 去重后'
          % (raw_n, len(excluded), len(visible), agg['duplicates'], agg['unique']))

    # 已知生产单的期望值：只提示，不当作断言（口径确认前允许不一致）
    if scan_id == 'api_scan_1798388311289_6':
        expected = {'raw': 3482, 'excluded': 2021, 'visible': 1461,
                    'fingerprint': 1436, 'uniq_fr_raw': 1443}
        got = {'raw': raw_n, 'excluded': len(excluded), 'visible': len(visible),
               'fingerprint': agg['unique'], 'uniq_fr_raw': _uniq_file_rule(issues)}
        print('-' * 68)
        for k, v in expected.items():
            mark = 'OK ' if got[k] == v else 'DIFF'
            print('%-6s expected=%-6s got=%-6s %s' % (mark, v, got[k], k))


if __name__ == '__main__':
    main()
