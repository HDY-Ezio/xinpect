---
title: 代码审查怎么从 Git diff 看出越权漏洞：这次改动少了归属校验，提交前能跑的形态检查
slug: git-diff-authorization-check
date: 2026-12-07
summary: 越权漏洞错在少写一句归属校验，而那句常常是被删掉的，不是新增的。本文用纯标准库脚本实跑 6 个构造提交，把 Git diff 拆成新增行、删除行、作用域三层视图，给出提交前能跑的形态检查清单与边界。
tags: 代码审查, 越权漏洞, 权限校验, Git
juejin_tags: 安全, 代码规范
cta_lead: 靠人盯 diff 不牢：越权漏洞错在「少了一句」，而那句常常是被删掉的，不是新增的，评审逐行看新代码根本看不见。
cta_checks: 新增行里有没有按对象编号取数据、删除行里有没有归属约束或鉴权挂载被拿掉、批量循环里有没有对每个对象单独复核、当前身份有没有真的写进查询条件、返回前有没有按具体对象再核一次。
keywords: Git diff, 归属校验, 越权漏洞, 代码审查, 提交前检查, pre-commit, 对象级授权, OWASP API1
---

# 代码审查怎么从 Git diff 看出越权漏洞：这次改动少了归属校验，提交前能跑的形态检查

先给结论：对象级越权漏洞错在**少写了一句**，不是写错了一行。评审逐行看 `+` 开头的新增代码，很难看出「本该有、却没了」的那句归属校验——它通常以 `-` 开头的删除行出现，或者压根不在这次改动涉及的文件里。把一次提交的补丁拆成两侧看，再补一层「作用域」视角，才拦得住。下面用一段能直接跑的 Python 脚本实跑 6 个构造提交，给出三层视图的召回差异，再落成一份提交前能跑的检查清单。

## 一、新增行为什么看不出来

OWASP API Security Top 10 把对象级授权失效列为 API1:2023，官方定义写得很直白：

> "APIs tend to expose endpoints that handle object identifiers, creating a wide attack surface of Object Level Access Control issues. Object level authorization checks should be considered in every function that accesses a data source using an ID from the user."

关键在后半句：**每一个**用用户传来的编号去取数据的函数，都要做对象级授权检查。注意它说的是「每个函数」，不是「每个危险调用」。这就决定了这类缺陷的形态：不是某个函数被用错了，而是某个函数旁边少了一句约束。

OWASP Authorization Cheat Sheet 把同一件事说得更严：

> "Permission should be validated correctly on every request, regardless of whether the request was initiated by an AJAX script, server-side, or any other source."

> "Validating permissions correctly on just the majority of requests is insufficient."

> "Perform access control checks on *every* request for the *specific* object or functionality being accessed."

「大多数请求校验正确」不够，漏一次就够出事。而代码审查的默认动作是读改动、读新代码，也就是 `git diff` 里绿色那一片。少写的那句不产生绿色，只在重构时产生红色，或者更隐蔽：约束从来就没写在这次改动涉及的文件里，改动只是把一个本来受保护的入口挪到了没有保护的位置。

先把一个反直觉的事实摆出来：**只看新增行，越权改动里只有一小部分会被点名。** 数字在第三节，先看机制。

## 二、把补丁拆成两侧：三种行给三种信号

`git diff --cached` 输出的 unified diff 里，行分三类，各自携带的信息不一样：

| 行的前缀 | 含义 | 对越权检查的价值 |
| --- | --- | --- |
| `+` | 本次新增 | 有没有新开一个「按编号取对象」的入口；有没有同时把当前身份写进条件 |
| `-` | 本次删除 | 有没有把归属约束、鉴权装饰器、逐对象复核一起删掉 |
| 空格 | 上下文 | 新增的读取和归属约束是不是在同一个函数作用域里配对出现 |

只扫 `+` 行是绝大多数提交前检查的默认做法，因为它简单：找新增的危险调用，看旁边有没有防护。但「防护被删掉」这件事在 `+` 行里完全看不见。

看两个真实形态的构造提交（补丁由 Python 标准库 `difflib` 生成，格式与 `git diff` 同构）：

**提交 C3：重构时把归属断言删掉，只加一行日志**

```diff
 def get_document(doc_id, current_user):
     doc = db.get_by_id(doc_id)
-    assert_owner(doc, current_user)
+    log.info('fetch document')
     return render(doc)
```

`+` 行只有一句日志。`db.get_by_id(doc_id)` 是上下文行，没进新增；被删的 `assert_owner(...)` 才是这次改动真正的后果。只看新增行，这段补丁干净得像一次无害的日志补充。

**提交 C5：把处理函数上的鉴权装饰器摘掉**

```diff
-@require_auth
 def delete_project(project_id, current_user):
+    log.info('delete project')
     return db.delete(project_id)
```

同样的形状：绿色一行日志，红色一行装饰器。评审的注意力在绿色，风险在红色。

这两类改动的共同点是：**代码没写错，是把「本该一直在」的保护拿走了。** 关键词匹配、危险函数名清单，对这些红色行都没用——它们匹配的是「一个正常的函数调用被删掉」这件事本身，而这件事只能从 `-` 行读出来。

## 三、六个构造提交、三层视图，实跑一遍数字

下面这段脚本构造 6 个提交，用 `difflib.unified_diff` 生成补丁，再用三层视图逐个判定。全部是脚本内构造的演示数据，不是任何项目实测；纯标准库，不联网、不启服务，运行一次即可复现本节所有数字。

信号表不是危险函数黑名单，而是从补丁行里读得出来的形态：

```python
SIGNALS = {
    "READ_BY_ID": re.compile(
        r"get_by_id|filter_by\(id|WHERE\s+id|path_of\(|objects\.get\(pk|SELECT .* WHERE"),
    "OWNER_GUARD": re.compile(
        r"owner_id\s*=|user_id\s*==|WHERE\s+owner|check_owner\(|assert_owner\("
        r"|require_owner\(|tenant_id\s*==|current_user\.id|\.owner\s*=="),
    "AUTH_MOUNT": re.compile(
        r"@login_required|@require_auth|@permission|check_permission\(|auth_required"),
    "BULK_LOOP": re.compile(r"^\s*for\s+\w+\s+in\s+.+:"),
}
```

`OWNER_GUARD` 有意不认签名里那个 `current_user` 参数名，只认「身份值真的进了条件或断言」（`owner_id =`、`current_user.id`、`check_owner(` 之类）。否则「删掉约束但保留参数名」会被误判成约束还在——这是第一版脚本真实踩到的坑，改的是信号定义，不是改结论凑数。

三层视图逐层累加，不推倒重算：

```python
def view_a(plus, minus):
    # 只看 + 行：新增了按编号读取，且新增行里连一次归属或鉴权都没有
    dangerous_add = hit("READ_BY_ID", plus)
    guarded = hit("OWNER_GUARD", plus) or hit("AUTH_MOUNT", plus)
    return bool(dangerous_add and not guarded)

def view_b(plus, minus):
    if view_a(plus, minus):
        return True
    # 加看 - 行：归属约束或鉴权挂载被删，且 + 行没把它加回来
    removed = hit("OWNER_GUARD", minus) or hit("AUTH_MOUNT", minus)
    readded = hit("OWNER_GUARD", plus) or hit("AUTH_MOUNT", plus)
    return bool(removed and not readded)

def view_c(plus, minus):
    if view_b(plus, minus):
        return True
    # 加看作用域：批量循环逐个读取，却没有逐对象归属复核
    return bool(hit("BULK_LOOP", plus) and not hit("OWNER_GUARD", plus))
```

6 个提交，4 个危险、2 个安全：

| 编号 | 改动 | 真实性质 |
| --- | --- | --- |
| C1 | 新增下载接口，按编号直取，无任何校验 | 危险 |
| C2 | 新增发票查询，把当前身份写进查询条件 | 安全 |
| C3 | 重构时删掉归属断言，只加一行日志 | 危险 |
| C4 | 新增批量导出，只在路由挂鉴权装饰器 | 危险 |
| C5 | 把处理函数上的鉴权装饰器摘掉 | 危险 |
| C6 | 新增接口，归属校验加返回前二次复核 | 安全 |

实跑结果：

```text
视图               拦下危险   漏掉危险   误报安全
A 只看 + 行           1/4       3        0/2
B 加看 - 行           3/4       1        0/2
C 加看作用域          4/4       0        0/2
```

结论不绕弯：**只看新增行，4 个危险改动里只拦下 1 个；把删除行一起看，才看到「约束被删掉」这个真正的信号；再看批量作用域，才把「只核了路由」拦下来。** 两个安全提交在三层里都没被误报。

脚本末尾带断言，数字由数据自己算出来：

```python
assert recall == [1, 3, 4], "三层召回与预期不符，检查信号表或场景：%s" % recall
```

三层召回单调递增、误报恒为 0，是因为每层只加一条判据、不推翻上一层。这个性质值得保留：**检查器可以逐层加严，但别让新一层把旧结论翻掉**，否则出了问题分不清是哪一层改坏了。

## 四、第三层为什么不能省：批量与「只核了路由」

C4 的形状值得单独看：

```python
@require_auth
def export_orders(order_ids):
    out = []
    for oid in order_ids:
        out.append(db.get_by_id(oid))
    return csv(out)
```

`@require_auth` 出现在 `+` 行里，所以 A 层认为「至少核了权限」放它过去；`-` 行只是一句 `return []`，B 层也放它过去。真正的问题是路由核了一次身份，循环里对每个 `oid` 都没有复核归属。OWASP Cheat Sheet 对此有对应的一条：

> "Just because a user has access to an object of a particular type does not mean they should have access to every object of that particular type."

还有一条常被拿来当挡箭牌的做法，官方也堵死了：

> "Developers must never rely on client-side access control checks."

> "While one can use various techniques to mask or randomize these IDs and make them hard to guess, such an approach is generally not sufficient by itself."

前端把按钮藏了、把编号换成随机串，都不算权限。Cheat Sheet 明确要求检查落在 server-side、gateway 或 serverless functions，并且对**每个具体对象**做。对应到 diff 检查，就是「批量循环里有没有逐对象复核」这一条形态——它读的是循环体和归属约束的配对，不需要跑起来。

## 五、提交前能跑的形态检查清单

把三层视图落成 `pre-commit` 钩子，动作很固定：拿 `git diff --cached` 的补丁，逐文件按 `+` / `-` / 上下文拆开，跑下面六条，命中就打印行号并中止提交，让人当场看一眼；不自动改代码、不自动替人补约束：

1. `+` 行新增了按编号取对象的调用或文件读取路径，且同一补丁的 `+` 行里没有把当前身份写进查询条件；
2. `-` 行删掉了归属约束（`owner_id =`、`check_owner(`、`assert_owner(` 之类），且 `+` 行没把它加回来；
3. `-` 行删掉了鉴权装饰器或权限校验挂载，且 `+` 行没补回来；
4. `+` 行出现批量循环，循环体里按编号取对象，却没有任何逐对象归属复核；
5. `+` 行新开了免登录或公开入口（`allow_anonymous`、`public = True` 之类），同时带上了对象编号；
6. 同一个函数作用域里，「按编号读取」和「归属约束」是不是配对出现，而不是分别散落在两个文件里。

接法上用 Git 自带的钩子就够了，不需要额外框架：

```bash
# .git/hooks/pre-commit
#!/usr/bin/env bash
set -euo pipefail
git diff --cached -U3 | python3 tools/diff_guard.py
```

`git diff --cached` 只取暂存区，正是「这次要提交什么」的范围；`-U3` 给足上下文，作用域配对才判得准。`pre-commit` 在生成提交对象之前运行，退出码非 0 会中止提交——这是 Git 钩子的标准行为，不是脚本自己发明的开关。

再补一条纪律：这套检查按文件跑，跨文件的「校验写在中间层、读取写在 handler」配对会漏。所以清单第 6 条要么靠调用链把两者归到同一作用域，要么单独留一份人工复核项，别假装自动全覆盖。Cheat Sheet 那句 "global, application-wide configuration rather than needing to be applied individually to every method or class" 说的正是这件事：**能做成全局约束的，别靠每个函数自己记得写。**

## 六、边界：形态能判什么，判不了什么

三层视图判的都是形态：从语法结构和补丁行里读得出来，不需要跑起来、不需要等出事。它能稳定回答「这次改动有没有把某句约束拿走」「新增的读取旁边有没有身份条件」。

它判不了业务规则。「谁能看谁的订单」由团队定义，从代码结构里读不出来；机器能读的是「代码有没有把这条规则写进约束」这个形态。Cheat Sheet 的 deny-by-default 也是同一层意思：

> "For security purposes an application should be configured to deny access by default."

> "Adopt a deny-by-default mentality both during initial development and whenever new functionality or resources are exposed by the app."

默认拒绝是设计决定，不是 diff 里能查出来的一行代码。把这两件事分开，检查器才不会越界去替团队做业务判断，也不会因为「没报警」就让人以为系统已经没问题。

还有一处要写清楚：本次 6 个提交、三层召回全部是**构造的演示数据**，用来说明「只看 `+` 行会漏」这个机制，不是任何产品或项目的实测结果，也不代表真实仓库里的比例。真实项目里信号表要按自己框架的写法扩充——ORM 的 `filter_by`、装饰器名、权限中间件的挂载方式，每个团队都不一样。判据可以复用，关键词不能照抄。

## 溯源 / 参考

- OWASP API Security Top 10 2023，API1:2023 Broken Object Level Authorization 官方定义（每个接收对象编号的函数都要做对象级授权检查）
  https://owasp.org/API-Security/editions/2023/en/0x11-t10/
- OWASP Authorization Cheat Sheet：每次请求校验、默认拒绝、不依赖客户端检查、按具体对象校验、编号混淆不充分
  https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html
- Git 官方文档 githooks：`pre-commit` 在生成提交对象前运行，退出码非 0 中止提交
  https://git-scm.com/docs/githooks
- 本文第三节全部数字由随稿脚本 `articles/out/gitdiff_probe.py` 生成：Python 标准库 `difflib` 按 unified diff 格式构造 6 个演示提交，不联网、不启服务、不读外部文件；数据为演示构造，非任何项目实测。

## 把清单固定下来

靠人盯 diff 不牢：越权漏洞错在「少了一句」，而那句常常是被删掉的，不是新增的，评审逐行看新代码根本看不见。

能机械判的那几项，交给每次都跑的检查更靠谱。新增行里有没有按对象编号取数据、删除行里有没有归属约束或鉴权挂载被拿掉、批量循环里有没有对每个对象单独复核、当前身份有没有真的写进查询条件、返回前有没有按具体对象再核一次。
这些都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。

煋鉴做的就是这件事：7 大规则引擎把能从代码结构里读出来的形态逐条跑一遍。[代码贴进 /try 页面](https://xinpect.xingwangzhineng.com/try?utm_source=blog&utm_medium=article&utm_campaign=git-diff-authorization-check)，不用登录，扫完直接出报告，按行号写清楚哪一行缺了什么。
业务上「谁允许看谁的数据」还得团队自己定义，机器替不了这个判断。
