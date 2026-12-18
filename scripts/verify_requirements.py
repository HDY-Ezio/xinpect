#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
官网依赖清单守卫 —— 干净 venv 真装 + 真 import。

为什么需要它
------------
官网 requirements.txt 原先写 Flask==3.0.3 / Werkzeug==3.0.3 / requests==2.32.3，
三个版本号与生产全部不符（实际 3.1.3 / 3.1.8 / 2.34.2），并且漏了 Markdown ——
modules/blog.py:30 是顶层 `import markdown as _md`，缺了博客页整片 500，
而这种缺法在「网站能起来」的粗检查下完全看不出来（首页/登录/扫描都不碰 blog）。

判据
----
  1. 清单非空（空清单 ≠ 没依赖，是假绿）；
  2. 清单里每个包都能在干净 venv 里装上（证明版本约束可解析、没写不存在的版本）；
  3. 装完能 import（dist 名与 import 名不同：Markdown→markdown、PySocks→socks）；
  4. **清单与源码一致**：源码顶层 import 的第三方必须在清单里（防「漏写」）。

第 4 条是这里最要紧的一条：它抓的正是本次的 bug —— 清单没写 Markdown，
但源码顶层硬 import。前三条都发现不了。

自检（--self-test）
------------------
坏例判红 = 自检成功 = 退出码 0（与 run_qa_suite.sh 的 e2e 口径一致）。

用法
----
  verify_requirements.py                # 真跑：干净 venv 全量校验
  verify_requirements.py --self-test    # 只跑自检，不装包
  verify_requirements.py --quick        # 只查当前环境，不建 venv
"""

import argparse
import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_REQ = os.path.join(ROOT, "requirements.txt")

# dist 名（pip 装的名字）-> import 名（代码里写的名字）
# 只登记两者不同的；相同的走 normalize 后直接比对。
DIST_TO_IMPORT = {
    "markdown": "markdown",
    "pysocks": "socks",
    "pyyaml": "yaml",
    "pillow": "PIL",
    "python-dotenv": "dotenv",
    "beautifulsoup4": "bs4",
}

# 这些 import 名属于本仓内部模块或 vendored 代码，不算第三方
INTERNAL = {
    "modules", "queue_system", "queue_api", "queue_worker", "queue_manager",
    "queue_emails", "monitoring", "secrets_env", "offsite_backup",
    "funnel_report", "slo_monitor", "app", "pyflakes",  # pyflakes 已 vendored
    "scripts", "tests", "engine", "ai_engine", "result_store",
    "scan_progress", "batch_module", "scan_cache", "misc", "patches",
    "perf_stats", "fixability", "fix_engine", "http_handlers",
    "scanner_service", "report_generator", "rule_registry_query",
    "vuln_chain_engine", "bounty_report_generator", "corpus_gate",
    "audit_rule_semantics",
}

# 只在 tests/ 与 scripts/ 里用的，不进官网运行期清单
TEST_ONLY = {"playwright", "pytest", "playwright_stealth"}

SKIP_DIRS = {"__pycache__", ".git", "node_modules", "tests", "test",
             "_archive", "data", "reports", "logs", "static", "templates",
             "vendor", "parsers", "examples", "corpus"}

REQ_LINE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*)$")


def normalize(name):
    return re.sub(r"[-_.]+", "", name.lower())


def parse_requirements(path):
    out = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            m = REQ_LINE.match(line)
            if m:
                out.append((m.group(1), m.group(2).strip()))
    return out


def import_name_of(dist):
    key = dist.lower()
    if key in DIST_TO_IMPORT:
        return DIST_TO_IMPORT[key]
    return normalize(dist).replace("-", "_")


def _local_module_names(root):
    """仓库里真实存在的模块名（.py 文件名 / 包目录）——本仓内部模块不是第三方依赖。

    原先只靠手写 INTERNAL 名单，新增一个同目录小工具就漏一个：12-18
    加了 monitoring/alert_pause.py 之后被当成「缺包」判红。改成同时从文件系统认。
    """
    names = set()
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS
                  and d not in ("tests", "scripts")
                  and not d.startswith(".bak") and not d.startswith("_backup")
                  and not d.startswith("_archive")]
        names.update(dns)
        for fn in fns:
            if fn.endswith(".py") and fn != "__init__.py":
                names.add(fn[:-3])
    return names


def scan_source_imports(root):
    """AST 扫源码，返回 (顶层 import 的第三方, 函数内 import 的第三方)。
    顶层 = 模块一加载就执行，缺了直接崩；函数内 = 按需，缺了只降级。"""
    stdlib = set(sys.stdlib_module_names)
    internal = set(INTERNAL) | _local_module_names(root)
    top, lazy = {}, {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS
                  and not d.startswith(".bak") and not d.startswith("_backup")
                  and not d.startswith("_archive")]
        for fn in fns:
            if not fn.endswith(".py"):
                continue
            p = os.path.join(dp, fn)
            rel = os.path.relpath(p, root)
            if rel.startswith("scripts" + os.sep) or rel.startswith("tests" + os.sep):
                continue
            try:
                tree = ast.parse(io.open(p, encoding="utf-8", errors="replace").read())
            except Exception:
                continue

            def note(mod, is_top):
                if not mod or mod in stdlib or mod == "__future__":
                    return
                if mod in internal or mod in TEST_ONLY:
                    return
                if mod.startswith("_"):
                    return
                (top if is_top else lazy).setdefault(mod, set()).add(rel)

            for node in tree.body:  # 只看模块层
                if isinstance(node, ast.Import):
                    for a in node.names:
                        note(a.name.split(".")[0], True)
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        continue
                    if node.module:
                        note(node.module.split(".")[0], True)
            for node in ast.walk(tree):  # 函数/类体内
                if node in tree.body:
                    continue
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef)):
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Import):
                            for a in sub.names:
                                note(a.name.split(".")[0], False)
                        elif isinstance(sub, ast.ImportFrom):
                            if sub.level and sub.level > 0:
                                continue
                            if sub.module:
                                note(sub.module.split(".")[0], False)
    return top, lazy


def check_coverage(req_path, root):
    """判据 4：源码顶层 import 的第三方必须在清单里。"""
    errs, warns = [], []
    req = parse_requirements(req_path)
    covered = {normalize(import_name_of(d)) for d, _ in req}
    covered |= {normalize(d) for d, _ in req}

    top, lazy = scan_source_imports(root)
    for mod, files in sorted(top.items()):
        if normalize(mod) not in covered:
            errs.append("源码顶层硬 import「%s」不在 requirements.txt 里"
                        "（缺了会直接崩）—— 出现在：%s"
                        % (mod, ", ".join(sorted(files)[:3])))
    for mod, files in sorted(lazy.items()):
        if normalize(mod) not in covered:
            warns.append("源码按需 import「%s」不在清单里（缺了静默降级）—— %s"
                         % (mod, ", ".join(sorted(files)[:2])))
    return errs, warns


def check_nonempty(req_path):
    if not parse_requirements(req_path):
        return ["requirements.txt 里一个包都没有——"
                "「空清单」不等于「没依赖」，这是假绿"]
    return []


def run_in_venv(req_path, workdir, timeout_install=600):
    """干净 venv 真装 + 真 import。返回 (log, import_result, errs)。"""
    errs = []
    venv_dir = os.path.join(workdir, "venv")
    py = os.path.join(venv_dir, "bin", "python")

    r = subprocess.run([sys.executable, "-m", "venv", venv_dir],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        return "", {}, ["建 venv 失败：%s" % (r.stderr or r.stdout)[-400:]]

    r = subprocess.run([py, "-m", "pip", "install", "--disable-pip-version-check",
                        "--no-input", "-q", "-r", req_path],
                       capture_output=True, text=True, timeout=timeout_install)
    log = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0:
        errs.append("pip install -r requirements.txt 失败（rc=%d）：%s"
                    % (r.returncode, log[-800:]))
        return log, {}, errs

    pairs = {d: import_name_of(d) for d, _ in parse_requirements(req_path)}
    probe = (
        "import json,sys,importlib\n"
        "pairs=json.loads(sys.stdin.read())\n"
        "out={}\n"
        "for dist,mod in pairs.items():\n"
        "    try:\n"
        "        importlib.import_module(mod); out[dist]='ok'\n"
        "    except Exception as e:\n"
        "        out[dist]='%s: %s'%(type(e).__name__,str(e)[:120])\n"
        "print(json.dumps(out,ensure_ascii=False))\n"
    )
    r = subprocess.run([py, "-c", probe], input=json.dumps(pairs),
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        errs.append("import 探测崩溃：%s" % (r.stderr or "")[-600:])
        return log, {}, errs
    try:
        res = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:
        errs.append("探测输出不是 JSON：%s / %s" % (e, (r.stdout or "")[-300:]))
        return log, {}, errs
    return log, res, errs


def judge_imports(res):
    return ["import「%s」失败：%s" % (d, msg)
            for d, msg in sorted(res.items()) if msg != "ok"]


def self_test():
    print("=== 自检：造坏验证 ===")
    results = []

    def case(name, expect_red, fn):
        got = fn()
        red = bool(got)
        ok = (red == expect_red)
        results.append((name, ok))
        print("  %-44s 期望%s 实际%s  %s"
              % (name, "红" if expect_red else "绿",
                 "红" if red else "绿", "OK" if ok else "!! 自检失败"))
        if got:
            for line in got[:2]:
                print("        └ %s" % line[:140])

    tmp = tempfile.mkdtemp(prefix="webreq_")
    try:
        # 造一棵最小源码树
        src = os.path.join(tmp, "src")
        os.makedirs(os.path.join(src, "modules"), exist_ok=True)
        with open(os.path.join(src, "app.py"), "w", encoding="utf-8") as fh:
            fh.write("import os\nfrom flask import Flask\nimport requests\n")
        with open(os.path.join(src, "modules", "blog.py"), "w", encoding="utf-8") as fh:
            fh.write("import markdown as _md\n")          # 顶层硬 import
        with open(os.path.join(src, "modules", "team.py"), "w", encoding="utf-8") as fh:
            fh.write("def f():\n    import qrcode\n")      # 按需 import

        good = os.path.join(tmp, "good.txt")
        with open(good, "w", encoding="utf-8") as fh:
            fh.write("Flask>=3.1.3\nrequests>=2.34.2\nMarkdown>=3.10\nqrcode>=8.2\n")

        empty = os.path.join(tmp, "empty.txt")
        open(empty, "w", encoding="utf-8").write("# 只有注释\n")

        # 坏例：漏掉 Markdown（正是本次线上 bug 的形状）
        miss = os.path.join(tmp, "miss.txt")
        with open(miss, "w", encoding="utf-8") as fh:
            fh.write("Flask>=3.1.3\nrequests>=2.34.2\nqrcode>=8.2\n")

        # 坏例：import 结果里有失败
        bad_import = {"Flask": "ok", "requests": "ok",
                      "Markdown": "ModuleNotFoundError: No module named 'markdown'"}

        case("好例：清单覆盖全部源码 import", False,
             lambda: check_coverage(good, src)[0])
        case("坏例1：空清单", True,
             lambda: check_nonempty(empty))
        case("坏例2：漏掉顶层硬 import 的 Markdown", True,
             lambda: check_coverage(miss, src)[0])
        case("坏例3：import 真失败", True,
             lambda: judge_imports(bad_import))
        case("好例：import 全 ok", False,
             lambda: judge_imports({"Flask": "ok", "requests": "ok",
                                    "Markdown": "ok", "qrcode": "ok"}))
        # 坏例 4：映射表本身被改坏（dist 名映射到错的 import 名）——
        # 验「映射表是判据的一部分，改错了要能被发现」
        saved = dict(DIST_TO_IMPORT)
        DIST_TO_IMPORT["pysocks"] = "socks_broken"
        try:
            case("坏例4：映射表被改坏（PySocks→socks_broken）", True,
                 lambda: (["映射错：PySocks 被映射成 %s" % import_name_of("PySocks")]
                          if import_name_of("PySocks") != "socks" else []))
        finally:
            DIST_TO_IMPORT.clear()
            DIST_TO_IMPORT.update(saved)
        case("好例：PySocks→socks 映射对", False,
             lambda: (["映射错"] if import_name_of("PySocks") != "socks" else []))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    bad = [r for r in results if not r[1]]
    print()
    if bad:
        print("!! 自检失败 %d 项：%s" % (len(bad), ", ".join(r[0] for r in bad)))
        return 1
    print("自检通过：%d/%d 项符合预期" % (len(results), len(results)))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--requirements", default=DEFAULT_REQ)
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    errs, warns = [], []
    errs += check_nonempty(args.requirements)
    cov_errs, cov_warns = check_coverage(args.requirements, args.root)
    errs += cov_errs
    warns += cov_warns

    res = {}
    if not errs:
        if args.quick:
            pairs = {d: import_name_of(d) for d, _ in parse_requirements(args.requirements)}
            probe = (
                "import json,sys,importlib\n"
                "pairs=json.loads(sys.stdin.read())\n"
                "out={}\n"
                "for dist,mod in pairs.items():\n"
                "    try:\n"
                "        importlib.import_module(mod); out[dist]='ok'\n"
                "    except Exception as e:\n"
                "        out[dist]='%s: %s'%(type(e).__name__,str(e)[:120])\n"
                "print(json.dumps(out,ensure_ascii=False))\n"
            )
            r = subprocess.run([sys.executable, "-c", probe],
                               input=json.dumps(pairs),
                               capture_output=True, text=True, timeout=180)
            try:
                res = json.loads(r.stdout.strip().splitlines()[-1])
            except Exception as e:
                errs.append("当前环境探测失败：%s / %s" % (e, (r.stderr or "")[-300:]))
        else:
            wd = tempfile.mkdtemp(prefix="webreqverify_")
            try:
                _, res, e2 = run_in_venv(args.requirements, wd)
                errs += e2
            finally:
                shutil.rmtree(wd, ignore_errors=True)
        if res:
            errs += judge_imports(res)

    if args.json:
        print(json.dumps({"ok": not errs, "errors": errs, "warnings": warns,
                          "imports": res}, ensure_ascii=False, indent=2))
    else:
        print("=== 官网依赖清单校验：%s ===" % args.requirements)
        print("模式：%s" % ("quick（当前环境）" if args.quick
                            else "full（干净 venv 真装真 import）"))
        if res:
            print("import 通过：%d/%d"
                  % (sum(1 for v in res.values() if v == "ok"), len(res)))
        if warns:
            print()
            print("提示 %d 项（不判红）：" % len(warns))
            for w in warns:
                print("  - %s" % w)
        if errs:
            print()
            print("!! 判红 %d 项：" % len(errs))
            for e in errs:
                print("  - %s" % e)
        else:
            print()
            print("通过：清单可重装、全部包可 import、源码无漏写依赖")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
