# 结果上传 HMAC 签名方案（v1，待实施）

状态：**方案稿，未写代码**。本文只定义协议、兼容策略与验收口径，不改变
`/api/v1/results/upload` 当前行为。实施时按第 9 节分阶段，任何阶段都可单独回滚。

涉及代码：

- 接收端：[modules/api.py](../modules/api.py) `api_upload_results()`（当前只有 `X-API-Key` + 服务端复算）
- 客户端：[scripts/xinpect-upload.py](../scripts/xinpect-upload.py)
- 审计：[modules/audit.py](../modules/audit.py) `audit_logs`

---

## 1. 要解决什么

当前上传接口已经做了三件事：API Key 鉴权、入口限流、服务端复算评分。仍然缺的是：

| 缺口 | 现状 | 后果 |
|---|---|---|
| 请求体完整性 | 只有 Bearer Key | 拿到 Key 的人可以随意改 `results`；传输层之外没有第二道校验 |
| 重放 | 同一份合法请求可无限重发 | 重复写 scans、污染看板统计、绕过「每次上传都算一次调用」的直觉 |
| 客户端身份绑定 | 只有 Key 前缀 | 同一个 Key 被多个脚本共用时，审计分不清是谁发的 |
| 失败留痕 | 拒绝请求只进应用日志 | 查不到「谁在什么时候拿错 Key / 改过 body」 |

HMAC 不能解决「Key 泄露后攻击者照样能签」——它证明的是**持有 Key 的人确实
对这段字节签过名**，配合时间戳和 nonce 解决重放、配合审计解决追溯。不要把
它宣传成「Key 泄露也不怕」。

## 2. 威胁模型

| 角色 | 能力 | 本方案是否覆盖 |
|---|---|---|
| 网络中间人 | 改 body / 重放请求 | 覆盖（TLS 之内再加一层完整性；重放由 timestamp + nonce 拦） |
| 持有合法 Key 的脚本 | 正常签名、伪造任意 results | 不覆盖「伪造」；覆盖「同一请求重放」和「行为可追溯」 |
| Key 泄露后的攻击者 | 可签名 | 不覆盖；靠 Key 吊销 / 轮换，签名不替代密钥管理 |
| 误配置客户端 | 不发签名 / 时钟错 / body 序列化不一致 | 通过 optional 模式平滑迁移，明确错误码 |

## 3. 协议 v1

### 3.1 请求头

| Header | 必填 | 示例 | 说明 |
|---|---|---|---|
| `X-API-Key` | 是 | `xk_xxx` | 保持现状，用于查 Key 与用户 |
| `X-Xinpect-Timestamp` | 是 | `1798425732` | Unix 秒；服务端允许 ±300s |
| `X-Xinpect-Nonce` | 是 | `p8Qm...` | 16–32 字节 URL-safe 随机串，同一 Key 在 TTL 内只能用一次 |
| `X-Xinpect-Signature` | 是 | `v1=ab12...` | `v1=` + 小写 hex HMAC-SHA256 |
| `X-Xinpect-Key-Id` | 否 | `7001` | `api_keys.id`，只用于审计对账；不参与签名，服务端仍以 `X-API-Key` 查库 |

### 3.2 签名密钥

v1 不新增数据库列，直接用 API Key 做域分离派生：

```text
K = HMAC-SHA256(key = API_KEY 的 UTF-8 字节, msg = "xinpect-upload-sign-v1")
```

这样客户端不需要额外保存第二个秘密，服务端也不需要存明文签名密钥。代价是
Key 泄露后签名同样可伪造——这正是第 1 节说明的边界。

> 如果要做到「签名密钥与 API Key 分离、可单独轮换」，走 v2：`api_keys` 增加
> `upload_secret_enc`，用环境变量 `XINPECT_UPLOAD_SECRET_MASTER_KEY` 做信封加密，
> 创建 Key 时一次性下发。v1 先不上，避免在还没有客户端版本基线时增加分发成本。

### 3.3 规范请求串

对**原始请求体字节**（HTTP 传输解码后的 body，不是重新 `json.dumps` 的结果）
计算 SHA-256，然后按以下顺序用 `\n` 连接，**末尾不加换行**：

```text
v1
POST
/api/v1/results/upload
<timestamp>
<nonce>
<sha256_hex(body)>
```

- 方法大写；路径固定为 `/api/v1/results/upload`，不含域名、不含 query。
- 如果未来加 query 参数，必须另立 `v2`，不能悄悄改 v1 的规范串。
- `sha256_hex` 为小写十六进制。
- 签名：`hex(HMAC-SHA256(K, canonical))`，比较时用 `hmac.compare_digest`。

### 3.4 服务端校验顺序

1. 入口限流（现有 `_check_rate_limit`，保持最先）。
2. `X-API-Key` 查库；无效直接 401，不进入签名校验（避免给无效 Key 做 HMAC 计算）。
3. 读取并缓存原始 body（`request.get_data(cache=True)`），再做大小检查。
4. 校验四个签名头存在且格式正确。
5. `abs(now - timestamp) <= 300`，否则 `401 signature_expired`。
6. nonce 未被该 Key 使用过：插入 `audit_logs` / nonce 记录时靠唯一约束判重，
   冲突即 `409 replay_detected`。
7. 计算规范串与 HMAC，`compare_digest` 不一致 → `401 signature_invalid`。
8. 通过后才解析 JSON、做 schema 校验、服务端复算、落库。
9. 无论通过或拒绝，都写一条 `audit_logs`，`result` 为 `ok/rejected`，
   `detail.signature_status` 为 `valid/invalid/absent/expired/replay`。

签名校验必须在 `request.get_json()` 之前完成，且只能对原始字节做哈希；先
`get_json` 再 `json.dumps` 会因键顺序、空格、Unicode 转义差异导致误判。

### 3.5 错误码

| HTTP | `code` | 含义 |
|---|---|---|
| 401 | `invalid_api_key` | Key 无效/停用（保持现状） |
| 401 | `signature_required` | required 模式下没带签名头 |
| 401 | `signature_invalid` | 签名不匹配；不返回期望值 |
| 401 | `signature_expired` | 时间戳超出 ±300s |
| 409 | `replay_detected` | 同 Key 的 nonce 已用过 |
| 413 | `payload_too_large` | 保持现状 |
| 400 | `bad_request` | JSON/schema 错误（保持现状） |

## 4. nonce 与时钟

- nonce TTL = 600s（时间戳窗口 300s 的两倍，覆盖边界）。
- 存储：优先在 `audit_logs` 上做唯一约束，例如
  `UNIQUE(event, actor_id, nonce) WHERE nonce IS NOT NULL`；实现时也可单独建
  `upload_nonces(key_id, nonce, expires_at, PRIMARY KEY(key_id, nonce))`，
  由调度器每 10 分钟清理过期行。两者选一，不双写。
- SQLite 单进程/多 worker 下都靠唯一索引保证原子性，不需要 Redis。
- 时钟：客户端与服务端都必须有 NTP；偏移超过 300s 时返回 `signature_expired`，
  错误文案提示「请校准系统时间」，不要把服务器时间戳回给客户端。

## 5. 客户端改造（scripts/xinpect-upload.py）

关键点：**一次序列化、签名和发送用同一份字节**。

```python
body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
ts = str(int(time.time()))
nonce = secrets.token_urlsafe(24)
canonical = "\n".join([
    "v1", "POST", "/api/v1/results/upload", ts, nonce,
    hashlib.sha256(body).hexdigest(),
])
signing_key = hmac.new(api_key.encode(), b"xinpect-upload-sign-v1", hashlib.sha256).digest()
signature = hmac.new(signing_key, canonical.encode(), hashlib.sha256).hexdigest()

requests.post(url, data=body, headers={
    "Content-Type": "application/json",
    "X-API-Key": api_key,
    "X-Xinpect-Timestamp": ts,
    "X-Xinpect-Nonce": nonce,
    "X-Xinpect-Signature": "v1=" + signature,
}, timeout=30)
```

不要用 `requests.post(json=payload)`：库内部再序列化一次，字节可能和签名时不同
（尤其 `ensure_ascii`、分隔符、浮点格式）。

## 6. 审计落点

上传审计写 `audit_logs`，不再往 `results.upload_meta` 里扩字段：

| 字段 | 值 |
|---|---|
| `event` | `scan_result_upload` |
| `actor_type` | `api_key` |
| `actor_id` | `user_id` |
| `target_type` / `target_id` | `scan` / `scan_id` |
| `result` | `ok` / `rejected` |
| `detail.api_key_id` | `api_keys.id` |
| `detail.signature_status` | `valid/invalid/absent/expired/replay` |
| `detail.nonce` / `detail.request_sha256` | 便于重放对账 |
| `detail.client_score/server_score` | 保留客户端自报与服务端复算的差异证据 |

`results.upload_meta` 现有字段保留一个版本周期，报告页兼容后再删；审计查询
一律走 `audit_logs`，不再解析业务结果 JSON。

## 7. 灰度与兼容

用 `XINPECT_UPLOAD_SIGNATURE_MODE` 控制，默认 `off`：

| 模式 | 行为 |
|---|---|
| `off` | 保持现状；即使带签名头也不校验（只记 `absent` 审计） |
| `optional` | 带了签名就校验，错了拒绝；没带仍接受，审计记 `absent` |
| `required` | 没带签名直接 401 `signature_required` |

建议顺序：

1. 先上 `optional` + 客户端签名，观察一周 `signature_status` 分布；
2. 新创建的 Key 默认 `required`（`api_keys.upload_signing_required` 默认 0，创建时写 1）；
3. 老 Key 发通知后统一切 `required`；
4. 保留 `off` 作为紧急回滚开关，不删代码。

## 8. 测试计划（实施时随代码提交）

- 规范串固定向量：给定 body/timestamp/nonce/key，签名 hex 必须稳定。
- body 改一个字节 → `signature_invalid`。
- 时间戳 ±301s → `signature_expired`；±299s 通过。
- 同 Key 同 nonce 第二次 → `replay_detected`；不同 Key 同 nonce 可过。
- 无签名头：`off/optional` 接受、`required` 拒绝。
- 签名通过但 JSON schema 非法 → 仍走 400，且审计记 `rejected`。
- CLI 端到端：真实 `requests` 发出，服务端校验通过；断言发送字节 == 签名字节。
- 日志/响应里不出现签名密钥、完整 API Key、期望签名。
- 审计行字段完整，`audit_logs` 不因业务回滚丢记录。

## 9. 实施清单

1. `modules/api.py`：抽 `_read_raw_body()`、`_verify_upload_signature()`，在 JSON 解析前调用。
2. `modules/audit.py`：`audit_logs` 增加 `nonce`、`signature_status`（或单独 nonce 表），加唯一索引。
3. `modules/db.py`：如需 `api_keys.upload_signing_required`，走幂等补列迁移。
4. `scripts/xinpect-upload.py`：按第 5 节改造，`--no-sign` 仅用于本地调试。
5. 测试：新增 `tests/test_upload_hmac.py`；既有 `test_security_hardening_batch.py` 的上传用例在 `off` 模式下必须继续全绿。
6. 文档：上线说明写清 `XINPECT_UPLOAD_SIGNATURE_MODE` 与客户端最低版本。

## 10. 待确认

- 是否接受 v1 用 API Key 派生签名密钥（不新增秘钥分发），还是直接做 v2 独立密钥。
- 生产与客户端机器的时钟同步现状；若无法保证 ±300s，需要放宽到 ±600s 并评估重放窗口。
- 老客户端版本分布：`required` 切换前需要拿到 CLI/插件的最低版本基线。
- nonce 存储选 `audit_logs` 唯一索引还是独立 `upload_nonces` 表（取决于审计保留期）。
