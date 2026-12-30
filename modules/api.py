"""Xinpect - Scan API with Member Credits System

Provides /api/v1/scan endpoint with API Key authentication + credits deduction.
Supports:
- Boss key (user_id=15): unlimited, no credits deducted
- Member keys: daily free scan + credits deduction
- Credits warning levels in response
"""
import gc
import hashlib
import json
import os
import re as _re
import secrets
import threading
import time
from datetime import datetime
from collections import defaultdict
from flask import Blueprint, request, jsonify, session

from .constants import (
    app, logger,
    ALL_BRAIN_IDS, FREE_BRAIN_IDS, brain_label,
    HTTP_OK, HTTP_BAD_REQUEST, HTTP_UNAUTHORIZED, HTTP_FORBIDDEN,
    HTTP_NOT_FOUND, HTTP_INTERNAL_ERROR, HTTP_PAYMENT_REQUIRED,
    HTTP_ENTITY_TOO_LARGE,
    SCAN_MAX_FILES, SCAN_MAX_BYTES, SCAN_MAX_LINES,
)
from .db import get_db, init_db, is_admin_user
from .audit import record_audit
from .helpers import total_elapsed_seconds
from .scanner import call_scanner, ScanEngineError, compute_chunk_budget
from . import scan_chunks as _scan_chunks
from . import scan_cache as _scan_cache
from . import findings
from .scoring import (
    calculate_score, calculate_building_block_scores, calculate_tier_scores,
    score_to_grade, grade_of, severity_label,
    get_user_credits, consume_credits, calculate_scan_cost, grant_credits,
    get_credit_pools, compute_risk_profile,
)
from .fix_roadmap import build_fix_roadmap, PRIORITY_MAP

api_bp = Blueprint('api', __name__)

# 会员/积分不足时给客户看的升级地址。
# 必须是真实路由 `/dashboard/recharge`——历史上这里写的是 `/dashboard?recharge`，
# 那个 query 参数全站无人处理，客户点进去只是空白首页，等于把最后一步堵死。
# tests/test_upgrade_url_is_reachable.py 钉住这条。
UPGRADE_URL = '/dashboard/recharge'

# 上传来源白名单：只允许已知客户端打标，未知一律按 cli 记账，
# 避免任意字符串写进 scans.source 之后按来源统计全乱。
UPLOAD_SOURCE_WHITELIST = ('cli', 'ci', 'plugin', 'webhook')

# ============================================================
# Rate Limiter（进程内滑动窗口，重启归零）
# ============================================================
# 2026-12-27：这里原来只有定义、没有任何调用点——限流是死代码，API Key
# 被拿到就能无限刷。现在两条通道（/api/v1/scan、/api/v1/results/upload）
# 都在入口调用它，超限返回 429 + Retry-After。
# 计数键用 key 的 sha256 前 16 位（不在内存里留明文密钥）；
# 拿不到 key 时按 IP 兜底。窗口/阈值可用环境变量调，默认 10 次/分钟。
_rate_limit_store = defaultdict(list)
_rate_limit_lock = threading.Lock()
RATE_LIMIT_WINDOW = int(os.environ.get('API_RATE_LIMIT_WINDOW', '60') or 60)
RATE_LIMIT_MAX = int(os.environ.get('API_RATE_LIMIT_MAX', '10') or 10)


def _rate_limit_subject(api_key=None):
    """限流键：优先 key 指纹，其次客户端 IP。"""
    if api_key:
        return 'k:' + hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:16]
    try:
        from .login_guard import client_ip
        return 'ip:' + (client_ip() or 'unknown')
    except Exception:
        return 'ip:' + (request.remote_addr or 'unknown')


def _check_rate_limit(subject):
    """滑动窗口。返回 (allowed, remaining, retry_after)。"""
    now = time.time()
    with _rate_limit_lock:
        hits = [t for t in _rate_limit_store[subject]
                if now - t < RATE_LIMIT_WINDOW]
        if len(hits) >= RATE_LIMIT_MAX:
            _rate_limit_store[subject] = hits
            retry = max(1, int(RATE_LIMIT_WINDOW - (now - hits[0])) + 1)
            return False, 0, retry
        hits.append(now)
        _rate_limit_store[subject] = hits
        return True, max(0, RATE_LIMIT_MAX - len(hits)), 0


def _rate_limited_response(retry_after):
    resp = jsonify({
        'error': '请求过于频繁，请稍后再试',
        'code': 'rate_limited',
        'retry_after': retry_after,
        'limit_per_window': RATE_LIMIT_MAX,
        'window_seconds': RATE_LIMIT_WINDOW,
    })
    resp.headers['Retry-After'] = str(retry_after)
    return resp, 429


# ============================================================
# API Key Generation & Validation
# ============================================================
def generate_api_key():
    """Generate API key in format: xk_ + 32 random hex chars"""
    return 'xk_' + secrets.token_hex(16)


def validate_api_key(api_key):
    """
    Validate API key and return user info dict.
    Returns None if key is invalid or inactive.
    """
    if not api_key or not api_key.startswith('xk_'):
        return None
    db = get_db()
    row = db.execute(
        'SELECT ak.*, u.email, u.is_vip FROM api_keys ak '
        'JOIN users u ON ak.user_id = u.id '
        'WHERE ak.api_key = ? AND ak.is_active = 1',
        (api_key,)
    ).fetchone()
    if row:
        return dict(row)
    return None


def _get_credits_warning(credits_remaining):
    """Generate warning message based on credits level."""
    if credits_remaining > 100:
        return None
    elif credits_remaining >= 50:
        return "积分余额不足100，建议充值"
    elif credits_remaining >= 10:
        return "积分余额不足50，请尽快充值"
    else:
        return "积分即将耗尽，请立即充值"


def _update_key_usage(db, key_id):
    """Update API key usage stats."""
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    db.execute(
        'UPDATE api_keys SET last_used = ?, usage_count = COALESCE(usage_count, 0) + 1 WHERE id = ?',
        (now, key_id)
    )


# ============================================================
# api_scan 拆分：参数验证
# ============================================================
def _validate_api_scan_request():
    """验证 API Key、VIP 状态、请求体。
    返回 (user_info, code_files, language, error_response) 四元组。
    error_response 非 None 表示验证失败，应直接返回。
    """
    api_key = request.headers.get('X-API-Key', '').strip()
    if not api_key:
        return None, None, None, (
            jsonify({'error': 'Missing X-API-Key header'}), HTTP_UNAUTHORIZED
        )

    user_info = validate_api_key(api_key)
    if not user_info:
        return None, None, None, (
            jsonify({'error': 'Invalid or inactive API key'}), HTTP_FORBIDDEN
        )

    if not user_info.get('is_vip'):
        return None, None, None, (
            jsonify({
                'error': 'API扫描功能仅对会员开放，请先开通会员',
                'upgrade_url': UPGRADE_URL,
            }), HTTP_PAYMENT_REQUIRED
        )

    if not request.is_json:
        return None, None, None, (
            jsonify({'error': 'Content-Type must be application/json'}), HTTP_BAD_REQUEST
        )

    data = request.get_json(silent=True)
    if not data:
        return None, None, None, (
            jsonify({'error': 'Invalid JSON body'}), HTTP_BAD_REQUEST
        )

    code_files = data.get('code_files', {})
    language = data.get('language', 'auto')

    if not code_files:
        return None, None, None, (
            jsonify({'error': 'code_files is required and cannot be empty'}),
            HTTP_BAD_REQUEST
        )

    if not isinstance(code_files, dict):
        return None, None, None, (
            jsonify({'error': 'code_files must be a JSON object (dict), e.g. {"main.py": "code here"}'}),
            HTTP_BAD_REQUEST
        )

    return user_info, code_files, language, None


# ============================================================
# api_scan 拆分：积分处理
# ============================================================
def _new_api_scan_id(user_id):
    """API 扫描 id：必须在扣费前生成，供流水 ref_id / 扫描行 / 退款共用。"""
    import uuid as _uuid
    return 'api_scan_%d_%s_%d' % (int(time.time() * 1000),
                                  _uuid.uuid4().hex[:8], user_id or 0)


def _process_api_credits(user_id, scan_cost, scan_id=None):
    """检查并扣除积分。
    返回 (credits_used, error_response)。
    error_response 非 None 表示积分不足或扣减失败。
    """
    # 空文件或免费扫描，scan_cost=0，跳过扣费
    if scan_cost == 0:
        return 0, None
    
    current_credits = get_user_credits(user_id)
    if current_credits < scan_cost:
        return 0, (
            jsonify({
                'error': '积分不足，请充值后重试',
                'credits_required': scan_cost,
                'credits_remaining': current_credits,
                'upgrade_url': UPGRADE_URL,
            }), HTTP_PAYMENT_REQUIRED
        )

    success = consume_credits(
        user_id, scan_cost,
        ref_type='api_scan',
        ref_id=str(scan_id) if scan_id else None,
        remark=f'API扫描: 积分扣减'
    )
    if not success:
        return 0, (
            jsonify({'error': '积分扣除失败'}), HTTP_INTERNAL_ERROR
        )

    return scan_cost, None


# ============================================================
# api_scan 拆分：结果格式化
# ============================================================
def _count_severity(issues):
    """统计各级别问题数量"""
    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0, "info": 0}
    _alias = {
        "suspicious": "high",
        "correctness": "medium",
        "restriction": "medium",
        "warning": "medium",
        "style": "low",
        "minor": "low",
    }
    for issue in issues:
        sev = issue.get("severity", "low")
        sev = _alias.get(sev, sev)
        if sev in counts:
            counts[sev] += 1
        else:
            counts["low"] += 1
    return counts

def _format_api_issues(issues):
    """格式化 issues 为 API 响应格式"""
    return [
        {
            'check_id': issue.get('rule_id', ''),
            'severity': issue.get('severity', 'medium'),
            'file': issue.get('file', ''),
            'line': issue.get('line', 0),
            'message': issue.get('description', ''),
            'suggestion': issue.get('suggestion', ''),
            'brain_id': issue.get('brain_id', ''),
            'brain_name': brain_label(issue.get('brain_id', '')),
            'title': issue.get('title', ''),
            'priority': PRIORITY_MAP.get(issue.get('severity', 'info'), 'P3'),
        }
        for issue in issues
    ]


def _build_credits_detail(user_id):
    """构建积分池详情"""
    credit_pools_info = get_credit_pools(user_id)
    return {
        'total_balance': credit_pools_info['total_balance'],
        'subscription_balance': credit_pools_info['subscription_balance'],
        'pack_balance': credit_pools_info['pack_balance'],
        'subscription_refresh_at': credit_pools_info.get('subscription_refresh_at'),
        'pack_expire_at': credit_pools_info.get('pack_nearest_expire_at'),
    }


def _build_scan_response(scan_ctx):
    """构建完整的 API 响应字典。scan_ctx: dict"""
    issues = scan_ctx['issues']
    result = scan_ctx['result']
    code_files = scan_ctx['code_files']
    total_lines = scan_ctx['total_lines']
    scan_cost = scan_ctx['scan_cost']
    user_id = scan_ctx['user_id']
    language = scan_ctx['language']

    score = calculate_score(issues, ALL_BRAIN_IDS)
    grade = score_to_grade(score)
    _scan_result = scan_ctx.get('result') or {}
    bb_scores = calculate_building_block_scores(
        issues,
        file_count=len(code_files),
        style_issues=_scan_result.get('style_issues') or [],
        engines=_scan_result.get('engines'),
    )

    warning = None
    if total_lines < 10:
        warning = f"样本过小（有效代码 {total_lines} 行），结果仅供参考"

    credits_remaining = get_user_credits(user_id)
    credits_warning = _get_credits_warning(credits_remaining)
    if credits_remaining < 50:
        credits_warning = "积分余额不足50，建议充值积分包"

    # 结果可信度三件套（2026-12-27）：全部是新增字段，旧字段一个不动。
    #   risk_profile  规模归一化的风险画像（与 score/grade 并存）
    #   grouping      去重聚合视图（grouped / raw 两种看法）
    #   incremental   基线增量（未请求基线时为 None）
    _aggregate = findings.aggregate(issues)
    # 口径标注（2026-12-28）：grouping 的 total/unique 是「引擎原始条目」的口径，
    # 与报告页的「可见条目」（剔除复核未采纳后）不是同一个分母。带上 scope 与
    # 各层计数，客户端就不必猜 3482 / 1461 / 1443 谁对谁。
    from .report_verdict import is_review_excluded as _is_review_excluded
    _visible_total = sum(1 for i in issues
                         if isinstance(i, dict) and not _is_review_excluded(i))
    _raw_items = _format_api_issues(issues)
    _grouped = [
        {
            'group_key': g['key'],
            'rule_id': g['rule_id'],
            'title': g['title'],
            'severity': g['severity'],
            'count': g['count'],
            'file_count': g['file_count'],
            'files': g['files'][:10],
            'fingerprints': g['fingerprints'][:50],
        }
        for g in _aggregate['groups_by_root_cause']
    ]
    _top = []
    for item in _aggregate['top']:
        _brief = _format_api_issues([item])
        if _brief:
            _brief[0]['fingerprint'] = item.get('_fingerprint') or ''
            _brief[0]['occurrences'] = int(item.get('occurrences', 1) or 1)
            _top.append(_brief[0])

    return {
        'score': score,
        'grade': grade,
        'total_issues': len(issues),
        'severity_counts': _count_severity(issues),
        'building_block_scores': bb_scores,
        'issues': _raw_items,
        'file_count': len(code_files),
        'language': language,
        'scan_mode': 'full',
        'scan_time': result.get('scan_time', 0),
        'version': result.get('version', ''),
        # 文件级缓存统计：hit_files 命中的文件数，scanned_files 真正送检的文件数
        # （整包缓存命中走的不是这里，响应里的 cached=true 才是那一层）
        'file_cache': result.get('file_cache'),
        'total_lines': total_lines,
        'warning': warning,
        'credits_used': scan_cost,
        'credits_remaining': credits_remaining,
        'credits_warning': credits_warning,
        'credits_detail': _build_credits_detail(user_id),
        'fix_roadmap': build_fix_roadmap(issues),
        'risk_profile': compute_risk_profile(issues, total_lines, len(code_files)),
        'grouping': {
            # scope=raw：total/unique 都按引擎原始条目算（含复核未采纳）。
            # visible_total 是剔除复核未采纳后的条数（报告页「可见」口径），
            # 两者不是一个分母，客户端必须按 scope 取数，不能混算。
            'scope': 'raw',
            'total': _aggregate['total'],
            'visible_total': _visible_total,
            'excluded_total': max(0, _aggregate['total'] - _visible_total),
            'unique': _aggregate['unique'],
            'dedupe_key': 'fingerprint(file,line,rule,normalized_title,normalized_description)',
            'duplicates': _aggregate['duplicates'],
            'mode_default': 'raw',
            'grouped': _grouped,
            'top': _top,
        },
        'incremental': scan_ctx.get('incremental'),
        'tier_scores': calculate_tier_scores(
            issues, available_brain_ids=ALL_BRAIN_IDS, is_vip=True,
            engines=result.get('engines') or None,
            unsupported=len(result.get('unsupported_files') or []),
            trimmed=len(result.get('trimmed_files') or []),
        ),
    }, score


# ============================================================
# api_scan 拆分：保存扫描历史
# ============================================================
def _save_api_scan_history(db, scan_ctx, score, grade):
    """保存 API 扫描历史到数据库"""
    try:
        import uuid as _uuid
        user_id = scan_ctx['user_id']
        code_files = scan_ctx['code_files']
        file_names = list(code_files.keys())
        title = (
            f"{file_names[0]} 等 {len(file_names)} 个文件"
            if len(file_names) > 1 else file_names[0]
        )
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # scan_id 由调用方给定（退款 ref_id 与历史记录共用一个 id），缺省才生成
        scan_id = scan_ctx.get('scan_id') or _uuid.uuid4().hex
        scan_ctx['scan_id'] = scan_id
        _cols = ["scan_id", "user_id", "title", "file_count", "files_meta",
                 "results", "score", "grade", "issue_count", "language",
                 "created_at", "credits_spent", "total_lines", "scan_mode",
                 "source", "scan_status", "content_hash", "duration_seconds",
                 "is_replay"]
        _vals = [scan_id, user_id, title, len(code_files),
                 json.dumps(file_names, ensure_ascii=False),
                 json.dumps(scan_ctx['result'], ensure_ascii=False),
                 score, grade,
                 len(scan_ctx['result'].get('issues', [])),
                 scan_ctx['language'], now,
                 scan_ctx['scan_cost'], scan_ctx['total_lines'],
                 'full', "api", "completed", scan_ctx.get('content_hash'),
                 round(float(scan_ctx.get('duration_seconds') or 0), 2),
                 1 if scan_ctx.get('is_replay') else 0]
        # 老库没跑完迁移时也要能落历史：缓存版本列存在才写
        if 'cache_version' in _scan_columns(db):
            _cols.append('cache_version')
            _vals.append(scan_ctx.get('cache_version'))
        db.execute(
            "INSERT INTO scans (%s) VALUES (%s)"
            % (", ".join(_cols), ", ".join(["?"] * len(_vals))), tuple(_vals))
        db.commit()
    except Exception as e:
        logger.exception(f"Failed to save API scan history: {e}")
    return scan_ctx.get('scan_id')


# ============================================================
# API Scan Endpoint（入口）
# ============================================================
@api_bp.route('/api/v1/scan', methods=['GET'])
def api_scan_info():
    """GET请求返回API说明，防止405噪音"""
    return jsonify({
        "endpoint": "/api/v1/scan",
        "method": "POST",
        "description": "煋鉴代码扫描API",
        "auth": "需要API Key (Header: X-API-Key)",
        "docs": "/api-docs"
    })


# ============================================================
# 同内容缓存（2026-10-23 幂等 → 2026-12-30 第一阶段提速改为真缓存）
#   命中要件：同用户 + 同内容指纹 + 同 cache_version + 已完成。
#   命中即回结果：不重算、不扣费、不 sleep（缓存不是一次扫描，没有算力成本）。
#   在途同内容仍走幂等短路：不重复入队、不重复扣费。
# ============================================================
def _scan_fingerprint(code_files, language):
    """内容指纹：语言 + 排序后的 (文件名, 内容MD5) 列表"""
    import hashlib
    h = hashlib.md5()
    h.update(str(language).encode("utf-8", "ignore"))
    for name in sorted(code_files.keys()):
        content = code_files[name]
        if not isinstance(content, str):
            content = ""
        h.update(b"\x00")
        h.update(str(name).encode("utf-8", "ignore"))
        h.update(b"\x00")
        h.update(hashlib.md5(content.encode("utf-8", "ignore")).hexdigest().encode())
    return h.hexdigest()


def _find_cached_scan(db, user_id, content_hash, cache_version):
    """24h 内同用户、同内容、同版本的已完成扫描（整包缓存的数据来源）。

    created_at 存的是本地时间(UTC+8)，故先 +8h 再 -1day 与旧口径保持一致。
    cache_version 为 NULL 的历史扫描不参与命中：旧规则跑出来的结论不能
    冒充新规则的结论。
    """
    if not content_hash or not cache_version:
        return None
    try:
        return db.execute(
            "SELECT scan_id, results, total_lines, file_count, files_meta, "
            "language, scan_status, created_at, score, grade, "
            "COALESCE(duration_seconds, 0) "
            "FROM scans WHERE user_id=? AND content_hash=? "
            "AND scan_status='completed' AND cache_version=? "
            "AND created_at > datetime('now','+8 hours','-1 day') "
            "ORDER BY created_at DESC LIMIT 1",
            (user_id, content_hash, cache_version)
        ).fetchone()
    except Exception as e:
        # 缓存只是加速：查不到/查不了就老实重扫，绝不拿半个结果顶上
        logger.warning("整包缓存查找失败，按未命中处理: %s", e)
        return None


def _find_inflight_scan(db, user_id, content_hash):
    """同用户同内容正在排队/执行的扫描（幂等短路，避免重复入队与重复扣费）。"""
    try:
        return db.execute(
            "SELECT scan_id FROM scans WHERE user_id=? AND content_hash=? "
            "AND scan_status IN ('pending','queued') "
            "AND created_at > datetime('now','+8 hours','-2 hours') "
            "ORDER BY created_at DESC LIMIT 1",
            (user_id, content_hash)).fetchone()
    except Exception as e:
        logger.warning("在途幂等查找失败: %s", e)
        return None


def _force_rescan_requested(body=None):
    """是否显式要求重新检测（跳过整包缓存）。body 字段或 query 参数均可。"""
    raw = body.get('force_rescan') if isinstance(body, dict) else None
    if raw is None:
        raw = request.args.get('force_rescan')
    return str(raw if raw is not None else '').strip().lower() in (
        '1', 'true', 'yes', 'on')


def _replay_scan_response(row, user_id):
    """用历史结果构建响应 dict（缓存命中专用：不扣费、不改历史）。"""
    scan_id, results_json, total_lines, file_count, files_meta, language, scan_status, created_at = row[:8]
    if scan_status in ("pending", "queued"):
        return {
            "status": "processing",
            "scan_id": scan_id,
            "idempotent_replay": True,
            "credits_used": 0,
            "message": "相同内容的扫描已在队列中或正在进行，请直接轮询该任务（不会重复扣费）",
            "poll_url": "/api/v1/scan/status/%s" % scan_id,
        }
    try:
        blob = json.loads(results_json)
    except Exception:
        return None
    # 两种存储形态：同步=原始 result dict（内含 issues）；异步={'issues':..., 'result':...}
    if isinstance(blob, dict) and isinstance(blob.get("result"), dict):
        result = blob["result"]
        issues = blob.get("issues") or result.get("issues", [])
    elif isinstance(blob, dict):
        result = blob
        issues = blob.get("issues", [])
    else:
        return None
    try:
        file_names = json.loads(files_meta) if files_meta else []
    except Exception:
        file_names = []
    fake_files = {n: "" for n in file_names}  # 仅需 len()
    scan_ctx = {
        "issues": issues, "result": result, "code_files": fake_files,
        "total_lines": total_lines or 0, "scan_cost": 0,
        "user_id": user_id, "language": language or "auto",
    }
    response, _score = _build_scan_response(scan_ctx)
    response["idempotent_replay"] = True
    response["replayed_from"] = scan_id
    response["original_scan_at"] = created_at
    return response


# ============================================================
# 排队机制（2026-10-23，用户拍板规格）
#   单账号串行（同一账号同时只跑一个任务）+ 全局并行槽位（服务器吃得消时多账号各跑一条）
#   排队不扣积分；出队开始跑才扣（余额不足则任务失败、不扣费）
#   排队中免费取消；运行中可取消但不退积分、结果丢弃
#   兜底：在途超 45 分钟判死退款；排队超 24h 自动取消；服务重启清扫在途
# ============================================================
import os as _os
import threading as _threading
try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - 非 POSIX 平台
    _fcntl = None

_QUEUE_PAYLOAD_DIR = _os.path.join(
    _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
    'data', 'queue_payloads')
# 判活只认心跳：心跳线程每 5 秒写一次 last_heartbeat_at，静默超过这个秒数
# 才认为执行它的进程已经不在了。不再按「提交时间 + 45 分钟」判死 ——
# 大文件分片扫描合法可达数十分钟，那样会把正在正常跑的任务当卡死。
_HEARTBEAT_SILENCE_SECONDS = 180
# 大文件分片扫描只要心跳在动就一直跑，不受固定钟点限制（历史最大单 38 分钟）
_dispatcher_guard = _threading.Event()

# 调度器单例锁：同一台机器上只允许一个进程认领队列任务。
# 2026-12-28：systemd 走 python app.py，只有 __main__ 会启动调度器；docker 走
# gunicorn app:app，__main__ 不执行，调度器原本根本不会启动。现在 gunicorn 由
# post_fork 调 start_runtime_services()，但 worker 重启 / 误配 preload / 手工再起
# 一份都可能让多个进程同时去认领任务（重复执行、互相判死）。这里用 flock 做
# 进程级单例：谁先拿到锁谁跑，其余进程明确拒绝启动，不做「看起来启动了」的假动作。
_DISPATCHER_LOCK_PATH = (
    _os.environ.get('XINPECT_DISPATCHER_LOCK')
    or _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                     'logs', 'queue-dispatcher.lock')
)
_dispatcher_lock_fd = None


def _acquire_dispatcher_lock(quiet=False):
    """拿调度器进程锁。成功返回 True，拿不到返回 False（不启动线程）。

    锁随进程退出自动释放（fd 关闭），不需要手工清理锁文件；锁文件里写 pid
    只为排障时能看出当前持有者是谁。quiet=True 用于发起方已知锁被正常持有、
    只做后台重试的场景，避免每 5 秒刷一条「锁被占用」。
    """
    global _dispatcher_lock_fd
    if _dispatcher_lock_fd is not None:
        return True
    if _fcntl is None:
        # 硬拦截：没有 flock 的平台宁可不起调度器，也不冒「多进程重复跑」的风险。
        logger.error('调度器守卫：当前平台不支持 flock，拒绝启动调度器')
        return False
    try:
        lock_dir = _os.path.dirname(_DISPATCHER_LOCK_PATH)
        if lock_dir:
            _os.makedirs(lock_dir, exist_ok=True)
        fd = _os.open(_DISPATCHER_LOCK_PATH, _os.O_RDWR | _os.O_CREAT, 0o644)
    except OSError as e:
        logger.error('调度器守卫：打不开锁文件 %s: %s', _DISPATCHER_LOCK_PATH, e)
        return False
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except OSError:
        _os.close(fd)
        if quiet:
            logger.debug('调度器守卫：锁已被其他进程持有（后台重试中）')
        else:
            logger.warning('调度器守卫：锁已被其他进程持有，本进程不启动调度器（%s）',
                           _DISPATCHER_LOCK_PATH)
        return False
    try:
        _os.ftruncate(fd, 0)
        _os.write(fd, ('pid=%d started=%s\n' % (
            _os.getpid(), datetime.now().strftime('%Y-%m-%d %H:%M:%S'))).encode('utf-8'))
        _os.fsync(fd)
    except OSError:
        pass
    _dispatcher_lock_fd = fd
    return True


# ============================================================
# 片级持久化（方案 B，2026-12-26）
#   scans 存整单游标/租约摘要，scan_chunks 存每片的输入、结果、owner、lease、epoch。
#   开关：SCAN_CHUNK_MODE=on/off。off = 回滚到旧的「整单内存循环 + 心跳线程」，
#   新建的扫描不再落片级明细；已存在的片级明细保留但不再续跑。
# ============================================================
_CHUNK_STORE_ENABLED = (_os.environ.get('SCAN_CHUNK_MODE', 'on').strip().lower()
                        not in ('off', '0', 'false', 'legacy'))

# 本进程正在执行的 scan_id：调度器据此区分「自己在跑」与「重启遗留」。
_ACTIVE_SCANS = set()
_ACTIVE_LOCK = _threading.Lock()


def _chunk_store_enabled():
    return _CHUNK_STORE_ENABLED


def _mark_scan_active(scan_id):
    with _ACTIVE_LOCK:
        _ACTIVE_SCANS.add(scan_id)


def _unmark_scan_active(scan_id):
    with _ACTIVE_LOCK:
        _ACTIVE_SCANS.discard(scan_id)


def _is_scan_active(scan_id):
    with _ACTIVE_LOCK:
        return scan_id in _ACTIVE_SCANS


def _now_str(offset_seconds=0):
    return _scan_chunks.now_str(offset_seconds)


def _scan_owner():
    return _scan_chunks.owner_token()


# 在途状态唯一口径：网页异步扫描写 running，API 扫描写 pending，
# 它们是同一件事（执行者正在跑），所有「在跑/占槽/串行/排队位置」都必须一起算。
IN_FLIGHT_STATUSES = ('pending', 'running')
IN_FLIGHT_SQL = ",".join("'%s'" % s for s in IN_FLIGHT_STATUSES)
ACTIVE_STATUSES = IN_FLIGHT_STATUSES + ('queued',)
ACTIVE_SQL = ",".join("'%s'" % s for s in ACTIVE_STATUSES)


_SCAN_COLS_CACHE = {}
_SCAN_COLS_LOCK = _threading.Lock()


def _scan_columns(db):
    """scans 实际列集合（缓存版）。

    这个 PRAGMA 原来直接跑在 5 秒心跳循环与 2 秒调度循环里；缓存到
    (库路径) 维度后，每个连接只查一次，避免把元数据查询做成热路径。
    """
    try:
        _path = db.execute("PRAGMA database_list").fetchone()[2] or ''
    except Exception:
        _path = ''
    key = _path if _path else ('mem', id(db))
    with _SCAN_COLS_LOCK:
        if key in _SCAN_COLS_CACHE:
            return _SCAN_COLS_CACHE[key]
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(scans)").fetchall()}
    except Exception:
        cols = set()
    with _SCAN_COLS_LOCK:
        _SCAN_COLS_CACHE[key] = cols
    return cols


class _ScanFenced(Exception):
    """执行权已被接管/任务被取消/被判死：丢弃结果，不写库、不退款。"""


class _ChunkAttemptsExceeded(Exception):
    """同一片反复失败超过上限：按普通失败处理（失败 + 退款一次）。"""



def _queue_payload_path(scan_id):
    return _os.path.join(_QUEUE_PAYLOAD_DIR, scan_id + '.json')


def _save_queue_payload(scan_id, code_files, language, force_rescan=False):
    _os.makedirs(_QUEUE_PAYLOAD_DIR, exist_ok=True)
    tmp = _queue_payload_path(scan_id) + '.tmp'
    payload = {'code_files': code_files, 'language': language}
    if force_rescan:
        # 排队任务出队执行时也要遵守「强制重扫」：不吃任何缓存
        payload['force_rescan'] = True
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    _os.replace(tmp, _queue_payload_path(scan_id))


def _load_queue_payload(scan_id):
    try:
        with open(_queue_payload_path(scan_id), encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _discard_queue_payload(scan_id):
    try:
        _os.remove(_queue_payload_path(scan_id))
    except OSError:
        pass


def _enqueue_scan(db, user_id, code_files, language, total_lines, content_hash,
                  total_bytes=0, baseline_ref=None, force_rescan=False):
    """入队（不扣费）。代码体落盘（payload 文件），库里只留元数据。"""
    import uuid as _uuid
    scan_id = 'api_scan_q_%d_%s' % (int(time.time() * 1000), _uuid.uuid4().hex[:8])
    names = list(code_files.keys())
    title = ('%s 等 %d 个文件' % (names[0], len(names))) if len(names) > 1 \
        else (names[0] if names else 'API扫描')
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    db.execute(
        "INSERT INTO scans (scan_id, user_id, title, file_count, files_meta, results, "
        "score, grade, issue_count, language, created_at, credits_spent, total_lines, "
        "scan_mode, source, scan_status, scan_progress, scan_progress_text, "
        "content_hash, total_bytes, baseline_ref) "
        "VALUES (?, ?, ?, ?, ?, '[]', 0, '', 0, ?, ?, 0, ?, 'full', 'api', 'queued', "
        "0, '排队中', ?, ?, ?)",
        (scan_id, user_id, title, len(names), json.dumps(names, ensure_ascii=False),
         language, now, total_lines, content_hash, int(total_bytes or 0),
         baseline_ref))
    db.commit()
    _save_queue_payload(scan_id, code_files, language, force_rescan=force_rescan)
    return scan_id


def _slot_limit():
    """全局并行槽位。

    必须 <= 扫描引擎的 SCAN_MAX_CONCURRENT，否则就是"虚假并行"：
    网站放行第二个任务，它却在引擎信号量门口干等到 HTTP 超时，
    客户既看不到排队位置也没法取消（2026-10-23 实测：小任务等 300s 未返回）。
    引擎侧默认 1 —— 单个扫描内部已按核数开 worker，再并行会把 2 核打爆（10-22 事故）。
    要提高这里，必须同步提高引擎 SCAN_MAX_CONCURRENT 且机器核数够。
    """
    try:
        n = int(_os.environ.get('SCAN_CONCURRENT_SLOTS', '') or 0)
    except Exception:
        n = 0
    if n <= 0:
        n = 1
    return max(1, min(n, 8))


def active_scan_count(db=None):
    """当前全局在途扫描数（pending|running）。

    统一槽位计数的唯一入口：API 排队调度、免登录试扫都读它，
    否则两条入口各数一套，合起来就会超过引擎并发。
    """
    try:
        if db is None:
            from .db import get_db
            db = get_db()
        row = db.execute(
            "SELECT COUNT(*) FROM scans WHERE scan_status IN (%s)"
            % IN_FLIGHT_SQL).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _queue_order_sql(alias='s'):
    """排队优先级：小任务优先（快速通道），大任务排队超 10 分钟升级防饿死。

    目的：一个大任务跑 7 分钟时不该让所有人干等——小任务插到它前面，
    引擎一有空就先跑小的；但大任务等够 10 分钟也会升到前面，不会被饿死。
    """
    return ("CASE WHEN COALESCE(%s.total_lines, 0) <= 2000 "
            "OR %s.created_at < datetime('now','+8 hours','-10 minutes') "
            "THEN 0 ELSE 1 END" % (alias, alias))


# ------------------------------------------------------------
# 进度估算：扫描引擎是"一次调用、内部没有中间进度"的黑盒，
# 客户提交后只能看到 0% 干等 —— 这是"API 查不到进度"的根因。
# 基线不写死常数：从本系统真实跑完的扫描里学（固定开销 + 每行开销），
# 样本不够时回落到实测默认值（小任务 ~15s 起步，大任务 ~0.06 s/行）。
# ------------------------------------------------------------
_ETA_CACHE = {'ts': 0.0, 'fixed': None, 'per_line': None}
_ETA_DEFAULT_FIXED = 15.0      # 一次扫描的固定开销（引擎调度/AI 降噪）
_ETA_DEFAULT_PER_LINE = 0.06   # 实测：6400 行 Java 项目 406s ≈ 0.063 s/行
_ETA_DEFAULT_PER_KB = 0.5      # 实测：121KB 单文件 24s ≈ 0.2 s/KB，取 0.5 留余量


def _eta_baseline():
    """从历史 completed 记录学出 (固定开销秒, 每行秒)。10 分钟刷新一次。

    只认真实扫描：复用结果落库带 is_replay=1，其"表演耗时"必须排除，
    否则基线会被自己造出来的假耗时污染（治本：让数据源可分辨）。
    """
    now = time.time()
    if _ETA_CACHE['per_line'] is not None and now - _ETA_CACHE['ts'] < 600:
        return _ETA_CACHE['fixed'], _ETA_CACHE['per_line']
    fixed, per_line = _ETA_DEFAULT_FIXED, _ETA_DEFAULT_PER_LINE
    try:
        db = get_db()
        rows = db.execute(
            "SELECT COALESCE(total_lines,0) l, duration_seconds d FROM scans "
            "WHERE scan_status='completed' AND COALESCE(duration_seconds,0) > 0 "
            "AND COALESCE(duration_seconds,0) < 1800 AND COALESCE(is_replay,0)=0 "
            "ORDER BY rowid DESC LIMIT 300").fetchall()
        pts = [(r['l'], r['d']) for r in rows if r['l'] > 0]
        if len(pts) >= 5:
            n = len(pts)
            sx = sum(p[0] for p in pts)
            sy = sum(p[1] for p in pts)
            sxx = sum(p[0] * p[0] for p in pts)
            sxy = sum(p[0] * p[1] for p in pts)
            denom = n * sxx - sx * sx
            if denom > 0:
                b = (n * sxy - sx * sy) / denom
                a = (sy - b * sx) / n
                fixed = min(60.0, max(5.0, a))
                per_line = min(0.5, max(0.005, b))
    except Exception as e:
        logger.warning("eta baseline fallback: %s", e)
    _ETA_CACHE.update({'ts': now, 'fixed': fixed, 'per_line': per_line})
    return fixed, per_line


def _estimate_scan_seconds(total_lines, total_bytes=0):
    """估算一次扫描需要多少秒。用于排队等待提示与在途任务的进度推进。

    行数与字节量各算一遍取大者：行数决定规则跑几遍，字节量决定单遍多大，
    只看一个维度会低估（实测 900 行 / 177KB 单文件跑满 100s+，
    按行只有 69s，按字节 354s 才贴近）。
    """
    fixed, per_line = _eta_baseline()
    by_lines = fixed + (total_lines or 0) * per_line
    by_bytes = (total_bytes or 0) / 1024.0 * _ETA_DEFAULT_PER_KB
    return max(20.0, min(1800.0, max(by_lines, by_bytes)))


_TICKER_INTERVAL = 5.0   # 心跳/租约续期间隔（测试可调小）
# 心跳线程在「当前片已超出该片引擎预算 + 宽限」后主动停止续租：
# 线程活着不等于扫描还在推进，卡死的任务必须让租约自然过期、由调度器接管或判死。
_TICKER_BUDGET_GRACE = 90
# 租约 TTL 只覆盖「下一次心跳」，不等于整片引擎预算。
# 2026-12-28：原来 TTL = chunk_budget + 90（2000 行/片约 1500 秒），进程一旦
# 重启，未完成片要等租约自然到期（约 26 分钟）才会被续跑——这段时间机器完全
# 空转（load≈0、无引擎调用）。心跳每 5 秒续一次，TTL 取 300 秒已有 60 倍余量；
# 「片是否已经跑超预算」仍由下面的 _budget + _TICKER_BUDGET_GRACE 判定，不受影响。
_LEASE_TTL_SECONDS = 300


def _start_progress_ticker(scan_id, total_lines=0, total_bytes=0,
                           owner=None, epoch=None, budget=0):
    """在途任务的心跳 + 租约续期（后台线程，返回 stop 事件）。

    2026-11-05：只续存活心跳，不写百分比、不报倒计时。
    2026-12-26（方案 B）：升级为「租约续期」——
      · 每 tick 先看 scans.chunk_started_at / chunk_budget_seconds：
        当前片已超出预算 + 宽限就停止续租（返回），让租约过期由调度器接管；
      · 带 owner + scan_epoch 的 writes 让被接管/取消的旧执行者无法继续续命。
    收尾由调用方 stop.set() 停表。
    """
    stop = _threading.Event()

    def _tick():
        fails = 0
        t0 = time.time()
        while not stop.wait(_TICKER_INTERVAL):
            try:
                with app.app_context():
                    _db = get_db()
                    cols = _scan_columns(_db)
                    row = _db.execute(
                        "SELECT scan_status, chunk_started_at, chunk_budget_seconds "
                        "FROM scans WHERE scan_id=?", (scan_id,)).fetchone()
                    if not row or (row['scan_status'] or '') not in ('pending', 'running'):
                        return
                    started = row['chunk_started_at'] if 'chunk_started_at' in cols else None
                    _budget = (row['chunk_budget_seconds']
                               if 'chunk_budget_seconds' in cols else 0) or budget or 0
                    try:
                        _elapsed = (datetime.now() - datetime.strptime(
                            started[:19], '%Y-%m-%d %H:%M:%S')).total_seconds() \
                            if started else (time.time() - t0)
                    except Exception:
                        _elapsed = time.time() - t0
                    if _budget and _elapsed > float(_budget) + _TICKER_BUDGET_GRACE:
                        logger.warning(
                            "scan %s 当前片已超预算（%.0fs > %ss+%ss），停止续租，"
                            "交给调度器接管/判死", scan_id, _elapsed, _budget,
                            _TICKER_BUDGET_GRACE)
                        return
                    # 心跳（保留这条独立语句：进度真实性守卫据此确认只写心跳字段）
                    _db.execute(
                        "UPDATE scans SET last_heartbeat_at=? "
                        "WHERE scan_id=? AND scan_status IN ('pending','running')",
                        (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), scan_id))
                    if 'lease_expires_at' in cols:
                        _sql = ("UPDATE scans SET lease_expires_at=? "
                                "WHERE scan_id=? AND scan_status IN ('pending','running')")
                        _params = [_now_str(_LEASE_TTL_SECONDS),
                                   scan_id]
                        if owner is not None and 'lease_owner' in cols:
                            _sql += " AND lease_owner=?"
                            _params.append(owner)
                        if epoch is not None and 'scan_epoch' in cols:
                            _sql += " AND COALESCE(scan_epoch,0)=?"
                            _params.append(int(epoch))
                        _db.execute(_sql, tuple(_params))
                    _db.commit()
                    fails = 0
            except Exception as e:
                # 一次数据库锁冲突就把心跳线程判死，等于让活着的任务从此失去心跳、
                # 再被收割逻辑误杀（2026-11-14 修）。连续失败才放弃。
                fails += 1
                if fails == 1 or fails % 12 == 0:
                    logger.warning("progress ticker %s 第 %d 次写心跳失败: %s",
                                   scan_id, fails, e)
                if fails >= 60:
                    return

    _threading.Thread(target=_tick, daemon=True,
                      name='scan-ticker-%s' % str(scan_id)[:24]).start()
    return stop


def _queue_position(db, created_at, total_lines, rowid):
    """排队位置（1 = 下一个就轮到）。算法必须与调度器 _dispatch_queued_scans 的
    ORDER BY 完全一致：小任务优先；大任务排队满 10 分钟升级防饿死；同级按提交先后。

    P1-2：原来把全部 queued 行拉进 Python 排序再比大小（O(N) 行传输 + 比较）。
    现在一次 SQL 聚合出「排在我前面的行数」，不再把队列搬进内存。
    """
    cut = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time() - 600))
    mine = 0 if ((total_lines or 0) <= 2000 or (created_at or '') < cut) else 1
    row = db.execute(
        "SELECT (SELECT COUNT(*) FROM scans WHERE scan_status IN (%s)) + "
        "(SELECT COUNT(*) FROM ("
        "  SELECT CASE WHEN COALESCE(total_lines,0) <= 2000 OR created_at < ? "
        "  THEN 0 ELSE 1 END AS pc, created_at AS ca, rowid AS rid "
        "  FROM scans WHERE scan_status='queued'"
        ") t WHERE t.pc < ? OR (t.pc = ? AND (t.ca < ? OR (t.ca = ? AND t.rid < ?))))"
        % IN_FLIGHT_SQL,
        (cut, mine, mine, created_at or '', created_at or '', rowid or 0)
    ).fetchone()
    return int(row[0] or 0) + 1


def _queued_wait_seconds(db):
    """队列预计等待（秒）：一条 SQL 聚合，不再把队列逐行拉进 Python 求和。"""
    fixed, per_line = _eta_baseline()
    row = db.execute(
        "SELECT COALESCE(SUM(MAX(20.0, MIN(1800.0, MAX("
        "? + COALESCE(total_lines,0) * ?, "
        "COALESCE(total_bytes,0) / 1024.0 * ?)))), 0) "
        "FROM scans WHERE scan_status IN (%s)" % ACTIVE_SQL,
        (fixed, per_line, _ETA_DEFAULT_PER_KB)).fetchone()
    return int(row[0] or 0)


def _dispatch_queued_scans():
    """调度一轮：在槽位允许范围内尽量多启动任务。返回本轮启动数。

    两条硬约束（用户拍板）：
      ① 同一账号同时只能有 1 个任务在跑 —— 队首若属于"已有任务在跑"的账号则跳过往下找
      ② 全局并行数 <= _slot_limit() —— 服务器吃得消时多个账号可各跑一条

    P1-3：认领与执行分离。这里只同步认领（pending 立即可见、槽位计数准确），
    执行交给独立线程；否则一个 30 分钟的排队任务会把 reaper / resume /
    后续出队全部堵死。
    """
    started = 0
    db = get_db()
    limit = _slot_limit()
    for _ in range(limit + 2):
        running = active_scan_count(db)
        if running >= limit:
            break
        row = db.execute(
            "SELECT s.scan_id, s.user_id, s.language, s.total_lines FROM scans s "
            "WHERE s.scan_status='queued' AND NOT EXISTS ("
            "  SELECT 1 FROM scans x WHERE x.user_id = s.user_id "
            "  AND x.scan_status IN (%s)) "
            "ORDER BY %s, s.created_at, s.rowid LIMIT 1"
            % (IN_FLIGHT_SQL, _queue_order_sql('s'))
        ).fetchone()
        if not row:
            break
        ctx = _claim_queued_scan(db, row)
        if ctx is None:
            break
        if ctx.get('aborted'):
            continue
        _threading.Thread(
            target=_run_queued_scan, args=(ctx,), daemon=True,
            name='scan-queued-%s' % str(ctx['scan_id'])[:20]).start()
        started += 1
    return started


# ------------------------------------------------------------
# 大文件服务端自动分片（2026-10-23 用户拍板：用户只交整包，拆分是服务端的事）
#
# 分片要解决的是「超大项目必超时」和「引擎对超 5000 行文件只扫前 5000 行」
# （静默截断：客户付全量的钱却只扫了前半截）。这两条与片大小无关，小片大片都能解决。
#
# 片大小怎么定（2026-11-14 重测，推翻了 10-23 那版结论）：
#   10-23 测的是"一次请求塞多少行"（700 行 19s / 1400 行 66s / 2251 行 207s），
#   据此定成 700 行/片。但那是【单次请求】的耗时，没有算每片的固定开销。
#   11-14 用同一批代码、只改切法、全部冷缓存重测：
#     每片 2100 行 → 1 片 18.7s；每片 700 行 → 3 片 99.5s（每片 33s）。
#   → 每片固定开销 ≈ 27s（10 个大脑模块重新初始化 + 进程池拉起），
#     片越细，这份"开工费"付的次数越多。4 万行的包按 700 行切 31 分钟，按 2000 行切约 8 分钟。
#
# 进度按"安装包"式推进：第 k/N 片 + 正在检查的文件名 + 剩余时间。
# ------------------------------------------------------------
_CHUNK_TARGET_LINES = 2000  # 每片目标行数（2026-11-14 实测校准）
_CHUNK_MAX_FILES = 30       # 每片文件数上限（引擎单请求 200 文件限制内留余量）

# 片大小的依据（2026-11-14 冷缓存实测，同一批代码只改切法）：
#   每片 2100 行 → 1 片，18.7s
#   每片  700 行 → 3 片，99.5s（每片均 33s）
# 每片都要把 10 个大脑模块重新初始化一遍，固定开销约 27 秒/片，
# 行数本身占的比例很小。所以片切得越细、重复付的"开工费"越多，
# 4 万行的包按 700 行切要 31 分钟，按 2000 行切约 8 分钟。
# 上限受三个东西约束：引擎单请求 5 万行/200 文件、单文件 5000 行截断、
# 官网调用引擎的动态超时（300~900s）。2000 行 / 30 文件远在安全区内。


def _plan_scan_chunks(code_files, target_lines=_CHUNK_TARGET_LINES,
                      max_files=_CHUNK_MAX_FILES):
    """把一次提交拆成小片（像安装包逐个文件安装）。

    返回 [{'files': {文件名: 内容}, 'lines': 有效行数,
           'offsets': {文件名: 行窗偏移}}, ...]
    - 小文件凑一片，累计有效行不超过 target_lines、文件数不超过 max_files
    - 超过 target_lines 的单文件按行窗切：片内第 i 行 = 原文件第 offset+i 行，
      合并结果时按偏移回正行号，保证告警行号与客户提交的代码一致
    """
    chunks = []
    cur, cur_lines = {}, 0

    def _flush():
        nonlocal cur, cur_lines
        if cur:
            chunks.append({'files': cur, 'lines': cur_lines, 'offsets': {}})
            cur, cur_lines = {}, 0

    for name, content in code_files.items():
        if not isinstance(content, str):
            continue
        n = sum(1 for ln in content.split('\n') if ln.strip())
        if n == 0:
            cur[name] = content      # 空文件搭首片，不占行数
            continue
        if n <= target_lines:
            if cur and (cur_lines + n > target_lines or len(cur) >= max_files):
                _flush()
            cur[name] = content
            cur_lines += n
            continue
        # 超大文件：按行窗切（片内行号 + 偏移 = 原文件真实行号）
        _flush()
        src = content.split('\n')
        win, win_lines, offset = [], 0, 0
        for ln in src:
            win.append(ln)
            if ln.strip():
                win_lines += 1
            if win_lines >= target_lines:
                chunks.append({'files': {name: '\n'.join(win)},
                               'lines': win_lines, 'offsets': {name: offset}})
                offset += len(win)
                win, win_lines = [], 0
        if win:
            chunks.append({'files': {name: '\n'.join(win)},
                           'lines': win_lines, 'offsets': {name: offset}})
    _flush()
    if not chunks:
        chunks = [{'files': {}, 'lines': 0, 'offsets': {}}]
    return chunks


def _chunk_files_brief(names):
    """进度文案里的文件名摘要：前三名 + 等 N 个文件。"""
    if not names:
        return '空文件'
    if len(names) <= 3:
        return '、'.join(names)
    return '%s 等 %d 个文件' % ('、'.join(names[:3]), len(names))


def _update_scan_progress(scan_id, pct, text):
    """更新在途任务进度 + 存活心跳。

    在途状态集合 = pending | running（网页异步扫描在库里写 running，2026-12-26
    收口：判活条件必须覆盖它，否则网页大扫描同样会被当成"遗留状态"误杀）。
    """
    if not scan_id:
        return   # 同步路径没有在途行，跳过进度落库
    try:
        _db = get_db()
        _db.execute(
            "UPDATE scans SET scan_progress=?, scan_progress_text=?, "
            "last_heartbeat_at=? WHERE scan_id=? AND scan_status IN ('pending','running')",
            (pct, text, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), scan_id))
        _db.commit()
    except Exception as e:
        logger.warning("progress update %s: %s", scan_id, e)


def _set_chunk_cursor(scan_id, chunk_idx, chunk_total, budget_seconds):
    """记录整单当前片游标 + 该片预算。

    心跳线程读 chunk_started_at/chunk_budget_seconds 判断「是否已超出该片预算」：
    线程活着但这一片早就超过引擎最大超时，就不再续租。
    """
    if not scan_id:
        return
    try:
        _db = get_db()
        _db.execute(
            "UPDATE scans SET chunk_index=?, chunk_total=?, chunk_started_at=?, "
            "chunk_budget_seconds=?, last_heartbeat_at=? "
            "WHERE scan_id=? AND scan_status IN ('pending','running')",
            (int(chunk_idx), int(chunk_total),
             datetime.now().strftime('%Y-%m-%d %H:%M:%S'), int(budget_seconds or 0),
             datetime.now().strftime('%Y-%m-%d %H:%M:%S'), scan_id))
        _db.commit()
    except Exception as e:
        logger.warning("chunk cursor update %s: %s", scan_id, e)


def _absorb_chunk_issues(ch, r):
    """把一片的引擎结果整理成可直接入库的 issues（行窗偏移回正 + 片段噪音过滤）。"""
    offs = ch.get('offsets') or {}
    _is_window = bool(offs)   # 行窗片 = 大文件切出的片段，不是完整文件
    out = []
    for i in r.get('issues', []):
        # 行窗片不是完整文件，有两类"整文件断言跑到片段上"的假象：
        # ① 编译失败——片段当然编译不过，不是客户代码有问题；
        # ② 整文件级架构规则（如 3S 行数红线）——把"片段共 873 行"
        #    当成"文件共 873 行"报，行数和语义都是假的。
        # 首片/整文件片的这两类发现是真信号，保留（治本：按片的性质分流，
        # 而不是给具体案例开白名单）
        if _is_window:
            _t = str(i.get('title') or '')
            _rid = str(i.get('rule_id') or '')
            if ('编译失败' in _t or 'compile' in _rid.lower()
                    or _rid.startswith('E5-ARCH-3S')
                    or _re.search(r'文件共\s*\d+\s*行', str(i.get('message') or ''))):
                continue
        off = offs.get(i.get('file'), 0)
        if off and isinstance(i.get('line'), int) and i['line'] > 0:
            i = dict(i)
            i['line'] = i['line'] + off
        out.append(i)
    return out


def _merge_issue_payloads(payloads, file_count, total_scan_time=None,
                          cache_stats=None):
    """合并片结果：去重（同文件+同行+同规则），最后一个 result 作骨架。

    cache_stats：文件级缓存命中统计（{'hit_files','scanned_files'}），
    汇总进 result['file_cache']，响应里能看出这次实际送检了多少文件。
    """
    all_issues, all_cached_style, last = [], [], None
    _times = 0.0
    for p in payloads:
        if not isinstance(p, dict):
            continue
        all_issues.extend(p.get('issues') or [])
        all_cached_style.extend(p.get('cached_style_issues') or [])
        _r = p.get('result')
        if isinstance(_r, dict):
            last = _r
            _times += float(_r.get('scan_time', 0) or 0)
    seen, issues = set(), []
    for i in all_issues:
        k = (i.get('file'), i.get('line'), i.get('rule_id'))
        if k in seen:
            continue
        seen.add(k)
        issues.append(i)
    result = dict(last or {})
    result.update({
        'issues': issues,
        'total_issues': len(issues),
        'file_count': file_count,
        'scan_time': round(total_scan_time if total_scan_time is not None else _times, 2),
    })
    if all_cached_style:
        # 缓存命中片的风格问题（不计分，但影响积木维度）要补回合并结果
        _seen_style, _style = set(), []
        for s in list(result.get('style_issues') or []) + all_cached_style:
            k = (s.get('file'), s.get('line'), s.get('rule_id'))
            if k in _seen_style:
                continue
            _seen_style.add(k)
            _style.append(s)
        result['style_issues'] = _style
    if cache_stats is not None:
        result['file_cache'] = dict(cache_stats)
    return issues, result


def _current_db_or_none():
    """取当前请求/后台线程的数据库连接；不在 Flask 上下文（单测/工具脚本）返回 None。

    文件级缓存是可选加速：没有上下文就按「不命中」处理，扫描照常跑。
    """
    try:
        return get_db()
    except Exception:
        return None


def _cached_chunk_call(db, user_id, files, offsets, language, thresholds,
                       cache_version):
    """跑一片：先查文件级缓存，只把未命中的文件送引擎。

    返回 (issues, result, cached_style_issues, stats)：
      issues       这一片的完整结论（命中部分 + 引擎新结论）
      result       引擎原始结果（全片命中时为最小骨架，没有引擎台账）
      stats        {'hit_files','scanned_files','total_files'}
    行窗片（offsets 非空）是文件片段，既不能命中整文件缓存，也不能写入。
    """
    total = len(files or {})
    _opts = {'language': language, 'scan_mode': 'full', 'is_vip': True,
             'thresholds': thresholds, 'user_id': str(user_id)}
    _no_cache_stats = {'hit_files': 0, 'scanned_files': total,
                       'total_files': total}
    # cache_version 为空串 = 本次不用文件缓存（force_rescan / 回滚开关）
    if db is None or offsets or not cache_version or not _scan_cache.enabled():
        r = call_scanner(files, ALL_BRAIN_IDS, _opts)
        return _absorb_chunk_issues({'offsets': offsets}, r), r, [], _no_cache_stats

    try:
        hit_issues, hit_style, miss_files, stats = _scan_cache.lookup(
            db, user_id, files, cache_version, language)
    except Exception as e:
        # 缓存读写失败绝不影响扫描：降级为整片送检
        logger.warning('文件缓存查询失败，降级整片送检: %s', e)
        r = call_scanner(files, ALL_BRAIN_IDS, _opts)
        return _absorb_chunk_issues({'offsets': offsets}, r), r, [], _no_cache_stats

    if not miss_files:
        # 整片命中：不调引擎，直接回历史结论（不产生算力成本）
        return hit_issues, {'scan_time': 0, 'cached_files': total,
                            'version': _scan_cache.engine_version()}, hit_style, stats

    r = call_scanner(miss_files, ALL_BRAIN_IDS, _opts)
    engine_issues = _absorb_chunk_issues({'offsets': {}}, r)
    try:
        _scan_cache.store(db, user_id, miss_files, engine_issues,
                          r.get('style_issues') or [], cache_version, language)
        db.commit()
    except Exception as e:
        logger.warning('文件缓存写入失败（不影响本次结果）: %s', e)
    return hit_issues + engine_issues, r, hit_style, stats


# 片间让路：每片跑完主动把 CPU 交还系统，避免连续占满全部核心。
#
# 依据（2026-11-14 实证）：321 个文件 / 4 万行的包切成 57 片后连续跑，
# 引擎的 CPU 上限设的是"可吃满 2 核"，于是 57 片首尾相接、中间不松手，
# 官网 / MySQL / nginx 全程抢不到 CPU —— 客户看到的是"整个网站卡死"。
# 这不是扫描慢，是把机器独占了。让路 0.8 秒 + 回收内存，机器才有喘息间隙。
_CHUNK_YIELD_SECONDS = 0.8


def _execute_scan_in_chunks(scan_id, code_files, language, thresholds, user_id,
                            total_lines, cache_version=None):
    """分片调用扫描引擎并合并结果（内存版：同步小任务 / 回滚模式使用）。

    文件级缓存（第一阶段提速）：每片先查 user+内容指纹+版本，命中文件不再送
    引擎；未命中文件照常检测，结论合并后按同一出口计分。
    返回 (issues, merged_result)。任何一片失败都向上抛异常，
    由调用方统一走失败退款流程（与整包扫描的失败语义一致）。
    """
    chunks = _plan_scan_chunks(code_files)
    total_chunks = len(chunks)
    all_issues = []
    total_scan_time = 0.0
    done_lines = 0
    last = None
    cached_style = []
    cache_stats = {'hit_files': 0, 'scanned_files': 0, 'total_files': len(code_files)}
    _db = _current_db_or_none()
    _cv = (cache_version if cache_version is not None
           else _scan_cache.cache_version(thresholds))
    started_at = time.time()
    for idx, ch in enumerate(chunks, 1):
        brief = _chunk_files_brief(list(ch['files'].keys()))
        if total_chunks > 1:
            # 用已完成片的平均耗时外推剩余时间；第 1 片还没跑，先不给
            eta = ''
            if idx > 1:
                per_chunk = (time.time() - started_at) / (idx - 1)
                remain_sec = per_chunk * (total_chunks - idx + 1)
                if remain_sec >= 60:
                    eta = '（约剩 %d 分钟）' % int(remain_sec / 60)
                elif remain_sec >= 10:
                    eta = '（约剩 %d 秒）' % int(remain_sec)
                else:
                    eta = '（马上完成）'
            _update_scan_progress(
                scan_id,
                int(5 + 90 * done_lines / max(1, total_lines)),
                '第 %d/%d 片%s · 正在检查：%s' % (idx, total_chunks, eta, brief))
        else:
            _update_scan_progress(
                scan_id,
                int(5 + 90 * done_lines / max(1, total_lines)),
                '正在检查：%s' % brief)
        issues, r, hit_style, stats = _cached_chunk_call(
            _db, user_id, ch['files'], ch.get('offsets') or {}, language,
            thresholds, _cv)
        total_scan_time += float(r.get('scan_time', 0) or 0)
        all_issues.extend(issues)
        cached_style.extend(hit_style)
        cache_stats['hit_files'] += stats.get('hit_files', 0)
        cache_stats['scanned_files'] += stats.get('scanned_files', 0)
        done_lines += ch['lines']
        if stats.get('scanned_files', 0) > 0 or last is None:
            # 只有真的调过引擎的片才能当合并骨架（引擎台账在里面）；
            # 全片命中时至少留一个骨架，响应里还看得到引擎版本
            last = r
        # 片间让路：交还 CPU + 回收本片占用的内存，下一片再开
        if idx < total_chunks:
            time.sleep(_CHUNK_YIELD_SECONDS)
            gc.collect()
    return _merge_issue_payloads(
        [{'issues': all_issues, 'result': last,
          'cached_style_issues': cached_style}],
        len(code_files), total_scan_time, cache_stats=cache_stats)


def _finalize_scan_success(scan_id, results_json, score, grade, issue_count,
                           duration, epoch=None):
    """整单完成：只有仍属本执行权（status=pending + epoch 匹配）的写入才生效。

    返回 True=已交付；False=任务已被取消/判死/接管，调用方必须丢弃结果。
    """
    db = get_db()
    cols = _scan_columns(db)
    sets = ["results=?", "score=?", "grade=?", "issue_count=?",
            "scan_status='completed'", "scan_progress=100",
            "scan_progress_text='扫描完成'", "duration_seconds=?"]
    params = [results_json, score, grade, issue_count, round(duration, 2)]
    if 'lease_owner' in cols:
        sets += ["lease_owner=NULL", "lease_expires_at=NULL"]
    if 'chunk_index' in cols:
        sets.append("chunk_index=chunk_total")
    sql = "UPDATE scans SET %s WHERE scan_id=? AND scan_status='pending'" % \
          ", ".join(sets)
    params.append(scan_id)
    if epoch is not None and 'scan_epoch' in cols:
        sql += " AND COALESCE(scan_epoch,0)=?"
        params.append(int(epoch))
    cur = db.execute(sql, tuple(params))
    db.commit()
    if cur.rowcount == 1:
        # 终态保留策略：合并结果已进 scans.results，片级重负载可以清掉了
        try:
            _scan_chunks.clear_payloads(db, scan_id)
        except Exception:
            pass
    return cur.rowcount == 1


def _refund_once(db, user_id, scan_id, amount, remark):
    """扫描积分退款（ref_id 统一 scan_id，幂等）。

    产品口径（2026-12-26）：
    - 新流水的 ref_id 一律是 scan_id，能直接挂回具体扫描任务；
    - 2026-12-26 之前的历史流水写的是 key_id，**不回填、不改写**，
      对账时按 `ref_id IN (scan_id, key_id)` 两段都匹配即可；
    - 这里按 (user_id, ref_id=scan_id) 查重，重复调用不会二次退款。
    """
    if not user_id or not amount or amount <= 0:
        return False
    try:
        dup = db.execute(
            "SELECT 1 FROM credit_transactions WHERE user_id=? AND type='grant' "
            "AND ref_type IN ('refund','scan_refund') AND ref_id=? LIMIT 1",
            (user_id, str(scan_id))).fetchone()
        if dup:
            logger.info('[积分] 退款已记账，跳过 user_id=%s scan_id=%s',
                        user_id, scan_id)
            return True
    except Exception as e:
        # 查重失败不阻断退款（fail-open：宁可重复也不漏退）
        logger.warning('[积分] 退款查重失败 user_id=%s: %s', user_id, e)
    return bool(grant_credits(user_id, amount, ref_type='refund',
                              ref_id=str(scan_id), remark=remark))


def _fail_scan_once(scan_id, error, epoch=None, refund=True,
                    lease_expired_before=None):
    """失败收敛（幂等）：只有把「在途 → failed」这个状态变迁做成的那一次才退款。

    多个执行者/收割器同时到达时，原子 UPDATE 只有一个 rowcount=1，
    其余直接返回 False —— 不会重复退款，也不会把已取消/已完成的任务改坏。
    """
    db = get_db()
    cols = _scan_columns(db)
    sets = ["scan_status='failed'", "scan_error=?"]
    params = [str(error)[:500]]
    if 'scan_epoch' in cols:
        sets.append("scan_epoch=COALESCE(scan_epoch,0)+1")
    if 'refunded_at' in cols:
        sets.append("refunded_at=?")
        params.append(_now_str())
    if 'lease_owner' in cols:
        sets += ["lease_owner=NULL", "lease_expires_at=NULL"]
    sql = "UPDATE scans SET %s WHERE scan_id=? AND scan_status IN ('pending','running')" % \
          ", ".join(sets)
    params.append(scan_id)
    if epoch is not None and 'scan_epoch' in cols:
        sql += " AND COALESCE(scan_epoch,0)=?"
        params.append(int(epoch))
    if lease_expired_before and 'lease_expires_at' in cols:
        sql += (" AND COALESCE(lease_expires_at, datetime(COALESCE("
                "last_heartbeat_at, created_at), '+%d seconds')) < ?"
                % _HEARTBEAT_SILENCE_SECONDS)
        params.append(lease_expired_before)
    cur = db.execute(sql, tuple(params))
    db.commit()
    if cur.rowcount != 1 or not refund:
        if cur.rowcount == 1:
            try:
                _scan_chunks.abandon_chunks(db, scan_id)
                _scan_chunks.clear_payloads(db, scan_id)
            except Exception:
                pass
        return cur.rowcount == 1
    # 失败是终态：作废未完成片，杜绝旧执行者的迟到写入
    try:
        _scan_chunks.abandon_chunks(db, scan_id)
        _scan_chunks.clear_payloads(db, scan_id)
    except Exception:
        pass
    row = db.execute("SELECT user_id, credits_spent FROM scans WHERE scan_id=?",
                     (scan_id,)).fetchone()
    if row and (row['credits_spent'] or 0) > 0:
        _refund_once(db, row['user_id'], scan_id, row['credits_spent'],
                     'API扫描失败退款')
        db.commit()
    return True


def _mark_scan_cancelled(db, scan_id, message, statuses=('pending', 'running')):
    """取消（幂等）：翻转状态 + epoch+1 + 作废未完成片，旧执行者写入全部失效。"""
    cols = _scan_columns(db)
    sets = ["scan_status='cancelled'", "scan_error=?"]
    params = [message]
    if 'scan_epoch' in cols:
        sets.append("scan_epoch=COALESCE(scan_epoch,0)+1")
    if 'lease_owner' in cols:
        sets += ["lease_owner=NULL", "lease_expires_at=NULL"]
    placeholders = ",".join("'%s'" % s for s in statuses)
    cur = db.execute(
        "UPDATE scans SET %s WHERE scan_id=? AND scan_status IN (%s)"
        % (", ".join(sets), placeholders), tuple(params + [scan_id]))
    db.commit()
    if cur.rowcount != 1:
        return False
    _scan_chunks.abandon_chunks(db, scan_id)
    try:
        _scan_chunks.clear_payloads(db, scan_id)
    except Exception:
        pass
    return True


def _execute_persisted_chunks(scan_id, owner, epoch, language, thresholds,
                              user_id, total_lines, file_count, code_files=None,
                              cache_version=None):
    """按片执行：逐片认领 -> 调用引擎 -> fencing 落片结果 -> 推进游标。

    - code_files 非空：首次执行，先幂等落切片计划；为空：重启续跑，输入从
      scan_chunks.input_json 还原。
    - 已完成片直接跳过，不重跑；被取消/接管时抛 _ScanFenced（不写不退款）。
    - 文件级缓存：每片先查 user+内容指纹+版本，命中文件不再送引擎；
      整片命中时直接落缓存结论，不调引擎。
    返回 (issues, merged_result)。
    """
    db = get_db()
    if code_files is not None:
        _scan_chunks.store_plan(db, scan_id, _plan_scan_chunks(code_files))
    rows = _scan_chunks.chunk_rows(db, scan_id)
    total_chunks = len(rows)
    if total_chunks == 0:
        raise ScanEngineError('分片计划为空，无法执行')
    _cv = (cache_version if cache_version is not None
           else _scan_cache.cache_version(thresholds))
    cache_stats = {'hit_files': 0, 'scanned_files': 0, 'total_files': file_count}
    done_lines = 0
    started_at = time.time()
    for pos, row in enumerate(rows, 1):
        idx = int(row['chunk_idx'])
        if row['status'] == _scan_chunks.STATUS_COMPLETED:
            done_lines += int(row['lines'] or 0)
            continue
        if int(row['attempts'] or 0) >= _scan_chunks.MAX_CHUNK_ATTEMPTS:
            raise _ChunkAttemptsExceeded(
                '第 %d/%d 片已连续失败 %d 次，判定为不可恢复'
                % (pos, total_chunks, int(row['attempts'] or 0)))
        cur = db.execute(
            "SELECT scan_status, COALESCE(scan_epoch,0) AS ep FROM scans "
            "WHERE scan_id=?", (scan_id,)).fetchone()
        if not cur or cur['scan_status'] != 'pending' or \
                (epoch is not None and int(cur['ep']) != int(epoch)):
            raise _ScanFenced('任务已不在本执行权下（status=%s）'
                              % (cur['scan_status'] if cur else 'missing'))
        try:
            files = json.loads(row['input_json']) if row['input_json'] else {}
            offsets = json.loads(row['offsets_json']) if row['offsets_json'] else {}
        except Exception as e:
            raise ScanEngineError('分片输入损坏（chunk %d）: %s' % (idx, e))
        budget = compute_chunk_budget(files)
        claimed = _scan_chunks.claim_chunk(
            db, scan_id, idx, owner, budget + _scan_chunks.LEASE_GRACE_SECONDS,
            budget_seconds=budget)
        if claimed is None:
            raise _ScanFenced('第 %d 片已被其他执行者认领' % pos)
        chunk_epoch, _attempts = claimed
        _set_chunk_cursor(scan_id, pos, total_chunks, budget)
        brief = _chunk_files_brief(list(files.keys()))
        if total_chunks > 1:
            # 用已完成片的平均耗时外推剩余时间；第 1 片还没跑，先不给
            eta = ''
            if pos > 1:
                per_chunk = (time.time() - started_at) / (pos - 1)
                remain_sec = per_chunk * (total_chunks - pos + 1)
                if remain_sec >= 60:
                    eta = '（约剩 %d 分钟）' % int(remain_sec / 60)
                elif remain_sec >= 10:
                    eta = '（约剩 %d 秒）' % int(remain_sec)
                else:
                    eta = '（马上完成）'
            _update_scan_progress(
                scan_id, int(5 + 90 * done_lines / max(1, total_lines)),
                '第 %d/%d 片%s · 正在检查：%s' % (pos, total_chunks, eta, brief))
        else:
            _update_scan_progress(
                scan_id, int(5 + 90 * done_lines / max(1, total_lines)),
                '正在检查：%s' % brief)
        _t_call = time.time()
        issues, r, hit_style, stats = _cached_chunk_call(
            db, user_id, files, offsets, language, thresholds, _cv)
        # 2026-12-28：把「网站看到的墙钟」和「引擎自报耗时」分开记。
        # 445 文件 79 片实测墙钟 137s/片，引擎只报 34s/片；差出来的 100s
        # 到底在引擎初始化、AI 排队还是本站 IO，靠这一行下一次就能定位。
        _chunk_wall = time.time() - _t_call
        try:
            _engine_elapsed = float(r.get('scan_time', 0) or 0)
        except (TypeError, ValueError):
            _engine_elapsed = 0.0
        _gap = max(0.0, _chunk_wall - _engine_elapsed)
        _log = logger.warning if _gap >= 30 else logger.info
        _log('chunk %d/%d wall=%.1fs engine=%.1fs gap=%.1fs files=%d '
             'cached=%d scanned=%d lines=%d',
             pos, total_chunks, _chunk_wall, _engine_elapsed, _gap,
             len(files), stats.get('hit_files', 0),
             stats.get('scanned_files', 0), int(row['lines'] or 0))
        cache_stats['hit_files'] += stats.get('hit_files', 0)
        cache_stats['scanned_files'] += stats.get('scanned_files', 0)
        _payload = {'issues': issues, 'result': r}
        if hit_style:
            _payload['cached_style_issues'] = hit_style
        if not _scan_chunks.finish_chunk(
                db, scan_id, idx, owner, chunk_epoch, _payload):
            # 片结果晚到：执行权已被接管/任务被取消 —— 丢弃，不覆盖新结果
            raise _ScanFenced('第 %d 片结果写入被 fencing 拒绝' % pos)
        done_lines += int(row['lines'] or 0)
        if pos < total_chunks:
            time.sleep(_CHUNK_YIELD_SECONDS)
            gc.collect()
    payloads = _scan_chunks.completed_payloads(db, scan_id)
    if len(payloads) < total_chunks:
        raise ScanEngineError(
            '分片结果不完整（已完成 %d/%d 片）' % (len(payloads), total_chunks))
    return _merge_issue_payloads(payloads, file_count, cache_stats=cache_stats)



def _claim_queued_scan(db, row):
    """认领 + 扣费（只做前置，不跑扫描）。

    P1-3：调度器原来在 _start_queued_scan 里同步跑完整个扫描（可长达数十分钟），
    期间 reaper / resume / 下一轮调度全部停摆。现在认领与执行分离：
    这里同步认领（槽位计数立刻生效），真正扫描交给独立线程。
    返回 ctx；None=认领失败（被取消/竞态）；ctx['aborted']=已终结不必执行。
    """
    scan_id, user_id = row['scan_id'], row['user_id']
    language, total_lines = row['language'], row['total_lines']
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    # 原子认领：被 cancel 抢先则放弃。
    # R3：started_at 记录真实开始时间，created_at 保留客户提交时间（排序/审计用）。
    claimed = db.execute(
        "UPDATE scans SET scan_status='pending', scan_progress=1, "
        "scan_progress_text='已出队，开始扫描', last_heartbeat_at=?, started_at=? "
        "WHERE scan_id=? AND scan_status='queued'",
        (now, now, scan_id)).rowcount
    db.commit()
    if not claimed:
        return None
    # 竞态兜底：认领后若同账号出现两个在途任务（pending|running），退回队列重排
    dup = db.execute(
        "SELECT COUNT(*) FROM scans WHERE user_id=? AND scan_status IN (%s)"
        % IN_FLIGHT_SQL, (user_id,)).fetchone()[0]
    if dup > 1:
        db.execute(
            "UPDATE scans SET scan_status='queued', scan_progress=0, "
            "scan_progress_text='排队中' WHERE scan_id=? AND scan_status='pending'",
            (scan_id,))
        db.commit()
        return None

    t0 = time.time()

    # 出队才扣费；余额不足 -> 失败、不扣费
    cost = calculate_scan_cost(total_lines or 0, is_full_scan=True, user_id=user_id)
    if cost > 0:
        if get_user_credits(user_id) < cost:
            db.execute("UPDATE scans SET scan_status='failed', "
                       "scan_error='排队到执行时积分余额不足' WHERE scan_id=?", (scan_id,))
            db.commit()
            _discard_queue_payload(scan_id)
            return {'scan_id': scan_id, 'aborted': True}
        if not consume_credits(user_id, cost, ref_type='api_scan',
                               ref_id=str(scan_id),
                               remark='API扫描: 排队出队扣费'):
            db.execute("UPDATE scans SET scan_status='failed', "
                       "scan_error='积分扣减失败' WHERE scan_id=?", (scan_id,))
            db.commit()
            _discard_queue_payload(scan_id)
            return {'scan_id': scan_id, 'aborted': True}
        db.execute("UPDATE scans SET credits_spent=? WHERE scan_id=?", (cost, scan_id))
        db.commit()

    return {'scan_id': scan_id, 'user_id': user_id, 'language': language,
            'total_lines': total_lines, 't0': t0, 'cost': cost}


def _run_queued_scan(ctx):
    """线程入口：在独立 app_context 里执行已认领任务。"""
    with app.app_context():
        try:
            return _run_queued_scan_locked(ctx)
        except Exception as e:
            # 线程静默死亡会让任务悬挂；收敛成幂等失败 + 退款
            scan_id = ctx.get('scan_id')
            logger.exception('scan %s 排队执行线程异常: %s', scan_id, e)
            try:
                _fail_scan_once(scan_id, str(e), refund=True)
            except Exception:
                logger.exception('scan %s 线程异常收尾失败', scan_id)
            return False


def _run_queued_scan_locked(ctx, db=None):
    """执行已认领任务（调用方保证处于 app_context 中）。"""
    db = db or get_db()
    scan_id, user_id = ctx['scan_id'], ctx['user_id']
    language, total_lines = ctx['language'], ctx['total_lines']
    _t0, cost = ctx['t0'], ctx['cost']

    payload = _load_queue_payload(scan_id)
    if payload is None:
        db.execute("UPDATE scans SET scan_status='failed', "
                   "scan_error='排队载荷丢失' WHERE scan_id=? AND "
                   "scan_status IN (%s)" % IN_FLIGHT_SQL, (scan_id,))
        db.commit()
        if cost > 0:
            grant_credits(user_id, cost, ref_type='refund', ref_id=scan_id,
                          remark='API扫描失败退款')
        return True

    # 方案 B：片级持久化执行（逐片认领/落结果/可断点续跑）；
    # SCAN_CHUNK_MODE=off 时回滚到旧的整单内存循环。
    _ticker_stop = None
    _owner = None
    _epoch = None
    try:
        thresholds = _load_user_thresholds(db, user_id)
        # 排队任务出队时才真正开跑：缓存版本按此刻的规则/引擎/阈值口径落库，
        # 排队期间规则没变就仍可被后续同内容提交命中。
        _cv = _scan_cache.cache_version(thresholds)
        if 'cache_version' in _scan_columns(db):
            db.execute("UPDATE scans SET cache_version=? WHERE scan_id=? "
                       "AND cache_version IS NULL", (_cv, scan_id))
            db.commit()
        # 排队时带了「强制重扫」的任务，出队执行同样不吃文件级缓存
        _exec_cv = '' if payload.get('force_rescan') else _cv
        lang = payload.get('language') or language or 'auto'
        file_count = len(payload['code_files'])
        if _chunk_store_enabled():
            _owner = _scan_owner()
            _mark_scan_active(scan_id)
            _scan_chunks.store_plan(
                db, scan_id, _plan_scan_chunks(payload['code_files']))
            _epoch = _scan_chunks.claim_scan(
                db, scan_id, _owner, 300 + _scan_chunks.LEASE_GRACE_SECONDS)
            if _epoch is None:
                return True        # 认领前被取消：按已处理返回
            _ticker_stop = _start_progress_ticker(
                scan_id, total_lines,
                sum(len(v) for v in payload['code_files'].values()
                    if isinstance(v, str)),
                owner=_owner, epoch=_epoch)
            issues, r = _execute_persisted_chunks(
                scan_id, _owner, _epoch, lang, thresholds, user_id,
                total_lines or 0, file_count, cache_version=_exec_cv)
        else:
            _ticker_stop = _start_progress_ticker(
                scan_id, total_lines,
                sum(len(v) for v in payload['code_files'].values()
                    if isinstance(v, str)))
            issues, r = _execute_scan_in_chunks(
                scan_id, payload['code_files'], lang, thresholds, user_id,
                total_lines or 0, cache_version=_exec_cv)
        # 扣分与等级走主站同一出口（2026-11-23）。
        # 这里原来是第四套算法：自建扣分表（critical 10 / blocker 15 / high 5）
        # 加自建等级表（S 线 90，网页端是 95）。同一份代码走 API 和走网页
        # 拿到两个分数、两个等级，评级就不再是「等级」而是「看你从哪个门进来」。
        score = calculate_score(issues, available_brain_ids=None)
        grade = grade_of(score, None, is_vip=True,
                         file_count=file_count, total_lines=total_lines)
        _payload = json.dumps({'issues': issues, 'result': r},
                              ensure_ascii=False, default=str)
        if _chunk_store_enabled():
            # 守卫：运行中被取消/判死的，完成写入命中 0 行，结果丢弃、积分不退
            if not _finalize_scan_success(
                    scan_id, _payload, score, grade, len(issues),
                    time.time() - _t0, epoch=_epoch):
                logger.info('scan %s 完成结果被丢弃（已取消/接管）', scan_id)
        else:
            db.execute(
                "UPDATE scans SET results=?, score=?, grade=?, issue_count=?, "
                "scan_status='completed', scan_progress=100, "
                "scan_progress_text='扫描完成', duration_seconds=? "
                "WHERE scan_id=? AND scan_status='pending'",
                (_payload, score, grade, len(issues),
                 round(time.time() - _t0, 2), scan_id))
            db.commit()
    except _ScanFenced as e:
        # 结果晚到：任务已被取消/接管/判死。丢弃，不退款、不覆盖。
        logger.info('scan %s 结果丢弃（fencing）: %s', scan_id, e)
    except Exception as e:
        if _chunk_store_enabled() and _epoch is not None:
            # 幂等失败收敛：只有把 pending→failed 做成的那一次才退款
            _fail_scan_once(scan_id, str(e), epoch=_epoch)
        else:
            cur = db.execute("SELECT scan_status FROM scans WHERE scan_id=?",
                             (scan_id,)).fetchone()
            if cur and cur['scan_status'] == 'pending':
                db.execute("UPDATE scans SET scan_status='failed', scan_error=? "
                           "WHERE scan_id=?", (str(e)[:500], scan_id))
                db.commit()
                if cost > 0:
                    grant_credits(user_id, cost, ref_type='refund',
                                  ref_id=scan_id, remark='API扫描失败退款')
    finally:
        if _ticker_stop:
            _ticker_stop.set()
        if _chunk_store_enabled():
            _unmark_scan_active(scan_id)
        _discard_queue_payload(scan_id)
    return True


def _start_queued_scan(db, row):
    """兼容入口：同步认领 + 就地执行（单测/单任务调用）。

    生产调度器不再走这里，而是 _claim_queued_scan 后把 _run_queued_scan 丢给线程，
    这样长扫描不会阻塞 reaper / resume / 后续出队。
    """
    ctx = _claim_queued_scan(db, row)
    if ctx is None:
        return False
    if ctx.get('aborted'):
        return True
    return _run_queued_scan_locked(ctx, db)


def count_active_scans():
    """当前在跑的任务数（pending | running）。

    巡检脚本据此判断「此刻重启会不会打断客户」——官网进程里跑着扫描线程，
    重启等于把客户正在等的任务掐断。健康检查端点也把它透出来。
    2026-12-26 收口：网页异步扫描在库里写 running，必须一并计入，否则巡检
    会在网页大扫描进行中重启服务。
    """
    try:
        db = get_db()
        row = db.execute(
            "SELECT COUNT(*) FROM scans WHERE scan_status IN (%s)"
            % IN_FLIGHT_SQL).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def _lease_expression(db):
    """判活表达式 + 比较基准。

    有 lease_expires_at（迁移后）就用租约；租约为空时回退到「心跳 + 180 秒」，
    老库/测试桩没这列时退回旧的「心跳即时间戳」口径，保证灰度期可混跑。
    """
    cols = _scan_columns(db)
    if 'lease_expires_at' in cols:
        return cols, ("COALESCE(lease_expires_at, datetime(COALESCE("
                      "last_heartbeat_at, created_at), '+%d seconds'))"
                      % _HEARTBEAT_SILENCE_SECONDS), _now_str(), True
    return (cols, "COALESCE(last_heartbeat_at, created_at)",
            _now_str(-_HEARTBEAT_SILENCE_SECONDS), False)


def _reap_stale_scans():
    """卡死兜底：租约过期判死退款；排队超 24h 自动取消（从未扣费）。

    2026-12-26（方案 B）：
      · 在途状态统一为 pending | running，同一套租约判据；
      · 有片级明细的扫描（chunk_total>0）不在这里判死——由
        _resume_orphaned_scans 接管续跑，超过重试上限才失败退款；
      · 失败/退款走 _fail_scan_once 的原子状态变迁，天然幂等。
    """
    db = get_db()
    cols, expr, threshold, has_lease = _lease_expression(db)
    guard = (" AND COALESCE(chunk_total,0)=0"
             if (_chunk_store_enabled() and 'chunk_total' in cols) else "")
    stuck = db.execute(
        "SELECT scan_id FROM scans WHERE scan_status IN ('pending','running') "
        "AND %s < ?%s" % (expr, guard), (threshold,)).fetchall()
    for r in stuck:
        _fail_scan_once(
            r['scan_id'],
            '扫描中断：心跳停止超过 %d 秒，执行它的进程已不在'
            % _HEARTBEAT_SILENCE_SECONDS,
            refund=True,
            lease_expired_before=threshold if has_lease else None)
    # 遗留状态兜底：老版本代码写过 'scanning' 等当前已不再产生的状态，
    # 调度/占位/轮询/收割都只认 pending/queued——这类行会永久滞留。
    # 按同一套租约判活规则一并收割（不停更才判死）。
    # NULL 状态是老内部 API 的已交付历史单，明确排除，避免误判失败重复退款。
    legacy = db.execute(
        "SELECT scan_id, user_id, credits_spent FROM scans "
        "WHERE scan_status IS NOT NULL "
        "AND scan_status NOT IN ('completed','failed','cancelled','pending','queued','running') "
        "AND %s < ?" % expr, (threshold,)).fetchall()
    for r in legacy:
        sets = ["scan_status='failed'", "scan_error=?"]
        params = ['扫描中断：心跳停止超过 %d 秒，执行它的进程已不在'
                  % _HEARTBEAT_SILENCE_SECONDS]
        if 'scan_epoch' in cols:
            sets.append("scan_epoch=COALESCE(scan_epoch,0)+1")
        if 'refunded_at' in cols:
            sets.append("refunded_at=?")
            params.append(_now_str())
        if 'lease_owner' in cols:
            sets += ["lease_owner=NULL", "lease_expires_at=NULL"]
        done = db.execute(
            "UPDATE scans SET %s WHERE scan_id=? AND scan_status IS NOT NULL "
            "AND scan_status NOT IN ('completed','failed','cancelled','pending','queued','running')"
            % ", ".join(sets), tuple(params + [r['scan_id']])).rowcount
        db.commit()
        if done and (r['credits_spent'] or 0) > 0:
            grant_credits(r['user_id'], r['credits_spent'], ref_type='refund',
                          ref_id=r['scan_id'], remark='API扫描超时退款(遗留状态兜底)')
    db.execute(
        "UPDATE scans SET scan_status='cancelled', "
        "scan_error='排队超过24小时自动取消' "
        "WHERE scan_status='queued' AND created_at < datetime('now','+8 hours','-1 day')")
    db.commit()


def _resume_scan_worker(scan_id, owner, epoch):
    """重启/接管后从第一个未完成片续跑（已完成片不重跑）。"""
    with app.app_context():
        ticker = None
        try:
            db = get_db()
            _cv_expr = ("cache_version" if 'cache_version' in _scan_columns(db)
                        else "NULL AS cache_version")
            row = db.execute(
                "SELECT user_id, total_lines, file_count, language, %s "
                "FROM scans WHERE scan_id=?" % _cv_expr, (scan_id,)).fetchone()
            if not row:
                return
            t0 = time.time()
            ticker = _start_progress_ticker(
                scan_id, row['total_lines'] or 0, 0, owner=owner, epoch=epoch)
            thresholds = _load_user_thresholds(db, row['user_id'])
            issues, r = _execute_persisted_chunks(
                scan_id, owner, epoch, row['language'] or 'auto', thresholds,
                row['user_id'], row['total_lines'] or 0, row['file_count'] or 0,
                cache_version=row['cache_version'])
            score = calculate_score(issues, available_brain_ids=None)
            grade = grade_of(score, None, is_vip=True,
                             file_count=row['file_count'] or 0,
                             total_lines=row['total_lines'] or 0)
            if not _finalize_scan_success(
                    scan_id, json.dumps({'issues': issues, 'result': r},
                                        ensure_ascii=False, default=str),
                    score, grade, len(issues), time.time() - t0, epoch=epoch):
                logger.info('scan %s 续跑完成结果被丢弃（已取消/接管）', scan_id)
        except _ScanFenced as e:
            logger.info('scan %s 续跑放弃（fencing）: %s', scan_id, e)
        except Exception as e:
            logger.warning('scan %s 续跑失败: %s', scan_id, e)
            _fail_scan_once(scan_id, str(e), epoch=epoch)
            try:
                _scan_chunks.abandon_chunks(get_db(), scan_id)
            except Exception:
                pass
        finally:
            if ticker:
                ticker.set()
            _unmark_scan_active(scan_id)


def _resume_orphaned_scans():
    """接管重启遗留：租约过期且有片级明细的 pending 扫描从断点续跑。

    单进程模型下「本进程正在执行」用内存登记表排除；租约 + scan_epoch
    保证即使两个调度器同时来抢，也只有一个能写结果。
    """
    if not _chunk_store_enabled():
        return 0
    db = get_db()
    cols, expr, threshold, _has_lease = _lease_expression(db)
    if not {'chunk_total', 'lease_expires_at', 'scan_epoch', 'lease_owner'} <= cols:
        return 0     # 还没跑迁移的老库：交给旧收割逻辑，不做续跑
    rows = db.execute(
        "SELECT scan_id FROM scans WHERE scan_status='pending' "
        "AND COALESCE(chunk_total,0)>0 AND %s < ?" % expr, (threshold,)).fetchall()
    started = 0
    for r in rows:
        scan_id = r['scan_id']
        # 本进程登记为活跃、但租约已经过期 = 执行线程卡死（或心跳线程停续租）。
        # 不能因为"登记还在"就既不续跑也不收割——那样卡死的单会永久悬挂。
        # 接管会 bump scan_epoch，旧线程晚到的写入被 fencing 拒绝。
        if _is_scan_active(scan_id):
            logger.warning('scan %s 本进程执行者租约已过期，疑似卡死，强制接管续跑',
                           scan_id)
            _unmark_scan_active(scan_id)
        if _scan_chunks.unfinished_count(db, scan_id) == 0:
            # 所有片都已完成、整单没收尾（崩在合并/落库前）：直接交付
            payloads = _scan_chunks.completed_payloads(db, scan_id)
            row = db.execute(
                "SELECT user_id, total_lines, file_count FROM scans WHERE scan_id=?",
                (scan_id,)).fetchone()
            if not payloads or not row:
                continue
            epoch = _scan_chunks.claim_scan(
                db, scan_id, _scan_owner(),
                300 + _scan_chunks.LEASE_GRACE_SECONDS)
            if epoch is None:
                continue
            issues, res = _merge_issue_payloads(payloads, row['file_count'] or 0)
            score = calculate_score(issues, available_brain_ids=None)
            grade = grade_of(score, None, is_vip=True,
                             file_count=row['file_count'] or 0,
                             total_lines=row['total_lines'] or 0)
            _finalize_scan_success(
                scan_id, json.dumps({'issues': issues, 'result': res},
                                    ensure_ascii=False, default=str),
                score, grade, len(issues), 0, epoch=epoch)
            continue
        if _scan_chunks.max_attempts(db, scan_id) >= _scan_chunks.MAX_CHUNK_ATTEMPTS:
            _fail_scan_once(
                scan_id,
                '扫描中断：同一分片连续失败 %d 次，已终止并退款'
                % _scan_chunks.MAX_CHUNK_ATTEMPTS, refund=True)
            _scan_chunks.abandon_chunks(db, scan_id)
            continue
        owner = _scan_owner()
        epoch = _scan_chunks.claim_scan(
            db, scan_id, owner, 300 + _scan_chunks.LEASE_GRACE_SECONDS)
        if epoch is None:
            continue
        _mark_scan_active(scan_id)
        _threading.Thread(
            target=_resume_scan_worker, args=(scan_id, owner, epoch),
            daemon=True, name='scan-resume-%s' % str(scan_id)[:20]).start()
        started += 1
        logger.info('scan %s 检测到重启遗留，从断点续跑（epoch=%s）',
                    scan_id, epoch)
    return started


def _queue_dispatcher_loop():
    while True:
        try:
            with app.app_context():
                _resume_orphaned_scans()
                _reap_stale_scans()
                _dispatch_queued_scans()
        except Exception as e:
            try:
                logger.exception('queue dispatcher error: %s', e)
            except Exception:
                pass
        time.sleep(2)


def _log_dispatcher_owner():
    """记下是谁启动了调度器。

    调度器会认领并执行排队任务，全局只该有一个。2026-11-14 之前本函数在**模块导入时**
    就被调用，于是任何 `from modules import api` 的进程（QA 的 pytest、巡检脚本、
    工具脚本）都会抢队列任务，还会把生产在途任务当成「自己重启前的遗留」清掉。
    现在只在服务入口 app.py 里启动；谁再在别处起，这条日志会点名。
    """
    try:
        me = _os.getpid()
        cmd = _proc_cmdline(me)
        ppid = 0
        try:
            with open('/proc/%d/stat' % me, 'rb') as f:
                ppid = int(f.read().rsplit(b') ', 1)[-1].split()[1])
        except Exception:
            pass
        log_dir = _os.path.join(
            _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), 'logs')
        _os.makedirs(log_dir, exist_ok=True)
        with open(_os.path.join(log_dir, 'dispatcher_owner.log'), 'a',
                  encoding='utf-8') as f:
            f.write('[%s] pid=%d ppid=%d cmd=%s parent=%s\n' % (
                datetime.now().strftime('%Y-%m-%d %H:%M:%S'), me, ppid,
                cmd, _proc_cmdline(ppid)))
    except Exception:
        pass


def _proc_cmdline(pid):
    try:
        with open('/proc/%d/cmdline' % int(pid), 'rb') as f:
            return f.read().replace(b'\x00', b' ').decode('utf-8', 'replace').strip()[:200]
    except Exception:
        return ''


def start_queue_dispatcher(quiet=False):
    """启动队列调度器。只许服务入口 app.py / gunicorn 启动钩子调用。

    返回 True 表示由本进程启动；False 表示已有本进程线程或锁被其他进程持有。
    多 worker 场景下每个进程都会走到这里，但只有拿到 flock 的那一个真正起线程，
    其余进程保持「没有调度器」的干净状态，不会抢任务、不会互相判死。
    """
    if _dispatcher_guard.is_set():
        return False
    if not _acquire_dispatcher_lock(quiet=quiet):
        return False
    _dispatcher_guard.set()
    _log_dispatcher_owner()
    _threading.Thread(target=_queue_dispatcher_loop, daemon=True,
                      name='scan-queue-dispatcher').start()
    return True


def _status_queued(resp, db, row, scan_id):
    """排队状态：补充队列位置、预计等待、取消链接。"""
    resp['queue_position'] = _queue_position(
        db, row['created_at'], row['total_lines'], row['rid'])
    resp['credits_used'] = 0
    resp['server_slots'] = _slot_limit()
    resp['fast_lane'] = (row['total_lines'] or 0) <= 2000
    # 预计等待：SQL 聚合（在途 pending|running + 排队 queued 一起算）
    resp['estimated_wait_seconds'] = _queued_wait_seconds(db)
    # 耗时口径：elapsed 从提交时间算起（排队也算客户在等）
    resp['elapsed_seconds'] = int(total_elapsed_seconds(
        row['created_at'], row['started_at'], row['duration_seconds'], 'queued'))
    resp['message'] = (
        '排队中（不扣积分）。%s轮到自动开始；可随时免费取消'
        % ('小任务优先通道，' if (row['total_lines'] or 0) <= 2000 else ''))
    resp['cancel_url'] = '/api/v1/scan/%s/cancel' % scan_id


def _status_pending(resp, row):
    """执行中状态：补充已用时、预计剩余。"""
    resp['credits_used'] = row['credits_spent'] or 0
    _est = _estimate_scan_seconds(row['total_lines'], row['tb'])
    # elapsed 是真实总耗时（排队 + 已执行），不是只算引擎时间
    _elapsed = total_elapsed_seconds(
        row['created_at'], row['started_at'], row['duration_seconds'], 'pending')
    resp['elapsed_seconds'] = int(_elapsed)
    resp['estimated_total_seconds'] = int(_est)
    resp['estimated_remaining_seconds'] = max(0, int(_est - _elapsed))
    if not resp.get('progress_text'):
        resp['progress_text'] = '代码分析中'


def _status_completed(resp, row):
    """完成状态：重建完整扫描报告。"""
    try:
        blob = json.loads(row['results'])
        result = (blob.get('result')
                  if isinstance(blob, dict) and isinstance(blob.get('result'), dict)
                  else blob)
        issues = blob.get('issues') or (
            result.get('issues', []) if isinstance(result, dict) else [])
        names = json.loads(row['files_meta']) if row['files_meta'] else []
        scan_ctx = {
            'issues': issues,
            'result': result if isinstance(result, dict) else {'issues': issues},
            'code_files': {n: '' for n in names},
            'total_lines': row['total_lines'] or 0,
            'scan_cost': row['credits_spent'] or 0,
            'user_id': row['user_id'],
            'language': row['language'] or 'auto',
        }
        full, _sc = _build_scan_response(scan_ctx)
        resp.update(full)
        resp['status'] = 'completed'
        resp['credits_used'] = row['credits_spent'] or 0
        # 终态 elapsed：排队 + 执行（固定值，不随刷新变大）
        resp['elapsed_seconds'] = int(total_elapsed_seconds(
            row['created_at'], row['started_at'], row['duration_seconds'], 'completed'))
        resp['duration_seconds'] = round(float(row['duration_seconds'] or 0), 2)
        # 异步任务请求过基线时，在这里补增量（baseline_ref 由提交时解析后落库）
        try:
            _bref = row['baseline_ref']
        except (IndexError, KeyError):
            _bref = None
        if _bref:
            _db = get_db()
            resp['incremental'] = findings.build_incremental(
                _db, row['user_id'], issues, _bref, None)
    except Exception as e:
        resp['result_error'] = '结果重建失败: %s' % e
        resp['score'] = row['score']
        resp['grade'] = row['grade']
        resp['total_issues'] = row['issue_count']


@api_bp.route('/api/v1/scan/status/<scan_id>', methods=['GET'])
def api_scan_status(scan_id):
    """API 钥匙版任务状态查询（排队位置 / 进度 / 完成后交付完整结果）。"""
    api_key = request.headers.get('X-API-Key', '')
    user_info = validate_api_key(api_key)
    if not user_info:
        return jsonify({'error': '无效或未激活的 API Key'}), HTTP_UNAUTHORIZED
    db = get_db()
    row = db.execute(
        "SELECT user_id, scan_status, scan_progress, scan_progress_text, scan_error, "
        "score, grade, issue_count, results, credits_spent, created_at, total_lines, "
        "file_count, files_meta, language, rowid AS rid, COALESCE(total_bytes, 0) AS tb, "
        "started_at, duration_seconds, baseline_ref "
        "FROM scans WHERE scan_id=?",
        (scan_id,)).fetchone()
    if not row or row['user_id'] != user_info['user_id']:
        return jsonify({'error': '扫描记录不存在'}), HTTP_NOT_FOUND
    st = row['scan_status'] or 'unknown'
    resp = {'scan_id': scan_id, 'status': st,
            'progress': row['scan_progress'] or 0,
            'progress_text': row['scan_progress_text'] or '',
            # staging 复现：探针/前端读 scan_error，但响应只给了 error 键，字段直接缺失。
            # 两个键都保留：scan_error 与库字段同名，error 兼容已有客户端。
            'scan_error': row['scan_error'],
            # 提交时间永远取 created_at；started_at 是真正开始执行的时间
            'submitted_at': row['created_at'],
            'started_at': row['started_at']}
    if row['scan_error']:
        resp['error'] = row['scan_error']
    if st == 'queued':
        _status_queued(resp, db, row, scan_id)
    elif st == 'pending':
        _status_pending(resp, row)
    elif st == 'completed':
        _status_completed(resp, row)
    elif st in ('failed', 'cancelled'):
        resp['credits_used'] = row['credits_spent'] or 0
        resp['elapsed_seconds'] = int(total_elapsed_seconds(
            row['created_at'], row['started_at'], row['duration_seconds'], st))
    return jsonify(resp)


@api_bp.route('/api/v1/scan/<scan_id>/cancel', methods=['POST'])
def api_cancel_scan(scan_id):
    """取消任务：排队中免费取消；运行中取消不退积分、结果丢弃。"""
    api_key = request.headers.get('X-API-Key', '')
    user_info = validate_api_key(api_key)
    if not user_info:
        return jsonify({'error': '无效或未激活的 API Key'}), HTTP_UNAUTHORIZED
    user_id = user_info['user_id']
    db = get_db()
    row = db.execute(
        "SELECT user_id, scan_status, credits_spent FROM scans WHERE scan_id=?",
        (scan_id,)).fetchone()
    if not row or row['user_id'] != user_id:
        return jsonify({'error': '扫描记录不存在'}), HTTP_NOT_FOUND
    st = row['scan_status']
    if st == 'queued':
        db.execute(
            "UPDATE scans SET scan_status='cancelled', "
            "scan_error='用户取消（排队中，全程未扣费）' "
            "WHERE scan_id=? AND scan_status='queued'", (scan_id,))
        db.commit()
        _discard_queue_payload(scan_id)
        return jsonify({
            'status': 'cancelled', 'scan_id': scan_id,
            'charged': 0, 'refunded': 0,
            'message': '排队任务已取消，全程未扣积分'}), HTTP_OK
    if st in ('pending', 'running'):
        # 运行中取消：状态翻转 + epoch+1 + 作废未完成片。
        # 旧执行者的迟到结果会被 fencing 拒绝，结果丢弃、积分不退（用户拍板）。
        _mark_scan_cancelled(
            db, scan_id, '用户取消（运行中中断，积分不退）',
            statuses=('pending', 'running'))
        return jsonify({
            'status': 'cancelled', 'scan_id': scan_id,
            'charged': row['credits_spent'] or 0, 'refunded': 0,
            'message': '运行中任务已标记取消，已扣积分不退回，扫描结果将不再交付'}), HTTP_OK
    return jsonify({'error': '任务已结束，无法取消', 'status': st}), HTTP_BAD_REQUEST


# 调度器不在这里启动：模块被任何进程导入（测试、巡检、工具脚本）都不该起调度线程。
# 服务入口见 app.py 的 __main__。

def _replay_scan_or_none(user_id, code_files, language, content_hash,
                         cache_version=None, force_rescan=False):
    """同内容短路：缓存命中直接回结果；在途同内容直接给在途任务。

    返回 (response, status) 或 None（未命中，继续真实扫描）。

    2026-12-30 第一阶段提速口径：
      · 任何大小（含 >1MB / >200 文件）都允许命中「已完成」的同内容缓存；
      · 命中即回结果，标注 cached=true，不 sleep、不扣费；
      · force_rescan=True 跳过已完成缓存（在途幂等仍然保留，避免重复入队）。
    旧实现在大包上不复用、在小包上按首次耗时"表演"一遍再扣费，两者都被
    这条口径取代。
    """
    _db = get_db()
    _row = _find_inflight_scan(_db, user_id, content_hash)
    if _row is not None:
        return jsonify({
            'status': 'processing',
            'scan_id': _row['scan_id'],
            'cached': False,
            'idempotent_replay': True,
            'credits_used': 0,
            'message': '相同内容的扫描已在队列中或正在进行，请直接轮询该任务（不会重复扣费）',
            'poll_url': '/api/v1/scan/status/%s' % _row['scan_id'],
        }), HTTP_OK
    if force_rescan:
        return None
    _prev = _find_cached_scan(_db, user_id, content_hash, cache_version)
    if _prev is None:
        return None
    _rep = _replay_scan_response(_prev, user_id)
    if _rep is None:
        return None
    _rep.update({
        'status': 'completed',
        'cached': True,
        'idempotent_replay': True,
        'credits_used': 0,
        'cache_version': cache_version,
        'message': ('相同内容命中缓存，直接返回上次检测结果；本次未重复检测、未扣积分。'
                    '需要以当前规则重新检测请传 force_rescan=true。'),
    })
    return jsonify(_rep), HTTP_OK


def _check_scan_limits(code_files, total_lines):
    """单次提交能力边界校验。超限返回 (response, 413)，否则返回 None。"""
    _MAX_FILES = SCAN_MAX_FILES
    _MAX_BYTES = SCAN_MAX_BYTES
    _MAX_LINES = SCAN_MAX_LINES
    _total_bytes = sum(len(v) for v in code_files.values() if isinstance(v, str))
    if not (len(code_files) > _MAX_FILES or _total_bytes > _MAX_BYTES
            or total_lines > _MAX_LINES):
        return None, _total_bytes
    _over = []
    if len(code_files) > _MAX_FILES:
        _over.append('文件数 %d > %d' % (len(code_files), _MAX_FILES))
    if _total_bytes > _MAX_BYTES:
        _over.append('代码量 %.1fMB > 10MB' % (_total_bytes / 1024.0 / 1024.0))
    if total_lines > _MAX_LINES:
        _over.append('有效行数 %d > %d' % (total_lines, _MAX_LINES))
    return jsonify({
        'error': '单次提交超出极限规模',
        'reason': '；'.join(_over),
        'limit': {'files': _MAX_FILES, 'bytes': _MAX_BYTES, 'lines': _MAX_LINES},
        'yours': {'files': len(code_files), 'bytes': _total_bytes,
                  'lines': total_lines},
        'message': ('单次极限为 %d 个文件 / 10MB / %d 行，您的提交已超出。'
                    '普通项目请直接整包提交（文件大只是检查时间更长）；'
                    '超出此规模请联系管理员定制扫描。'
                    % (_MAX_FILES, _MAX_LINES)),
        'credits_used': 0,
    }), 413


def _enqueue_if_busy(user_id, code_files, language, total_lines, content_hash,
                     _total_bytes, scan_cost, _chunked, baseline_ref=None,
                     force_rescan=False):
    """排队闸门：同账号串行 + 服务器槽位限制。需排队返回 (response, HTTP_OK)，否则 None。"""
    _qdb = get_db()
    # 在途口径统一：pending | running 都是「正在执行」，排队另计
    _my_active = _qdb.execute(
        "SELECT COUNT(*) FROM scans WHERE user_id=? "
        "AND scan_status IN (%s)" % ACTIVE_SQL, (user_id,)).fetchone()[0]
    _running = _qdb.execute(
        "SELECT COUNT(*) FROM scans WHERE scan_status IN (%s)"
        % IN_FLIGHT_SQL).fetchone()[0]
    _slots = _slot_limit()
    if not (_my_active or _running >= _slots):
        return None
    _qid = _enqueue_scan(_qdb, user_id, code_files, language, total_lines,
                     content_hash, _total_bytes, baseline_ref=baseline_ref,
                     force_rescan=force_rescan)
    _qm = _qdb.execute(
        "SELECT created_at, rowid AS rid FROM scans WHERE scan_id=?", (_qid,)).fetchone()
    _pos = _queue_position(_qdb, _qm['created_at'], total_lines, _qm['rid'])
    # 预计等待：P1-2 用一条 SQL 聚合算出队列总耗时，不再把队列拉进 Python 逐行求和
    _eta_seconds = _queued_wait_seconds(_qdb)
    return jsonify({
        'status': 'queued',
        'scan_id': _qid,
        'queue_position': _pos,
        'credits_used': 0,
        'queue_reason': ('您的账号已有任务在跑或在排队（同一账号串行执行）'
                         if _my_active else '服务器并行槽位已满，按提交顺序排队'),
        'server_slots': _slots,
        'fast_lane': total_lines <= 2000,
        'estimated_wait_seconds': _eta_seconds,
        'message': ('%s；本任务已入队（排队不扣积分，轮到执行时扣 %d 分）%s；排队中可随时免费取消%s'
                    % ('您的账号已有任务在跑或在排队（同一账号串行执行）'
                       if _my_active else '服务器当前有任务在执行，按提交顺序排队',
                       scan_cost,
                       '，小任务优先插队' if total_lines <= 2000 else '',
                       '；代码量较大，将逐文件依次检查，耗时会更长' if _chunked else '')),
        'poll_url': '/api/v1/scan/status/%s' % _qid,
        'cancel_url': '/api/v1/scan/%s/cancel' % _qid,
    }), HTTP_OK


def _start_async_scan(user_id, key_id, code_files, language, user_thresholds,
                      total_lines, content_hash, credits_used, _chunked,
                      baseline_ref=None, scan_id=None, cache_version=None,
                      file_cache_version=None):
    """异步扫描：>100KB 立即返回 scan_id，后台线程执行。返回 (response, HTTP_OK)。"""
    db = get_db()
    total_code_size = sum(len(v) for v in code_files.values() if isinstance(v, str))
    scan_id = scan_id or _new_api_scan_id(user_id)
    _cols = ["scan_id", "user_id", "title", "file_count", "files_meta",
             "results", "score", "grade", "issue_count", "language",
             "created_at", "credits_spent", "total_lines", "scan_mode",
             "source", "scan_status", "content_hash", "total_bytes",
             "baseline_ref"]
    _vals = [scan_id, user_id, f"API扫描({len(code_files)}个文件)", len(code_files),
             json.dumps(list(code_files.keys()), ensure_ascii=False),
             '[]', 0, '', 0, language,
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             credits_used, total_lines, 'full', 'api', 'pending',
             content_hash, int(total_code_size or 0), baseline_ref]
    if 'cache_version' in _scan_columns(db):
        _cols.append('cache_version')
        _vals.append(cache_version)
    db.execute(
        "INSERT INTO scans (%s) VALUES (%s)"
        % (", ".join(_cols), ", ".join(["?"] * len(_vals))), tuple(_vals))
    db.commit()

    def _bg_scan():
        _t_bg = time.time()
        db = get_db()          # 后台线程必须取自己的连接（不能复用请求上下文的 g）
        ticker = None
        owner = None
        epoch = None
        try:
            if _chunk_store_enabled():
                # 方案 B：先落切片计划再认领整单（epoch 为 fencing 令牌），
                # 之后逐片认领/落结果/推进游标；进程重启可从第一个未完成片续跑。
                _mark_scan_active(scan_id)
                _scan_chunks.store_plan(db, scan_id, _plan_scan_chunks(code_files))
                owner = _scan_owner()
                epoch = _scan_chunks.claim_scan(
                    db, scan_id, owner, 300 + _scan_chunks.LEASE_GRACE_SECONDS)
                if epoch is None:
                    return
                ticker = _start_progress_ticker(
                    scan_id, total_lines, total_code_size,
                    owner=owner, epoch=epoch)
                issues, r = _execute_persisted_chunks(
                    scan_id, owner, epoch, language, user_thresholds,
                    user_id, total_lines, len(code_files),
                    cache_version=file_cache_version)
            else:
                ticker = _start_progress_ticker(
                    scan_id, total_lines, total_code_size)
                issues, r = _execute_scan_in_chunks(
                    scan_id, code_files, language, user_thresholds,
                    user_id, total_lines, cache_version=file_cache_version)
            # 同上一处：扣分与等级都走主站出口，不再自算一套。
            score = calculate_score(issues, available_brain_ids=None)
            grade = grade_of(score, None, is_vip=True,
                             file_count=len(code_files), total_lines=total_lines)
            _payload = json.dumps({'issues': issues, 'result': r},
                                  ensure_ascii=False, default=str)
            if _chunk_store_enabled():
                if not _finalize_scan_success(
                        scan_id, _payload, score, grade, len(issues),
                        time.time() - _t_bg, epoch=epoch):
                    logger.info('scan %s 完成结果被丢弃（已取消/接管）', scan_id)
            else:
                _db = get_db()
                _db.execute(
                    "UPDATE scans SET results=?, score=?, grade=?, issue_count=?, "
                    "scan_status='completed', scan_progress=100, "
                    "scan_progress_text='扫描完成', duration_seconds=? "
                    "WHERE scan_id=? AND scan_status='pending'",
                    (_payload, score, grade, len(issues),
                     round(time.time() - _t_bg, 2), scan_id))
                _db.commit()
        except _ScanFenced as e:
            logger.info('scan %s 结果丢弃（fencing）: %s', scan_id, e)
        except Exception as e:
            try:
                if _chunk_store_enabled() and epoch is not None:
                    _fail_scan_once(scan_id, str(e), epoch=epoch)
                else:
                    _db = get_db()
                    _db.execute(
                        "UPDATE scans SET scan_status='failed', scan_error=? "
                        "WHERE scan_id=? AND scan_status='pending'",
                        (str(e)[:500], scan_id))
                    _db.commit()
                    if credits_used > 0:
                        _refund_once(_db, user_id, scan_id, credits_used,
                                     'API扫描失败退款')
                        _db.commit()
            except Exception as e2:
                logger.exception('_bg_scan 收尾失败: %s (原异常: %s)', e2, e)
        finally:
            if ticker:
                ticker.set()
            if _chunk_store_enabled():
                _unmark_scan_active(scan_id)

    def _bg_scan_with_ctx():
        # 后台线程无请求上下文，get_db() 依赖 flask.g -> 必须包 app_context
        with app.app_context():
            _bg_scan()
    import threading
    threading.Thread(target=_bg_scan_with_ctx, daemon=True).start()

    return jsonify({
        'status': 'processing',
        'scan_id': scan_id,
        'message': (f'大项目扫描已提交（{total_code_size/1024:.0f}KB，{total_lines} 行'
                    + ('，将逐文件依次检查' if _chunked else '')
                    + '）。请轮询获取结果，进度会显示正在检查哪些文件'),
        'poll_url': f'/api/v1/scan/status/{scan_id}',
        'cancel_url': f'/api/v1/scan/{scan_id}/cancel',
        'estimated_seconds': int(_estimate_scan_seconds(total_lines, total_code_size)),
        'credits_used': credits_used,
    }), HTTP_OK


def _run_sync_scan(user_id, key_id, code_files, language, user_thresholds,
                   total_lines, content_hash, credits_used, scan_id=None,
                   file_cache_version=None):
    """同步扫描：<100KB 阻塞执行。成功返回 (issues, result)；失败返回 (None, response, 503)。"""
    db = get_db()
    # 退款 ref_id 统一用 scan_id（2026-12-26 产品口径）。扣费前已生成并传给
    # 本函数，失败退款、失败留痕、成功历史共用同一个 id。
    _fid = scan_id or _new_api_scan_id(user_id)
    try:
        _sync_issues, result = _execute_scan_in_chunks(
            None, code_files, language, user_thresholds, user_id, total_lines,
            cache_version=file_cache_version)
        return _sync_issues, result
    except ScanEngineError as e:
        if credits_used > 0:
            _refund_once(db, user_id, _fid, credits_used, 'API扫描失败退款',
                         legacy_key_id=key_id)
        # 5.1 修复（2026-10-23）：同步失败也留痕——扣过费的扫描必须有账可查，
        # 不能只退款了事（历史上 43% 失败率无任何扫描记录，客户无从对账）
        try:
            _fnames = list(code_files.keys())
            db.execute(
                "INSERT INTO scans (scan_id, user_id, title, file_count, "
                "files_meta, results, score, grade, issue_count, language, "
                "created_at, credits_spent, total_lines, scan_mode, source, "
                "scan_status, scan_error, content_hash) "
                "VALUES (?, ?, ?, ?, ?, '[]', 0, '', 0, ?, ?, 0, ?, 'full', "
                "'api', 'failed', ?, ?)",
                (_fid, user_id,
                 ("%s 等 %d 个文件" % (_fnames[0], len(_fnames)))
                 if len(_fnames) > 1 else (_fnames[0] if _fnames else "API扫描"),
                 len(_fnames),
                 json.dumps(_fnames, ensure_ascii=False),
                 language,
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 total_lines, str(e)[:500], content_hash)
            )
        except Exception as _se:
            logger.exception("failed-scan 落库失败: %s", _se)
        db.commit()
        return None, jsonify({
            'error': '扫描服务暂时不可用，请稍后重试',
            'detail': str(e),
        }), 503


@api_bp.route('/api/v1/scan', methods=['POST'])
def api_scan():
    """Scan API endpoint with credits system."""
    _t_start = time.time()
    # 1. 参数验证
    user_info, code_files, language, err = _validate_api_scan_request()
    if err:
        return err

    user_id = user_info['user_id']
    key_id = user_info['id']

    # 限流（此前 _check_rate_limit 是死代码，拿到 key 就能无限刷）
    _key_raw = request.headers.get('X-API-Key', '')
    _allowed, _remain, _retry = _check_rate_limit(_rate_limit_subject(_key_raw))
    if not _allowed:
        return _rate_limited_response(_retry)

    # 增量扫描参数（默认关闭：不传就是原来的行为，客户无感）
    _body = request.get_json(silent=True) or {}
    _baseline_scan_id = str(_body.get('baseline_scan_id') or '').strip()[:128]
    _baseline_git_sha = str(_body.get('baseline_git_sha') or '').strip()[:64]
    _baseline_ref = None
    if _baseline_scan_id or _baseline_git_sha:
        _baseline_ref = findings.find_baseline_scan(
            get_db(), user_id, _baseline_scan_id or None, _baseline_git_sha or None
        ) or (_baseline_scan_id or _baseline_git_sha)

    content_hash = _scan_fingerprint(code_files, language)
    # 阈值参与检测：阈值变了，缓存版本也要变（否则拿旧阈值结论顶新阈值）
    user_thresholds = _load_user_thresholds(get_db(), user_id)
    _cache_version = _scan_cache.cache_version(user_thresholds)
    _force_rescan = _force_rescan_requested(_body)
    # 强制重扫：两层缓存都不吃（整包缓存 + 文件级缓存），新结论照常写回缓存
    _file_cache_version = '' if _force_rescan else _cache_version
    _replay = _replay_scan_or_none(
        user_id, code_files, language, content_hash,
        cache_version=_cache_version,
        force_rescan=_force_rescan)
    if _replay is not None:
        return _replay

    # 2. 计算费用
    total_lines = sum(
        sum(1 for ln in c.split('\n') if ln.strip())
        for c in code_files.values() if isinstance(c, str)
    )
    scan_cost = calculate_scan_cost(total_lines, is_full_scan=True, user_id=user_id)

    # 单次提交能力边界（硬顶防失控；正常多大的项目都整包收下、自动分片）
    _limit_resp = _check_scan_limits(code_files, total_lines)
    if _limit_resp[0] is not None:
        return _limit_resp
    _total_bytes = _limit_resp[1]

    # 分片是内部机制，对客户不可见（进度只说在检查哪些文件，不说分了几片）
    _chunks = _plan_scan_chunks(code_files)
    _chunked = len(_chunks) > 1

    # 排队闸门（排队不扣积分，出队真正开始跑才扣）
    _q_resp = _enqueue_if_busy(user_id, code_files, language, total_lines,
                               content_hash, _total_bytes, scan_cost, _chunked,
                               baseline_ref=_baseline_ref,
                               force_rescan=_force_rescan)
    if _q_resp is not None:
        return _q_resp

    # 3. 扣除积分
    # 扣费前先定 scan_id：流水 ref_id 必须从一开始就是 scan_id。旧逻辑先扣费、
    # 后生成 scan_id，回放卡死时只留下 ref_id=NULL 的孤儿扣费，事后挂不回任务。
    scan_id = _new_api_scan_id(user_id)
    db = get_db()
    credits_used, err = _process_api_credits(user_id, scan_cost, scan_id=scan_id)
    if err:
        return err

    # 5. 调用扫描引擎（大项目走异步模式）
    total_code_size = sum(len(v) for v in code_files.values() if isinstance(v, str))
    ASYNC_THRESHOLD = 100 * 1024  # 100KB以上走异步
    if total_code_size >= ASYNC_THRESHOLD:
        return _start_async_scan(user_id, key_id, code_files, language,
                                 user_thresholds, total_lines, content_hash,
                                 credits_used, _chunked,
                                 baseline_ref=_baseline_ref, scan_id=scan_id,
                                 cache_version=_cache_version,
                                 file_cache_version=_file_cache_version)

    # 同步模式（<100KB，客户契约：POST 阻塞直到返回完整报告）
    _sync_result = _run_sync_scan(user_id, key_id, code_files, language,
                                  user_thresholds, total_lines, content_hash,
                                  credits_used, scan_id=scan_id,
                                  file_cache_version=_file_cache_version)
    if len(_sync_result) == 3:  # 出错时返回 (None, error_response, status)
        return _sync_result[1], _sync_result[2]
    issues, result = _sync_result

    issues = result.get('issues', [])

    # 6. 构建响应 + 保存历史
    scan_ctx = {
        'issues': issues, 'result': result, 'code_files': code_files,
        'total_lines': total_lines, 'scan_cost': credits_used,
        'user_id': user_id, 'language': language,
        'content_hash': content_hash,
        'cache_version': _cache_version,
        'duration_seconds': time.time() - _t_start,
        # 与扣费流水、失败退款共用扣费前生成的 scan_id（2026-12-30 口径）
        'scan_id': scan_id,
        # 未请求基线时为 None：响应里 incremental 字段就是 null，与旧版一致
        'incremental': findings.build_incremental(
            db, user_id, issues, _baseline_scan_id or None,
            _baseline_git_sha or None) if _baseline_ref else None,
    }
    try:
        response, score = _build_scan_response(scan_ctx)
        _update_key_usage(db, key_id)
        _save_api_scan_history(db, scan_ctx, score, response['grade'])
    except Exception as e:
        import traceback
        app.logger.error('API scan result error: %s\n%s', e, traceback.format_exc())
        if credits_used > 0:
            _refund_once(db, user_id, scan_ctx['scan_id'], credits_used,
                         'API scan result error refund')
            db.commit()
        return jsonify({'error': 'Scan result error, credits refunded'}), 500

    return jsonify(response), HTTP_OK



def _build_sarif_response(response, version="1.0.0"):
    """将扫描响应转换为 SARIF 2.1.0 格式"""
    issues = response.get("issues", [])
    
    # Build rules (deduplicated)
    rules = []
    seen_rules = set()
    for issue in issues:
        rule_id = issue.get("check_id", "UNKNOWN")
        if rule_id not in seen_rules:
            seen_rules.add(rule_id)
            rules.append({
                "id": rule_id,
                "shortDescription": {
                    "text": issue.get("title", issue.get("message", ""))
                },
                "properties": {
                    "brain_id": issue.get("brain_id", ""),
                    "brain_name": brain_label(issue.get("brain_id", "")),
                    "priority": issue.get("priority", "P3"),
                }
            })
    
    # Map severity to SARIF level
    severity_to_level = {
        "critical": "error", "blocker": "error",
        "high": "warning", "suspicious": "warning",
        "medium": "warning", "correctness": "warning",
        "restriction": "warning", "warning": "warning",
        "low": "note", "style": "note", "info": "note", "minor": "note",
    }
    
    # Build results
    sarif_results = []
    for issue in issues:
        sev = issue.get("severity", "info")
        entry = {
            "ruleId": issue.get("check_id", "UNKNOWN"),
            "level": severity_to_level.get(sev, "note"),
            "message": {"text": issue.get("message", "")},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": issue.get("file", "")},
                    "region": {"startLine": issue.get("line", 1)},
                }
            }],
        }
        if issue.get("suggestion"):
            entry["fixes"] = [{
                "description": {"text": issue["suggestion"]},
            }]
        sarif_results.append(entry)
    
    return {
        "$schema": "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/Schemata/sarif-schema-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": "Xinpect",
                    "version": version,
                    "informationUri": "https://xinpect.xingwangzhineng.com",
                    "rules": rules,
                }
            },
            "results": sarif_results,
            "properties": {
                "score": response.get("score", 0),
                "grade": response.get("grade", ""),
                "file_count": response.get("file_count", 0),
                "total_lines": response.get("total_lines", 0),
                "scan_time": response.get("scan_time", 0),
            }
        }]
    }


def _load_user_thresholds(db, user_id):
    """加载用户自定义阈值配置"""
    try:
        row = db.execute(
            'SELECT config_json FROM scan_thresholds WHERE user_id=?',
            (user_id,),
        ).fetchone()
        if row and row[0]:
            return json.loads(row[0])
    except Exception:
        pass
    return None


# ============================================================
# API Key Management Endpoints (for dashboard, session auth)
# ============================================================
@api_bp.route('/api/v1/keys', methods=['GET'])
def api_list_keys():
    """List API keys for current logged-in user"""
    from flask import session as flask_session

    if not flask_session.get('user_id'):
        return jsonify({'error': 'Not authenticated'}), HTTP_UNAUTHORIZED

    user_id = flask_session.get('user_id')
    db = get_db()
    rows = db.execute(
        'SELECT id, name, api_key, is_active, created_at, last_used, usage_count '
        'FROM api_keys WHERE user_id = ? ORDER BY created_at DESC',
        (user_id,)
    ).fetchall()

    keys = []
    for row in rows:
        key_dict = dict(row)
        full_key = key_dict['api_key']
        masked = full_key[:8] + '***' if len(full_key) > 8 else '***'
        key_dict['masked_key'] = masked
        del key_dict['api_key']
        keys.append(key_dict)

    return jsonify({'keys': keys}), HTTP_OK


@api_bp.route('/api/v1/keys/create', methods=['POST'])
def api_create_key():
    """Create a new API key for current user"""
    from flask import session as flask_session

    if not flask_session.get('user_id'):
        return jsonify({'error': 'Not authenticated'}), HTTP_UNAUTHORIZED

    user_id = flask_session.get('user_id')
    data = request.get_json(silent=True) or {}
    name = data.get('name', 'default').strip()[:50]

    db = get_db()
    count = db.execute(
        'SELECT COUNT(*) as cnt FROM api_keys WHERE user_id = ?', (user_id,)
    ).fetchone()
    if count['cnt'] >= 5:
        return jsonify({'error': '每个用户最多5个API密钥'}), HTTP_BAD_REQUEST

    new_key = generate_api_key()

    try:
        db.execute(
            'INSERT INTO api_keys (user_id, api_key, name, is_active) VALUES (?, ?, ?, 1)',
            (user_id, new_key, name or 'default')
        )
        db.commit()
    except Exception as e:
        logger.exception('Failed to create API key: %s', e)
        return jsonify({'error': '创建API密钥失败'}), HTTP_INTERNAL_ERROR

    return jsonify({
        'message': 'API密钥已创建，请立即保存 - 之后无法再次查看完整密钥！',
        'key': new_key,
        'name': name or 'default',
    }), HTTP_OK


@api_bp.route('/api/v1/keys/<int:key_id>/delete', methods=['POST'])
def api_delete_key(key_id):
    """Delete an API key"""
    from flask import session as flask_session

    if not flask_session.get('user_id'):
        return jsonify({'error': 'Not authenticated'}), HTTP_UNAUTHORIZED

    user_id = flask_session.get('user_id')
    db = get_db()

    row = db.execute(
        'SELECT id FROM api_keys WHERE id = ? AND user_id = ?',
        (key_id, user_id)
    ).fetchone()
    if not row:
        return jsonify({'error': 'Key not found'}), HTTP_NOT_FOUND

    db.execute('DELETE FROM api_keys WHERE id = ? AND user_id = ?', (key_id, user_id))
    db.commit()

    return jsonify({'message': 'API密钥已删除'}), HTTP_OK


# ============================================================
# P2-02: 本地扫描结果上传 API
# ============================================================
def _derive_score_grade(results, issues, file_count=None, total_lines=None):
    """从结果中推导评分与等级（缺失时用简单算法兜底）。返回 (score, grade)。"""
    score = results.get('score')
    grade = results.get('grade')
    if score is None:
        critical = sum(1 for i in issues if isinstance(i, dict) and i.get('severity') in ('critical', 'P0'))
        high = sum(1 for i in issues if isinstance(i, dict) and i.get('severity') in ('high', 'P1'))
        medium = sum(1 for i in issues if isinstance(i, dict) and i.get('severity') in ('medium', 'P2'))
        low = sum(1 for i in issues if isinstance(i, dict) and i.get('severity') in ('low', 'P3'))
        score = max(0, 100 - critical * 15 - high * 10 - medium * 5 - low * 2)
    if grade is None:
        # 这里原来是第二套等级表（95→SSS、90→SS、80→S、70→A…），
        # 网页上传走 grade_of（95→S、80→A），同一份代码走 API 和走网页
        # 会拿到两个不同的等级。等级只有一个出口，档位只能有一个来源。
        grade = grade_of(score, None, is_vip=True,
                         file_count=file_count, total_lines=total_lines)
    return score, grade


def _extract_file_info(results):
    """从结果中提取文件信息。返回 (file_count, file_names)。"""
    files = results.get('files', results.get('file_list', []))
    if isinstance(files, list):
        file_count = len(files)
        file_names = [f.get('name', f) if isinstance(f, dict) else str(f) for f in files[:50]]
    elif isinstance(files, dict):
        file_count = len(files)
        file_names = list(files.keys())[:50]
    else:
        file_count = results.get('file_count', 0)
        file_names = []
    return file_count, file_names


def _make_upload_title(file_names):
    """根据文件名生成扫描标题。"""
    if file_names:
        return file_names[0] if len(file_names) == 1 else "{} 等 {} 个文件".format(file_names[0], len(file_names))
    return "CLI上传 {}".format(datetime.now().strftime('%m-%d %H:%M'))


def _count_severities(issues):
    """按严重级别统计 issue 数量。返回 dict。"""
    severity_counts = {'critical': 0, 'high': 0, 'medium': 0, 'low': 0}
    for issue in issues:
        if isinstance(issue, dict):
            sev = str(issue.get('severity', '')).lower()
            for key in severity_counts:
                if key in sev or sev in key:
                    severity_counts[key] += 1
                    break
    return severity_counts


@api_bp.route('/api/v1/results/upload', methods=['POST'])
def api_upload_results():
    """
    接收本地 CLI 扫描结果并存储到云端看板。
    请求格式:
    {
        "results": { ... },
        "source": "cli",
        "language": "python",
        "project_tag": "my-project",
        "uploaded_at": "2026-..."
    }
    认证: X-API-Key header

    2026-12-27 加固：
    1) 入口限流（与 /api/v1/scan 同一套滑动窗口，429 + Retry-After）。
    2) 大小 + schema 校验：请求体、results 类型、issues 条目类型与数量上限。
       原来直接把客户端 JSON 落库，一个超大 body 或 issues 里混入字符串就能
       把看板写进脏数据（报告页再读出来就是 500）。
    3) 来源标记：source 只接受白名单（cli/ci/plugin/webhook），落库留痕。
    4) 评分服务端复算：**不采信客户端 score/grade**，一律用 issues 重新算。
       这样「客户端报 100 分、实际 40 条高危」不会写进看板。
       （HMAC 签名方案见 docs/result-upload-hmac.md：本期只出方案，未启用
        签名；当前仍以 API Key + 服务端复算为准。）
    """
    # 1. 限流 + 验证 API Key
    api_key = request.headers.get('X-API-Key', '')
    _allowed, _remain, _retry = _check_rate_limit(_rate_limit_subject(api_key))
    if not _allowed:
        return _rate_limited_response(_retry)

    user_info = validate_api_key(api_key)
    if not user_info:
        return jsonify({'error': '无效的 API Key'}), HTTP_UNAUTHORIZED

    user_id = user_info['user_id']
    db = get_db()

    # 2. 大小 + 解析请求体
    max_bytes = int(os.environ.get('XINPECT_UPLOAD_MAX_BYTES', '5242880') or 5242880)
    if (request.content_length or 0) > max_bytes:
        return jsonify({
            'error': '上传内容过大',
            'code': 'payload_too_large',
            'max_bytes': max_bytes,
        }), HTTP_ENTITY_TOO_LARGE
    data = request.get_json(silent=True)
    if not data:
        return jsonify({'error': '请求体必须是 JSON'}), HTTP_BAD_REQUEST
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), HTTP_BAD_REQUEST

    results = data.get('results')
    if not results:
        return jsonify({'error': '缺少 results 字段'}), HTTP_BAD_REQUEST
    if not isinstance(results, dict):
        return jsonify({'error': 'results 必须是对象'}), HTTP_BAD_REQUEST

    # 3. schema 校验
    issues = results.get('issues', [])
    if not isinstance(issues, list):
        return jsonify({'error': 'results.issues 必须是数组'}), HTTP_BAD_REQUEST
    max_issues = int(os.environ.get('XINPECT_UPLOAD_MAX_ISSUES', '20000') or 20000)
    if len(issues) > max_issues:
        return jsonify({
            'error': 'issues 条目过多',
            'code': 'too_many_issues',
            'max_issues': max_issues,
        }), HTTP_ENTITY_TOO_LARGE
    clean_issues = []
    for idx, issue in enumerate(issues):
        if not isinstance(issue, dict):
            return jsonify({
                'error': 'results.issues[%d] 必须是对象' % idx,
            }), HTTP_BAD_REQUEST
        clean_issues.append(issue)
    results = dict(results)
    results['issues'] = clean_issues
    issue_count = len(clean_issues)
    # 规模要先取出来：等级要按它封顶，原来先算等级后取文件数，
    # 等于把「片段快检」和「完整项目」当成同一件事。
    file_count, file_names = _extract_file_info(results)
    total_lines = results.get('total_lines', 0)
    # 服务端复算：忽略客户端 score/grade（只留痕，不采信）
    client_score = results.get('score')
    client_grade = results.get('grade')
    score = calculate_score(clean_issues, ALL_BRAIN_IDS)
    grade = grade_of(score, None, is_vip=True,
                     file_count=file_count, total_lines=total_lines)

    language = data.get('language', results.get('language', ''))
    project_tag = data.get('project_tag', '')
    title = _make_upload_title(file_names)
    raw_source = str(data.get('source') or 'cli').strip().lower()
    source = raw_source if raw_source in UPLOAD_SOURCE_WHITELIST else 'cli'
    if raw_source not in UPLOAD_SOURCE_WHITELIST:
        logger.info('[上传] 未知来源 %r 已归一为 cli（user_id=%s）', raw_source, user_id)

    # 4. 存入 scans 表
    import uuid as _uuid
    scan_id = _uuid.uuid4().hex
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        # 来源标记 + 服务端复算结论一起留痕：客户端报的分只写进 results.upload_meta，
        # 不进 scans.score/grade（看板只认服务端复算值）
        results['upload_meta'] = {
            'source': source,
            'client_score': client_score,
            'client_grade': client_grade,
            'server_score': score,
            'server_grade': grade,
            'received_at': now,
        }
        db.execute(
            "INSERT INTO scans "
            "(scan_id, user_id, title, file_count, files_meta, results, "
            "score, grade, issue_count, language, created_at, "
            "credits_spent, total_lines, scan_mode, source, ci_repo) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
            (
                scan_id, user_id, title, file_count,
                json.dumps(file_names, ensure_ascii=False),
                json.dumps(results, ensure_ascii=False),
                score, grade, issue_count,
                language, now,
                total_lines, 'full', source,
                project_tag,
            )
        )

        # 5. 同时写入 scan_metrics 表
        severity_counts = _count_severities(issues)
        db.execute(
            "INSERT INTO scan_metrics "
            "(user_id, scan_id, score, grade, issue_count, "
            "critical_count, high_count, medium_count, low_count, "
            "file_count, total_lines, scan_mode, project_tag, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user_id, scan_id, score, grade, issue_count,
                severity_counts['critical'], severity_counts['high'],
                severity_counts['medium'], severity_counts['low'],
                file_count, total_lines, 'full', project_tag, now,
            )
        )
        db.commit()

    except Exception as e:
        import traceback
        logger.error('Upload results error: %s\n%s', e, traceback.format_exc())
        return jsonify({'error': '保存失败', 'detail': str(e)}), HTTP_INTERNAL_ERROR

    # 独立审计：上传动作与业务结果分表留痕。失败只告警，不影响上传回包
    # （审计表不可写时，客户的结果仍应正常入库）。
    record_audit(
        'scan_result_upload',
        actor_type='api_key',
        actor_id=user_id,
        target_type='scan',
        target_id=scan_id,
        result='ok',
        ip=(request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
            or request.remote_addr or ''),
        user_agent=request.headers.get('User-Agent', ''),
        detail={
            'api_key_id': user_info.get('id'),
            'source': source,
            'client_score': client_score,
            'client_grade': client_grade,
            'server_score': score,
            'server_grade': grade,
            'issue_count': issue_count,
            'file_count': file_count,
            'total_lines': total_lines,
            'project_tag': project_tag,
        },
    )

    msg = "上传成功，评分 {} ({})".format(score, grade)
    return jsonify({
        'status': 'ok',
        'scan_id': scan_id,
        'score': score,
        'grade': grade,
        'issue_count': issue_count,
        'source': source,
        # 客户端自报的分数不采信；不一致时明确告知（便于客户端自检版本）
        'client_score_ignored': (client_score is not None
                                 and client_score != score),
        'message': msg,
    }), HTTP_OK

# ============================================================
# Benchmark APIs (P1-09/P1-10/P1-11)
# ============================================================

@api_bp.route("/api/v1/benchmark/stats", methods=["GET"])
def benchmark_stats():
    if "user_id" not in session or not is_admin_user(session.get("user_id")):
        return jsonify({"error": "admin required"}), 403
    db = get_db()
    total = db.execute("SELECT COUNT(*) FROM benchmark_samples").fetchone()[0]
    if total == 0:
        return jsonify({"total": 0, "message": "标注集为空"}), HTTP_OK
    tp = db.execute("SELECT COUNT(*) FROM benchmark_samples WHERE ground_truth='true_positive'").fetchone()[0]
    fp = db.execute("SELECT COUNT(*) FROM benchmark_samples WHERE ground_truth='false_positive'").fetchone()[0]
    pending = db.execute("SELECT COUNT(*) FROM benchmark_samples WHERE ground_truth='pending'").fetchone()[0]
    by_language = db.execute("SELECT language, COUNT(*) as cnt FROM benchmark_samples GROUP BY language").fetchall()
    by_issue_type = db.execute("SELECT issue_type, COUNT(*) as cnt FROM benchmark_samples GROUP BY issue_type ORDER BY cnt DESC").fetchall()
    by_severity = db.execute("SELECT severity, COUNT(*) as cnt FROM benchmark_samples GROUP BY severity ORDER BY severity").fetchall()
    return jsonify({
        "total": total, "true_positive": tp, "false_positive": fp, "pending": pending,
        "by_language": {r["language"]: r["cnt"] for r in by_language},
        "by_issue_type": {r["issue_type"]: r["cnt"] for r in by_issue_type},
        "by_severity": {r["severity"]: r["cnt"] for r in by_severity},
    }), HTTP_OK

@api_bp.route("/api/v1/benchmark/samples", methods=["GET"])
def benchmark_samples_list():
    if "user_id" not in session or not is_admin_user(session.get("user_id")):
        return jsonify({"error": "admin required"}), 403
    db = get_db()
    language = request.args.get("language")
    severity = request.args.get("severity")
    truth = request.args.get("truth")
    issue_type = request.args.get("issue_type")
    page = max(1, int(request.args.get("page", 1)))
    per_page = min(100, max(1, int(request.args.get("per_page", 20))))
    conditions = []
    params = []
    if language:
        conditions.append("language = ?")
        params.append(language)
    if severity:
        conditions.append("severity = ?")
        params.append(severity)
    if truth:
        conditions.append("ground_truth = ?")
        params.append(truth)
    if issue_type:
        conditions.append("issue_type = ?")
        params.append(issue_type)
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    total = db.execute("SELECT COUNT(*) FROM benchmark_samples " + where, params).fetchone()[0]
    offset = (page - 1) * per_page
    rows = db.execute(
        "SELECT id, file_path, language, code_snippet, issue_type, severity, cwe_id, ground_truth, notes, source, created_at FROM benchmark_samples " + where + " ORDER BY id LIMIT ? OFFSET ?",
        params + [per_page, offset]
    ).fetchall()
    return jsonify({"total": total, "page": page, "per_page": per_page, "samples": [dict(r) for r in rows]}), HTTP_OK

@api_bp.route("/api/v1/benchmark/annotate", methods=["POST"])
def benchmark_annotate():
    if "user_id" not in session or not is_admin_user(session.get("user_id")):
        return jsonify({"error": "admin required"}), 403
    data = request.get_json(silent=True) or {}
    sample_id = data.get("sample_id")
    ground_truth = data.get("ground_truth")
    notes = data.get("notes", "")
    if not sample_id or ground_truth not in ("true_positive", "false_positive", "pending"):
        return jsonify({"error": "参数错误"}), HTTP_BAD_REQUEST
    db = get_db()
    row = db.execute("SELECT id FROM benchmark_samples WHERE id = ?", (sample_id,)).fetchone()
    if not row:
        return jsonify({"error": "样本不存在"}), HTTP_NOT_FOUND
    db.execute(
        "UPDATE benchmark_samples SET ground_truth=?, annotated_by=?, annotated_at=?, notes=? WHERE id=?",
        (ground_truth, "api_user", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), notes, sample_id)
    )
    db.commit()
    return jsonify({"status": "ok", "sample_id": sample_id, "ground_truth": ground_truth}), HTTP_OK

@api_bp.route("/api/v1/benchmark/run", methods=["POST"])
def benchmark_run():
    if "user_id" not in session or not is_admin_user(session.get("user_id")):
        return jsonify({"error": "admin required"}), 403
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_bench", "/opt/xinpect-website/scripts/run_benchmark.py")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
        result = mod.run_offline_benchmark()
        if result:
            return jsonify(result), HTTP_OK
        return jsonify({"error": "Benchmark运行失败"}), HTTP_INTERNAL_ERROR
    except Exception as e:
        import traceback
        logger.error("Benchmark run error: %s\n%s", e, traceback.format_exc())
        return jsonify({"error": str(e)}), HTTP_INTERNAL_ERROR

@api_bp.route("/api/v1/benchmark/results", methods=["GET"])
def benchmark_results():
    if "user_id" not in session or not is_admin_user(session.get("user_id")):
        return jsonify({"error": "admin required"}), 403
    db = get_db()
    limit = min(50, max(1, int(request.args.get("limit", 10))))
    rows = db.execute("SELECT * FROM benchmark_results ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    results = []
    for r in rows:
        d = dict(r)
        try:
            d["by_severity"] = json.loads(d["by_severity"]) if d["by_severity"] else {}
            d["by_language"] = json.loads(d["by_language"]) if d["by_language"] else {}
        except Exception:
            pass
        results.append(d)
    return jsonify({"results": results, "count": len(results)}), HTTP_OK

@api_bp.route("/api/v1/benchmark/latest", methods=["GET"])
def benchmark_latest():
    if "user_id" not in session or not is_admin_user(session.get("user_id")):
        return jsonify({"error": "admin required"}), 403
    db = get_db()
    row = db.execute("SELECT * FROM benchmark_results ORDER BY created_at DESC LIMIT 1").fetchone()
    if not row:
        return jsonify({"available": False, "message": "暂无benchmark数据"}), HTTP_OK
    d = dict(row)
    try:
        d["by_severity"] = json.loads(d["by_severity"]) if d["by_severity"] else {}
        d["by_language"] = json.loads(d["by_language"]) if d["by_language"] else {}
    except Exception:
        pass
    d["available"] = True
    # 2026-12-27：这里原来按 precision 分档写死「误报率低于10%」「误报率<10%」。
    # 那是拿一次内部运行的数字去套一句对外承诺——阈值一改文案就跟数据脱节，
    # 而且「低于10%」是营销口径，不是可复算结论。现在：
    #   1) 有对外口径（xinpect-bench 实测发布后）→ 用环境变量配置；
    #   2) 没配置 → 给中性占位，只说明数据来源，不承诺任何百分比。
    _msg = (os.environ.get('XINPECT_BENCH_MESSAGING') or '').strip()
    _msg_short = (os.environ.get('XINPECT_BENCH_MESSAGING_SHORT') or '').strip()
    if _msg:
        d["messaging"] = _msg
        d["messaging_short"] = _msg_short or _msg[:20]
        d["messaging_source"] = 'config'
    else:
        d["messaging"] = "检测精度数据来自内部基准运行；对外引用以 xinpect-bench 实测报告为准"
        d["messaging_short"] = "精度数据待实测发布"
        d["messaging_source"] = 'placeholder'
    return jsonify(d), HTTP_OK
