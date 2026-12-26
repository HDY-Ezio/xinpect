---
title: 站内信与通知中心的越权漏洞：按编号读取、标记已读、点开附件，代码审查该补的五道校验
slug: notice-center-object-level-authorization
date: 2026-12-25
summary: 通知中心常被当成只读模块，实际上列表、未读数、详情、标记已读、批量已读、附件、后台群发七类入口都带对象编号。本文用 35 条请求实跑 6 档实现，逐层量化五道校验分别挡住什么，给出官方依据、代码骨架和提交前清单。
tags: 接口安全, 代码审查, 越权漏洞, 权限校验, Python
juejin_tags: 安全, Python
cta_lead: 靠人记住「通知中心的每个入口都要复用同一条收件人条件」不牢：列表和未读数有没有收窄、单条读取和写动作是不是走了同一个取数函数、附件有没有回连通知归属、拒绝时是不是同一个公开响应，都不是看一眼页面能确认的事。
cta_checks: 身份是否只来自会话、可见数据集是否统一、状态变更与附件是否复用归属判定、序列化是否按身份裁剪、功能级是否默认拒绝，这五项都能从代码结构里读出来。
keywords: 站内信越权, 通知中心越权, 对象级授权, BOLA, IDOR, 代码审查, 标记已读, 附件鉴权
---

# 站内信与通知中心的越权漏洞：按编号读取、标记已读、点开附件，代码审查该补的五道校验

先给结论：通知中心不是只读模块，它是一组带对象编号的写接口。列表页老实写了 `AND recipient_id = :current_user`，未读数、详情、标记已读、批量已读、附件下载、后台群发这六处却常常各自写一句 `find_by_id(?)`。编号换一位，别人的合同附件、验证码、审批提醒就跟着出来；更隐蔽的是「标记已读」这类动作会把别人的通知状态改掉，页面上看不出任何痕迹。

还有一个反直觉的点：只把「能不能读」判对，覆盖率看起来上去了，泄露形态反而会变。加了一道单条读取校验之后，越权字段从 44 降到 20，却冒出 4 次「空响应 200」——接口在告诉调用方这个编号确实存在。授权检查不是加得越多越好，得连拒绝时的响应形态一起收口。

下面用一段纯标准库脚本实跑 35 条请求 × 6 档实现，把五道校验各挡住什么量化出来，再给能直接抄的代码骨架、双账号测试形态和提交前逐条打勾的清单。所有条数由脚本统计生成，官方依据和实验边界在最后一节写清楚。

## 一、通知中心为什么是越权漏洞的高发区

OWASP 对 API1:2023 Broken Object Level Authorization 的定义落在一句话上：「Every API endpoint that receives an ID of an object, and performs any action on the object, should implement object-level authorization checks.」注意是 every，而且包含 performs any action，不只是读。

通知这类对象有三个特点，正好把授权面撑大：

**第一，收件人是记录上的一个字段，不是会话属性。** 列表查询天然会写 `WHERE recipient_id = :me`，于是很多人以为「通知天生是隔离的」。实际上一份代码里凡是绕过列表、直接用编号取记录的地方，那句条件就没了。WSTG-ATHZ-04 讲双账号测试方法时举的例子里就明确写了 private messages，不是巧合。

**第二，通知有状态，也有附属文件。** 标记已读是 `UPDATE`，批量已读是带编号数组的 `UPDATE ... WHERE id IN (...)`；附件是另一张表里的文件对象，文件记录上通常没有 `recipient_id`，必须回连通知表才能判归属。IDOR Prevention Cheat Sheet 说得很直白：object references are not limited to numeric identifiers and may include filenames, account numbers, tokens, or other values。文件名本身就是对象引用。

**第三，容易被归入「低风险模块」而跳过评审。** 通知中心常常是后加的功能，由另一个人在另一个 controller 里写，没沿用主业务的取数函数。API5:2023 提醒过：「Don't assume that an API endpoint is regular or administrative only based on the URL path.」群发入口混在普通路由里，就是功能级越权。

把入口摊开，一次评审至少要看七类：

| 入口 | 客户端传进来的对象引用 | 动作类型 |
|---|---|---|
| 通知列表 | 无（隐含当前身份） | 读一批 |
| 未读数 | 无（隐含当前身份） | 读聚合值 |
| 通知详情 | `notice_id` | 读一条 |
| 标记已读 | `notice_id` | 改一条的状态 |
| 批量已读 | `notice_id[]` | 改多条的状态 |
| 附件下载 | `file_id` / 文件名 | 读另一个对象 |
| 后台群发 | 无（功能级） | 写全表 |

这里还有个常见的合法例外：全员广播通知。它的 `recipient_id` 是空，对每个登录用户都可见。正确的处理是把它显式写进「可见数据集」的定义里，而不是在判定函数里加一段 `if n.recipient is None: return True` 的散装分支——后者一旦和客户端可控字段拼在一起，就会变成绕过口子。

## 二、35 条请求 × 6 档实现：五道校验分别挡住什么

实验用演示构造值：3 个普通用户加 1 个运营账号、12 条私信通知加 2 条广播通知、5 个附件、4 个会话。请求按 WSTG 的双账号思路编排——用 A 的登录态去打 B 的编号，覆盖上面七类入口，共 35 条。实现按「校验痕迹」逐层叠加，V1 是只验登录的基线，V6 是五道全开：

| 档 | 新增的校验 | 越权字段 | 越权状态变更 | 越权附件 | 越权计数 | 存在性泄露 | 越权功能调用 | 误拒 |
|---|---|---|---|---|---|---|---|---|
| V1 | 无 | 260 | 7 | 4 | 4 | 0 | 2 | 0 |
| V2 | 列表与未读数收窄 | 44 | 7 | 4 | 0 | 0 | 2 | 0 |
| V3 | 单条读取收窄 | 20 | 7 | 4 | 0 | 4 | 2 | 0 |
| V4 | 写动作收窄 | 20 | 0 | 4 | 0 | 11 | 2 | 0 |
| V5 | 附件回连归属 | 8 | 0 | 0 | 0 | 15 | 2 | 0 |
| V6 | 同响应 + 字段裁剪 + 功能默认拒绝 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

「越权字段」按响应里实际吐出别人对象的字段数累加；「存在性泄露」指无权访问时返回空 200 或带编号的拒绝体，等于确认编号有效；「误拒」指业务上本该成功的请求被打回。逐档读下来有四处值得停一下：

**V1→V2：260 降到 44，但剩下的才是最贵的。** 列表收窄之后，越权字段只剩 detail 和 attachment 两处，可它们返回的是正文全文和附件内容。通知正文里常常直接带合同编号、验证码、审批意见——数量少不等于后果轻。严重性按后果算，不按条数算。

**V2→V3：44 降到 20，却新增 4 次存在性泄露。** 单条读取加了归属判定，判定失败时返回 `200 {}`。对调用方来说，「404 不存在」和「200 空体」是两种完全不同的信息。IDOR Prevention Cheat Sheet 专门写了这一点：If the resource's existence is sensitive, use the scoped lookup and map both cases to the same public response, such as a 404 (Not Found) response。

**V3→V4：合计都是 37，性质却变了。** 越权状态变更从 7 归零，存在性泄露从 4 涨到 11。只看总数会以为这层白做了；把维度拆开才看到「别人通知被改状态」这个更重的后果消失了，代价是拒绝响应还没统一。评审时按维度看，别只看一个总分。

**V5→V6：最后一档把残余清干净。** 附件回连归属之后，越权附件从 4 归零、越权字段降到 8（这 8 个来自广播通知的内部字段和裁剪前的响应），但空 200 涨到 15、群发入口仍被普通用户调到 2 次。加上「不存在与无权同一个公开响应、序列化按身份裁剪、功能默认拒绝」，六项全归零，误拒始终 0——正确实现没有把任何合法请求挡在门外。

脚本里带了三层断言，避免「实验自己太弱却报了个好看的结论」：

```text
造坏自检 ok：去掉「C1 列表与计数收窄」→ 越权合计 184
造坏自检 ok：去掉「C2 单条读取收窄」→ 越权合计 20
造坏自检 ok：去掉「C3 写动作收窄」→ 越权合计 7
造坏自检 ok：去掉「C4 附件回连归属」→ 越权合计 16
造坏自检 ok：去掉「C5 同响应 + 字段裁剪 + 功能默认拒绝」→ 越权合计 25
逐层单调 ok / 误拒全 0 ok / 末档越权合计 0 ok
不可猜编号对照 ok：6 档指标逐档完全相同（ID 复杂度不改变授权结论）
```

造坏自检是从全开档里逐个拆掉一道校验，看测试集会不会变红；五道全部拆一次，每次都能造出真实泄露。最后一条是把所有编号换成不可猜的随机串再跑一遍，请求仍然按「A 账号拿 B 账号的编号」构造，6 档指标逐档完全相同。Authorization Cheat Sheet 说的就是这件事：While one can use various techniques to mask or randomize these IDs and make them hard to guess, such an approach is generally not sufficient by itself。API1:2023 把 GUID 放在 How To Prevent 里，用的是 Prefer，不是 Instead；IDOR Prevention Cheat Sheet 也把复杂标识符定性为 defense-in-depth measure。

## 三、五道校验的代码骨架

五道校验的关键不是「加五个 if」，而是让所有入口共用同一个可见数据集和同一个拒绝形态。Authorization Cheat Sheet 的 Validate the Permissions on Every Request 一节给的理由是：`Remember an attacker only needs to find one way in`，而且推荐全局配置而不是逐方法手工加。

```python
def visible_dataset(session):
    """唯一事实来源：当前身份能看见的通知集合。"""
    return (db.query(Notice)
              .filter((Notice.recipient_id == session.user_id)
                      | (Notice.broadcast.is_(True))))

def get_notice(session, notice_id):
    """C2 / C3 / C4 都从这里取数，不允许别处出现 find_by_id。"""
    n = visible_dataset(session).filter(Notice.id == notice_id).first()
    if n is None:
        raise NotFound()          # 和无权访问同一个公开响应
    return n
```

第一道，列表与未读数必须复用它，别在统计接口里另写一句 `COUNT(*)`：

```python
def unread_count(session):
    # 错：SELECT COUNT(*) FROM notices WHERE is_read = 0
    return visible_dataset(session).filter(Notice.is_read.is_(False)).count()
```

第二道，单条读取走 `get_notice`。第三道，所有写动作也走它，并且把归属条件放进写语句，避免「先查后写」之间被插队：

```python
def mark_read(session, notice_ids):
    ids = list(notice_ids)
    allowed = {n.id for n in visible_dataset(session)
               .filter(Notice.id.in_(ids)).all()}
    # 越权编号直接忽略，不回显、不报错、不说存在
    return (db.query(Notice)
              .filter(Notice.id.in_(allowed))
              .update({Notice.is_read: True}, synchronize_session=False))
```

第四道，附件必须回连通知归属。文件表里没有收件人字段，就要通过 `file.notice_id` 反查一次，不能拿 `file_id` 全表取：

```python
def attachment(session, file_id):
    f = db.query(AttachmentFile).filter_by(id=file_id).first()
    if f is None:
        raise NotFound()
    n = get_notice(session, f.notice_id)   # 复用同一条可见数据集
    if f.id != n.attachment_id:
        raise NotFound()
    return f.blob
```

第五道是收口，三件事一起做：不存在与无权映射成同一个 404；序列化按身份裁剪（广播通知的内部投放编号、别的表里带过来的 `recipient_id` 都不该给普通用户）；功能级默认拒绝，群发这类入口按角色白名单放行，不靠路由前缀猜。API5:2023 的 How To Prevent 第一条就是 `The enforcement mechanism(s) should deny all access by default, requiring explicit grants to specific roles for access to every function`。

```python
ROLE_POLICY = {
    "ops_send": {"ops"},
    "notice:read": {"user", "ops"},
    "notice:mark_read": {"user", "ops"},
}

def authorize_function(session, action):
    if session.role not in ROLE_POLICY.get(action, set()):
        raise NotFound()      # 无权限与不存在同形态
```

广播通知是显式写在 `visible_dataset` 里的业务例外，运营账号读别人的私信不是例外——实验里 V6 的 `u_ops` 打别人编号照样 404。例外要能被代码审查看见，写进策略表和注释，别藏在某个分支里。

## 四、把判定钉成测试：双账号 × 七类入口

API1:2023 的 How To Prevent 里有一句 `Write tests to evaluate the vulnerability of the authorization mechanism. Do not deploy changes that make the tests fail`；Authorization Cheat Sheet 也有 Create Unit and Integration Test Cases for Authorization Logic 一节。断言要落在「接口拒绝别人的编号」，不落在「自己的编号能查到」——后者只证明功能正常。

```python
def test_notice_center_no_cross_recipient():
    a, b = session("u_alice"), session("u_bob")
    ops = session("u_ops")
    for nid in notices_owned_by(b) + notices_owned_by("u_carol"):
        for action in ("detail", "mark_read", "attachment"):
            assert handle(a, action, nid)[0] in (403, 404)
    assert handle(a, "detail", 4100)[0] == 200            # 广播是合法可见
    assert "campaign_id" not in handle(a, "detail", 4100)[1]
    assert handle(a, "list", None)[1]["unread"] == own_unread(a)
    assert handle(a, "ops_send", None)[0] in (403, 404)
    assert handle(ops, "ops_send", None)[0] == 200
    assert handle(a, "detail", 4999)[0] == handle(a, "detail", b_nid)[0]
```

最后一条断言是把「不存在」和「无权」绑成同一个响应，防止以后有人改拒绝分支又把它分开。再加一层反面用例：把正确实现故意去掉任意一道校验，测试必须变红——实验脚本里的造坏自检做的就是这件事，防止测试集自己太弱。

## 五、提交前逐条打勾

按这次实验的五道痕迹，逐条核代码结构：

- [ ] 七类入口全列出来了，包含未读数、批量已读、附件和后台群发，没有只评列表页。
- [ ] 当前身份只来自服务端会话或可信鉴权上下文；请求体里的 `user_id` / `recipient_id` / `role` 没有一个被当成身份用。
- [ ] 存在唯一的 `visible_dataset`，广播例外显式写在里面；全局搜一次 `find_by_id` / `get(id)`，确认没有绕过它的单条取数。
- [ ] 写动作与附件复用同一个取数函数；`UPDATE` 限定在可见编号集合内，附件通过 `notice_id` 回连归属。
- [ ] 序列化按身份裁剪字段；广播通知的内部字段和 `recipient_id` 不下发给普通用户。
- [ ] 不存在与无权访问返回同一个公开响应，不给空 200、不给带编号的拒绝体。
- [ ] 功能级策略是默认拒绝的白名单表，群发这类入口不靠路由前缀判断。
- [ ] 未读数走可见数据集，不是全表 `COUNT(*)`。
- [ ] 双账号测试覆盖七类入口，断言的是「拒绝别人的编号」和「两种拒绝同形态」。
- [ ] 改完跑一次造坏检查：去掉任意一道校验，测试必须变红。

## 六、溯源 / 参考

官方资料（写稿当天逐页核对）：

- OWASP API Security Top 10 2023，API1:2023 Broken Object Level Authorization（Is the API Vulnerable? / Scenario #3 / How To Prevent）
- OWASP API Security Top 10 2023，API5:2023 Broken Function Level Authorization（三问 / How To Prevent / 不按 URL 路径判断Endpoint性质）
- OWASP Cheat Sheet Series：Authorization Cheat Sheet（Deny by Default / Validate the Permissions on Every Request / Ensure Lookup IDs are Not Accessible Even When Guessed or Cannot Be Tampered With / Create Unit and Integration Test Cases for Authorization Logic）
- OWASP Cheat Sheet Series：Insecure Direct Object Reference Prevention Cheat Sheet（IDOR 三要素 / Identifier complexity / Verifying access controls / Mitigation 与 Rails、Spring Boot 例 / 404 同响应）
- OWASP Web Security Testing Guide v4.2，WSTG-ATHZ-04 Testing for Insecure Direct Object References（Test Objectives / How to Test 的多账号方法与 private messages 例）
- MITRE CWE-639 Authorization Bypass Through User-Controlled Key、CWE-285 Improper Authorization

实验口径：`articles/out/notice_center_authz_probe.py`，35 条请求 × 6 档实现，14 条通知与 5 个附件均为演示构造值；每条请求独立求值，不模拟跨请求状态累积，因此幂等、并发与附件存储层的路径穿越不在结论范围内。文中所有条数由脚本统计生成，断言包含造坏自检、逐层单调、末档全零、误拒全零、不可猜编号对照五项。

## 把清单固定下来

靠人记住「通知中心的每个入口都要复用同一条收件人条件」不牢：列表和未读数有没有收窄、单条读取和写动作是不是走了同一个取数函数、附件有没有回连通知归属、拒绝时是不是同一个公开响应，都不是看一眼页面能确认的事。

能机械判的那几项，交给每次都跑的检查更靠谱。身份是否只来自会话、可见数据集是否统一、状态变更与附件是否复用归属判定、序列化是否按身份裁剪、功能级是否默认拒绝，这五项都能从代码结构里读出来。
这些都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。

煋鉴做的就是这件事：7 大规则引擎把能从代码结构里读出来的形态逐条跑一遍。[代码贴进 /try 页面](https://xinpect.xingwangzhineng.com/try?utm_source=blog&utm_medium=article&utm_campaign=notice-center-object-level-authorization)，不用登录，扫完直接出报告，按行号写清楚哪一行缺了什么。
业务上「谁允许看谁的数据」还得团队自己定义，机器替不了这个判断。
