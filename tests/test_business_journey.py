#!/usr/bin/env python3
"""核心业务链实测：免费扫描、付费扫描、报告导出、到账履约、新用户公告。

用隔离数据库和真实扫描引擎，不读不写生产库，也不伪造微信支付。
生产真实支付只验证到二维码；这里验证门房已付款后的网站履约与幂等。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VULN_CODE = '''import os
import sqlite3

PASSWORD = "abc123"

def run(uid, cmd):
    conn = sqlite3.connect("app.db")
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE id=" + uid)
    os.system(cmd)
    return cur.fetchall()
'''


def _check(condition, label, failures):
    if condition:
        print('PASS %s' % label, flush=True)
    else:
        failures.append(label)
        print('FAIL %s' % label, flush=True)


def _user(db, email, vip=False, created_at=None):
    created_at = created_at or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    expire = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d %H:%M:%S')
    cur = db.execute(
        "INSERT INTO users (email,password_hash,is_vip,vip_expire_at,created_at,"
        "session_version,onboarding_completed) VALUES (?,?,?,?,?,1,1)",
        (email, 'not-a-real-password', 1 if vip else 0, expire if vip else None,
         created_at))
    db.commit()
    return cur.lastrowid


def _login(client, uid, email, vip=False):
    with client.session_transaction() as sess:
        sess.clear()
        sess['user_id'] = uid
        sess['session_version'] = 1
        sess['user_email'] = email
        sess['is_vip'] = bool(vip)


def _scan(client, mode):
    resp = client.post('/api/scan/submit', data={
        'code': VULN_CODE, 'filename': 'main.py',
        'language': 'auto', 'scan_mode': mode,
    }, headers={'X-Requested-With': 'XMLHttpRequest'})
    assert resp.status_code == 200, (resp.status_code, resp.get_data(as_text=True)[:300])
    data = resp.get_json()
    scan_id = data['scan_id']
    deadline = time.time() + 120
    while time.time() < deadline:
        status_resp = client.get('/api/scan/status/' + scan_id)
        assert status_resp.status_code == 200, status_resp.get_data(as_text=True)[:300]
        status = status_resp.get_json()
        if status.get('status') == 'completed':
            return scan_id, data, status
        if status.get('status') == 'failed':
            raise AssertionError('扫描失败：%s' % status)
        time.sleep(0.5)
    raise AssertionError('扫描 120 秒仍未完成：%s' % status)


def _mutate(root, rel, old, new):
    """在隔离副本里造坏；锚点找不到或替换空转都必须让自检失败。"""
    path = os.path.join(root, rel)
    with open(path, 'rb') as fh:
        text = fh.read().decode('utf-8')
    for candidate in (old, old.replace('\n', '\r\n')):
        if candidate in text:
            assert text.count(candidate) == 1, '%s 锚点不唯一：%r' % (rel, old[:100])
            replacement = new if candidate == old else new.replace('\n', '\r\n')
            text = text.replace(candidate, replacement, 1)
            with open(path, 'wb') as fh:
                fh.write(text.encode('utf-8'))
            return
    raise AssertionError('%s 造坏锚点失效：%r' % (rel, old[:100]))


def _self_test():
    """真实改坏一份隔离源码，要求每条业务断言都准确判红。

    只判断「进程非零」不够：导入失败也会非零。这里必须看到每一项预期失败，
    防止坏例根本没造出来、或测试因为别的原因报错却被算成自检成功。
    """
    tmp = tempfile.mkdtemp(prefix='xp-business-selftest-')
    copy = os.path.join(tmp, 'site')
    os.makedirs(copy)
    try:
        # 大目录和静态资源用 symlink；被造坏的三个目录真实复制。
        for name in os.listdir(ROOT):
            if name == '.git':
                continue
            src = os.path.join(ROOT, name)
            dst = os.path.join(copy, name)
            if name in ('modules', 'templates', 'tests'):
                shutil.copytree(
                    src, dst,
                    ignore=shutil.ignore_patterns('__pycache__', 'reports', '*.pyc'))
            elif name == 'logs':
                # 日志也留在隔离副本，测试不能往生产日志里写，更不能依赖其权限。
                os.makedirs(dst)
            else:
                os.symlink(src, dst, target_is_directory=os.path.isdir(src))

        _mutate(copy, 'modules/scan.py',
                'visible_issues, gaps=_gaps, locked_count=paywalled_count)',
                'visible_issues, gaps=_gaps)')
        _mutate(copy, 'modules/scan.py',
                'locked_count=max(0, len(all_issues) - len(_md_visible)))',
                'locked_count=0)')
        _mutate(copy, 'modules/helpers.py',
                '          AND a.created_at >= u.created_at\n', '')
        _mutate(copy, 'modules/helpers.py', '        LIMIT 1\n', '')
        _mutate(copy, 'templates/dashboard/recharge.html',
                '9,400+ 条规则', '7,000+ 有效规则')
        _mutate(copy, 'templates/dashboard/_referral_pitch_js.html',
                '7大检测引擎', '9大检测引擎')
        _mutate(copy, 'templates/dashboard/_referral_pitch_js.html',
                '得30积分', '得50积分')

        env = os.environ.copy()
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        proc = subprocess.run(
            [sys.executable, os.path.join(copy, 'tests', 'test_business_journey.py')],
            cwd=copy, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=300)
        print(proc.stdout, flush=True)
        expected_failures = (
            '免费报告不能把待解锁问题说成没有问题',
            'Markdown 与网页使用同一待解锁结论',
            '充值页数字和套餐差异说清楚了',
            'recommend 页推荐口径与现行权益一致',
            'account 页推荐口径与现行权益一致',
            '新用户不收到注册前公告',
            '付费新用户同样不收到历史公告',
            '老用户只看到最新一条未读公告',
        )
        missing = [label for label in expected_failures
                   if ('FAIL ' + label) not in proc.stdout]
        if proc.returncode != 1 or missing:
            print('SELF_TEST FAIL rc=%s 未抓到=%s' % (
                proc.returncode, '；'.join(missing) or '无'), flush=True)
            return 1
        print('SELF_TEST PASS：8 类造坏均被对应业务断言抓住', flush=True)
        return 0
    except Exception as exc:
        print('SELF_TEST FAIL：%s' % exc, flush=True)
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run():
    tmp = tempfile.mkdtemp(prefix='xp-business-journey-')
    app_ctx = None
    try:
        os.environ['XINPECT_DB_PATH'] = os.path.join(tmp, 'journey.db')
        os.environ['XINPECT_DATA_DIR'] = os.path.join(tmp, 'data')
        os.makedirs(os.environ['XINPECT_DATA_DIR'], exist_ok=True)
        os.environ.setdefault('XINPECT_SECRET', 'x' * 64)
        sys.path.insert(0, ROOT)
        sys.path.insert(0, os.path.join(ROOT, 'tests'))
        import app as site_app
        from e2e_serve import _init_like_production
        from modules.db import get_db
        from modules.scoring import get_user_credits, grant_credits
        from modules import payment

        site_app.app.config['TESTING'] = True
        site_app.app.config['VISITOR_ANALYTICS_ALLOW_TESTING'] = False
        _init_like_production()
        app_ctx = site_app.app.app_context()
        app_ctx.push()
        db = get_db()
        failures = []

        free_uid = _user(db, 'free-journey@example.com')
        paid_uid = _user(db, 'paid-journey@example.com', vip=True)
        recharge_uid = _user(db, 'recharge-journey@example.com')
        grant_credits(paid_uid, 300, ref_type='subscription', ref_id='journey-init')

        # 免费用户即使请求 deep，也只能走 free，且不能扣积分。
        client = site_app.app.test_client()
        _login(client, free_uid, 'free-journey@example.com')
        free_id, free_submit, free_status = _scan(client, 'deep')
        _check(free_submit.get('credits_spent') == 0, '免费扫描不扣积分', failures)
        free_report = client.get('/report/' + free_id)
        free_html = free_report.get_data(as_text=True)
        _check(free_report.status_code == 200, '免费报告可打开', failures)
        _check('待解锁' in free_html and '没有需要处理的问题' not in free_html
               and '这次扫描没有发现可处理的问题' not in free_html,
               '免费报告不能把待解锁问题说成没有问题', failures)
        free_md_resp = client.get('/report/%s/download' % free_id)
        free_md = free_md_resp.get_data(as_text=True)
        _check(free_md_resp.status_code == 200 and '待解锁' in free_md
               and '这次扫描没有发现可处理的问题' not in free_md,
               'Markdown 与网页使用同一待解锁结论', failures)
        _check('SQL注入风险' not in free_md and '硬编码密钥' not in free_md,
               '免费导出不泄漏付费问题详情', failures)

        # 付费 quick：真扣积分、真跑全规则、报告和两种导出必须看到同一批问题。
        paid_before = get_user_credits(paid_uid)
        _login(client, paid_uid, 'paid-journey@example.com', vip=True)
        paid_id, paid_submit, paid_status = _scan(client, 'quick')
        paid_after = get_user_credits(paid_uid)
        _check(paid_submit.get('credits_spent', 0) > 0 and paid_after < paid_before,
               '付费扫描真实扣除积分', failures)
        _check(paid_status.get('total_issues', 0) >= 2, '付费扫描查出高危样例', failures)
        paid_report = client.get('/report/' + paid_id)
        paid_html = paid_report.get_data(as_text=True)
        _check(paid_report.status_code == 200 and 'SQL注入风险' in paid_html
               and '硬编码密钥' in paid_html, '付费报告展示完整问题与位置', failures)
        paid_html_export = client.get('/report/%s/html' % paid_id)
        _check(paid_html_export.status_code == 200
               and 'attachment' in paid_html_export.headers.get('Content-Disposition', '')
               and 'SQL注入风险' in paid_html_export.get_data(as_text=True),
               'HTML 报告可下载且内容与网页一致', failures)
        paid_md_export = client.get('/report/%s/download' % paid_id)
        _check(paid_md_export.status_code == 200
               and 'SQL注入风险' in paid_md_export.get_data(as_text=True),
               'Markdown 报告可下载且包含完整问题', failures)
        recharge_html = client.get('/dashboard/recharge').get_data(as_text=True)
        _check('9,400+ 条规则' in recharge_html and '7,000+' not in recharge_html
               and '仅时长和价格不同' in recharge_html,
               '充值页数字和套餐差异说清楚了', failures)
        for page in ('recommend', 'account'):
            resp = client.get('/dashboard/' + page)
            html = resp.get_data(as_text=True)
            _check(resp.status_code == 200
                   and '9大检测引擎' not in html and '得50积分' not in html
                   and '7大检测引擎' in html and '得30积分' in html,
                   '%s 页推荐口径与现行权益一致' % page, failures)

        # 门房已付款后的履约：会员和积分到账；轮询重复也不能发两遍。
        order_id = 'JOURNEY-PAID-ORDER'
        db.execute(
            "INSERT INTO orders (order_id,user_id,plan_id,plan_name,order_type,"
            "amount,status,mf_order_id) VALUES (?,?,?,?,?,?,?,?)",
            (order_id, recharge_uid, 'monthly', '月卡', 'subscription', 99,
             'pending', order_id))
        db.commit()
        _login(client, recharge_uid, 'recharge-journey@example.com')
        original_status = payment._menfang_get_order_status
        payment._menfang_get_order_status = lambda oid: {
            'found': True, 'status': 'paid', 'paid_at': '2026-11-30T07:00:00Z'}
        try:
            first = client.get('/api/pay/status/' + order_id)
            second = client.get('/api/pay/status/' + order_id)
        finally:
            payment._menfang_get_order_status = original_status
        row = db.execute(
            "SELECT status FROM orders WHERE order_id=?", (order_id,)).fetchone()
        vip_row = db.execute(
            "SELECT is_vip,vip_expire_at FROM users WHERE id=?", (recharge_uid,)).fetchone()
        _check(first.get_json().get('status') == 'paid' and row[0] == 'paid'
               and vip_row[0] == 1, '已付款订单开通会员', failures)
        _check(get_user_credits(recharge_uid) == 300, '月卡 300 积分到账', failures)
        _check(second.get_json().get('status') == 'paid'
               and get_user_credits(recharge_uid) == 300,
               '重复查询不重复发积分', failures)

        # 新用户不继承注册前的历史公告；老用户同时也只看到最新一条。
        db.execute(
            "INSERT INTO announcements (title,content,type,is_active,created_at) VALUES "
            "('旧公告一','一','update',1,'2026-01-01 00:00:00'),"
            "('旧公告二','二','update',1,'2026-02-01 00:00:00')")
        db.commit()
        from modules.helpers import get_unread_announcements
        _check(len(get_unread_announcements(free_uid)) == 0,
               '新用户不收到注册前公告', failures)
        _check(len(get_unread_announcements(paid_uid)) == 0,
               '付费新用户同样不收到历史公告', failures)
        old_uid = _user(db, 'old-journey@example.com', created_at='2026-01-01 00:00:00')
        old_unread = get_unread_announcements(old_uid)
        _check(len(old_unread) == 1 and old_unread[0]['title'] == '旧公告二',
               '老用户只看到最新一条未读公告', failures)

        print('BUSINESS_JOURNEY %s' % ('PASS' if not failures else 'FAIL'), flush=True)
        if failures:
            print('失败 %d 项：%s' % (len(failures), '；'.join(failures)), flush=True)
            return 1
        return 0
    finally:
        if app_ctx is not None:
            app_ctx.pop()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(_self_test() if '--self-test' in sys.argv[1:] else run())
