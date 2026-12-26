---
title: 订单与审批流转接口的越权漏洞：付款、取消、退款、审批按编号取单，代码审查该验哪五层
slug: order-approval-flow-object-level-authorization
date: 2026-12-23
summary: 订单接口不是查一条记录，是一串会改状态的动作。付款、取消、退款、审批只要有一处按客户端编号全表取单，别人的单就会被改。本文用 35 条请求实跑 5 档实现，量化五层校验各挡住什么，给出官方依据、代码骨架与提交前清单。
tags: 接口安全, 代码审查, 越权漏洞, 权限校验, Python
juejin_tags: 安全, Python
cta_lead: 靠人记住「每个动作都要复用同一条归属条件」不牢：付款、取消、退款、审批是不是走了同一个取数函数、动作角色和状态机有没有判、返回字段有没有裁剪，都不是看一眼列表页能确认的事。
cta_checks: 会话身份是否独立于请求体、单条动作是否走可见数据集、动作与角色是否分开判、状态流转是否合法、序列化是否按身份裁剪，这五项都能从代码结构里读出来。
keywords: 订单接口越权, 审批流转越权, 对象级授权, BOLA, IDOR, 代码审查, 状态机, 接口安全
---

# 订单与审批流转接口的越权漏洞：付款、取消、退款、审批按编号取单，代码审查该验哪五层

先给结论：订单接口不是「查一条记录」，是一串会改状态的动作。列表页老实带上 `AND buyer_id = :current_user`，付款、取消、退款、审批这四处却常常各自写一句 `find_by_id(?)`。前者只是读，后者会把别人的单从待付款改成已付款、从已付款改成已取消、从待审批改成已通过。这类越权漏洞的后果落在钱和流程上，比多读几行字段重得多。

还有个容易漏掉的点：把取数改成「同团队可见数据集」能挡住跨团队，但挡不住同团队同事之间按编号操作彼此的单。团队级过滤不等于对象级归属。

下面用一段纯标准库脚本实跑 35 条请求 × 5 档实现，把每道判断分别挡住什么量化出来，再给能直接抄的骨架、双账号测试形态和提交前逐条打勾的清单。所有条数由脚本统计生成，官方依据和实验边界在最后一节写清楚。

## 一、订单为什么把授权面撑大

看一条典型写法。订单列表是这样：

```sql
SELECT id, state, amount FROM orders
WHERE buyer_id = :current_user AND status != 'deleted';
```

这一句把数据集限定在当前身份可见的范围。到了付款接口，很多人顺手写成：

```python
def pay(oid):
    order = db.query("SELECT * FROM orders WHERE id = :oid", oid=oid).one()
    order.state = "paid"
    db.commit()
    return serialize(order)
```

参数化查询挡住了 SQL 注入，挡不住越权漏洞，因为编号是客户端给的，查询里没有当前身份。CWE-639 把这个弱点叫「Authorization Bypass Through User-Controlled Key」，它在「Horizontal Authorization」词条下写的是：两个权限级别相同的用户，必须互相不能访问对方的资源。同团队的 Alice 和 Bob 正是这种关系。

订单比文档类对象难处理的地方在于，同一个编号挂着一串动作，每个动作的合法身份、合法前置状态、合法字段范围都不一样：

- **详情**：读状态、金额、标题；买家手机号、支付流水号、成本、审批备注不该出现在同一个序列化结果里。
- **付款**：买家本人、待付款状态，改到已付款。
- **取消**：买家本人、待付款或已付款，改到已取消。
- **申请退款**：买家本人、已付款，改到退款中。
- **审批**：经理、本团队、待审批状态，改到已通过。
- **退款审批**：财务角色，退款中状态，改到已退款。演示里财务是集中处理，业务上可跨团队，这类「合法跨团队」必须在策略表里显式写出来，不能靠一句 `AND team_id = :team` 蒙过去。

六条路径只要有一条全表按编号取单，列表页那条归属条件就白写了。更麻烦的是写动作的后果：OWASP API1:2023 把影响写成「unauthorized information disclosure, modification, or destruction of all data」，修改和销毁都在里面；API5:2023 把管理函数的后果写成「data disclosure, data loss, or data corruption」。

## 二、官方依据：别只盯 API1

OWASP API1:2023（对象级授权失效）的判据是「Every API endpoint that receives an ID of an object, and performs any action on the object, should implement object-level authorization checks」，注意是 **any action**，不是 any read。它还有三句容易被跳过：

- 「Comparing the user ID of the current session (e.g. by extracting it from the JWT token) with the vulnerable ID parameter isn't a sufficient solution to solve Broken Object Level Authorization (BOLA). This approach could address only a small subset of cases.」——拿会话里的用户编号和请求里的编号比一下，覆盖面很窄。订单场景里经常还要看团队、审批角色、状态。
- 「Use the authorization mechanism to check if the logged-in user has access to perform the requested action on the record in every function that uses an input from the client to access a record in the database.」——每个函数都要判，不是只判列表和详情。
- 「Write tests to evaluate the vulnerability of the authorization mechanism. Do not deploy changes that make the tests fail.」——要有测试，测试不过不许部署。

它的场景三就是动作类越权：在线文档服务删除时发 GraphQL mutation，变量里带文档编号，官方结论是「Since the document with the given ID is deleted without any further permission checks, a user may be able to delete another user's document」。把「删除文档」换成「取消订单」，结构完全一样。

另一条线是 API5:2023（函数级授权失效）。它给的三个自测问题里，第二个直接点名动作：「Can a user perform sensitive actions (e.g. creation, modification, or deletion) that they should not have access to by simply changing the HTTP method (e.g. from `GET` to `DELETE`)?」，并提醒「Don't assume that an API endpoint is regular or administrative only based on the URL path.」。预防条款要求「The enforcement mechanism(s) should deny all access by default, requiring explicit grants to specific roles for access to every function」。审批、退款审批这类动作正好归它管：普通成员能不能直接打审批接口，是函数级问题；经理能不能审批别的团队的单，是对象级问题。两个都要判。

OWASP Authorization Cheat Sheet 把「Validate the Permissions on Every Request」写得更直白：「Remember an attacker only needs to find one way in. Even if just a single access control check is 'missed', the confidentiality and/or integrity of a resource can be jeopardized. Validating permissions correctly on just the majority of requests is insufficient.」同一份文档的「Ensure Lookup IDs are Not Accessible Even When Guessed or Cannot Be Tampered With」一节要求「Perform access control checks on *every* request for the *specific* object or functionality being accessed. Just because a user has access to an object of a particular type does not mean they should have access to every object of that particular type.」，并且明确说靠随机化编号「generally not sufficient by itself」。

CWE-862（Missing Authorization）的缓解条款里有一句值得单独拎出来：「Ensure that access control checks are performed related to the business logic. These checks may be different than the access control checks that are applied to more generic resources」。它举的例子是医疗记录：数据库权限可能允许某个用户访问整张表，但每条记录只应被患者及其医生访问。订单状态机就是这类业务逻辑检查，CWE-840（Business Logic Errors）分类下还有一个更贴切的成员条目 CWE-841「Improper Enforcement of Behavioral Workflow」。

IDOR Prevention Cheat Sheet 给的三要素是对象、对该对象的引用、缺失的对象级授权检查；验证步骤是建 A、B 两个账号、各建对象、以 A 的身份改引用去访问 B 的对象，并写明「This verification should be performed for all operations involving object references, including read, create, update, delete, export, and administrative actions」。缓解一节给的是从当前用户有权访问的数据集里查：

```text
# vulnerable, searches all projects
@project = Project.find(params[:id])
# secure, searches projects related to the current user
@project = @current_user.projects.find(params[:id])
```

WSTG-ATHZ-04 补了一个非常贴合本篇的测试形态：「The Value of a Parameter Is Used Directly to Perform an Operation in the System」，例子是拿 `user` 参数决定给谁改密码。同一段还建议「having at least two (often more) users to cover different owned objects and functions」，即两个账号不够时还要加不同权限的账号。

## 三、实验：35 条请求 × 5 档实现

脚本 `articles/out/order_flow_authz_probe.py`，纯标准库、不联网、不启服务、不写外部文件。判定与实现分开：`EXPECT` 由一份独立的正确策略算出「应该交出什么、应该改哪一单」，V1~V5 只管怎么答，结论由统计函数自动生成，不手写。

数据全是演示构造值：5 个会话（2 个同团队普通成员、1 个经理、1 个财务、1 个跨团队成员，另有匿名请求故意不在会话表里）、10 张订单（状态覆盖待付款 / 已付款 / 退款中 / 待审批 / 已取消，编号含一个不可猜字符串）、6 类动作。35 条请求分 6 组：9 条正确实现应该放行、26 条应该拒绝，覆盖换编号读别人的单、按别人的编号做动作、函数级越权、状态不合法、匿名与不存在编号等边界。每条请求独立求值，不模拟跨请求状态累积，所以幂等和并发不在本实验范围。

五档是逐层加检查，判定逻辑共用：

| 档位 | 加了什么 |
|---|---|
| V1 | 只判有没有会话，全表按编号取单，整对象返回，不判动作角色与状态 |
| V2 | 加函数级动作策略表，默认拒绝 |
| V3 | 取数改成同团队可见数据集（财务按业务例外放行），序列化按身份裁剪 |
| V4 | 加动作级对象归属，把「能不能读」和「能不能做这个动作」分开 |
| V5 | 加状态机，非法流转一律拒绝 |

统计分五个维度：越权读次数与越权字段个数、越权状态变更（改到不该改的单）、非法流转（归属对了但状态不合法，如重复付款、对已取消单付款）、误拒、校验痕迹层数。结果：

```text
V1 只判登录         越权读  8 次 / 越权字段 75 个  越权状态变更 12  非法流转 5  误拒 0  痕迹 0
V2 +函数级角色       越权读  8 次 / 越权字段 75 个  越权状态变更  6  非法流转 5  误拒 0  痕迹 1
V3 +团队可见集/裁剪   越权读  3 次 / 越权字段  0 个  越权状态变更  2  非法流转 5  误拒 0  痕迹 3
V4 +动作级归属       越权读  0 次 / 越权字段  0 个  越权状态变更  0  非法流转 5  误拒 0  痕迹 4
V5 +状态机           越权读  0 次 / 越权字段  0 个  越权状态变更  0  非法流转 0  误拒 0  痕迹 5
```

逐层读，有四件事值得记：

**函数级策略先把一半的越权状态变更挡掉**（12→6）。V1 里普通成员能直接打审批和退款审批，改掉别人的单状态；V2 用一张默认拒绝的动作角色表把这些全拦了。但它对读和字段一个都没改善（75→75）——函数级和对象级是两码事。

**团队级过滤不是对象级归属**。V3 把取数改成同团队可见数据集，越权字段立刻归零（75→0），跨团队的动作也挡住了，但越权状态变更还剩 2 条：`u_alice pay 9102` 这类跨团队被挡，同团队里 `u_alice cancel 9003`（Bob 已付款的单）、`u_alice refund 9004`（Bob 退款中的单）照样放行。V4 加了动作级归属才归零。这是本次最该带走的一条：一句 `AND team_id = :team` 看着像修好了，同团队横向越权还在。

**字段裁剪会留下「空响应 200」**。V3 的越权字段已经是 0，但还有 3 次越权读：对不该看到的单，实现返回了 200 加空字段集。字段没漏，接口却承认了这单存在。IDOR Prevention Cheat Sheet 对这种情况给了处理方式：如果资源是否存在本身敏感，就该把「不存在」和「无权访问」映射成同一个公开响应，比如 404。V4 把归属判定提前，这 3 次才变成 403/404。

**状态机是最后一道，也是唯一挡住非法流转的一道**（5→0）。G5 那 5 条请求归属全对、角色也对：对已付款单重复付款、对已取消单付款、对已取消单申请退款、对退款中单再申请退款、经理对已付款单走审批。V4 全部放行，V5 用一张合法流转表全挡住。归属判对了不等于这次动作合法，这两层不能合并。

脚本里还带三条断言，跑不过就报错：造坏自检要求每个坏例组在 V1 至少造出一次「本该拒绝却放行」（实测 G2 4 条、G3 5 条、G4 5 条、G5 5 条、G6 3 条）；三个维度逐层单调不回升；V5 的越权读、越权字段、越权状态变更、非法流转、误拒、改错单全部归零。所有档位误拒都是 0，说明收紧校验没有误伤正常业务，包括「财务跨团队退款审批」这种合法例外。

## 四、能直接抄的骨架：一张取数函数、两张表

把三件事拆开，代码审查时就能一处一处核。身份只从服务端会话取，绝不从请求体里读 `user_id` / `buyer_id`；对象从「当前身份有权访问的数据集」里取；动作能不能做、状态能不能转，各查一张表。

```python
# 演示骨架：纯标准库形态，数据库调用以伪代码表示
ROLE_POLICY = {
    "detail":         {"member", "manager", "finance"},
    "pay":            {"member"},
    "cancel":         {"member"},
    "refund":         {"member"},
    "approve":        {"manager"},
    "refund_approve": {"finance"},
}
TRANSITIONS = {
    "pay":            {"unpaid": "paid"},
    "cancel":         {"unpaid": "cancelled", "paid": "cancelled"},
    "refund":         {"paid": "refund_pending"},
    "approve":        {"pending_approval": "approved"},
    "refund_approve": {"refund_pending": "refunded"},
}
FIELDS_OWNER = {"id", "state", "amount", "title"}
FIELDS_MANAGER = FIELDS_OWNER | {"audit"}


def visible_dataset(session, oid):
    """可见数据集：成员按本人、经理按本团队、财务按业务例外放行。"""
    q = "SELECT * FROM orders WHERE id = :oid"
    if session["role"] == "member":
        q += " AND buyer_id = :uid"
    elif session["role"] == "manager":
        q += " AND team_id = :team"
    elif session["role"] == "finance":
        pass                      # 财务集中处理退款审批，业务上合法跨团队
    else:
        return None
    return db.query(q, oid=oid, uid=session["uid"], team=session["team"]).one_or_none()


def action_allowed(session, action, order):
    """动作级归属：能不能读，和能不能做这个动作，分开判。"""
    uid, role, team = session["uid"], session["role"], session["team"]
    if action == "detail":
        return order["buyer_id"] == uid or (role == "manager" and order["team"] == team)
    if action in ("pay", "cancel", "refund"):
        return role == "member" and order["buyer_id"] == uid
    if action == "approve":
        return role == "manager" and order["team"] == team
    if action == "refund_approve":
        return role == "finance"
    return False                  # 默认拒绝


def handle(session, action, oid):
    if session is None:
        return 401
    if session["role"] not in ROLE_POLICY.get(action, set()):
        return 403                # 函数级：默认拒绝
    order = visible_dataset(session, oid)
    if order is None:
        return 404                # 不存在与无权访问给同一个公开响应
    if not action_allowed(session, action, order):
        return 403                # 对象级：动作与身份匹配
    if action == "detail":
        fields = FIELDS_OWNER if order["buyer_id"] == session["uid"] else FIELDS_MANAGER
        return 200, {k: order[k] for k in fields}
    next_state = TRANSITIONS[action].get(order["state"])
    if next_state is None:
        return 409                # 状态机：非法流转一律拒绝
    db.execute("UPDATE orders SET state = :to WHERE id = :oid AND state = :from",
               to=next_state, oid=oid, from_=order["state"])
    return 200, {"id": oid, "state": next_state}
```

三个细节是有意的：

1. `visible_dataset` 不返回「全表查出来再比一下 owner」，而是把归属条件写进查询。IDOR Prevention Cheat Sheet 的 Rails 例子就是这个形态，CWE-566 的实施阶段缓解同样要求「Modify the query to include a clause that performs an authorization check, or otherwise ensure that the check is performed before the query is executed」。
2. `UPDATE` 里带 `AND state = :from`，把状态判定放进同一条写语句。状态机只在内存里判、写的时候不带上，两个请求并发打进来仍可能重复生效——这一段超出本实验范围，但代码形态要留着。
3. 财务跨团队是**显式写在策略表里的业务例外**，不是靠绕过归属判断实现的。例外必须能被代码审查看见，写进注释和策略表，别藏在某个 `if` 里。

## 五、把判定钉成测试：双账号 × 六类接口

Authorization Cheat Sheet 有一节「Create Unit and Integration Test Cases for Authorization Logic」，API1:2023 也要求「Do not deploy changes that make the tests fail」。订单场景照 WSTG-ATHZ-04 的「至少两个账号、覆盖不同对象和功能」扩成四个账号更稳：

```python
def test_no_cross_owner_state_change():
    a, b = session("u_alice"), session("u_bob")       # 同团队、同角色，横向越权最难发现
    mgr = session("u_mgr")
    fin = session("u_fin")
    other = session("u_carol")                        # 跨团队
    actions = ["detail", "pay", "cancel", "refund", "approve", "refund_approve"]
    for oid in orders_owned_by(b) + orders_owned_by(other):
        for action in actions:
            assert handle(a, action, oid)[0] in (403, 404)
    # 经理可读本团队但要裁剪字段，不能审批跨团队的单
    assert handle(mgr, "detail", 9003)[0] == 200
    assert "audit" not in handle(a, "detail", 9001)[1]
    assert handle(mgr, "approve", 9101)[0] in (403, 404)
    # 财务跨团队退款审批是合法业务，不能被一刀切误拒
    assert handle(fin, "refund_approve", 9103)[0] == 200
```

断言落在「接口拒绝别人的编号」上，不落在「自己的编号能查到」。后者只证明功能正常，前者才证明授权生效。再加一层反面用例：把每个动作的正确实现故意去掉一层检查，用例必须变红——实验脚本里的造坏自检做的就是这件事，防止测试集自己太弱。

## 六、提交前逐条打勾

按这次实验的五个痕迹层，逐条核代码结构：

- [ ] 所有带订单编号的入口（路径参数、query、POST body、GraphQL variables）列全，没有漏掉审批和退款审批这类后台动作。
- [ ] 当前身份只来自服务端会话或可信鉴权上下文，请求体里没有任何 `user_id` / `buyer_id` / `role` 被当成身份用。
- [ ] 单条取数统一走 `visible_dataset`，没有残留 `find_by_id(oid)` 式的全表取单。
- [ ] 动作角色策略是默认拒绝的白名单表，普通成员打不到审批接口。
- [ ] 「能不能读」和「能不能做这个动作」分开判；同团队成员之间不能按编号操作彼此的单。
- [ ] 合法跨团队的业务例外写进策略表，有注释、有测试，不是绕过归属判断。
- [ ] 状态流转查一张合法流转表，`UPDATE` 带 `AND state = :from`。
- [ ] 序列化按身份裁剪字段；不存在与无权访问映射成同一个公开响应，不给空字段 200。
- [ ] 双账号测试覆盖六类动作，且断言的是「拒绝别人的编号」。
- [ ] 改完跑一次造坏检查：去掉任意一层，测试必须变红。

## 七、溯源 / 参考

官方资料（写稿当天逐页核对）：

- OWASP API Security Top 10 2023，API1:2023 Broken Object Level Authorization（Is the API Vulnerable? / Scenario #3 / How To Prevent）
- OWASP API Security Top 10 2023，API5:2023 Broken Function Level Authorization（三问 / How To Prevent）
- OWASP Cheat Sheet Series：Authorization Cheat Sheet（Deny by Default / Validate the Permissions on Every Request / Ensure Lookup IDs are Not Accessible Even When Guessed or Cannot Be Tampered With / Create Unit and Integration Test Cases for Authorization Logic）
- OWASP Cheat Sheet Series：Insecure Direct Object Reference Prevention Cheat Sheet（三要素 / Verifying access controls / Mitigation 与 Rails、Spring Boot 例）
- OWASP Web Security Testing Guide v4.2，WSTG-ATHZ-04 Testing for Insecure Direct Object References
- MITRE CWE-639 Authorization Bypass Through User-Controlled Key、CWE-862 Missing Authorization、CWE-566 Authorization Bypass Through User-Controlled SQL Primary Key、CWE-840 Business Logic Errors（含成员条目 CWE-841 Improper Enforcement of Behavioral Workflow）

实验口径：`articles/out/order_flow_authz_probe.py`，35 条请求 × 5 档实现，10 张订单与 5 个会话均为演示构造值；每条请求独立求值，不模拟跨请求状态累积，因此幂等与并发不在结论范围内。文中所有条数由脚本统计生成，断言包含造坏自检、逐层单调与 V5 全零三项。

## 把清单固定下来

靠人记住「每个动作都要复用同一条归属条件」不牢：付款、取消、退款、审批是不是走了同一个取数函数、动作角色和状态机有没有判、返回字段有没有裁剪，都不是看一眼列表页能确认的事。

能机械判的那几项，交给每次都跑的检查更靠谱。会话身份是否独立于请求体、单条动作是否走可见数据集、动作与角色是否分开判、状态流转是否合法、序列化是否按身份裁剪，这五项都能从代码结构里读出来。
这些都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。

煋鉴做的就是这件事：7 大规则引擎把能从代码结构里读出来的形态逐条跑一遍。[代码贴进 /try 页面](https://xinpect.xingwangzhineng.com/try?utm_source=blog&utm_medium=article&utm_campaign=order-approval-flow-object-level-authorization)，不用登录，扫完直接出报告，按行号写清楚哪一行缺了什么。
业务上「谁允许看谁的数据」还得团队自己定义，机器替不了这个判断。
