---
title: 多租户接口把 tenant_id 放在请求参数里，为什么等于没鉴权：跨租户越权漏洞的四层校验与代码审查清单
slug: tenant-id-from-request-is-not-authorization
date: 2026-12-11
summary: 把 tenant_id 从请求参数读进来再拼进 WHERE，看着像租户隔离，实际是让调用方自己声明身份。本文用 12 条请求实跑 5 档实现，给出登录态、租户上下文、对象级授权、缓存键四层分别挡住什么，附官方依据与可抄的代码骨架。
tags: 多租户, 代码审查, 越权漏洞, 权限校验
juejin_tags: 安全, 架构
cta_lead: 靠人记住每个接口都要校验租户归属不牢：tenant_id 一旦从请求参数进来，登录态、参数化查询、随机编号这三件看着稳妥的事，一件都不会替你拦住跨租户读取。
cta_checks: 每个按编号取对象的接口，租户上下文是不是来自服务端已核验的成员关系、查询条件用的是不是那个上下文而不是请求参数、有没有对象级和动作级授权、别人的对象是不是统一回 404、缓存键与对象存储路径有没有带租户。
keywords: 多租户, tenant_id, 跨租户越权, 租户隔离, 对象级授权, 代码审查, OWASP
---

# 多租户接口把 tenant_id 放在请求参数里，为什么等于没鉴权：跨租户越权漏洞的四层校验与代码审查清单

先给结论：`tenant_id` 从请求参数、请求头或路径里读进来，再拼进查询条件，这不叫租户隔离，这叫让调用方自己申报「我是哪个租户的」。参数化查询能挡住注入，挡不住有人把那个值改成别家的编号。你的接口只要按编号取数据，就得由服务端回答「这个身份现在有没有资格在这个租户里动这个对象」，而不是由请求回答。

下面用一段纯标准库脚本实跑 12 条请求 × 5 档实现，把四层校验分别挡住什么量化出来，再给能直接抄的骨架和审查清单。数字全部由脚本自动生成，来源和边界在最后一节写清楚。

## 一、那行看着最稳妥的代码，问题在哪

多租户项目里最常见的一版写法长这样：

```python
def get_invoice(request):
    tenant_id = request.headers.get("X-Tenant-ID")   # 调用方说了算
    invoice_id = request.args.get("id")
    return db.execute(
        "SELECT * FROM invoices WHERE tenant_id = :tid AND id = :iid",
        {"tid": tenant_id, "iid": invoice_id},
    ).fetchone()
```

`:tid` 是绑定参数，SQL 注入进不来；查询条件里也确实有 `tenant_id`，看起来数据被隔开。但那个 `tid` 是攻击者填的。一个属于租户 A 的合法账号，把 `X-Tenant-ID` 换成 B，再带上 B 那边一个能拿到的发票编号，条件照样命中。

OWASP 的 Multi-Tenant Application Security Cheat Sheet 把这件事写成了两句话：

> "Treat client-supplied tenant identifiers as selectors only. Verify that the authenticated principal is authorized to act in the selected tenant."

> "Query parameterization prevents injection but does not enforce tenant isolation; tenant authorization and tenant-scoped queries are still required."

同一份文档的 Key Risks 里，对应条目叫 **Tenant Context Injection**（"Manipulating tenant identifiers in requests, tokens, or headers"）和 **Insecure Direct Object References (IDOR)**（"Accessing resources by manipulating tenant/resource IDs"）。它不是某个框架的坑，是架构层的一类风险，所以修法也不能停在某个 handler 上。

## 二、官方对这类缺陷的定性

三份一手资料说的是同一个动作：改掉标识，看能不能拿到别人的数据。

OWASP API Security Top 10 2023 把对象级授权失效列为 API1，定义是：

> "APIs tend to expose endpoints that handle object identifiers, creating a wide attack surface of Object Level Access Control issues."

攻击面描述里点得很直白：

> "Attackers can exploit API endpoints that are vulnerable to broken object-level authorization by manipulating the ID of an object that is sent within the request."

还有一句常被忽略、对多租户尤其要紧：

> "Comparing the user ID of the current session (e.g. by extracting it from the JWT token) with the vulnerable ID parameter isn't a sufficient solution to solve Broken Object Level Authorization (BOLA). This approach could address only a small subset of cases."

MITRE CWE-639（Authorization Bypass Through User-Controlled Key）的描述：

> "The system's authorization functionality does not prevent one user from gaining access to another user's data or record by modifying the key value identifying the data."

它的扩展描述还专门列了标识可能藏在哪：隐藏表单字段、URL 参数、未加密的 cookie。注意多租户场景里 `tenant_id` 就是这样的 key，只不过换一维之后，一次越权拿到的不是一个人的记录，是另一个租户整批数据。

OWASP Authorization Cheat Sheet 给了三条配套规矩：

> "Remember an attacker only needs to find one way in. Even if just a single access control check is 'missed', the confidentiality and/or integrity of a resource can be jeopardized."

> "Developers must never rely on client-side access control checks."

> "Perform access control checks on *every* request for the *specific* object or functionality being accessed. Just because a user has access to an object of a particular type does not mean they should have access to every object of that particular type."

连「编号改成不好猜」这条退路，官方也提前堵了：

> "Opaque, random identifiers can reduce enumeration, but they are not authorization controls."

## 三、实证：12 条请求 × 5 档实现

实验脚本在 `articles/out/tenant_id_probe.py`，纯 Python 标准库，不联网、不启服务、不读外部文件。

设计上把三件事分开，避免「自己判自己」：

- **数据层**：3 个租户、6 个用户、7 份文档。用户表里 `claim_tenant` 是登录签发时写进令牌的静态声明，`memberships` 是服务端当前有效的成员关系；其中 `u3` 已被移出 `t2`，令牌还没过期，`u6` 同时是 `t1` 和 `t3` 的合法成员。
- **判定层**：`is_allowed()` 只看成员表和文档归属算「本来该不该给」，与被测实现完全隔离。私有文档只有归属人或该租户管理员可读，共享文档同租户可读，删除要归属人或管理员。
- **被测层**：L0~L4 五档 handler 跑同一组 12 条请求——4 条正常基线、8 条应被拒绝的请求。

8 条攻击覆盖四类：改租户参数（X1、X7）、只改文档编号（X2、X6）、用已失效的成员关系（X3）、同租户内的对象级与动作级越权（X4、X5、X8）。

五档分别是：

| 层 | 加了什么 | 租户条件的值来自哪 |
| --- | --- | --- |
| L0 | 按编号裸查，不看登录、不带租户条件 | 无 |
| L1 | 加登录态校验 | 无 |
| L2 | 查询带上 `WHERE tenant_id = ?` | 请求参数 |
| L3 | 租户上下文由服务端实时成员表核验，参数降级为选择器 | 已核验的成员关系 |
| L4 | 再叠对象级 / 动作级授权、统一 404、缓存键带租户 | 已核验的成员关系 |

脚本先做「坏例确实造坏」自检：X1、X2、X3、X4、X7、X8 在 L0 下必须真的把别人的敏感字段交出去，否则直接断言失败；同时每一层的 4 条正常基线都不许被误拒，防「一刀切全 403」这种假修复混进来。实跑结果：

| 层 | 该拦没拦（泄漏） | 误拒正常请求 | 正确 | 仍漏的用例 |
| --- | --- | --- | --- | --- |
| L0 | 8 | 0 | 4 | X1~X8 全漏 |
| L1 | 8 | 0 | 4 | X1~X8 全漏 |
| L2 | 6 | 0 | 6 | X1、X3、X4、X5、X7、X8 |
| L3 | 3 | 0 | 9 | X4、X5、X8 |
| L4 | 0 | 0 | 12 | 无 |

第一个值得停一下的数字是 **L1 = L0 = 8**。加了登录态，一条都没少。因为这类攻击的前提就是攻击者手里有合法账号，登录校验从来不回答「这个账号能不能看那份数据」。把「已登录」当成「已鉴权」，是这四类写法里最普遍的一个误会。

第二个是 L2 只从 8 降到 6。查询条件里已经有租户了，可条件值仍由调用方指定，X1 那种「参数换成 B、编号也换成 B 的」照样一路放行。

## 四、四层分别挡住了什么

**L2：范围过滤不等于范围可信。** 挡住的是 X2、X6——参数没改、只把文档编号换成别家的，查询条件一比就不匹配。没挡住的是 X1、X7：攻击者把租户参数和文档编号一起改了，过滤条件忠实地按他给的范围执行。这里的问题不是 SQL 写错，是**隔离范围的解释权在请求方手里**。把 `tenant_id` 从 query 挪到 header、挪到子域名、挪进 JSON body，性质完全不变，只是换了个位置让调用方申报。

**L3：让参数退化为选择器。** 官方给的顺序是：在请求生命周期早期（中间件 / 拦截器）建立租户上下文，从服务端已验证的身份和当前成员关系推导出来，再传给下游，且不许下游拿未验证的输入覆盖它：

> "Bind tenant context to a server-verified identity and current tenant membership or service authorization."

> "Propagate server-verified tenant context to components that need it for tenant-sensitive decisions or observability; do not let downstream components replace it with unverified input."

这一层把 X1、X3、X7 挡掉了。X3 是关键：用户已被移出租户，令牌里的静态声明还写着那个租户，代码若只做「请求参数 == 令牌声明」就放行，等于拿一张过期的身份凭证当实时权限。官方示例里那句注释说得明白：

> "A verified claim may select the tenant, but authorization still depends on issuer guarantees or checking current tenant membership for the authenticated principal."

多租户合法用户不是例外。`u6` 同时属于两个租户，请求里带哪个编号都可以，但每一步都要查「这个身份此刻是不是这个租户的成员」。文档 Do's and Don'ts 的原话：

> "Don't: Treat tenant IDs from client headers or request parameters as authorization proof; they are selectors that require server-side verification."

这里还有个很常见的两面写法值得单独点名：中间件里认真核了成员关系，handler 里拼查询时却顺手又用了 `request.headers["X-Tenant-ID"]`。校验用的是可信上下文，读取用的是请求参数，两个来源分叉，前面的校验等于白做。审查时别只看「有没有校验」，要顺着数据流看到实际那条查询用的是哪个变量。

**L4：租户隔离做对了，对象级还没完。** L3 剩下的 3 条全在同一租户内部：普通成员读别人的私有合同（X4、X5）、普通成员删别人创建的共享文档（X8）。这正是 API1 说的对象级授权，也是 Cheat Sheet 那句「有权访问某类对象不等于有权访问每一个对象」。补三件事：

1. 对象级与动作级授权：读、改、删、导出分别判，别只判「是不是本租户的」；
2. 别人的对象和不存在的对象给同一个响应。官方示例的注释是：
   > "Return 404 rather than 403 so the response does not reveal that the object exists in another tenant"
   403 会告诉调用方「这个编号存在，只是不给你」，等于提供了一个枚举探针；
3. 租户范围要贯穿查询、缓存键、存储路径。文档第 3 节的说法是：
   > "Enforce authorization at a boundary traversed by every tenant-owned access path."

缓存这一条脚本也单独跑了：两个租户各有一份业务编号同为 `42` 的报表，`t2` 用户先生成，缓存键若写成 `report:42`，`t1` 用户紧接着取到的就是 `T2-季度报表`；键改成 `report:{tenant}:42` 后取到 `None`，串数据消失。这一类漏点不在 handler 里，光审接口代码看不出来。

## 五、换成随机 UUID，泄漏数一个不变

「把编号换成不可猜的 UUID 就安全了」是最常见的一条假修复。对照实验把 `t1/t2/t3` 全部换成 128 位随机 UUID（`t2` 样例 `a03996af-66cd-6dac-ba13-01fd4aa6a5a1`），攻击请求里使用目标租户的真实标识——模拟标识从日志、邮件、分享链接、客服工单里泄露出去，这是现实里最普通的路径。重跑结果：

| 层 | 泄漏条数 | 误拒 |
| --- | --- | --- |
| L0 | 8 | 0 |
| L2 | 6 | 0 |
| L4 | 0 | 0 |

与原始实验的 8 / 6 / 0 完全一致。原因是编号只影响「猜不猜得到」，不影响「拿到以后校验不校验」。官方那句 "they are not authorization controls" 说的就是这个。同一份文档在 IDOR 预防一节又重复了一次：

> "Treat opaque or random identifiers as defense in depth against enumeration, not as a substitute for authorization."

## 六、不止 handler：几条最容易漏的旁路

修完主接口还没结束。官方第 5、6 节把隔离边界铺到了所有「租户数据会经过」的地方，代码审查时可以照着扫：

- **备用路由与内部调用**：导出接口、管理后台、服务间调用常常绕开共享中间件。原文的 Do's 里写着 "Skip authorization because a service is internal or because a request arrives over a trusted network" 属于明确禁止项。
- **缓存与异步消息**：缓存键要带租户；共享队列本身不是隔离边界，租户上下文要从已认证的生产者绑定进消息，消费端重新建立上下文并再授权，别让未验证的消息字段覆盖它。
- **文件与签名 URL**：对象路径和文件名也是引用；签名之前要授权到具体的租户、对象和操作。原文还提醒前缀边界要写 `tenants/acme/` 而不是 `tenants/acme`，否则会把 `tenants/acme-west/` 一起匹配进去。
- **数据库层**：用行级安全时，官方要求 "Test the authorization matrix"——同一角色、同一连接路径下，证明跨租户操作被拒、同租户操作成功；并且不要用 `superuser` 或带 `BYPASSRLS` 的角色跑普通请求，这两类角色会绕开行级策略。
- **成员关系变更**：把用户移出租户、降级角色之后，旧令牌和旧缓存里的上下文还能不能读到数据，要有负向用例守住。

## 七、可抄的骨架

服务端建立上下文、handler 只认上下文、查询与授权都用同一个来源：

```python
from contextvars import ContextVar

current_tenant = ContextVar("current_tenant", default=None)

def tenant_middleware(request, call_next):
    principal = verify_token(request)                 # 服务端验证过的身份
    requested = request.headers.get("X-Tenant-ID")    # 只是选择器
    membership = active_membership(principal.user_id, requested)  # 查实时成员表
    if membership is None:
        return response(403, {"error": "Tenant access denied"})
    token = current_tenant.set({
        "tenant_id": membership["tenant_id"],
        "user_id": principal.user_id,
        "roles": membership["roles"],
    })
    try:
        return call_next(request)
    finally:
        current_tenant.reset(token)

def get_invoice(invoice_id, op="read"):
    ctx = current_tenant.get()
    if ctx is None:
        raise SecurityError("tenant context required")   # 失败即关闭，不跑无范围查询
    row = db.execute(
        "SELECT * FROM invoices WHERE tenant_id = :tid AND id = :iid",
        {"tid": ctx["tenant_id"], "iid": invoice_id},   # 查询用的是 ctx，不是请求参数
    ).fetchone()
    if row is None or not may(ctx, op, row):
        raise NotFound()                                 # 别人的对象与不存在的对象同一个响应
    return row

def report_cache_key(report_id):
    return "report:%s:%s" % (current_tenant.get()["tenant_id"], report_id)
```

配套一条负向用例，用两个真实租户的账号互拿编号：

```python
def test_cross_tenant_read_is_denied(client_a, client_b):
    doc_b = create_doc(client_b, tenant="t2")
    r = client_a.get("/invoices/%s" % doc_b.id, headers={"X-Tenant-ID": "t2"})
    assert r.status_code == 404
    assert doc_b.secret not in r.text
```

要点在断言方向：拿 A 的身份、带 B 的编号、带 B 的租户标识，三处一起改，断言被拒且响应体里没有 B 的字段。只测「自己的编号能查到」，这类改动上会全绿。

## 八、代码审查清单

把上面几层压成提交前能逐条打勾的形态：

1. 每个按编号取对象的接口，租户上下文是不是从服务端已验证身份 + 实时成员关系推导出来的；
2. 请求里的 `tenant_id` 是不是只被当作选择器，且每次都核过成员关系；
3. 实际执行查询的那个变量，和前面校验用的可信上下文是不是同一个，有没有在中途被请求参数覆盖；
4. 查询条件里有没有同时约束租户与对象编号，租户范围是不是覆盖到所有读、写、批量、导出路径；
5. 对象级和动作级授权有没有分别判，读共享文档的人能不能顺手删它；
6. 别人的对象是不是和不存在的对象返回同一个状态码与响应体；
7. 缓存键、对象存储路径、消息队列里的租户上下文有没有带租户，签名 URL 是不是先授权后签发；
8. 有没有两个租户账号互拿编号的负向用例，成员关系被移除后旧令牌还会不会放行。

这几条都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。业务上「谁能看谁的数据」仍由团队定义，机器替不了这个定义；定义本身错了，用例再全也跟着错。

## 九、边界与数据说明

本文第三节到第五节的 12 条请求、5 档实现、8 / 8 / 6 / 3 / 0 的泄漏数、UUID 对照的 8 / 6 / 0，全部来自**构造的演示实现与演示数据**，用来说明「校验发生在哪一层」造成的差异，不是任何产品或项目的实测结果，也不代表真实仓库里的缺陷比例。真实项目里的成员表、令牌签发方式、拒绝状态码、字段命名要按自己的框架替换，判据可以复用，具体代码不能照抄。

还有一层边界：静态检查能从形态上点名「这里按调用方传来的编号取了数据，却没见归属约束」，尤其在校验写在中间件、读取写在 handler 的跨文件情形里；跑起来的负向用例给的是行为证据——这次请求真的把别人的数据交出去了没有。两者互补，不能互相替代，更替代不了专门的渗透测试。

## 溯源 / 参考

- OWASP Multi-Tenant Application Security Cheat Sheet：Key Risks（Tenant Context Injection / IDOR）、Tenant Identification & Context Management、Preventing Cross-Tenant Data Access、Database Isolation Strategies、File Storage & Blob Isolation、Do's and Don'ts
  https://cheatsheetseries.owasp.org/cheatsheets/Multi_Tenant_Security_Cheat_Sheet.html
- OWASP API Security Top 10 2023，API1:2023 Broken Object Level Authorization（定义、攻击面、How To Prevent、与会话用户标识比对的局限）
  https://owasp.org/API-Security/editions/2023/en/0xa1-broken-object-level-authorization/
- OWASP Authorization Cheat Sheet：Deny by Default / Validate the Permissions on Every Request / Ensure Lookup IDs are Not Accessible Even When Guessed / Verify that Authorization Checks are Performed in the Right Location
  https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html
- MITRE CWE-639: Authorization Bypass Through User-Controlled Key（描述、扩展描述、Common Consequences、Potential Mitigations）
  https://cwe.mitre.org/data/definitions/639.html
- 本文第三至第五节全部数字由随稿脚本 `articles/out/tenant_id_probe.py` 生成：Python 标准库构造数据层、独立判定层与五档被测实现，先自检坏例确实泄漏、各层无误拒再统计结论；不联网、不启服务、不读外部文件，数据为演示构造，非任何项目实测。

## 把清单固定下来

靠人记住每个接口都要校验租户归属不牢：tenant_id 一旦从请求参数进来，登录态、参数化查询、随机编号这三件看着稳妥的事，一件都不会替你拦住跨租户读取。

能机械判的那几项，交给每次都跑的检查更靠谱。每个按编号取对象的接口，租户上下文是不是来自服务端已核验的成员关系、查询条件用的是不是那个上下文而不是请求参数、有没有对象级和动作级授权、别人的对象是不是统一回 404、缓存键与对象存储路径有没有带租户。
这些都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。

煋鉴做的就是这件事：7 大规则引擎把能从代码结构里读出来的形态逐条跑一遍。[代码贴进 /try 页面](https://xinpect.xingwangzhineng.com/try?utm_source=blog&utm_medium=article&utm_campaign=tenant-id-from-request-is-not-authorization)，不用登录，扫完直接出报告，按行号写清楚哪一行缺了什么。
业务上「谁允许看谁的数据」还得团队自己定义，机器替不了这个判断。
