#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""告警暂停开关：改代码前暂停告警邮件，改动完成后恢复（2026-12-18）。

起因：一边改代码、全站自检/指纹守卫一边判红，告警邮件一边发，收件箱被刷屏。
流程：动代码前 start（走生产锁 claim 会自动暂停）→ 改完、提交、自检转绿后 end
     （release 会自动恢复）。

约定：
  * 状态文件 monitoring/alert_pause.json（指纹守卫按 monitoring/*.json 排除，不进基线）
  * 暂停只拦「开发自检类」告警邮件（改代码期间必然红的全站自检失败等）；检查本身
    照跑、队列照攒，恢复后的第一轮汇总成一封发出来，不会丢。
  * 影响用户使用的真故障永不受暂停影响（critical_path_monitor 里的服务异常/端口/
    健康检查/支付/数据库/备份/外网官网不可用），暂停期间照常按一小时最多一封发出。
  * 到期自动恢复（默认 180 分钟，最长 720 分钟）：忘了恢复也不会把告警永久关掉。
  * 同一时间只认一个暂停持有者（与生产锁 owner 对应），别人的暂停不会被误解除。

命令行：
  alert_pause.py start --owner workbuddy-xinpect --reason "改侧边栏" [--ttl 180] [--force]
  alert_pause.py end   --owner workbuddy-xinpect [--force]
  alert_pause.py status
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

PAUSE_FILE = '/opt/xinpect-website/monitoring/alert_pause.json'
AUDIT_LOG = '/opt/xinpect-website/monitoring/alert_pause_audit.log'
DEFAULT_TTL_MIN = 180
MAX_TTL_MIN = 720


def _path(path=None):
    return path or os.environ.get('XINPECT_ALERT_PAUSE_FILE') or PAUSE_FILE


def _fmt(epoch):
    return datetime.fromtimestamp(epoch).strftime('%Y-%m-%d %H:%M:%S')


def _audit(line):
    target = os.environ.get('XINPECT_ALERT_PAUSE_AUDIT') or AUDIT_LOG
    try:
        with open(target, 'a', encoding='utf-8') as fp:
            fp.write('%s %s\n' % (_fmt(time.time()), line))
    except OSError:
        pass


def read_pause(now=None, path=None):
    """读暂停状态，返回 (paused: bool, info: dict | None)。

    不存在 / 损坏 / 已过期都算未暂停（到期自动恢复）。
    """
    now = time.time() if now is None else now
    try:
        with open(_path(path), 'r', encoding='utf-8') as fp:
            data = json.load(fp)
    except (OSError, ValueError):
        return False, None
    if not isinstance(data, dict) or not data.get('paused'):
        return False, None
    expires_ts = data.get('expires_ts')
    if not isinstance(expires_ts, (int, float)) or expires_ts <= now:
        return False, None
    return True, data


def is_paused(now=None, path=None):
    return read_pause(now=now, path=path)[0]


def start_pause(owner, reason='', ttl_min=DEFAULT_TTL_MIN, path=None, now=None,
                force=False):
    """开始暂停。返回写入的状态 dict。

    已被别人暂停且未过期时抛 PermissionError（除非 force=True）。
    """
    now = time.time() if now is None else now
    owner = (owner or '').strip()
    if not owner:
        raise ValueError('owner 不能为空')
    try:
        ttl_min = int(ttl_min)
    except (TypeError, ValueError):
        raise ValueError('ttl 必须是分钟数')
    if ttl_min <= 0:
        raise ValueError('ttl 必须大于 0 分钟')
    ttl_min = min(ttl_min, MAX_TTL_MIN)
    paused, cur = read_pause(now=now, path=path)
    if paused and cur.get('owner') != owner and not force:
        raise PermissionError(
            '告警已被 %s 暂停至 %s（%s）；要抢先用 --force' % (
                cur.get('owner'), cur.get('expires_at'), cur.get('reason') or '-'))
    expires_ts = now + ttl_min * 60
    data = {
        'paused': True,
        'owner': owner,
        'reason': reason or '',
        'ttl_min': ttl_min,
        'started_ts': now,
        'started_at': _fmt(now),
        'expires_ts': expires_ts,
        'expires_at': _fmt(expires_ts),
    }
    target = _path(path)
    os.makedirs(os.path.dirname(target) or '.', exist_ok=True)
    tmp = '%s.tmp.%d' % (target, os.getpid())
    with open(tmp, 'w', encoding='utf-8') as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp, target)
    _audit('start owner=%s until=%s ttl=%dmin reason=%s' % (
        owner, data['expires_at'], ttl_min, data['reason']))
    return data


def end_pause(owner='', path=None, now=None, force=False):
    """恢复告警，返回 (changed: bool, message: str)。

    暂停由别人持有且未过期时抛 PermissionError（除非 force=True）。
    过期残留的暂停文件顺手清掉，返回 changed=True。
    """
    now = time.time() if now is None else now
    target = _path(path)
    if not os.path.exists(target):
        return False, '当前没有暂停记录（告警本来就开着）'
    paused, cur = read_pause(now=now, path=path)
    if paused and cur.get('owner') != owner and not force:
        raise PermissionError(
            '暂停归 %s 持有至 %s，%s 不能解除（要抢先用 --force）' % (
                cur.get('owner'), cur.get('expires_at'), owner or '(未指定 owner)'))
    try:
        os.remove(target)
    except FileNotFoundError:
        return False, '当前没有暂停记录（告警本来就开着）'
    was = cur.get('owner') if paused else '(已过期)'
    _audit('end owner=%s was=%s force=%s' % (owner or '-', was, force))
    return True, '已恢复告警邮件（原暂停持有者 %s）' % was


def status_text(now=None, path=None):
    paused, info = read_pause(now=now, path=path)
    if not paused:
        return '状态：告警开启（未暂停）'
    now = time.time() if now is None else now
    left = max(1, int((info['expires_ts'] - now) // 60) + 1)
    return '状态：告警已暂停（owner=%s，至 %s，约剩 %d 分钟，原因：%s）' % (
        info.get('owner'), info.get('expires_at'), left, info.get('reason') or '-')


def main(argv=None):
    ap = argparse.ArgumentParser(description='告警邮件暂停开关（改代码前暂停，改完恢复）')
    sub = ap.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('start', help='暂停告警邮件')
    s.add_argument('--owner', required=True)
    s.add_argument('--reason', default='')
    s.add_argument('--ttl', type=int, default=DEFAULT_TTL_MIN,
                   help='暂停分钟数，默认 %d，最长 %d' % (DEFAULT_TTL_MIN, MAX_TTL_MIN))
    s.add_argument('--force', action='store_true', help='抢占别人的暂停')

    e = sub.add_parser('end', help='恢复告警邮件')
    e.add_argument('--owner', default='')
    e.add_argument('--force', action='store_true', help='强制解除别人的暂停')

    sub.add_parser('status', help='查看当前是否暂停')

    args = ap.parse_args(argv)
    if args.cmd == 'start':
        try:
            info = start_pause(args.owner, args.reason, args.ttl, force=args.force)
        except (ValueError, PermissionError, OSError) as ex:
            print('❌ %s' % ex)
            return 2
        print('✅ 已暂停告警邮件：owner=%s 至 %s（%s）' % (
            info['owner'], info['expires_at'], info['reason'] or '-'))
        return 0
    if args.cmd == 'end':
        try:
            changed, msg = end_pause(args.owner, force=args.force)
        except (PermissionError, OSError) as ex:
            print('❌ %s' % ex)
            return 2
        print(('✅ ' if changed else '') + msg)
        return 0
    print(status_text())
    return 0


if __name__ == '__main__':
    sys.exit(main())
