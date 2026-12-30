# -*- coding: utf-8 -*-
"""积分误扣修复：replay 卡死期的扣费补退（2026-12-30）。

背景：API 扫描扣费时没有写 ref_id，replay 卡死后任务没有生成 scans 行，
credit_transactions 里只留下 consume 流水，事后无法按 scan_id 挂回任务，
也无法自动退款。这里对指定的一批历史流水做一次性人工补退：

  transactions 2316 / 2317 / 2318
  user_id = 6，type = consume，amount = -447，ref_id IS NULL
  合计应补退 1341

要求：
  · 幂等：同一修复 ref_id 只允许一条 grant；重复执行直接返回已处理。
  · 可回溯：退款流水带固定 ref_id + remark，audit_logs 记录源流水 id、
    操作前后余额、执行时间，便于对账。
  · 只处理明确列出的流水，不做「按用户全量扫描」这类模糊修复。
"""

import os
from datetime import datetime

from .audit import record_audit
from .db import get_db
from .scoring import get_user_credits, grant_credits

# 本次修复的固定标识：一旦写入，后续重复执行靠它判重。
REPAIR_REF_ID = 'repair:replay-stuck-20261230:2316-2318'
REPAIR_USER_ID = 6
REPAIR_SOURCE_IDS = (2316, 2317, 2318)
REPAIR_PER_TX = -447
REPAIR_AMOUNT = 1341  # 3 × 447，必须与源流水求和一致


def _source_rows(db):
    placeholders = ','.join('?' * len(REPAIR_SOURCE_IDS))
    return db.execute(
        "SELECT id, user_id, type, amount, ref_type, ref_id, created_at "
        "FROM credit_transactions WHERE id IN (%s) ORDER BY id" % placeholders,
        REPAIR_SOURCE_IDS,
    ).fetchall()


def _validate_sources(rows):
    problems = []
    by_id = {r['id']: r for r in rows}
    for tx_id in REPAIR_SOURCE_IDS:
        r = by_id.get(tx_id)
        if r is None:
            problems.append('缺少流水 %s' % tx_id)
            continue
        if r['user_id'] != REPAIR_USER_ID:
            problems.append('流水 %s user_id=%s，预期 %s'
                            % (tx_id, r['user_id'], REPAIR_USER_ID))
        if r['type'] != 'consume':
            problems.append('流水 %s type=%s，预期 consume' % (tx_id, r['type']))
        if r['amount'] != REPAIR_PER_TX:
            problems.append('流水 %s amount=%s，预期 %s'
                            % (tx_id, r['amount'], REPAIR_PER_TX))
        if r['ref_id'] not in (None, ''):
            problems.append('流水 %s ref_id=%r，预期 NULL（已关联任务）'
                            % (tx_id, r['ref_id']))
    total = sum((by_id[i]['amount'] for i in REPAIR_SOURCE_IDS if i in by_id), 0)
    if total != -REPAIR_AMOUNT:
        problems.append('源流水合计 %s，预期 -%s' % (total, REPAIR_AMOUNT))
    return problems


def _existing_refund(db):
    return db.execute(
        "SELECT id, amount, balance_after, created_at FROM credit_transactions "
        "WHERE user_id=? AND type='grant' AND ref_type='refund' AND ref_id=? "
        "ORDER BY id LIMIT 1",
        (REPAIR_USER_ID, REPAIR_REF_ID),
    ).fetchone()


def refund_replay_stuck_charges(apply=False):
    """执行/演练补退。返回 dict，ok=False 表示前置校验失败或写入失败。

    apply=False 只读演练，不写任何数据；apply=True 时在一个 BEGIN IMMEDIATE
    事务里「再查重 + 退款」，避免两个运维进程同时执行时重复补退。
    """
    db = get_db()
    rows = _source_rows(db)
    problems = _validate_sources(rows)
    if problems:
        return {'ok': False, 'stage': 'validate', 'problems': problems,
                'source_ids': list(REPAIR_SOURCE_IDS),
                'amount': REPAIR_AMOUNT, 'applied': False}

    existing = _existing_refund(db)
    balance_before = get_user_credits(REPAIR_USER_ID)
    if existing is not None:
        return {
            'ok': existing['amount'] == REPAIR_AMOUNT,
            'stage': 'already_refunded',
            'already_refunded': True,
            'refund_tx_id': existing['id'],
            'refund_amount': existing['amount'],
            'refund_ref_id': REPAIR_REF_ID,
            'balance': balance_before,
            'source_ids': list(REPAIR_SOURCE_IDS),
            'problems': ([] if existing['amount'] == REPAIR_AMOUNT
                         else ['已有退款金额 %s，预期 %s'
                               % (existing['amount'], REPAIR_AMOUNT)]),
            'applied': False,
        }

    if not apply:
        return {
            'ok': True,
            'stage': 'dry_run',
            'already_refunded': False,
            'amount': REPAIR_AMOUNT,
            'balance_before': balance_before,
            'balance_after': balance_before + REPAIR_AMOUNT,
            'refund_ref_id': REPAIR_REF_ID,
            'source_ids': list(REPAIR_SOURCE_IDS),
            'applied': False,
        }

    started_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    try:
        db.execute('BEGIN IMMEDIATE')
        # 锁内二次查重：并发执行时只有一个进程能写 ref_id。
        existing = _existing_refund(db)
        if existing is not None:
            db.rollback()
            return {
                'ok': existing['amount'] == REPAIR_AMOUNT,
                'stage': 'already_refunded',
                'already_refunded': True,
                'refund_tx_id': existing['id'],
                'refund_amount': existing['amount'],
                'refund_ref_id': REPAIR_REF_ID,
                'balance': get_user_credits(REPAIR_USER_ID),
                'source_ids': list(REPAIR_SOURCE_IDS),
                'applied': False,
            }

        ok = grant_credits(
            REPAIR_USER_ID, REPAIR_AMOUNT,
            ref_type='refund', ref_id=REPAIR_REF_ID,
            remark=('replay 卡死误扣补退：transactions %s，合计 %s'
                    % ('/'.join(str(i) for i in REPAIR_SOURCE_IDS),
                       REPAIR_AMOUNT)),
        )
        if not ok:
            db.rollback()
            return {'ok': False, 'stage': 'grant', 'problems': ['退款写入失败'],
                    'source_ids': list(REPAIR_SOURCE_IDS),
                    'amount': REPAIR_AMOUNT, 'applied': False}
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        return {'ok': False, 'stage': 'exception',
                'problems': ['%s: %s' % (type(exc).__name__, exc)],
                'source_ids': list(REPAIR_SOURCE_IDS),
                'amount': REPAIR_AMOUNT, 'applied': False}

    balance_after = get_user_credits(REPAIR_USER_ID)
    refund_row = _existing_refund(db)
    audit_ok = record_audit(
        'credit_repair_refund',
        actor_type='system',
        actor_id=REPAIR_USER_ID,
        target_type='user',
        target_id=REPAIR_USER_ID,
        result='ok',
        detail={
            'reason': 'replay 卡死误扣补退',
            'refund_ref_id': REPAIR_REF_ID,
            'source_transaction_ids': list(REPAIR_SOURCE_IDS),
            'source_amounts': [REPAIR_PER_TX] * len(REPAIR_SOURCE_IDS),
            'refund_amount': REPAIR_AMOUNT,
            'balance_before': balance_before,
            'balance_after': balance_after,
            'refund_tx_id': refund_row['id'] if refund_row else None,
            'operator': os.environ.get('USER') or os.environ.get('LOGNAME') or '',
            'started_at': started_at,
        },
    )
    return {
        'ok': True,
        'stage': 'applied',
        'already_refunded': False,
        'amount': REPAIR_AMOUNT,
        'balance_before': balance_before,
        'balance_after': balance_after,
        'refund_tx_id': refund_row['id'] if refund_row else None,
        'refund_ref_id': REPAIR_REF_ID,
        'source_ids': list(REPAIR_SOURCE_IDS),
        'audit_logged': audit_ok,
        'applied': True,
    }
