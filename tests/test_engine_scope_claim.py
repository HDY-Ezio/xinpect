#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""守卫：示例数据说明不许被当成「引擎范围声明」。

为什么要有这条（2026-12-06 实测）
================================
`verify_engine_claims.py` 的 SCOPE_RE 原来写的是：

    r"E1\\s*[~-]\\s*E(\\d+)[^\\n]{0,16}?(?:全|并行)"

index.html 有一句注释：

    // rows 里 E1~E5 全是真实检出（flask 3.1.3 / requests 2.34.2 / …）

它在讲「能力区示例数据里，E1~E5 这几档出的是真实检出」，
不是「引擎总数/范围是 E1-E5」。但「全是」的「全」撞上了 `(?:全|并行)`，
被判成「声明 5 个引擎，应为 7」，QA 套件 cost=1。

主守卫已收紧判据：「全」后面必须是引擎类名词（引擎/规则引擎/模块），
「并行」后面必须是扫描类动词（扫描/检测/运行）。主守卫自检里也加了
一条对应用例。

**但主守卫的自检证明不了判据真的被守住** —— 自检代码和判据代码在同一个
文件里，换回旧判据时新用例一起消失，反向验证照样绿（实测：旧判据下
自检 14/14 全过）。所以这条独立守卫单独存在，判据与用例分开。

判据：
  · 「E1~E5 全是真实检出」/「E1~E5 都有数据」/「E1~E5 全为真检出」
    → 不算范围声明
  · 「E1-E7 全引擎」/「E1~E7 全引擎并行」/「E1-E7 并行扫描」
    → 算范围声明，且数字必须是事实源的 7

自检：把 SCOPE_RE 换回 `(?:全|并行)`，本测试必须判红。

用法：python3 tests/test_engine_scope_claim.py
"""
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

TARGET = os.path.join(HERE, "verify_engine_claims.py")
FACTS = os.path.join(ROOT, "config", "engine_facts.json")

# (名字, 文本, 期望是否算范围声明, 期望声明的引擎数)
SAMPLES = [
    ("示例说明_全是真实检出",
     "// rows 里 E1~E5 全是真实检出（flask 3.1.3 / requests 2.34.2）\n",
     False, None),
    ("示例说明_都有数据",
     "// E1~E5 都有真实数据\n", False, None),
    ("示例说明_全为真检出",
     "// E1~E5 全为真检出\n", False, None),
    ("范围声明_全引擎",
     "<div>E1-E7 全引擎</div>\n", True, 7),
    ("范围声明_全引擎并行",
     "<div>E1~E7 全引擎并行</div>\n", True, 7),
    ("范围声明_并行扫描",
     "<div>E1-E7 并行扫描</div>\n", True, 7),
    ("范围声明_并行检测",
     "<div>E1-E7 并行检测</div>\n", True, 7),
    ("范围声明_错的数字",
     "<div>E1-E9 全引擎</div>\n", True, 9),
]


def _load_scope_re(src_text):
    """从守卫源码里取出 SCOPE_RE 的编译后对象。"""
    ns = {"re": re}
    for line in src_text.split("\n"):
        if line.startswith("SCOPE_RE = re.compile("):
            # SCOPE_RE 可能是多行写法，收集到配平的括号为止
            buf = line
            depth = buf.count("(") - buf.count(")")
            i = src_text.split("\n").index(line)
            lines = src_text.split("\n")
            while depth > 0 and i + 1 < len(lines):
                i += 1
                buf += "\n" + lines[i]
                depth += lines[i].count("(") - lines[i].count(")")
            exec(buf, ns)
            return ns["SCOPE_RE"]
    return None


def _declared(scope_re, text):
    m = scope_re.search(text)
    return int(m.group(1)) if m else None


def _expected_engine_count():
    try:
        d = json.load(open(FACTS, encoding="utf-8"))
        return d.get("rule_engine_count")
    except Exception:
        return 7


def _check(scope_re, label, truth):
    bad = []
    for name, text, want_is_scope, want_n in SAMPLES:
        got = _declared(scope_re, text)
        is_scope = got is not None
        if is_scope != want_is_scope:
            bad.append("  [%s] %s：期望%s范围声明，实得%s（抓到 %s）"
                       % (label, name,
                          "算" if want_is_scope else "不算",
                          "算" if is_scope else "不算", got))
            continue
        if want_is_scope and want_n is not None and got != want_n:
            # 数字本身不是判据错，只要能抓出来就算对；
            # 但要与事实源一致才放绿（这条守卫管的是「别误判」，数字归主守卫管）
            if got != truth and want_n == truth:
                bad.append("  [%s] %s：抓到 %s，与事实源 %s 不一致"
                           % (label, name, got, truth))
    return bad


def _mutate(src):
    """把 SCOPE_RE 换回旧判据 (?:全|并行)。"""
    m = re.search(r"^SCOPE_RE = re\.compile\(.*?\)\s*$", src, re.M | re.S)
    if not m:
        # 多行写法
        m = re.search(r"^SCOPE_RE = re\.compile\([\s\S]*?^\)\s*$", src, re.M)
    if not m:
        return None, "找不到 SCOPE_RE 定义，造不出坏例"
    old_block = m.group(0)
    buggy = ('SCOPE_RE = re.compile(r"E1\\s*[~-]\\s*E(\\d+)[^\\n]{0,16}?'
            '(?:全|并行)")')
    return src.replace(old_block, buggy), None


def main():
    src = io.open(TARGET, encoding="utf-8").read()
    truth = _expected_engine_count()
    print("事实源引擎数：%s" % truth)

    fails = []
    real = _load_scope_re(src)
    if real is None:
        print("FAIL: 取不到 SCOPE_RE")
        return 1
    fails.extend(_check(real, "实装", truth))

    mutated, err = _mutate(src)
    if err:
        fails.append("  [造坏] %s —— 本测试已空转" % err)
    else:
        try:
            buggy = _load_scope_re(mutated)
        except Exception as e:
            fails.append("  [造坏] 坏例编译失败：%r" % (e,))
        else:
            if buggy is None:
                fails.append("  [造坏] 坏例取不到 SCOPE_RE")
            else:
                for name, text, want_is_scope, _n in SAMPLES:
                    if name not in ("示例说明_全是真实检出", "示例说明_全为真检出"):
                        continue
                    got = _declared(buggy, text)
                    if got is None:
                        fails.append("  [造坏] %s 在旧判据下没被抓到 —— "
                                     "坏例没造出来，判据没被守住" % name)

    if fails:
        print("❌ 引擎范围声明判据失守：")
        for f in fails:
            print(f)
        return 1

    print("✅ 引擎范围声明判据成立（%d 个样例 + 造坏自检）" % len(SAMPLES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
