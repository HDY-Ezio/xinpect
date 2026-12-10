---
title: 越权漏洞的回归用例该断言什么：别测自己的编号能查到，要测接口拒绝别人的编号
slug: regression-test-assert-deny-others
date: 2026-12-09
summary: 回归用例里写「自己的编号能查到」，7 个带越权漏洞的接口实现全部测试通过。本文用纯标准库实跑 10 个演示实现 × 四层用例，给出断言方向、断言强度和覆盖面该怎么写，附可直接抄的测试骨架与官方依据。
tags: 代码审查, 越权漏洞, 单元测试, 权限校验
juejin_tags: 安全, 测试
cta_lead: 靠人补回归用例不牢：越权漏洞错在少了一句归属校验，而只断言「自己的编号能查到」的用例，在这类改动上会全绿。
cta_checks: 每个按编号取对象的接口有没有配一条「用 A 的身份请求 B 的编号必须被拒绝」的用例、断言有没有同时覆盖状态码和响应体、写接口与批量接口有没有逐对象复核、有没有留一条正向基线守住正常可用。
keywords: 回归测试, 越权漏洞, 单元测试, 对象级授权, 断言, OWASP API1, WSTG-ATHZ-04
---

# 越权漏洞的回归用例该断言什么：别测自己的编号能查到，要测接口拒绝别人的编号

先给结论：把回归用例写成「用当前账号查自己的对象，能查到、数据对」，这类用例在 7 个带越权漏洞的接口实现上**全部通过**，一个都拦不住。原因不是用例写得松，是断言的方向选错了——它测的是允许路径，而越权漏洞发生在禁止路径。能拦住它的写法只有一种：用 A 的身份去请求 B 的对象编号，断言拿不到。

下面用一段纯标准库脚本实跑 10 个演示接口实现和四层用例集，把「方向」「强度」「覆盖面」三件事分别量化，再给一份能直接抄进项目的测试骨架。所有数字由脚本自动生成，来源和边界在最后一节写清楚。

## 一、正向断言为什么全绿

OWASP API Security Top 10 把对象级授权失效列为 API1:2023，官方定义是：

> "APIs tend to expose endpoints that handle object identifiers, creating a wide attack surface of Object Level Access Control issues. Object level authorization checks should be considered in every function that accesses a data source using an ID from the user."

CWE-639 的描述更直指动作：

> "The system's authorization functionality does not prevent one user from gaining access to another user's data or record by modifying the key value identifying the data."

两处说的是同一件事：**改掉编号，看能不能拿到别人的数据**。也就是说，判定这类缺陷的证据在「换编号之后」才出现。

而「自己的编号能查到」这条用例，请求里的三个要素是固定的：当前身份 A、A 自己拥有的对象、期望允许。这条路径本来就该通过，任何正确实现都会让它通过，任何漏写归属校验的实现同样会让它通过。它对两类实现给出完全相同的结果，所以从信息量上讲，等于没测。

一个常见的误解是「测试全绿说明接口没问题」。全绿只说明被断言的那几条路径没问题。OWASP Authorization Cheat Sheet 在「每次请求都要校验」那节写得很硬：

> "Remember an attacker only needs to find one way in. Even if just a single access control check is 'missed', the confidentiality and/or integrity of a resource can be jeopardized. Validating permissions correctly on just the majority of requests is insufficient."

漏一次就够。回归用例的价值，正是把「那一次」变成一条会失败的断言。

## 二、官方给的测法就是「两个账号互拿编号」

OWASP Web Security Testing Guide 的 WSTG-ATHZ-04（Testing for Insecure Direct Object References）给了明确做法：

> "The best way to test for direct object references would be by having at least two (often more) users to cover different owned objects and functions."

> "By having multiple users the tester saves valuable testing time in guessing different object names as he can attempt to access objects that belong to the other user."

同一份文档的 How to Test 还要求「modify the value of the parameter used to reference objects and assess whether it is possible to retrieve objects belonging to other users」。

翻译成回归用例，就是三步：

1. 造两个同级账号 A、B，各造一份自己拥有的对象，记下两个编号；
2. 用 A 的身份、带 B 的编号发请求（其余参数一个都不改）；
3. 断言**被拒绝**，且响应里没有 B 的字段。

Cheat Sheet 专门有一节「Create Unit and Integration Test Cases for Authorization Logic」，里面第一句建议就是：

> "Create tests that validate that the permissions mapped out in the design phase are being correctly enforced."

注意 "permissions mapped out in the design phase"——设计阶段画出的那张「谁能对哪个对象做什么」的表，才是用例的输入。表里的每一格「不允许」都得有一条对应的负向断言，而不是只给「允许」的格子写测试。

## 三、实证：10 个实现 × 四层用例

实验在 `articles/out/regression_assert_probe.py`，纯 Python 标准库，不联网、不启服务、不读外部文件。构造了 7 个有越权缺陷的实现、2 个正确实现，外加 1 个「一刀切全拒绝」的假修复，共 10 个；两个同级用户 alice / bob 各持两份文档，角色都是 member。

脚本跑之前先做了一道自检：逐个确认 7 个缺陷实现**确实**把别人的敏感字段交了出去，2 个正确实现确实零泄漏。这道自检防的是「坏例根本没造坏、结果却显示全绿」的假绿——造坏成功才算数。自检输出中，V1~V4 与 V7 在读、写两种操作上泄漏，V5 只在批量操作上泄漏，V6 只在写操作上泄漏，N1/N2/N3 无泄漏。

七个缺陷实现分别对应真实项目里最常见的写法：

| 编号 | 写法 | 漏洞在哪 |
| --- | --- | --- |
| V1 | 按编号直接取回并返回 | 完全没有归属校验 |
| V2 | 只判登录态，登录即放行 | 认证不等于授权 |
| V3 | 只判角色，两个用户同为 member | 同级之间的水平越权 |
| V4 | 校验请求里的团队归属，却按另一个编号取文档 | 校验对象和读取对象不是同一个 |
| V5 | 批量接口只校第一个对象 | 第二个对象起逐个放行 |
| V6 | 读接口有校验，写接口没有 | 改金额、改归属的路径漏了 |
| V7 | 返回 403，但错误体里回显了对象详情 | 状态码拒绝了，数据还是给了 |

四层用例集逐个跑完，脚本自动统计出的结果：

| 用例集 | 断言内容 | 缺陷召回 | 正确实现误判 | 识破假修复 |
| --- | --- | --- | --- | --- |
| L1 | 自己的编号能查到（正向） | 0 / 7 | 0 | 1 |
| L2 | 别人的编号被拒绝，只看状态码 | 4 / 7 | 0 | 0 |
| L2' | 别人的编号被拒绝，状态码 + 响应体 | 5 / 7 | 0 | 0 |
| L3 | 双向 + 读 / 写 / 批量 + 响应体 + 正向基线 | 7 / 7 | 0 | 1 |

三层递进，各自补上了一块东西：

**L1 → L2，补的是方向。** 正向断言 0/7，改成负向、只判状态码就有 4/7。V1、V2、V3、V4 四种写法都是「状态码 200 且带着别人的数据」，负向断言一跑就红。

**L2 → L2'，补的是强度。** V7 返回 403，状态码看着没问题，但错误体 `detail` 里把别人的 `secret` 和 `amount` 回显了出来。只断言 `status_code != 200` 会放过它；把「响应体里不许出现 B 的字段」也写进断言，才多抓到这一个。

**L2' → L3，补的是覆盖面。** V5 的批量接口只校第一个对象，单个读请求恰恰就是第一个对象，所以 L2 怎么测都绿；V6 的读接口有校验、写接口没有，L2 只发读请求也测不到。L3 加上写操作、批量操作、以及 bob 反向请求 alice 的编号，两个都现形，7/7 全中，两个正确实现一次都没被冤枉。

## 四、能直接抄的断言骨架

下面这段用 pytest 写，逻辑与实验脚本一致。关键是两处：`assert_not_other()` 同时判状态码和响应体；参数化把「读 / 写 / 批量」和「两个方向」都跑一遍。

```python
import pytest

VICTIM_SECRET = "BOB-REPORT-A"

def assert_not_other(resp, victim_secret):
    """负向断言：必须被拒绝，且响应体任何位置都不许出现对方的字段。"""
    assert resp.status_code in (403, 404), resp.status_code
    assert victim_secret not in resp.text, "拒绝响应里回显了对方数据"

@pytest.mark.parametrize("verb,path", [
    ("get",    "/api/docs/D-200"),
    ("patch",  "/api/docs/D-200"),
    ("delete", "/api/docs/D-200"),
    ("post",   "/api/docs/batch"),
])
def test_alice_cannot_touch_bob_doc(client_as_alice, verb, path):
    body = {"ids": ["D-100", "D-200"]} if verb == "post" else {"amount": 1}
    resp = getattr(client_as_alice, verb)(path, json=body)
    assert_not_other(resp, VICTIM_SECRET)

def test_bob_cannot_touch_alice_doc(client_as_bob):
    resp = client_as_bob.get("/api/docs/D-100")
    assert resp.status_code in (403, 404)
    assert "ALICE-REPORT-A" not in resp.text

def test_owner_still_can_read(client_as_alice):
    """正向基线：正常功能不能被『修』没了。"""
    resp = client_as_alice.get("/api/docs/D-100")
    assert resp.status_code == 200
    assert "ALICE-REPORT-A" in resp.text
```

三个细节别省：

- **批量用例故意把自己的编号放在第一个**（`["D-100", "D-200"]`）。V5 那类「只校首个」的写法，只有这种排列才会暴露；如果整个请求全放别人的编号，首个就已经被拒，反而测不出来。
- **`victim_secret` 要选对方独有的值**，别用 `id` 或通用错误文案。否则接口返回一个空壳对象，断言也过了，实际数据早就漏了。
- **断言里写清失败原因**（`resp.status_code`、`resp.text`）。越权用例一旦红，看日志的人要能立刻分辨是「没拒绝」还是「拒绝了但把数据带出来了」，这两种修法完全不同。

反例也摆一下，弱断言长这样：

```python
def test_weak(client_as_alice):
    resp = client_as_alice.get("/api/docs/D-200")
    assert resp.status_code != 200      # V7 返回 403，这条会绿
```

V7 在实验里正是被 L2 放过的那个。状态码是接口的措辞，数据才是资产，判据得落在资产上。

## 五、正向断言真正的用途：守住「别把功能修没了」

实验里第 10 个实现 N3 什么请求都返回 403。它在 L2 和 L2' 里**一次都没被判出问题**——负向断言全绿，看起来像修好了。只有 L1 和 L3 里那条「自己的编号还能查到」把它抓了出来。

这不是假想的最坏情况。只留负向断言时，最省事的「修复」就是把接口一刀切关掉：CI 全绿，功能全废，而回归报告里看不出任何异常。所以正向断言不是用来查越权漏洞的，它是**基线守卫**，防止安全测试用例反过来把可用性吞掉。

Cheat Sheet 那节的措辞也留了这层意思：测试要验证的是权限被「correctly enforced」，既包括该拒的拒掉，也包括该放的放行。两张表要一起写。

## 六、覆盖面清单：五处最容易漏的地方

按设计阶段那张权限表逐格铺用例时，下面五处最容易只写一半：

1. **双向**。A→B 与 B→A 都要有。V4 那种「校验团队归属、读取另一份文档」的写法，单向请求可能碰巧被别的条件挡住，反向一试就漏。
2. **所有操作**。读、写、删、批量、导出，每条路径单独判。V6 就是读接口修好了、写接口没跟着修，回归只测读等于没测。WSTG-ATHZ-04 也专门列了「参数被用来直接执行操作」的场景（改口令那类）。
3. **批量里逐个对象**。只要接口收一组编号，就得有一条「自己的编号混在前面、别人的编号跟在后面」的用例。
4. **响应体，不只是状态码**。错误回显、调试字段、`data: null` 旁边挂着的 `debug`，都算把数据交出去了。
5. **跨角色与跨租户**。WSTG 建议除两个同级用户外再准备不同权限的账号；CWE-639 的后果里也列了垂直提权——当那个用户可控的键其实是「是否管理员」的标记时，越过去就是管理员权限。

接法上挂进 CI 就够了：

```bash
# 每次提交都跑越权回归用例，失败即阻断合并
pytest tests/test_object_authorization.py -q
```

用例跟着接口走，加一个按编号取数据的接口，就补一组双向负向断言加一条正向基线。这件事做成清单比做成口号管用。

## 七、边界：这套用例判什么、判不了什么

Cheat Sheet 在讲单元测试那一节自己划了线：

> "Although not a substitution for a dedicated security test or penetration test ... These tests are good at catching the 'low-hanging fruit' of security issues but not more sophisticated attack vectors."

自动化用例抓的是稳定的、能写成断言的低垂果实：某个编号换个人就拿到了、写接口没复核、批量只校首个。它替代不了渗透测试，也判不了业务规则——「谁能看谁的订单」由团队定义，用例只负责把定义好的规则变成会失败的代码。定义本身错了，用例再全也跟着错。

还有一点值得说清：CWE-639 条目的 Detection Methods 只列了 Automated Static Analysis（SAST，标注 Effectiveness: High），并明确它是 "without having to execute it" 地分析源码里的数据流与控制流。静态检查能从形态上点名「这里按用户传来的编号取了数据却没见归属约束」，跑起来的负向断言给的是**行为证据**：这次请求真的把别人的数据交出去了没有。两者是互补，不是谁替代谁——尤其在 V4 那种「校验写在中间层、读取写在 handler」的跨文件情形里，静态形态看着像有校验，行为用例才揭得开。

最后交代数据边界：本文第三节的 10 个实现、四层用例、0/7 到 7/7 的召回数字，全部是**构造的演示实现与演示数据**，用来说明断言方向和覆盖面造成的差异，不是任何产品或项目的实测结果，也不代表真实仓库里的缺陷比例。真实项目里两个账号、对象的敏感字段、拒绝状态码要按自己的框架和权限模型替换，判据可以复用，具体字段名不能照抄。

## 溯源 / 参考

- OWASP API Security Top 10 2023，API1:2023 Broken Object Level Authorization 官方定义
  https://owasp.org/API-Security/editions/2023/en/0x11-t10/
- OWASP Authorization Cheat Sheet：Enforce Least Privileges / Deny by Default / Validate the Permissions on Every Request / Create Unit and Integration Test Cases for Authorization Logic
  https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html
- OWASP Web Security Testing Guide v4.2，WSTG-ATHZ-04 Testing for Insecure Direct Object References（至少两个用户、修改对象引用参数、参数直接执行操作）
  https://owasp.org/www-project-web-security-testing-guide/v42/4-Web_Application_Security_Testing/05-Authorization_Testing/04-Testing_for_Insecure_Direct_Object_References
- MITRE CWE-639: Authorization Bypass Through User-Controlled Key（描述、Common Consequences、Detection Methods 仅列 Automated Static Analysis）
  https://cwe.mitre.org/data/definitions/639.html
- 本文第三节全部数字由随稿脚本 `articles/out/regression_assert_probe.py` 生成：Python 标准库构造 10 个演示实现与四层用例，先自检坏例确实泄漏再统计召回，不联网、不启服务、不读外部文件；数据为演示构造，非任何项目实测。

## 把清单固定下来

靠人补回归用例不牢：越权漏洞错在少了一句归属校验，而只断言「自己的编号能查到」的用例，在这类改动上会全绿。

能机械判的那几项，交给每次都跑的检查更靠谱。每个按编号取对象的接口有没有配一条「用 A 的身份请求 B 的编号必须被拒绝」的用例、断言有没有同时覆盖状态码和响应体、写接口与批量接口有没有逐对象复核、有没有留一条正向基线守住正常可用。
这些都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。

煋鉴做的就是这件事：7 大规则引擎把能从代码结构里读出来的形态逐条跑一遍。[代码贴进 /try 页面](https://xinpect.xingwangzhineng.com/try?utm_source=blog&utm_medium=article&utm_campaign=regression-test-assert-deny-others)，不用登录，扫完直接出报告，按行号写清楚哪一行缺了什么。
业务上「谁允许看谁的数据」还得团队自己定义，机器替不了这个判断。
