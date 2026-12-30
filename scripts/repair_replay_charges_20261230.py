#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""replay 卡死误扣补退（2026-12-30）——一次性运维脚本。

默认只演练，不写库；确认输出无误后加 --apply 落库。重复执行安全：
同一修复 ref_id 只会产生一条退款流水。

用法：
    python3 scripts/repair_replay_charges_20261230.py --db /opt/xinpect-website/xinpect.db
    python3 scripts/repair_replay_charges_20261230.py --db /opt/xinpect-website/xinpect.db --apply
"""

import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)


def main():
    parser = argparse.ArgumentParser(description='replay 卡死误扣补退')
    parser.add_argument('--db', default=os.environ.get('XINPECT_DB_PATH')
                        or os.path.join(BASE, 'xinpect.db'),
                        help='站点 SQLite 路径（默认 XINPECT_DB_PATH 或站点目录）')
    parser.add_argument('--apply', action='store_true',
                        help='真正写库；不加只做只读演练')
    args = parser.parse_args()

    if not os.path.exists(args.db):
        print(json.dumps({'ok': False, 'problems': ['数据库不存在: %s' % args.db]},
                         ensure_ascii=False))
        return 1

    # constants.db 在 import 时读取 DB_PATH，必须先设置再导入。
    os.environ['XINPECT_DB_PATH'] = os.path.abspath(args.db)
    os.environ.setdefault('XINPECT_SECRET', 'repair-script-' + 'x' * 32)

    from modules.constants import app
    from modules.credit_repair import refund_replay_stuck_charges

    with app.app_context():
        result = refund_replay_stuck_charges(apply=args.apply)
    result['db'] = os.path.abspath(args.db)
    result['mode'] = 'apply' if args.apply else 'dry-run'
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
