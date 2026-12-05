#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""守卫：定时任务失败必须有人知道。

为什么需要（2026-12-06 审计实测）：
  cleanup_error_logs.py 以 ubuntu 身份跑、库属主是 xinpect-web，
  报 "attempt to write a readonly database"，**静默失败 5 周**。
  同一轮又查出 6 个同类病：backup_database.sh（备份降级成文件拷贝，
  WAL 模式下不一致）、generate_error_report.py、collect_project_errors.sh、
  slo_monitor.py（状态落不了盘，last_alert_ts 停在 10-23）、xinpect_monitor.py（被 OOM kill）。
  「跑不成的定时任务没人看」是这次审计最贵的一条教训。

判据（3 条）：
  1. 每个 cron 任务的日志里，**本次新增内容**不许出现失败特征。
  2. 关键任务必须留下「新鲜产物」—— 只看退出码不够，脚本可能 rc=0 但什么都没产出。
  3. 任务清单不许写死在脚本里：直接读 root + ubuntu 的 crontab，新加的任务自动纳入。

关键设计：**只看上次检查之后新增的内容**。
  第一版扫整个日志尾巴，结果把三个月前修好的老 bug 一直判红 ——
  守卫自己变成噪音，就等于没有守卫（这正是它要防的病）。
  现在用状态文件记每个日志的字节偏移；首次运行把旧内容单独标成
  「历史遗留」，不计入判红，但列出来让人知道。

自检（--self-test）：造 4 个坏例必须全红 + 好例全绿。返回 0 = 自检通过。
"""
import io
import json
import os
import re
import subprocess
import sys
import time

STATE_PATH = "/opt/xinpect-website/data/cron_health_state.json"

FAIL_PATTERNS = [
    r"Traceback \(most recent call last\)",
    r"^\s*FATAL",
    r"attempt to write a readonly database",
    r"unable to open database file",
    r"Permission denied",
    r"No such file or directory",
    r"\bKilled\b",
    r"Out of memory",
    r"rc=[1-9]",
    r"❌",
]
FAIL_RE = re.compile("|".join(FAIL_PATTERNS), re.M)

# 只管煋鉴自己的任务；同机还有 starwang / canteen / ai-cost-optimizer
OWN_PREFIXES = ("/opt/xinpect-", "/var/log/xinpect")

# 关键任务必须留产物：(任务名, 产物路径, 允许的最大年龄小时数)
ARTIFACTS = [
    ("30项目语料闸门", "/opt/xinpect-corpus/reports", 30),
    ("官网状态快照", "/opt/xinpect-website/monitoring/status.json", 2),
    ("本地数据库备份", "/opt/xinpect-website/backups/database", 30),
    ("云上备份", "/var/log/xinpect/offsite_backup.log", 30),
    ("恢复演练", "/opt/xinpect-website/tests/reports/last_restore_check.json", 24 * 8),
    ("SLO 状态", "/opt/xinpect-website/monitoring/slo/slo_state.json", 30),
]


def _crontab(user):
    try:
        r = subprocess.run(["crontab", "-u", user, "-l"],
                           capture_output=True, text=True, timeout=20)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def collect_jobs():
    """从 crontab 读出 (用户, 行号, 原始行, 日志路径)。"""
    jobs = []
    for user in ("root", "ubuntu"):
        for i, line in enumerate(_crontab(user).splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            m = re.search(r">>\s*(\S+)", s)
            if not m:
                continue  # 没有重定向日志的无法判失败，跳过
            log = m.group(1)
            if not log.startswith("/"):
                continue
            jobs.append((user, i, s, log))
    return jobs


def _load_state():
    try:
        return json.load(io.open(STATE_PATH, encoding="utf-8"))
    except Exception:
        return {}


def _save_state(st):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        io.open(STATE_PATH, "w", encoding="utf-8").write(
            json.dumps(st, ensure_ascii=False, indent=2))
    except Exception as e:
        print("⚠️  状态文件写不进去（下次会重复报历史遗留）：%s" % e)


def _read_from(path, offset):
    """读 offset 之后的新内容；文件被轮转（变小了）就从头读。"""
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as f:
            if offset is not None and 0 <= offset <= sz:
                f.seek(offset)
            return f.read().decode("utf-8", "ignore"), sz
    except Exception:
        return "", None


def check():
    errs, warns, legacy, checked = [], [], [], []
    now = time.time()
    state = _load_state()
    new_state = dict(state)

    for user, ln, raw, log in collect_jobs():
        own = log.startswith(OWN_PREFIXES)
        if not os.path.exists(log):
            if own:
                warns.append("日志文件还不存在（任务可能从没跑过）: %s  [%s 第%d行]"
                             % (log, user, ln))
            continue
        if not own:
            continue  # 别的项目的任务，不判红

        mtime = os.path.getmtime(log)
        age_h = (now - mtime) / 3600.0
        if age_h > 24 * 14:
            warns.append("日志 14 天没更新，任务可能早就不跑了: %s（%.0f 天前）"
                         % (log, age_h / 24))

        prev = state.get(log)
        text, sz = _read_from(log, prev)
        if sz is None:
            continue
        checked.append(log)
        hits = sorted(set(m.group(0).strip() for m in FAIL_RE.finditer(text)))
        if hits:
            if prev is None:
                # 第一次见这个日志：旧内容单独标出来，不判红
                legacy.append("%s\n    历史命中: %s  [%s 第%d行]"
                              % (log, ", ".join(hits[:5]), user, ln))
            else:
                errs.append("定时任务本次运行有失败特征: %s\n    命中: %s\n"
                            "    crontab: [%s 第%d行] %s"
                            % (log, ", ".join(hits[:5]), user, ln, raw[:150]))
        new_state[log] = sz

    for name, path, max_age_h in ARTIFACTS:
        if not os.path.exists(path):
            errs.append("关键任务没留产物: %s -> %s" % (name, path))
            continue
        if os.path.isdir(path):
            newest = 0.0
            try:
                for f in os.listdir(path):
                    try:
                        m = os.path.getmtime(os.path.join(path, f))
                    except OSError:
                        continue
                    newest = max(newest, m)
            except OSError:
                pass
            if newest == 0.0:
                errs.append("关键任务产物目录是空的: %s -> %s" % (name, path))
                continue
            age_h = (now - newest) / 3600.0
        else:
            age_h = (now - os.path.getmtime(path)) / 3600.0
        if age_h > max_age_h:
            errs.append("关键任务产物过期: %s -> %s（%.0f 小时前，上限 %d 小时）"
                        % (name, path, age_h, max_age_h))

    return errs, warns, legacy, checked, new_state


def self_test():
    """造 4 个坏例必须全红 + 好例全绿。"""
    fails = []
    good = "[2026-12-06 04:00:00] 任务开始\n[2026-12-06 04:00:05] 完成 rc=0\n"
    bad_cases = {
        "Traceback": good + "Traceback (most recent call last):\n  File x\n",
        "readonly database": good + "sqlite3.OperationalError: attempt to write a readonly database\n",
        "unable to open database": good + "sqlite3.OperationalError: unable to open database file\n",
        "Killed": good + "Killed\n",
        "rc 非 0": good + "[2026-12-06 04:00:05] 闸门结束 rc=1\n",
    }
    for name, text in bad_cases.items():
        if not FAIL_RE.search(text):
            fails.append("坏例没被判红: %s" % name)
        else:
            print("  判红 OK  %s" % name)
    if FAIL_RE.search(good):
        fails.append("好例被误判红")
    else:
        print("  好例全绿 OK")
    if fails:
        for f in fails:
            print("SELF_TEST FAIL:", f)
        return 1
    print("SELF_TEST PASS：5 个坏例全红 + 好例全绿")
    return 0


def main():
    if "--self-test" in sys.argv:
        return self_test()
    errs, warns, legacy, checked, new_state = check()
    print("已检查 %d 个煋鉴定时任务日志" % len(checked))
    for w in warns:
        print("⚠️ ", w)
    if legacy:
        print("\nℹ️  历史遗留（首次纳入检查，旧内容不判红；修完的可以清日志）：")
        for l in legacy:
            print("   -", l)
    if errs:
        print("\n❌ 定时任务健康检查失败：")
        for e in errs:
            print("  -", e)
        if "--no-alert" in sys.argv:
            print("（--no-alert：QA 套件里跑，不发告警）")
        else:
            try:
                sys.path.insert(0, "/opt/xinpect-website/monitoring/slo")
                from slo_monitor import send_alert
                send_alert("煋鉴定时任务健康检查失败", "\n".join(errs)[:4000])
                print("已发告警")
            except Exception as exc:
                print("告警发送不可用（不影响判红）：%s" % exc)
        _save_state(new_state) if "--no-state" not in sys.argv else None
        return 1
    if "--no-state" in sys.argv:
        print("（--no-state：QA 套件里跑，不推进偏移，避免把每日 cron 该看的新内容吃掉）")
    else:
        _save_state(new_state)
    print("✅ 定时任务健康检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
