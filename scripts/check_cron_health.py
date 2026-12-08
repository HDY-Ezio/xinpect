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

判据分三层（2026-12-06 第二次修订；第一版把三类信号混成一层）：
  1. 崩溃层 —— 作业**没跑成**：Traceback / Killed / 只读库 / 权限拒绝 / 文件不存在。
     判红、发告警。
  2. 结论层 —— 作业**跑完了并自报判红**：rc=1、❌。这不是作业失败，是作业的产出。
     只提示、不判红、不告警 —— 自报判红由作业自己的出口负责
     （QA 套件 -> last_result.json -> critical_path_monitor 每 15 分钟发信；
      语料闸门 -> 自己发信）。第一版把这一层也判红，于是 QA 每判一次红，
     守卫就把 QA 自己的日志判成「定时任务失败」，告警标签还是错的。
  3. 产物层 —— 关键任务必须留新鲜产物（只判退出码不够，脚本可能 rc=0 但什么都没产出）。
     判红、发告警。

两条防止守卫自己变成噪音的规矩：
  A. **不判「调用我的那条作业」正在写的日志**。守卫在 QA 套件里跑时，cron.log
     就是正在跑它的那条作业的日志：还没写完，里面还有守卫自己的输出。
     靠父进程链认这条作业，不靠白名单。
  B. **只看上次检查之后新增的内容**。第一版扫整个日志尾巴，把三个月前修好的老 bug
     一直判红。状态文件记每个日志的字节偏移；首次运行把旧内容单独标成「历史遗留」。
  C. **不扫「以判红为产出」的作业报告**。QA 套件的 stdout 是几十个守卫的报告，
     每个守卫的造坏自检都必须打印 Traceback / Killed / ❌ 才能证明自己会判红 ——
     拿这份日志判「作业有没有跑成」永远判红。所以 QA 的 crontab 行改成：
     业务全量输出照旧进 cron.log（给人看），作业级标记（开始 / 结束 rc=N）另写
     qa_job.log（给守卫看）。QA 的业务判红由 last_result.json -> critical_path_monitor
     每 15 分钟发信负责；「QA 跑没跑成」由 qa_job.log 的 rc（被信号杀掉判红）
     与 last_result.json 的产物新鲜度负责。

「日志 14 天没更新」不等于「任务停了」（2026-12-06 实测）：
  xinpect_monitor.py 每 5 分钟都在跑，成功时把日志写进 monitor.log，
  重定向的那份 cron.log 一个字都不写，mtime 停在 62 天前。
  所以先查 syslog 里这条任务最近有没有被 cron 触发：还在调度就只提示，
  不判「可能已停」；syslog 里连 CRON 记录都没有时直说「判不了」，不猜。

自检（--self-test）：每条判据各造一次坏例必须判红 + 好例全绿。返回 0 = 自检通过。
"""
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime

STATE_PATH = os.environ.get('CRON_HEALTH_STATE',
                            '/opt/xinpect-website/data/cron_health_state.json')

# 崩溃层：作业没跑成
CRASH_PATTERNS = [
    r"Traceback \(most recent call last\)",
    r"^\s*FATAL",
    r"attempt to write a readonly database",
    r"unable to open database file",
    r"Permission denied",
    r"No such file or directory",
    r"\bKilled\b",
    r"Out of memory",
    # 退出码 128+信号号 = 进程被信号杀掉（137=SIGKILL/OOM、143=SIGTERM、139=SIGSEGV）。
    # 作业级日志里只有这一行能证明「没跑完」，所以它属于崩溃层，不属于结论层。
    r"rc=(12[89]|1[3-5][0-9])\b",
]
# 结论层：作业跑完并自报判红（不是作业失败）
VERDICT_PATTERNS = [
    r"rc=[1-9]",
    r"❌",
]
CRASH_RE = re.compile("|".join(CRASH_PATTERNS), re.M)
VERDICT_RE = re.compile("|".join(VERDICT_PATTERNS), re.M)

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
    # QA 套件每 6 小时跑一次；它跑没跑成，结论文件就是产物。
    # 作业级日志只留「开始/结束 rc=」，业务判红由 last_result.json -> critical_path_monitor 负责。
    ("全站自检结论", "/opt/xinpect-website/tests/reports/last_result.json", 8),
]

# 认「这条作业是谁」时不能把解释器当脚本，否则 /usr/bin/python3 会让一堆作业互相误认
INTERPRETERS = {
    'python', 'python2', 'python3', 'bash', 'sh', 'dash', 'node', 'perl', 'ruby',
    'sudo', 'env', 'flock', 'nohup', 'cd', 'timeout',
}

CRON_CMD_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})[^\s]*\s+\S+\s+CRON\[\d+\]:\s+"
    r"\((\w+)\)\s+CMD\s+\((.*)\)\s*$", re.M)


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
            log = m.group(1).strip('"\'')
            if not log.startswith("/"):
                continue
            jobs.append((user, i, s, log))
    return jobs


def job_tokens(raw, log=None):
    """这条 crontab 行里真正被执行的脚本路径（解释器、目录、日志路径都不算）。"""
    parts = raw.split()
    cmd = parts[1:] if parts and parts[0].startswith('@') else parts[5:]
    toks = []
    for p in cmd:
        p = p.strip('"\'')
        if not p.startswith('/'):
            continue
        if log and p == log:
            continue
        base = os.path.basename(p)
        if base in INTERPRETERS or base.split('.')[0] in INTERPRETERS:
            continue
        if not os.path.isfile(p):
            continue
        toks.append(p)
    return toks


def _ancestor_cmds():
    """从自己往上走父进程链，拿到每层的命令行。"""
    out = []
    pid = os.getpid()
    seen = set()
    while pid and pid > 1 and pid not in seen:
        seen.add(pid)
        try:
            with open('/proc/%d/cmdline' % pid, 'rb') as f:
                cmd = f.read().replace(b'\x00', b' ').decode('utf-8', 'ignore').strip()
            with open('/proc/%d/stat' % pid, 'r') as f:
                ppid = int(f.read().rsplit(')', 1)[1].split()[1])
        except Exception:
            break
        out.append(cmd)
        pid = ppid
    return out


SELF_PATH = os.path.realpath(__file__)


def my_job_logs(jobs, ancestor_cmds=None):
    """哪些日志不能判内容。

    两种「自己」，都跟白名单无关：
    1. **本守卫自己的日志**：它的输出按定义就是它抓到的字面量
       （命中: Killed / Traceback / ❌），下一轮扫到必然判红。
       判据是「这条 crontab 作业的命令就是本脚本」，跟谁在调用无关。
    2. **正在跑我的那条作业的日志**：还没写完，里面还有本守卫这一轮的输出。
       靠父进程链认这条作业。
    """
    cmds = _ancestor_cmds() if ancestor_cmds is None else ancestor_cmds
    mine = set()
    for _user, _ln, raw, log in jobs:
        toks = job_tokens(raw, log)
        if any(os.path.realpath(t) == SELF_PATH for t in toks):
            mine.add(log)
            continue
        if any(tok in c for c in cmds for tok in toks):
            mine.add(log)
    return mine


def _syslog_tail(path='/var/log/syslog', limit=5 * 1024 * 1024):
    try:
        sz = os.path.getsize(path)
        with open(path, 'rb') as f:
            if sz > limit:
                f.seek(sz - limit)
            return f.read().decode('utf-8', 'ignore')
    except Exception:
        return ''


def last_trigger(tokens, log=None, syslog_text=None):
    """返回 (这条任务最近一次被 cron 触发的 epoch 或 None, syslog 里有没有 CRON 记录)。

    钥匙只用**日志路径**；令牌（脚本路径）只在拿不到日志路径时才用。

    为什么不能两把并联（2026-12-08 查实）：
      两条任务共用同一脚本、各写不同日志时，令牌钥匙会让已停的那条认领到
      另一条的触发记录，被判成「仍在调度」—— 真停了的任务漏报。
      日志路径是每条任务都有的可靠钥匙（cron 记的 CMD 带着重定向目标），
      令牌只在日志路径缺失时兜底。收窄判据：宁可「判不了」，也不认领别人的记录。

    为什么必须留令牌这把钥匙：
      `cd 某目录 && python 相对脚本.py`（xinpect_monitor.py 就是这样）令牌一个都
      提不出来，但那种写法**必然**带 `>> 日志` 重定向，日志路径一定拿得到。
      真正拿不到日志路径的只有裸命令（无重定向），那时才需要令牌兜底。
    """
    text = _syslog_tail() if syslog_text is None else syslog_text
    seen_any = False
    best = None
    for m in CRON_CMD_RE.finditer(text):
        seen_any = True
        cmd = m.group(3)
        if log:
            matched = log in cmd
        else:
            matched = any(t in cmd for t in tokens)
        if not matched:
            continue
        try:
            ts = datetime.fromisoformat(m.group(1)).timestamp()
        except ValueError:
            continue
        if best is None or ts > best:
            best = ts
    return best, seen_any


def classify(text):
    """把新增内容分成两层：崩溃（作业没跑成）与结论（作业自报判红）。"""
    crash = sorted(set(m.group(0).strip() for m in CRASH_RE.finditer(text)))
    verdict = sorted(set(m.group(0).strip() for m in VERDICT_RE.finditer(text)))
    return crash, verdict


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


def check(artifacts=None, jobs=None, state=None, extra_mine=None, ancestor_cmds=None,
          syslog_text=None, own_prefixes=None, now=None):
    errs, warns, notes, legacy, checked = [], [], [], [], []
    now = time.time() if now is None else now
    artifacts = ARTIFACTS if artifacts is None else artifacts
    jobs = collect_jobs() if jobs is None else jobs
    state = _load_state() if state is None else state
    own_prefixes = OWN_PREFIXES if own_prefixes is None else own_prefixes
    mine = my_job_logs(jobs, ancestor_cmds)
    if extra_mine:
        mine |= set(extra_mine)
    new_state = dict(state)

    for user, ln, raw, log in jobs:
        own = log.startswith(own_prefixes)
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
            trig, cron_seen = last_trigger(job_tokens(raw, log), log, syslog_text)
            if trig is not None and (now - trig) < 24 * 3600:
                notes.append("日志 %.0f 天没更新，但 cron 仍在调度（最近一次 %s）；"
                             "该任务成功时可能不写这份日志: %s  [%s 第%d行]"
                             % (age_h / 24,
                                time.strftime('%m-%d %H:%M', time.localtime(trig)),
                                log, user, ln))
            elif cron_seen:
                warns.append("日志 14 天没更新，且最近 24 小时没在 cron 里出现，任务可能已停: "
                             "%s（%.0f 天前）  [%s 第%d行]"
                             % (log, age_h / 24, user, ln))
            else:
                warns.append("日志 14 天没更新；syslog 里没有 CRON 记录，判不了调度情况"
                             "（判不了≠该判死）: %s（%.0f 天前）  [%s 第%d行]"
                             % (log, age_h / 24, user, ln))

        prev = state.get(log)
        text, sz = _read_from(log, prev)
        if sz is None:
            continue
        checked.append(log)

        if log in mine:
            notes.append("跳过不判内容（本守卫自己的输出，或正在跑我的那条作业）: "
                         "%s  [%s 第%d行]" % (log, user, ln))
            new_state[log] = sz  # 推进偏移，但不下结论
            continue

        crash, verdict = classify(text)
        if crash or verdict:
            if prev is None:
                # 第一次见这个日志：旧内容单独标出来，不判红
                legacy.append("%s\n    历史命中: %s  [%s 第%d行]"
                              % (log, ", ".join((crash + verdict)[:5]), user, ln))
            else:
                if crash:
                    errs.append("定时任务本次运行没跑成: %s\n    命中: %s\n"
                                "    crontab: [%s 第%d行] %s"
                                % (log, ", ".join(crash[:5]), user, ln, raw[:150]))
                if verdict:
                    warns.append("作业自报判红（跑完了，不是作业失败；由它自己的出口告警）: "
                                 "%s\n    命中: %s  [%s 第%d行]"
                                 % (log, ", ".join(verdict[:5]), user, ln))
        new_state[log] = sz

    for name, path, max_age_h in artifacts:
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

    return errs, warns, notes, legacy, checked, new_state


def self_test():
    """每条判据各造一次坏例必须判红 + 好例全绿。"""
    fails = []
    good = "[2026-12-06 04:00:00] 任务开始\n[2026-12-06 04:00:05] 完成 rc=0\n"
    crash_cases = {
        "Traceback": good + "Traceback (most recent call last):\n  File x\n",
        "readonly database": good + "sqlite3.OperationalError: attempt to write a readonly database\n",
        "unable to open database": good + "sqlite3.OperationalError: unable to open database file\n",
        "Killed": good + "Killed\n",
        "Permission denied": good + "sh: 1: /opt/x/y: Permission denied\n",
        "被信号杀掉 rc=137": good + "[2026-12-06 04:00:05] qa_suite 结束 rc=137\n",
    }
    verdict_cases = {
        "rc 非 0": good + "[2026-12-06 04:00:05] 闸门结束 rc=1\n",
        "❌ 汇总": good + "❌ 套件失败: qa=0 cost=1\n",
    }

    # 1) 判据分层：崩溃层判红，结论层只提示
    for name, text in crash_cases.items():
        crash, _v = classify(text)
        if not crash:
            fails.append("崩溃层坏例没被判红: %s" % name)
        else:
            print("  判红 OK  崩溃层 %s" % name)
    for name, text in verdict_cases.items():
        crash, verdict = classify(text)
        if crash:
            fails.append("结论层坏例被误判成崩溃: %s" % name)
        elif not verdict:
            fails.append("结论层坏例没被识别: %s" % name)
        else:
            print("  只提示 OK  结论层 %s" % name)
    if classify(good) != ([], []):
        fails.append("好例被误判红")
    else:
        print("  好例全绿 OK")

    # 2) 端到端：check() 的每条判据各造一次坏
    with tempfile.TemporaryDirectory(prefix='xp_cron_health_') as td:
        script = os.path.join(td, 'job.py')
        with open(script, 'w', encoding='utf-8') as f:
            f.write('#!/usr/bin/python3\n')

        def mklog(name, text):
            p = os.path.join(td, name)
            with open(p, 'w', encoding='utf-8') as f:
                f.write(text)
            return p

        crash_log = mklog('crash.log', crash_cases['Traceback'])
        verdict_log = mklog('verdict.log', verdict_cases['❌ 汇总'])
        good_log = mklog('good.log', good)
        mine_log = mklog('mine.log', crash_cases['Killed'])
        stale_log = mklog('stale.log', good)
        signal_log = mklog('signal.log', crash_cases['被信号杀掉 rc=137'])
        cd_log = mklog('cd.log', good)
        old = time.time() - 30 * 24 * 3600
        os.utime(stale_log, (old, old))
        os.utime(cd_log, (old, old))
        art_ok = mklog('artifact_ok.json', '{}')
        art_old = mklog('artifact_old.json', '{}')
        os.utime(art_old, (old, old))
        art_missing = os.path.join(td, 'nope.json')

        def job(ln, log):
            return ('root', ln, '0 4 * * * /usr/bin/python3 %s >> %s 2>&1' % (script, log), log)

        # 这条作业用 cd + 相对脚本，job_tokens 一个令牌都提不出来；
        # 调度证据只能靠日志路径认（xinpect_monitor.py 就是这个形状）。
        cd_job = ('root', 6, '*/5 * * * * cd %s && /usr/bin/python3 rel.py >> %s 2>&1'
                  % (td, cd_log), cd_log)

        jobs = [job(1, crash_log), job(2, verdict_log), job(3, good_log),
                job(4, mine_log), job(5, stale_log), job(7, signal_log), cd_job]
        # 这条作业的命令就是本守卫自己：它的日志按定义全是判据字面量，永远不判。
        self_log = mklog('self.log', crash_cases['Killed'])
        self_job = ('root', 8, '20 7 * * * /usr/bin/python3 %s >> %s 2>&1'
                    % (SELF_PATH, self_log), self_log)
        jobs.append(self_job)
        state = {log: 0 for _u, _l, _r, log in jobs}
        # 固定 now：syslog 时间戳是写死的，now 若取真实时间，样本一过期
        # 「最近 24 小时内被触发过」就不成立，好例会被判成坏例（2026-12-08 就是
        # 这么假红的）。判据一个字不改，改的是测试里那个会漂移的锚点。
        fixed_now = datetime.fromisoformat("2026-12-06T08:30:00+08:00").timestamp()
        syslog_text = (
            "2026-12-06T08:20:01.900820+08:00 localhost CRON[1]: (root) CMD "
            "(/usr/bin/python3 %s >> %s 2>&1)\n"
            "2026-12-06T08:25:01.900820+08:00 localhost CRON[2]: (root) CMD "
            "(cd %s && /usr/bin/python3 rel.py >> %s 2>&1)\n"
            % (script, stale_log, td, cd_log))
        # 确实停了的坏例：日志同样 30 天没更新，但 syslog 里它最近没被触发过
        # （触发记录在 5 天前，超出 24 小时窗口）。
        dead_log = mklog('dead.log', good)
        os.utime(dead_log, (old, old))
        dead_job = ('root', 9, '0 4 * * * /usr/bin/python3 %s >> %s 2>&1'
                    % (script, dead_log), dead_log)
        jobs.append(dead_job)
        state[dead_log] = 0
        syslog_text += (
            "2026-12-01T08:20:01.900820+08:00 localhost CRON[3]: (root) CMD "
            "(/usr/bin/python3 %s >> %s 2>&1)\n" % (script, dead_log))
        artifacts = [("新鲜产物", art_ok, 24), ("过期产物", art_old, 24),
                     ("缺失产物", art_missing, 24)]

        errs, warns, notes, _legacy, _checked, _ns = check(
            artifacts=artifacts, jobs=jobs, state=state, extra_mine={mine_log},
            ancestor_cmds=[], syslog_text=syslog_text,
            own_prefixes=(td + '/',), now=fixed_now)

        blob = "\n".join(errs)
        wblob = "\n".join(warns)
        nblob = "\n".join(notes)

        if crash_log not in blob:
            fails.append("崩溃日志没进 errs")
        else:
            print("  判红 OK  check() 崩溃日志")
        if verdict_log in blob:
            fails.append("结论层日志被误判红")
        elif verdict_log not in wblob:
            fails.append("结论层日志没进提示")
        else:
            print("  只提示 OK  check() 结论层日志")
        if mine_log in blob:
            fails.append("「正在跑我的那条作业」的日志被判红")
        elif mine_log not in nblob:
            fails.append("被跳过的日志没留痕")
        else:
            print("  跳过 OK  check() 正在跑我的那条作业")
        if self_log in blob:
            fails.append("本守卫自己的日志被判红（它的输出按定义就是判据字面量）")
        elif self_log not in nblob:
            fails.append("本守卫自己的日志没留痕")
        else:
            print("  跳过 OK  check() 本守卫自己的日志")
        for name in ("过期产物", "缺失产物"):
            if name not in blob:
                fails.append("产物层没判红: %s" % name)
            else:
                print("  判红 OK  check() %s" % name)
        if "新鲜产物" in blob:
            fails.append("新鲜产物被误判红")
        else:
            print("  好例 OK  check() 新鲜产物")
        if stale_log in wblob:
            fails.append("仍在调度的任务被误判成可能已停")
        elif stale_log not in nblob:
            fails.append("日志停滞没留痕")
        else:
            print("  只提示 OK  check() 日志停滞但仍在调度")
        if signal_log not in blob:
            fails.append("作业级日志里的信号退出码没判红")
        else:
            print("  判红 OK  check() 作业被信号杀掉 rc=137")
        if cd_log in wblob:
            fails.append("cd+相对脚本的任务被误判成可能已停（令牌提不出来时要靠日志路径认调度）")
        elif cd_log not in nblob:
            fails.append("cd+相对脚本的任务没留痕")
        else:
            print("  只提示 OK  check() cd+相对脚本但仍在调度")
        if good_log in blob or good_log in wblob:
            fails.append("正常日志被误判")
        else:
            print("  好例 OK  check() 正常日志")
        # 判据的另一头：确实停了（syslog 里最近 24 小时没它）必须判「可能已停」。
        # 缺这条就只验了「仍在调度不判红」，没验「真停了要判红」。
        if dead_log not in wblob:
            fails.append("确实停了的任务没被判「可能已停」（只验了好例那一头）")
        else:
            print("  判红 OK  check() 任务确实已停")

    if fails:
        for f in fails:
            print("SELF_TEST FAIL:", f)
        return 1
    print("SELF_TEST PASS：崩溃层 %d 例判红 + 结论层 %d 例只提示 + "
          "check() 端到端 %d 条判据各造一次坏"
          % (len(crash_cases), len(verdict_cases), 10))
    return 0


def main():
    if "--self-test" in sys.argv:
        return self_test()
    errs, warns, notes, legacy, checked, new_state = check()
    print("已检查 %d 个煋鉴定时任务日志" % len(checked))
    for n in notes:
        print("ℹ️ ", n)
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
