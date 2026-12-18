---
title: 文件下载接口的三处归属漏点：路径拼接、对象编号、临时链接，代码审查怎么查越权漏洞
slug: file-download-three-ownership-gaps
date: 2026-12-14
summary: 下载接口要连过三道归属判断：路径是不是在允许目录里、编号是不是当前身份的对象、临时链接是不是发给这个人并且还有效。本文用 16 条请求实跑 4 档实现，把每道判断各挡住什么量化出来，附官方依据、代码骨架与提交前可查的形态清单。
tags: 文件下载, 代码审查, 越权漏洞, 权限校验
juejin_tags: 安全, 架构
cta_lead: 靠人记住每个下载接口都要连过三道归属判断不牢：路径规范化、随机编号、链接有效期这三件看着稳妥的事，一件都不会替你回答「这份文件是不是他的」。
cta_checks: 每条下载路径是不是先解码一次再规范化并落在允许目录、有没有固定编号到文件名的映射、查询是不是限定在当前身份可见的数据集上、临时链接有没有签名与用户绑定和过期校验、别人的对象是不是统一回 404。
keywords: 文件下载接口, 越权漏洞, 路径穿越, 对象级授权, 临时链接, presigned URL, 代码审查
---

# 文件下载接口的三处归属漏点：路径拼接、对象编号、临时链接，代码审查怎么查越权漏洞

先给结论：下载接口不是「按名字读一个文件」，是三次独立的归属判断连着做。路径要落在允许目录里，编号要属于当前身份可见的数据集，临时链接要绑定这个人、这个对象、这个时间。三处缺一处，登录态、参数化查询、随机编号、链接有效期这些看着稳妥的东西，一件都不会替你回答「这份文件是不是他的」。

下面用一段纯标准库脚本实跑 16 条请求 × 4 档实现，把每道判断分别挡住什么量化出来，再给能直接抄的骨架和提交前能逐条打勾的清单。数字全部由脚本自动生成，来源和边界在最后一节写清楚。

## 一、为什么下载接口特别容易只做一半

登录态只回答「你是谁」，不回答「这个文件是不是你的」。下载接口的特殊之处在于，同一个请求里可以同时出现三种对象引用：文件名、内部编号、临时链接。开发时通常只给其中一种做了处理，另外两种顺着「反正用户已经登录了」就放过去了。

- 文件名被拿去拼路径，处理的是「别跑出目录」，属于 CWE-22 的范围，不是授权。
- 编号被拿去查库，处理的是「这个身份能不能动这条记录」，属于 OWASP API1:2023 的对象级授权，也就是 CWE-639 那一类越权漏洞。
- 临时链接被当成通行证，处理的是「签发时授权过、链接本身没被改、还在有效期内」，和上面两层不是一回事。

这三层的失败方式互不重叠。路径规范化做得再干净，也挡不住有人把编号从 101 改成 201；编号查得再严，一个把别人的链接贴进地址栏的请求照样能把文件取走。所以审查时要分别点名，不能拿「我们做了路径校验」当作整条下载链路已经安全的证据。

## 二、实验怎么搭的

脚本分四层，判定与实现分开，避免自己判自己：

- **数据层**：4 份构造的用户文档（用户 A 两份、用户 B 两份），加 1 份放在允许目录之外的系统文件，用来当穿越目标；每份文档同时有顺序编号、UUID 和相对文件名三种引用。
- **请求层**：16 条请求，写死每组「正确实现应该交出哪份文档」或「必须拒绝」。6 条正常请求、3 条路径拼接类、4 条对象编号类、3 条临时链接类。
- **实现层**：V1 拼接加单遍黑名单删除，无归属校验；V2 解码一次、规范化、固定映射与已知好路径清单，仍无归属校验；V3 在 V2 上加对象归属校验，但临时链接仍被直接采信；V4 再加链接签名、用户绑定、过期校验。
- **判定层**：交出了不该交的文档算泄漏，该交的没交算误拒。结论由脚本统计，不手写；脚本还会自检坏例确实造出来了、每层效果能被逐条指认、正常请求零误拒。

实跑结果（数字由脚本生成）：

| 实现 | 泄漏 | 误拒 | 路径拼接类 | 对象编号类 | 临时链接类 |
|---|---|---|---|---|---|
| V1 拼接 + 黑名单 | 9 | 0 | 2 | 4 | 3 |
| V2 规范化 + 白名单 | 7 | 0 | 0 | 4 | 3 |
| V3 再加对象归属 | 3 | 0 | 0 | 0 | 3 |
| V4 再加链接绑定 | 0 | 0 | 0 | 0 | 0 |

四档实现在 6 条正常请求上全部交对了对象，误拒一列全 0，所以泄漏数的下降不是靠「一律拒绝」换来的。三个分组的归零顺序恰好对应三道判断各自的作用范围。

## 三、第一处：路径拼接，处理的是目录边界

最常见的写法是黑名单加拼接：

```python
ROOT = "/srv/files"

def download_v1(user, name):
    name = name.replace("../", "")            # 单遍删掉危险序列
    path = posixpath.normpath(posixpath.join(ROOT, name))
    return FILES.get(path)                    # 没有归属判断
```

`replace("../", "")` 是字符删除，不是规范化。CWE-22 的官方缓解说明专门点过这一类过滤：仅靠删除危险字符等价于不完整的黑名单，顺序删除后剩下的字符仍可能重新拼出危险序列。实验里 `.../...//etc/secret.txt` 单遍删完变成 `../etc/secret.txt`，拼上根目录后正好落到根外的系统文件；绝对路径 `/srv/etc/secret.txt` 被 `posixpath.join` 直接吞掉根目录，也落到同一个文件。V1 在路径组泄漏 2 条。

CWE-22 给的顺序是先解码并规范化到内部表示，再验证，且不要对同一输入解码两次；验证用「只接受已知好输入」的允许清单，别单靠黑名单；可接受对象集合已知时，用固定输入值到实际文件名的映射，拒绝映射外的一切输入（官方叫 Enforcement by Conversion，举的例子就是 ID 1 映射到 inbox.txt）。这一层用 Python 表达是这样：

```python
def canonical(rel):
    path = posixpath.normpath(posixpath.join(ROOT, unquote(rel)))  # 解码一次
    if posixpath.commonpath([ROOT, path]) != ROOT:
        return None
    return path
```

实验里 V2 用这个 `canonical` 加一份已知好路径清单，还把编号请求走固定映射到文件名，路径组 3 条全部拒绝（含 `..%2fetc%2fsecret.txt` 这种编码一次的穿越，解码后规范化立刻越界）；但对象编号组仍泄漏 4 条，临时链接组仍泄漏 3 条。这就是这层的边界：它保证读到的文件在允许目录里，不保证这个文件属于当前用户。

## 四、第二处：对象编号，处理的是记录归属

OWASP API Security Top 10 2023 把 API1:2023 定义为对象级授权失效：接收对象 ID 并对该对象执行操作的每个端点，都应实现对象级授权检查，校验登录用户是否有权对请求的对象执行请求的动作；官方还写得很直白，只把当前会话的用户标识与那个有问题的 ID 参数比对，并不足以解决 BOLA，那只能覆盖很小一部分情形。服务端的响应通常就足以判断请求是否成功，所以改编号这类攻击在 API 场景里门槛极低。

OWASP 的 IDOR Prevention Cheat Sheet 把成因拆成三样：对象、对象引用、缺失的对象级授权检查；并特别说明文件名、账户号、令牌、slug 都能当引用，不限于数字编号。它也点出，GUID 这类复杂标识能让猜测变得不现实，但访问控制检查仍然不可省——拿到别人 URL 时仍应拦下。OWASP Authorization Cheat Sheet 同样要求每次请求都校验权限、默认拒绝、检查放在服务端，并把「靠混淆标识代替权限控制」明确排除在推荐做法之外。

V2 的实现正是这个误区：路径干净、映射固定、编号改成 UUID 也照查，可就是没判对象归属。实验里 A 把编号改成 201、换用 B 文档的 UUID、把请求名直接写成 `uB/b1.pdf`，以及 B 反过来改编号拿 A 的文档，四条全部成功读到别人的内容。I2 那条专门说明随机编号不等于鉴权：引用不可猜，不代表持有引用的人有资格。

修法是把「先取对象再判权限」换成「在以当前身份为范围的数据集里取对象」，并把不存在与无权访问映射成同一个对外响应：

```python
def scoped_lookup(user, ref):
    # ref 只允许命中固定映射；查询条件带上归属，不做无范围查询
    doc = BY_REF.get(ref)
    if doc is None or doc["owner"] != user:
        raise NotFound()          # 与「对象不存在」同一个状态码与响应体
    return doc
```

OWASP 给的对照也是这个形态：`Project.find(params[:id])` 换成 `@current_user.projects.find(params[:id])`，或 Spring 里的 `findByIdAndOwnerId(id, currentUser().getId())`；当资源是否存在本身敏感时，把无权访问统一映射为 404。加上这层后，V3 在对象编号组归零，正常请求依然 6 条全对。

## 五、第三处：临时链接，处理的是签发与使用的闭环

对象存储或 CDN 场景下，常见做法是先签发一个带签名的临时链接，再让浏览器直接去取。这里最容易把链接本身当成鉴权结论。

AWS S3 官方文档写得很清楚：预签名 URL 使用的是生成它的那个 IAM 主体的凭据；同一个 URL 可以多次使用直到过期；用 AWS CLI 或 SDK 生成时有效期最长可设到 7 天；文档还专门列了审计一节，说明 CloudTrail 数据事件里识别的是签名者，不是后来使用链接的人，并给出示例代码注释「Before you call it, authorize the authenticated application user to access the object」，以及发行前记录「已认证的应用用户、签名会话、桶、键、操作、过期时间」的要求。

换句话说，签名回答的是「这条 URL 没被改、还在有效期内」，不回答「现在打开它的人是不是当初那位」。实验的 V3 正是这个状态：常规路径已经查了归属，但一遇到临时链接分支就采信链接里的对象编号，不查签名、不查过期、不查用户绑定。结果三条全泄漏：

| 请求 | V3 交出的对象 |
|---|---|
| B 拿 A 的链接 | A 的 101 号文档 |
| A 用过期的链接 | A 的 101 号文档 |
| 改链接里的对象编号但不重算签名 | B 的 201 号文档 |

V4 补的校验不多，关键是位置对了：签名对「用户 + 对象引用 + 过期时间」整体做 HMAC，比对用常数时间比较，再核用户绑定与过期，最后仍然回到归属判断。

```python
def verify_link(req, lk, now):
    msg = "%s|%s|%s" % (lk["user"], lk["ref"], lk["exp"])
    want = hmac.new(SIGN_KEY, msg.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, lk["sig"]):
        raise NotFound()
    if lk["user"] != req["user"] or lk["exp"] < now:
        raise NotFound()
    return BY_REF[lk["ref"]]
```

签发侧同样不能省：先完成对象级授权，再签名；签名里带上用户与对象；把发行记录落到日志里，才能把「谁签的」和「谁用的」对上。链接有效期按业务最小化，别顺手取允许的最大值。

## 六、把四层合成一段骨架

```python
def download(req, raw_name=None, ref=None, link=None, now=NOW):
    if link is not None:
        doc = verify_link(req, link, now)
    elif ref is not None:
        doc = scoped_lookup(req["user"], ref)     # 固定映射 + 归属约束
    else:
        path = canonical(raw_name)                # 解码一次 + 规范化 + 根内判定
        if path is None or path not in ALLOWED_PATHS:
            raise NotFound()
        doc = FILES[path]
    if doc["owner"] != req["user"]:
        raise NotFound()                          # 失败即关闭，统一 404
    return doc
```

顺序有讲究：规范化在最前，归属判断在最后且覆盖所有分支，链接分支不绕过归属判断。这样任何一条输入发生变化，都要重新过一遍完整链路，而不是在某个分支里靠「上游应该查过了」来推断。

再配一条负向用例，用两个账号互拿引用：

```python
def test_other_users_file_is_denied(client_a, client_b):
    doc_b = create_doc(client_b)
    assert client_a.get("/files/%s" % doc_b.id).status_code == 404
    assert doc_b.secret not in client_a.get("/files/%s" % doc_b.uuid).text
    assert client_a.get("/files/%s" % doc_b.name).status_code == 404
    assert client_a.get("/files", params={"link": link_of(client_b, doc_b)}).status_code == 404
```

断言方向是「别人的引用拿不到」，编号、UUID、文件名、临时链接四种引用各测一次。只测「自己的文件能下载」，上面三处漏点任意一处都会全绿。

## 七、代码审查清单

把上面几层压成提交前能逐条打勾的形态：

1. 外部输入参与构造路径时，是不是先解码一次再规范化，并判定结果仍在允许目录内，且没有对同一输入二次解码；
2. 有没有固定编号到文件名的映射或已知好路径清单，映射外的输入是不是一律拒绝，还是仍在拼字符串；
3. 每个按编号、UUID、文件名取对象的下载端点，查询条件里有没有带上从服务端已核验身份推出的归属约束；
4. 实际打开文件的那个路径变量，和前面校验过的变量是不是同一个，有没有在中途被请求参数覆盖；
5. 对象级授权检查是不是覆盖所有分支，包括临时链接、批量导出、后台代理下载这类「看起来不经过业务层」的路径；
6. 别人的对象与不存在的对象是不是返回同一个状态码与响应体，错误体里有没有回显别人的字段；
7. 临时链接的签名是不是覆盖用户、对象、过期时间三项，比对是不是常数时间比较，签发前有没有完成对象级授权、发行有没有留日志；
8. 有没有两个账号互换四种对象引用的负向用例，归属关系被撤销后旧链接与旧编号还会不会放行。

这几条都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。业务上「谁可以看哪份文件」仍由团队定义，机器替不了这个定义；定义本身错了，用例再全也跟着错。

## 八、边界与数据说明

本文第二到第五节的 16 条请求、4 档实现、9 / 7 / 3 / 0 的泄漏数与三个分组明细，全部来自**构造的演示实现与演示数据**，用来说明「校验发生在哪一层」造成的差异，不是任何产品或项目的实测结果，也不代表真实仓库里的缺陷比例。HMAC 密钥、固定时钟、文件路径都是演示用的，真实项目里的会话机制、对象存储签名算法、拒绝状态码要按自己的框架替换；判据可以复用，具体代码不能照抄。

还有一层边界：静态检查能从形态上点名「这里按调用方传来的引用取了文件，却没见归属约束」，尤其在校验写在中间件、读取写在下载 handler 的跨文件情形里；跑起来的负向用例给的是行为证据——这次请求真的把别人的文件交出去了没有。两者互补，不能互相替代，更替代不了专门的渗透测试。

## 溯源 / 参考

- MITRE CWE-22: Improper Limitation of a Pathname to a Restricted Directory（定义、常见后果、accept known good / canonicalization / Enforcement by Conversion、不要依赖黑名单与字符删除）
  https://cwe.mitre.org/data/definitions/22.html
- OWASP API Security Top 10 2023，API1:2023 Broken Object Level Authorization（对象 ID 的攻击面、每个端点都应做对象级授权、会话用户标识比对的局限、How To Prevent）
  https://owasp.org/API-Security/editions/2023/en/0xa1-broken-object-level-authorization/
- OWASP Insecure Direct Object Reference Prevention Cheat Sheet（IDOR 三要素、标识符复杂度仍须访问控制、scoped lookup、统一 404 与负向测试）
  https://cheatsheetseries.owasp.org/cheatsheets/Insecure_Direct_Object_Reference_Prevention_Cheat_Sheet.html
- OWASP Authorization Cheat Sheet：Deny by Default / Validate the Permissions on Every Request / Ensure Lookup IDs are Not Accessible Even When Guessed / Verify that Authorization Checks are Performed in the Right Location
  https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html
- AWS S3 User Guide, Download and upload objects with presigned URLs（签名者凭据、可多次使用到过期、最长 7 天、审计识别的是签名者、签发前授权与发行记录）
  https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html
- 本文第二至第五节全部数字由随稿脚本 `articles/out/download_authz_probe.py` 生成：Python 标准库构造数据层、请求层、实现层与独立判定层，先自检坏例确实泄漏、逐层翻转可指认、正常请求零误拒，再统计结论；不联网、不启服务、不读外部文件，数据为演示构造，非任何项目实测。

## 把清单固定下来

靠人记住每个下载接口都要连过三道归属判断不牢：路径规范化、随机编号、链接有效期这三件看着稳妥的事，一件都不会替你回答「这份文件是不是他的」。

能机械判的那几项，交给每次都跑的检查更靠谱。每条下载路径是不是先解码一次再规范化并落在允许目录、有没有固定编号到文件名的映射、查询是不是限定在当前身份可见的数据集上、临时链接有没有签名与用户绑定和过期校验、别人的对象是不是统一回 404。
这些都是形态，从代码结构里读得出来，写代码当天就能被点名，不用等出事。

煋鉴做的就是这件事：7 大规则引擎把能从代码结构里读出来的形态逐条跑一遍。[代码贴进 /try 页面](https://xinpect.xingwangzhineng.com/try?utm_source=blog&utm_medium=article&utm_campaign=file-download-three-ownership-gaps)，不用登录，扫完直接出报告，按行号写清楚哪一行缺了什么。
业务上「谁允许看谁的数据」还得团队自己定义，机器替不了这个判断。
