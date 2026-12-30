# -*- coding: utf-8 -*-
"""扣费 ref_id 与 replay 误扣补退守卫（2026-12-30）。

覆盖：
  1. 个人扫描扣费流水直接写 ref_id=scan_id；
  2. API 扫描扣费流水直接写 ref_id=scan_id；
  3. 团队共享池扣费同样带 scan_id；
  4. replay 误扣补退 1341：幂等、可回溯、源流水不符时拒绝执行。
"""
import contextlib
import json
import os
import subprocess
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

os.environ.setdefault('XINPECT_SECRET', 'z' * 40)

from modules import api as api_mod            # noqa: E402
from modules import audit as audit_mod        # noqa: E402
from modules import credit_repair             # noqa: E402
from modules import db as db_mod              # noqa: E402
from modules import scan as scan_mod          # noqa: E402
from modules import team as team_mod          # noqa: E402
from modules.constants import app             # noqa: E402
from modules.db import get_db, init_db        # noqa: E402


@contextlib.contextmanager
def _fresh_db():
    """每个用例独立库，避免 user_credits / 流水互相干扰。"""
    old = db_mod.DB_PATH
    path = os.path.join(tempfile.mkdtemp(prefix='xp-credit-'), 'site.db')
    db_mod.DB_PATH = path
    audit_mod._ready_paths.clear()
    try:
        init_db()
        with app.app_context():
            yield path
    finally:
        db_mod.DB_PATH = old
        audit_mod._ready_paths.clear()


def _seed_user(uid, balance=5000):
    db = get_db()
    db.execute("INSERT OR REPLACE INTO users (id, email, password_hash, is_vip) "
               "VALUES (?, ?, 'x', 1)", (uid, 'u%s@example.com' % uid))
    db.execute("INSERT OR REPLACE INTO user_credits (user_id, balance, total_spent) "
               "VALUES (?, ?, 0)", (uid, balance))
    db.commit()


def _last_consume(uid):
    return get_db().execute(
        "SELECT ref_type, ref_id FROM credit_transactions "
        "WHERE user_id=? AND type='consume' ORDER BY id DESC LIMIT 1",
        (uid,)).fetchone()


def test_personal_scan_charge_writes_scan_id():
    with _fresh_db():
        _seed_user(9101)
        cost, err = scan_mod._scan_credits_handling(
            True, 9101, 2000, 5, scan_mode='quick', scan_id='scan_ref_personal')
        assert err is None and cost > 0
        row = _last_consume(9101)
        assert row['ref_id'] == 'scan_ref_personal', \
            '个人扫描扣费没有写 ref_id=scan_id：%r' % (dict(row),)
        assert row['ref_type'] == 'scan_pre'


def test_api_scan_charge_writes_scan_id():
    with _fresh_db():
        _seed_user(9102)
        cost, err = api_mod._process_api_credits(
            9102, 30, scan_id='api_scan_ref_1')
        assert err is None and cost == 30
        row = _last_consume(9102)
        assert row['ref_id'] == 'api_scan_ref_1', \
            'API 扫描扣费没有写 ref_id=scan_id：%r' % (dict(row),)


def test_team_scan_charge_uses_scan_id():
    captured = {}

    class FakeGov:
        def consume_team_credits(self, team_id, amount, actor_id,
                                 ref_type='team_scan', ref_id=None, remark=''):
            captured.update(team_id=team_id, amount=amount, actor_id=actor_id,
                            ref_type=ref_type, ref_id=ref_id, remark=remark)
            return True

    old = team_mod._governance
    team_mod._governance = lambda: FakeGov()
    try:
        with _fresh_db():
            _seed_user(9103)
            cost, err, paid_from = team_mod._team_scan_credits(
                7, True, 9103, 2000, 5, 'quick', scan_id='scan_ref_team')
    finally:
        team_mod._governance = old

    assert err is None and cost == 0 and paid_from == 'team_pool'
    assert captured['ref_id'] == 'scan_ref_team', \
        '团队扣费没有用 scan_id：%r' % (captured,)


def test_charge_wiring_passes_generated_scan_id():
    """入口必须先生成 scan_id 再扣费，并把同一个 id 传给扫描落库。"""
    scan_src = open(os.path.join(BASE, 'modules', 'scan.py'), encoding='utf-8').read()
    api_src = open(os.path.join(BASE, 'modules', 'api.py'), encoding='utf-8').read()
    assert 'scan_id = _generate_scan_id()' in scan_src
    assert 'scan_id=scan_id' in scan_src
    assert '_process_api_credits(user_id, scan_cost, scan_id=scan_id)' in api_src
    assert 'scan_id=_new_api_scan_id(user_id)' in api_src or \
        'scan_id = _new_api_scan_id(user_id)' in api_src


# ============================================================
# replay 误扣补退
# ============================================================

def _seed_replay_charges(balance=1000, ids=(2316, 2317, 2318)):
    db = get_db()
    db.execute("INSERT OR REPLACE INTO users (id, email, password_hash, is_vip) "
               "VALUES (6, 'replay@example.com', 'x', 1)")
    db.execute("INSERT OR REPLACE INTO user_credits (user_id, balance, total_spent) "
               "VALUES (6, ?, 1341)", (balance,))
    for i, tx_id in enumerate(ids):
        db.execute(
            "INSERT INTO credit_transactions "
            "(id, user_id, type, amount, balance_after, ref_type, ref_id, remark, created_at) "
            "VALUES (?, 6, 'consume', -447, ?, 'api_scan', NULL, "
            "'API扫描: 积分扣减', ?)",
            (tx_id, balance - 447 * (i + 1),
             '2026-12-28 10:%02d:00' % (42 + i * 4)))
    db.commit()


def _grant_count():
    return get_db().execute(
        "SELECT COUNT(*) FROM credit_transactions WHERE user_id=6 "
        "AND type='grant' AND ref_type='refund' AND ref_id=?",
        (credit_repair.REPAIR_REF_ID,)).fetchone()[0]


def test_replay_repair_is_idempotent_and_auditable():
    with _fresh_db():
        _seed_replay_charges()
        assert credit_repair.refund_replay_stuck_charges(apply=False)['stage'] == 'dry_run'
        assert _grant_count() == 0, '演练不应写退款流水'

        first = credit_repair.refund_replay_stuck_charges(apply=True)
        assert first['ok'] and first['applied']
        assert first['amount'] == 1341
        assert first['balance_before'] == 1000 and first['balance_after'] == 2341
        assert _grant_count() == 1

        second = credit_repair.refund_replay_stuck_charges(apply=True)
        assert second['ok'] and second['already_refunded']
        assert _grant_count() == 1, '重复执行不能二次退款'
        assert get_db().execute(
            "SELECT balance FROM user_credits WHERE user_id=6").fetchone()['balance'] == 2341

        audit_row = get_db().execute(
            "SELECT event, result, detail FROM audit_logs "
            "WHERE event='credit_repair_refund' ORDER BY id DESC LIMIT 1").fetchone()
        assert audit_row is not None, '补退没有写 audit_logs'
        assert audit_row['result'] == 'ok'
        detail = json.loads(audit_row['detail'])
        assert detail['source_transaction_ids'] == [2316, 2317, 2318]
        assert detail['refund_amount'] == 1341
        assert detail['refund_ref_id'] == credit_repair.REPAIR_REF_ID
        assert detail['balance_before'] == 1000
        assert detail['balance_after'] == 2341


def test_replay_repair_rejects_unexpected_sources():
    with _fresh_db():
        _seed_replay_charges(ids=(2316, 2317))  # 缺 2318
        result = credit_repair.refund_replay_stuck_charges(apply=True)
        assert result['ok'] is False and result['stage'] == 'validate'
        assert any('缺少流水 2318' in p for p in result['problems'])
        assert _grant_count() == 0


def test_repair_script_cli_dry_run_then_apply():
    with _fresh_db() as path:
        _seed_replay_charges()
        script = os.path.join(BASE, 'scripts', 'repair_replay_charges_20261230.py')
        env = dict(os.environ)
        env['XINPECT_DB_PATH'] = path

        dry = subprocess.run([sys.executable, script, '--db', path],
                             capture_output=True, text=True, env=env, timeout=60)
        assert dry.returncode == 0, dry.stderr[-800:]
        assert json.loads(dry.stdout)['stage'] == 'dry_run'

        applied = subprocess.run([sys.executable, script, '--db', path, '--apply'],
                                 capture_output=True, text=True, env=env, timeout=60)
        assert applied.returncode == 0, applied.stderr[-800:]
        body = json.loads(applied.stdout)
        assert body['stage'] == 'applied' and body['amount'] == 1341

        again = subprocess.run([sys.executable, script, '--db', path, '--apply'],
                               capture_output=True, text=True, env=env, timeout=60)
        assert again.returncode == 0, again.stderr[-800:]
        assert json.loads(again.stdout)['already_refunded'] is True
        assert _grant_count() == 1
