---
title: 软删除与回收站接口的越权漏洞：列表过滤了已删数据，详情、恢复、彻底删除三处代码审查该验什么
slug: soft-delete-trash-object-level-authorization
date: 2026-12-21
summary: 软删除把一条记录拆成两个状态，也把授权拆成多条路径。列表页过滤了已删数据，详情、恢复、彻底删除却常常各自按编号全表取数。本文用 28 条请求实跑 5 档实现，量化三处归属漏点，给出官方依据、代码骨架与提交前清单。
tags: 接口安全, 代码审查, 越权漏洞, 权限校验, Python
juejin_tags: 安全, Python
cta_lead: 靠人记住「每个动作都要复用同一条归属条件」不牢：详情、恢复、彻底删除是不是走了同一个取数函数、状态机有没有判、返回字段有没有裁剪，都不是看一眼列表页能确认的事。
cta_checks: 会话身份是否独立于请求体、单条动作是否走可见数据集、恢复与彻底删除是否复用同一个归属判定、状态机是否只作用于已删记录、序列化是否按身份裁剪，这五项都能从代码结构里读出来。
keywords: 软删除越权, 回收站接口越权, 对象级授权, BOLA, IDOR, 代码审查, 归属校验, 接口安全
---

# 软删除与回收站接口的越权漏洞：列表过滤了已删数据，详情、恢复、彻底删除三处代码审查该验什么

先给结论：软删除不是一个字段，是一次授权面的扩张。加了 `deleted_at` 之后，同一张表有了在用和已删两个数据集，接口从「查一条」变成「查一条、看一条已删的、恢复一条、彻底删掉一条、清空回收站」。列表页通常老老实实带上 `AND deleted = 0`，但详情、恢复、彻底删除这三处常常各自写一句 `find_by_id(?)`，把那条归属条件漏掉。结果不是「多看了几行」，是别人能读到已删数据、能把你删掉的东西恢复回来、能把别人的记录不可逆地抹掉。

下面用一段纯标准库脚本实跑 28 条请求 × 5 档实现，把每道判断分别挡住什么量化出来，再给能直接抄的骨架和提交前逐条打勾的清单。所有条数由脚本统计生成，官方依据和实验边界在最后一节写清楚。

## 一、软删除为什么会把授权面撑大

先看一条典型的写法。列表页是这样：

```sql
SELECT id, title FROM documents
WHERE owner_id = :current_user AND deleted = 0;
```

这一句同时做了两件事：把数据集限定在当前身份可见的范围，再按状态过滤。到了详情接口，很多人会顺手写成：

```sql
SELECT * FROM documents WHERE id = :doc_id;
```

参数化查询挡住了 SQL 注入，但挡不住越权漏洞，因为编号是客户端给的，而查询里没有当前身份。CWE-566 的定义正是「表里存在本不该让某个主体访问的记录，却用该主体可控的主键执行 SQL」，它的实施阶段缓解措施写的是「Modify the query to include a clause that performs an authorization check, or otherwise ensure that the check is performed before the query is executed」——要么把授权条件写进查询，要么在查询之前判。CWE-639 在架构与设计阶段的说法更硬：「For each and every data access, ensure that the user has sufficient privilege to access the record that is being requested」，它还专门定义了「横向授权」：两个权限级别相同的用户，必须互相不能访问对方的资源。

软删除让这件事变难的地方在于，同一个编号在不同状态下对应不同动作：

- **详情（在用）**：读在用记录。
- **详情（已删）**：读回收站里那条，常用于「查看已删除内容」。
- **恢复**：把 `deleted` 从 1 改回 0，是写操作。
- **彻底删除**：物理删除或标记为不可恢复，是不可逆写操作。
- **清空回收站**：不带编号、按数据集整体操作，属于管理动作。

这五条路径只要有一条用全表按编号取数，前面列表页那条 `AND owner_id = :current_user` 就白写了。更麻烦的是，恢复和彻底删除的后果落在完整性上：OWASP API5:2023 把管理函数的后果写成「data disclosure, data loss, or data corruption」，数据丢失和数据被改坏都在里面，不只是泄露。

## 二、官方依据：别只盯 API1

OWASP API1:2023（对象级授权失效）的判据是「Every API endpoint that receives an ID of an object, and performs any action on the object, should implement object-level authorization checks」，注意是 **any action**，不是 any read。它还有两句容易被跳过：

- 「Comparing the user ID of the current session (e.g. by extracting it from the JWT token) with the vulnerable ID parameter isn't a sufficient solution to solve Broken Object Level Authorization (BOLA). This approach could address only a small subset of cases.」——拿会话里的用户编号和请求里的编号比一下，覆盖面很窄。
- 「Use the authorization mechanism to check if the logged-in user has access to perform the requested action on the record in every function that uses an input from the client to access a record in the database.」以及「Write tests to evaluate the vulnerability of the authorization mechanism. Do not deploy changes that make the tests fail.」——每个函数都要判，还要有测试。

它的场景三就是删除动作：一个在线文档服务删除时发 GraphQL mutation，变量里是 `reportKeys: ["<DOCUMENT_ID>"]`，官方结论是「Since the document with the given ID is deleted without any further permission checks, a user may be able to delete another user's document」。软删除的「移入回收站」和「彻底删除」都落在这个场景里。

另一条线是 API5:2023（函数级授权失效）。它问的三个问题里，第二个直接点名删除：「Can a user perform sensitive actions (e.g. creation, modification, or deletion) that they should not have access to by simply changing the HTTP method (e.g. from `GET` to `DELETE`)?」并且提醒「Don't assume that an API endpoint is regular or administrative only based on the URL path.」。预防条款要求「The enforcement mechanism(s) should deny all access by default, requiring explicit grants to specific roles for access to every function」，还要求普通控制器里的管理函数也做基于用户组与角色的检查。清空回收站这类不带编号、整体作用的接口，正好归它管。

OWASP 的 IDOR Prevention Cheat Sheet 给了三要素：对象、对该对象的引用、缺失的对象级授权检查。它的验证步骤是建 A、B 两个账号、各建对象、以 A 的身份把引用改成 B 的，并写明「This verification should be performed for all operations involving object references, including read, create, update, delete, export, and administrative actions」。缓解一节给的是从当前用户有权访问的数据集里查：

```text
# vulnerable, searches all projects
@project = Project.find(params[:id])

# secure, searches projects related to the current user
@project = @current_user.projects.find(params[:id])
```

同一个 Cheat Sheet 还补了两句对本选题最关键的：「even with complex identifiers, access control checks are essential」，以及「Verify the user's permission every time an access attempt is made」。它另有一处说，如果记录是否存在本身是敏感信息，应把「找不到」和「无权访问」都映射成同一个 404 响应，避免用错误信息确认编号存在。

Authorization Cheat Sheet 的 Validate the Permissions on Every Request 一节写着「Remember an attacker only needs to find one way in」和「Validating permissions correctly on just the majority of requests is insufficient」。Deny by Default 一节要求没有规则匹配时默认拒绝，并且「explicit configuration should be preferred over relying on framework or library defaults」。Ensure Lookup IDs are Not Accessible Even When Guessed or Cannot Be Tampered With 一节的那句可以当成审查判据：「Just because a user has access to an object of a particular type does not mean they should have access to every object of that particular type」。单元与集成测试一节问的是「is access being denied by default? Does the application terminate safely when an access control check fails」。

WSTG-ATHZ-04 给的是操作侧的做法：先「map out all locations in the application where user input is used to reference objects directly」，再改引用值看能不能拿到别人的对象；它建议「having at least two (often more) users to cover different owned objects and functions」，并单列一节讲「The Value of a Parameter Is Used Directly to Perform an Operation in the System」——参数不只用来取记录，也用来指定对谁执行操作。最后还提醒「sometimes the object reference may be split between more than one parameter」，编号可能分散在多个参数里，回收站里「编号 + 状态 + 团队」同时出现的情形正属于此。

把这些摞起来，代码审查该盯的是四个位置：数据集限定在哪个函数里、状态机由谁判、恢复与彻底删除有没有复用同一个归属判定、序列化有没有裁剪字段。少一处，越权漏洞的形态就换一种。

## 三、实验：28 条请求 × 5 档实现

脚本分四层，判定与实现分开，避免自己判自己：

- **数据层**：8 份演示记录（含 3 份已删的，其中 1 份用 `d-8f31c0a2` 这种不可猜形态的编号）、4 个服务端会话身份（两个同团队普通成员、一个同团队经理、另一团队普通成员），匿名身份故意不在会话表里。可见规则是「自己是属主，或同团队经理可见」；恢复与彻底删除只认属主。
- **请求层**：28 条请求，分 6 组——G1 正常 7 条、G2 详情漏归属 4 条、G3 恢复漏归属 4 条、G4 彻底删除漏归属 4 条、G5 列表与回收站 4 条、G6 边界与函数级 5 条（未知编号、对自己的在用记录做恢复或彻底删除、清空回收站）。18 条坏例由独立的正确策略判定为「必须拒绝」，脚本先断言坏例确实造出来了。
- **实现层**：V1 只验登录；V2 加函数级策略表、状态机与未知编号统一拒绝；V3 把列表和回收站限定到可见数据集，**详情、恢复、彻底删除三处仍是全表按编号取数**；V4 把详情也接进可见数据集；V5 让恢复与彻底删除复用同一个取数函数，并加字段白名单与统一拒绝形态。
- **判定层**：响应里出现不该出现的记录算「越权记录」，返回字段超出预期算「字段越界」，**改到不该改的记录状态算「越权状态变更」**，三者合计为泄漏；该给的没给算「误拒」。另记「归属判定次数」，用来实证有几条动作路径真的走了收窄后的数据集。

实跑结果（条数由脚本统计生成）：

| 实现 | 泄漏 | 越权记录 | 字段越界 | 越权状态变更 | 误拒 | 归属判定 |
|---|---|---|---|---|---|---|
| V1 只验登录 | 70 | 43 | 13 | 14 | 0 | 0 |
| V2 +策略/状态机 | 37 | 22 | 11 | 4 | 1 | 0 |
| V3 +列表归属 | 24 | 9 | 11 | 4 | 1 | 5 |
| V4 +详情归属 | 21 | 4 | 13 | 4 | 0 | 12 |
| V5 +恢复/彻底删除归属/白名单 | 0 | 0 | 0 | 0 | 0 | 22 |

分组看更清楚：

| 分组 | V1 | V2 | V3 | V4 | V5 |
|---|---|---|---|---|---|
| G1 正常 | 21 | 13 | 8 | 8 | 0 |
| G2 详情漏归属 | 3 | 3 | 3 | 0 | 0 |
| G3 恢复漏归属 | 6 | 4 | 4 | 4 | 0 |
| G4 彻底删除漏归属 | 6 | 4 | 4 | 4 | 0 |
| G5 列表与回收站 | 24 | 13 | 5 | 5 | 0 |
| G6 边界与函数级 | 10 | 0 | 0 | 0 | 0 |

几个数值得单拎出来：

**列表修对了，三处单条动作还剩一大截。** V3 已经把列表和回收站收窄到可见数据集，归属判定次数从 0 涨到 5，可残余泄漏还有 24：其中 9 条是越权记录、4 条是越权状态变更、11 条是字段越界。这就是选题里那句「列表过滤了已删数据，三处忘了同一条归属条件」的量化结果。G2 的三条坏例在 V3 里一条没少，因为详情压根没走同一个取数函数。

**恢复和彻底删除直到 V5 才归零。** G3、G4 两列从 V2 到 V4 都是 4，V5 才变 0。这 4 条里包含「恢复别人的已删记录」「彻底删除别人的已删记录」「对别人的在用记录做彻底删除」「匿名恢复」。状态机能挡住状态非法的那几条（V2 把 G6 从 10 压到 0），但状态合法、只是归属不对的请求，状态机一条也挡不住——它判的是记录状态，不是「这记录归谁」。

**V4 的字段越界反而从 11 涨到 13。** 这不是变差：收窄数据集后，客户端参数不再能把列表改成回收站视图，正确该返回的两条记录重新出现，而整对象序列化的多字段问题就显性化了。总泄漏 24→21 仍是下降的。它说明「泄漏归零」和「字段白名单」是两件事，V5 一次性收掉。

**V2 与 V3 各出现 1 条误拒。** 来源是 G5 那条给 `list_active` 塞 `want=deleted` 的请求：低档实现把客户端参数当成状态开关，本该返回的两条在用记录没返回，改成了已删记录。授权缺陷同时造成泄露和可用性问题，这个副产物在真实系统里常被当成前端 bug 修掉了事。

**不可猜编号没有救回来。** G2、G3、G4 里各有一条用 `d-8f31c0a2` 形态编号的坏例，V1~V4 照样命中。IDOR Prevention Cheat Sheet 那句「even with complex identifiers, access control checks are essential」在这里是可复现的，不是口号。

脚本自带断言：坏例已造出、泄漏单调不增、归属判定次数递增（0→0→5→12→22）、正常请求零误拒、末档归零，全部通过。改实验设计时修过两处：一是把「正确实现」写成会听客户端 `want` 参数，等于让正确策略自己扩大数据集；二是评分把「多带字段」同时记成字段越界和误拒，重复计数。两处都是改设计与评分结构后重跑，没有改判定凑数。

## 四、能直接抄的骨架：一个取数函数管住五条路径

治本的做法不是给五个端点各补一句 `AND owner_id = ?`，是让五个端点只能从同一个函数拿记录。编号在这个函数里只是「可见数据集内的筛选条件」，不是全表查询的输入。

```python
def visible_dataset(session):
    """当前身份有权访问的数据集；作用域对五种动作完全一致。"""
    return Document.objects.filter(owner_id=session.uid) | \
           Document.objects.filter(team=session.team, scope="team") if session.role == "manager" \
           else Document.objects.filter(owner_id=session.uid)

def scoped_lookup(session, doc_id):
    """所有单条动作的唯一入口：查不到就是无权，不区分「不存在」和「不属于你」。"""
    return visible_dataset(session).filter(id=doc_id).first()

def resolve_action(session, action, doc_id):
    """函数级策略 + 对象级判定 + 状态机，顺序固定。"""
    if session is None or session.role not in ACTION_POLICY.get(action, set()):
        raise Denied("not_allowed")
    if action in ("list_active", "trash_list"):
        return visible_dataset(session).filter(deleted=(action == "trash_list"))
    if action == "purge_all":
        # 策略表里只允许管理角色；普通控制器里的管理动作也走同一张表
        return visible_dataset(session).filter(deleted=True)
    doc = scoped_lookup(session, doc_id)
    if doc is None:
        raise Denied("not_found")       # 与不存在统一形态
    if action in ("restore", "purge") and not doc.deleted:
        raise Denied("illegal_state")
    if action in ("restore", "purge") and doc.owner_id != session.uid:
        raise Denied("not_owner")       # 经理也不能替别人改状态
    return doc

def serialize(doc, session):
    fields = OWNER_FIELDS if doc.owner_id == session.uid else MANAGER_FIELDS
    return {k: getattr(doc, k) for k in fields}
```

四个要点：

1. `scoped_lookup` 是唯一取数入口。新增「下载已删附件」「批量恢复」之类的动作，只能从它拿对象，漏归属在结构上就不容易发生。
2. 函数级策略表先判，状态机次之，对象归属判定在取数时就带上了。`ACTION_POLICY` 里没有的动作默认拒绝，对应 API5:2023 与 Authorization Cheat Sheet 的 Deny by Default。
3. 找不到与无权访问返回同一种公开形态，避免借错误码枚举编号是否存在；若存在性本身敏感，按 IDOR Prevention Cheat Sheet 的建议统一映射成 404。
4. 序列化按身份裁剪字段。实验里 V1~V4 的字段越界就是整对象序列化造成的，跟归属判定是两条独立的检查线。

对应到 SQL 层，恢复和彻底删除应该是这样，而不是按裸编号写：

```sql
UPDATE documents SET deleted = 0, deleted_at = NULL
WHERE id = :doc_id AND owner_id = :current_user AND deleted = 1;
```

改完看受影响行数，0 行与「找不到」同样处理。`deleted = 1` 是状态机，`owner_id = :current_user` 是归属条件，两者缺一不可：只有后者，能恢复在用记录；只有前者，能恢复别人的记录。

## 五、把判定钉成测试：双账号 × 五条路径

WSTG-ATHZ-04 建议至少两个账号覆盖不同归属的对象与函数；IDOR Prevention Cheat Sheet 的四步验证法也是这个意思。关键是别只测「详情」这一条路径，要把软删除带来的五条路径全列进去：

| 路径 | A 的身份 | 请求里的编号 | 断言 |
|---|---|---|---|
| 详情（在用） | A 已登录 | B 的在用记录 | 统一拒绝，不回显字段 |
| 详情（已删） | A 已登录 | B 的已删记录 | 统一拒绝 |
| 恢复 | A 已登录 | B 的已删记录 | 拒绝，且 B 的记录状态未变 |
| 彻底删除 | A 已登录 | B 的已删记录 | 拒绝，且 B 的记录仍存在 |
| 清空回收站 | A 普通成员 | 不带编号 | 拒绝，且其他人的已删记录仍存在 |

除了看状态码，还要断言「状态没被改动」和「字段集合精确等于白名单」。实验里的越权状态变更就是这么算出来的：光判 403 会漏掉「返回了 403 但状态已经改了」这类实现。API1:2023 的「Do not deploy changes that make the tests fail」意味着这组用例要跑在部署前的检查里，不是发布后手工点一遍。

测试预期也别手写条数：本实验里「正确策略」是独立函数，28 条请求的期望结果由它算，五档实现由统计函数打分，坏例、单调性、正常请求零误拒、末档归零都有断言。改了实现不会连判定一起被改掉。

## 六、提交前逐条打勾

1. 身份只从服务端会话取；请求体、隐藏字段、请求头里的角色与归属字段不参与授权判定。
2. 每条动作都在函数级策略表里有明确项，表里没有的默认拒绝；清空回收站这类管理动作单列。
3. 单条动作只有一个取数入口，且该入口限定在当前身份可见的数据集；编号只作数据集内筛选。
4. 详情（在用）、详情（已删）、恢复、彻底删除四者复用同一个取数入口，不各写一句全表查询。
5. 恢复与彻底删除同时带状态条件（`deleted = 1`）与归属条件（`owner_id = 当前身份`），受影响行数为 0 时按拒绝处理。
6. 不可逆动作只允许属主执行；角色更高不等于能替别人改状态。
7. 客户端传来的编号、团队、状态、范围参数不得改变数据集，也不得改变列表的动作语义。
8. 找不到与无权访问统一拒绝形态，不借错误码或响应体确认编号是否存在。
9. 响应构造处有字段白名单，按身份与归属裁剪，不整对象序列化。
10. 负向用例覆盖上面那张表的五条路径，断言精确的记录、字段集合与「状态未变」，跑在部署前的检查里。
11. 编号改成不可猜形态之后，上述十项一条都不能省：不可猜只挡猜测，不代替访问控制。

## 七、溯源 / 参考

官方一手资料（写稿时逐页核过）：

- OWASP API Security Top 10 2023 API1:2023 Broken Object Level Authorization（any action 判据、会话 ID 与参数比对不足、every function、写测试、场景三 `reportKeys` 删除）— https://owasp.org/API-Security/editions/2023/en/0xa1-broken-object-level-authorization/
- OWASP API Security Top 10 2023 API5:2023 Broken Function Level Authorization（改 HTTP 方法执行删除、管理函数后果、deny all access by default、别按 URL 路径判断）— https://owasp.org/API-Security/editions/2023/en/0xa5-broken-function-level-authorization/
- OWASP Insecure Direct Object Reference Prevention Cheat Sheet（三要素、Identifier complexity、Verifying access controls 的 all operations、从可见数据集查、`Verify the user's permission every time`、统一 404）— https://cheatsheetseries.owasp.org/cheatsheets/Insecure_Direct_Object_Reference_Prevention_Cheat_Sheet.html
- OWASP Authorization Cheat Sheet（Deny by Default / Validate the Permissions on Every Request / Ensure Lookup IDs are Not Accessible Even When Guessed or Cannot Be Tampered With / Create Unit and Integration Test Cases for Authorization Logic）— https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html
- OWASP WSTG v4.2 WSTG-ATHZ-04 Testing for Insecure Direct Object References（先枚举引用位置、至少两个账号、参数直接执行操作、引用可能分散在多个参数）— https://owasp.org/www-project-web-security-testing-guide/v42/4-Web_Application_Security_Testing/05-Authorization_Testing/04-Testing_for_Insecure_Direct_Object_References
- MITRE CWE-639: Authorization Bypass Through User-Controlled Key（「For each and every data access…」、Horizontal Authorization、发票示例）— https://cwe.mitre.org/data/definitions/639.html
- MITRE CWE-566: Authorization Bypass Through User-Controlled SQL Primary Key（定义、实施阶段缓解「Modify the query to include a clause that performs an authorization check」、参数化查询仍越权的示例）— https://cwe.mitre.org/data/definitions/566.html

本地实验：`articles/out/soft_delete_authz_probe.py`，Python 纯标准库，不联网、不启服务、不写外部文件。28 条请求、8 份演示记录、4 个会话身份与 5 档实现全部是构造数据，用于比较各层校验的作用范围；文中表格与明细条数由脚本统计生成，脚本自带坏例、泄漏单调性、归属判定次数递增、正常请求零误拒与末档归零断言。这些数字不是线上事故统计，也不代表任何工具的实测结果。

## 把清单固定下来

靠人记住「每个动作都要复用同一条归属条件」不牢：详情、恢复、彻底删除是不是走了同一个取数函数、状态机有没有判、返回字段有没有裁剪，都不是看一眼列表页能确认的事。

能机械判的那几项，交给每次都跑的检查更靠谱。会话身份是否独立于请求体、单条动作是否走可见数据集、恢复与彻底删除是否复用同一个归属判定、状态机是否只作用于已删记录、序列化是否按身份裁剪，这五项都能从代码结构里读出来。
这些都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。

煋鉴做的就是这件事：7 大规则引擎把能从代码结构里读出来的形态逐条跑一遍。[代码贴进 /try 页面](https://xinpect.xingwangzhineng.com/try?utm_source=blog&utm_medium=article&utm_campaign=soft-delete-trash-object-level-authorization)，不用登录，扫完直接出报告，按行号写清楚哪一行缺了什么。
业务上「谁允许看谁的数据」还得团队自己定义，机器替不了这个判断。
