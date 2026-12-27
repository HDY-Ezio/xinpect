"""Xinpect - 日志/错误上报脱敏。

为什么单独一个模块：脱敏只有一份实现，才不会被「顺手加的第二个拼装处」
绕过去。error_logs 里目前真实存在的内容包括：表单里的 password / 密码确认、
支付回调里的 token / 签名、发票申请里的 tax_number、邀请/账号邮箱。
这些东西进了日志表就等于永久落盘，谁有读权限谁能看，而且会随备份一起扩散。

策略（宁可多数、不可漏数）：
  * 键名命中敏感词 → 值整体替换为 ***；
  * 自由文本里形如 password=xxx / "token": "xxx" / 邮箱 → 就地脱敏；
  * 身份证/税号这类纯数字长串 → 保留前 3 后 2。
"""
import json
import re

MASK = '***'

# 键名命中即整体打码。大小写不敏感，允许 - 和 _ 混用。
_SENSITIVE_KEY_RE = re.compile(
    r'(password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|'
    r'private[_-]?key|credential|session|cookie|authorization|auth|'
    r'tax[_-]?number|tax[_-]?no|id[_-]?card|id[_-]?number|'
    r'card[_-]?no|bank[_-]?account|phone|mobile)',
    re.I,
)

# 自由文本里的 key=value / key: value
_KV_RE = re.compile(
    r'(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|apikey|'
    r'access[_-]?key|private[_-]?key|credential|authorization|'
    r'tax[_-]?number|tax[_-]?no|id[_-]?card)\b'
    r'(\s*[=:]\s*)'
    r'([^\s,&;}\)"\']+)'
)

_EMAIL_RE = re.compile(
    r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}'
)

# 15/18 位身份证、12 位以上纯数字（税号/银行卡/手机号）
_LONG_DIGITS_RE = re.compile(r'(?<!\d)(\d{3})\d{5,14}(\d{2})(?!\d)')

# 允许原样保留的邮箱（系统地址，脱敏后反而查不出问题）
_EMAIL_KEEP_DOMAINS = ('xinpect.com', 'localhost')


def mask_email(email):
    """a***@example.com 形式：保留首字符与域名，够定位、不够识别。"""
    try:
        local, _, domain = email.partition('@')
    except AttributeError:
        return MASK
    if not domain:
        return MASK
    if any(domain.lower().endswith(d) for d in _EMAIL_KEEP_DOMAINS):
        return email
    return '%s%s@%s' % (local[:1], MASK, domain)


def redact_text(text, max_len=4000):
    """对自由文本脱敏（异常消息、堆栈、URL query）。"""
    if not text:
        return text
    s = str(text)
    s = _KV_RE.sub(lambda m: m.group(1) + m.group(2) + MASK, s)
    s = _EMAIL_RE.sub(lambda m: mask_email(m.group(0)), s)
    s = _LONG_DIGITS_RE.sub(lambda m: m.group(1) + '****' + m.group(2), s)
    if max_len and len(s) > max_len:
        s = s[:max_len] + '…(truncated)'
    return s


def redact_obj(obj, depth=0):
    """递归脱敏 JSON 结构（请求参数里嵌套的 dict/list）。"""
    if depth > 6:
        return MASK
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k):
                out[k] = MASK
            else:
                out[k] = redact_obj(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v, depth + 1) for v in obj[:200]]
    if isinstance(obj, str):
        return redact_text(obj, 1000)
    return obj


def redact_json(payload, max_len=4000):
    """把请求参数（dict / 原始 body）序列化为脱敏后的 JSON 字符串。"""
    try:
        dumped = json.dumps(redact_obj(payload), ensure_ascii=False)
    except (TypeError, ValueError):
        dumped = redact_text(str(payload), max_len)
    if len(dumped) > max_len:
        dumped = dumped[:max_len] + '…(truncated)'
    return dumped
