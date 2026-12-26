#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Xinpect - Constants & Configuration
"""


import os
import re
import io
import zipfile
import tarfile
import json
import uuid
import sqlite3
import random
import secrets
import hashlib
import logging
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, jsonify, g, make_response)
from werkzeug.security import generate_password_hash, check_password_hash

HAS_REQUESTS = False
http_requests = None
try:
    import requests as http_requests
    HAS_REQUESTS = True
except ImportError:
    print("WARNING: requests 库未安装，支付功能不可用")

# ============================================================
# 配置
# ============================================================

# Project root is parent of modules/
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 数据库位置。默认仍是站点目录下的 xinpect.db，对外行为不变。
# 允许用环境变量指到别处，用途只有一个：让「真浏览器端到端测试」跑在空库上。
# 试扫会往库里写访客、事件、配额，拿生产库当试验田等于污染真实统计。
# 这与 SCANNER_URL / MENFANG_BASE_URL 是同一种注入方式，不构成行为分支。
DB_PATH = os.environ.get('XINPECT_DB_PATH') or os.path.join(BASE_DIR, 'xinpect.db')

# 站点对外地址：邮件里的按钮、分享链接一律以它为准，不要各处手写域名
SITE_BASE_URL = os.environ.get(
    'SITE_BASE_URL', 'https://xinpect.xingwangzhineng.com').rstrip('/')

# 静态资源缓存版本号：唯一出处。模板里一律写 ?v={{ asset_v }}，不许手写日期。
# 2026-11-22 之前它散在 11 个模板里各写一遍，两张样式表版本对不上就让
# 「浅底版面守卫」判红 —— 为了对齐得手改 9 处，重复的代价。
ASSET_VERSION = '20261122.1'


_project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
app = Flask(__name__,
            template_folder=os.path.join(_project_root, 'templates'),
            static_folder=os.path.join(_project_root, 'static'))
app.config["TEMPLATES_AUTO_RELOAD"] = True
logger = logging.getLogger("xinpect")
logger.setLevel(logging.INFO)

# 日志格式
_log_fmt = logging.Formatter(
    "[%(asctime)s] %(levelname)-7s %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)

# 应用日志（info+，自动轮转，最大50MB x 5份）
from logging.handlers import RotatingFileHandler
_log_dir = os.path.join(BASE_DIR, "logs")
os.makedirs(_log_dir, exist_ok=True)

_app_handler = RotatingFileHandler(
    os.path.join(_log_dir, "xinpect.log"),
    maxBytes=50*1024*1024, backupCount=5, encoding="utf-8"
)
_app_handler.setLevel(logging.INFO)
_app_handler.setFormatter(_log_fmt)
logger.addHandler(_app_handler)

# 错误日志（error+，单独文件，最大20MB x 3份）
_err_handler = RotatingFileHandler(
    os.path.join(_log_dir, "error.log"),
    maxBytes=20*1024*1024, backupCount=3, encoding="utf-8"
)
_err_handler.setLevel(logging.ERROR)
_err_handler.setFormatter(_log_fmt)
logger.addHandler(_err_handler)

# 同时输出到控制台（便于 journalctl 捕获）
_console = logging.StreamHandler()
_console.setLevel(logging.INFO)
_console.setFormatter(_log_fmt)
logger.addHandler(_console)
# ── 会话签名密钥 ────────────────────────────────────────────────
# 安全修复(2026-10-20)：删除硬编码默认值。
# 原实现 `os.environ.get('XINPECT_SECRET', 'xinpect-dev-secret-key-...')`
# 在未配置环境变量时用公开的开发密钥签名 session，任何人只要知道该字符串
# 即可伪造任意 user_id 的会话（实测可拿到管理员权限）。默认值本身就是漏洞，
# 因此这里改为「不配置就拒绝启动」，不再提供任何兜底值。
_secret_key = (os.environ.get('XINPECT_SECRET') or '').strip()
if len(_secret_key) < 32:
    raise RuntimeError(
        'XINPECT_SECRET 未配置或长度不足 32 位，拒绝启动。'
        '请在 systemd 单元 / EnvironmentFile 中设置强随机密钥'
        '（python3 -c "import secrets;print(secrets.token_hex(32))"）。'
    )
app.secret_key = _secret_key

# 会话 Cookie 加固：禁止 JS 读取、只走 HTTPS、跨站请求不携带
app.config.update(
    MAX_CONTENT_LENGTH=20 * 1024 * 1024,  # 20MB 总上传限制
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE='Lax',
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)


# ============================================================
# 常量定义（消除魔法数字）
# ============================================================
MAX_CONTENT_SIZE_MB = 20
MAX_CONTENT_LENGTH = MAX_CONTENT_SIZE_MB * 1024 * 1024  # 20MB
MAX_CODE_LENGTH = 50000  # 单文件最大字符数（WXML 小程序模板专用）
# 单次扫描提交能力边界（唯一权威来源，api.py 的 _check_scan_limits 引用此处，勿再散落硬编码）
SCAN_MAX_FILES = 500        # 单次最多文件数
SCAN_MAX_BYTES = 10 * 1024 * 1024  # 单次总代码量 10MB
SCAN_MAX_LINES = 200000     # 单次有效行数上限
# 压缩包条目上限（防 zip bomb：几 KB 的包塞几十万个小文件）。
# 可配置；累计解压字节另受 SCAN_MAX_BYTES 约束。
try:
    SCAN_ARCHIVE_MAX_ENTRIES = int(
        os.environ.get('SCAN_ARCHIVE_MAX_ENTRIES', '') or 10000)
except (TypeError, ValueError):
    SCAN_ARCHIVE_MAX_ENTRIES = 10000
RESET_CODE_EXPIRY_MINUTES = 15
SCAN_TIMEOUT_SECONDS = 300
REPORT_TIMEOUT_SECONDS = 30
MENFANG_TIMEOUT_SECONDS = 5
MENFANG_PAY_TIMEOUT_SECONDS = 10
SMTP_TIMEOUT_SECONDS = 15        # SMTP 邮件发送超时（验证码/设备绑定）
GIT_TIMEOUT_SECONDS = 5          # git 命令 subprocess 超时（CI 扫描）
WEBHOOK_TIMEOUT_SECONDS = 10     # webhook 推送/测试超时
MAX_REFERRAL_ATTEMPTS = 50

# --- 推荐奖励配置 ---
REFERRAL_REGISTER_CREDITS = 30          # 推荐人和被推荐人各得30积分
# 充值奖励改为套餐总积分的1/3，见 REFERRAL_REWARD_RATIO below
REFERRAL_REWARD_RATIO = 3                # 充值奖励 = 月积分 / REFERRAL_REWARD_RATIO
# 推荐充值奖励已改为统一公式：双方各得月积分/3
# REFERRAL_REWARD_CREDITS 保留用于兼容

ESTIMATED_UNZIP_FACTOR = 5
ESTIMATED_LINE_SIZE = 50

# HTTP 状态码常量
HTTP_OK = 200
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_PAYMENT_REQUIRED = 402
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_ENTITY_TOO_LARGE = 413
HTTP_TOO_MANY_REQUESTS = 429
HTTP_INTERNAL_ERROR = 500
HTTP_SERVICE_UNAVAILABLE = 503

# 评分阈值
SCORE_S_THRESHOLD = 95
SCORE_A_THRESHOLD = 80
SCORE_B_THRESHOLD = 60
SCORE_C_THRESHOLD = 30
SCORE_COLOR_AMBER = 60

# 时间常量
REFERRAL_COOKIE_MAX_AGE = 30 * 24 * 3600  # 30天
DEFAULT_CREDIT_TX_LIMIT = 20
DEFAULT_SUBSCRIPTION_DAYS = 30
DEFAULT_MONTHLY_CREDITS = 300
DEFAULT_PORT = 8621
MOCK_SCAN_TIMEOUT = 5

# 评分扣分常量
DEDUCTION_PER_CRITICAL = 10
DEDUCTION_PER_HIGH = 5
DEDUCTION_PER_MEDIUM = 3
DEDUCTION_PER_LOW = 0.5
MAX_DEDUCTION_MEDIUM = 30
MAX_DEDUCTION_LOW = 20
MAX_SCORE = 100

# 风险封顶（2026-11-23）：最严重的一档问题决定分数上限。
# 扣分制对「少而重」不敏感——一处阻断级漏洞只扣 10 分，全库实测有 1 份带
# blocker 的扫描拿到 SSS、57 份带 high 的拿到 SSS，评级和风险完全脱钩。
# 封顶做进分数，不给等级另写一套算法：等级必须继续是分数的读法。
# 档位与 SCORE_*_THRESHOLD 对齐：29→D、59→C、79→B、94→A。
RISK_SCORE_CAP = {
    'blocker': 29,     # 阻断级：不及格
    'critical': 29,    # 严重：不及格
    'high': 59,        # 高危：最高 C
    'medium': 79,      # 中等：最高 B
    'low': 94,         # 低危：最高 A（有低危就不算满分）
}

# 审查范围（2026-11-23）
#
# 评级的含义是「这个项目质量如何」，不是「这段代码有没有报错」。一个 5 行的
# t.py 扫完没报错就是 100 分——那是「没看」不是「优秀」。实测全库 975 份 S
# 里 603 份（62%）是单文件或不到 200 行的片段快检，S 因此从荣誉变成默认值。
#
# 判据：分数回答「查出来的东西有多严重」，范围回答「这份审查够不够格下结论」。
# 片段扫描不给等级字母，只标「文件级」——不是压到 A，是不占这个刻度；低档
# 仍然照给，因为找到问题不需要样本量，只有「没问题」才需要。
#
# 未知规模（两个数都没记）不设限：判不了不等于该判死。
SAMPLE_SINGLE_FILE_MAX_FILES = 1    # 文件数不超过这个 → 片段快检
SAMPLE_SNIPPET_MAX_LINES = 200      # 总行数不到这个 → 片段快检
SAMPLE_SMALL_MAX_FILES = 10         # 小样本：文件数不到这个…
SAMPLE_SMALL_MAX_LINES = 2000       # …且总行数不到这个

SCOPE_PROJECT = 'project'           # 规模够下一个项目级结论
SCOPE_FRAGMENT = 'fragment'         # 片段/小样本：只能说「这段代码查过」
SCOPE_UNKNOWN = 'unknown'           # 规模没记下来：不设限
GRADE_SCOPE_FRAGMENT = '文件级'      # 片段扫描拿到的不是等级，是范围标注


def scan_scope(file_count, total_lines):
    """这份审查覆盖了多大范围：项目级 / 片段级 / 未知。

    只看规模，不看分数——分数是另一条轴。
    两个数都拿不到时返回「未知」而不是判片段：判不了不等于该判死。
    历史扫描的 file_count / total_lines 默认是 0，把它们当「0 行代码」
    会把整批老报告无理由降级。
    """
    def _int(v):
        if v is None or v == '':
            return None
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None

    files = _int(file_count)
    lines = _int(total_lines)
    # 0 与 None 同义：都是「规模没记下来」。
    if not files and not lines:
        return SCOPE_UNKNOWN
    # 片段快检：单个文件，或总行数太少
    if files is not None and 0 < files <= SAMPLE_SINGLE_FILE_MAX_FILES:
        return SCOPE_FRAGMENT
    if lines is not None and lines < SAMPLE_SNIPPET_MAX_LINES:
        return SCOPE_FRAGMENT
    # 小样本：文件少且行数少（任一维度够大就放行）
    if (files is not None and lines is not None
            and files < SAMPLE_SMALL_MAX_FILES and lines < SAMPLE_SMALL_MAX_LINES):
        return SCOPE_FRAGMENT
    return SCOPE_PROJECT


# 验证码常量
RESET_CODE_LENGTH = 6
RESET_CODE_CHECK_LENGTH = 6

# 免费版「看得到详情」的引擎（规范层：E1 语法 + E4 代码质量 + E5 架构 + E6 组件合规）
FREE_BRAIN_IDS = ['1', '4', '5', '6']
FREE_BRAIN_ID_SET = {'1', '4', '5', '6'}
# 免费版「实际运行」的引擎：规范层之上加 E2 安全检测（纯规则）。
# 2026-12-17：免费扫描原来只跑 1/4/5/6，安全引擎根本没启动，76 分 B 级被
# 新用户读成「没漏洞」。现在跑 E2，但详情仍锁在 FREE_BRAIN_ID_SET 之外：
# 报告只给安全问题的条数与严重度分布，不给标题/位置/代码/修复建议。
FREE_SCAN_BRAIN_IDS = ['1', '2', '4', '5', '6']
FREE_SCAN_BRAIN_ID_SET = {'1', '2', '4', '5', '6'}
# 全量引擎ID（扫描器真实引擎：E1-E7(含8号部署就绪) + AI语义分析 + PoC验证，共 10 个）
ALL_BRAIN_IDS = ['1', '2', '3', '4', '5', '6', '7', '8', 'ai', 'poc']

# 密码最小长度
MIN_PASSWORD_LENGTH = 6

# 次卡积分映射
TOPUP_CREDITS_MAP = {
    'topup_1': 1,
    'topup_5': 5,
    'topup_10': 10,
}

# 代码文件扩展名
CODE_EXTS = {'.py', '.js', '.ts', '.tsx', '.jsx', '.java', '.go', '.cpp', '.c',
             '.h', '.cs', '.php', '.rb', '.rs', '.swift', '.kt', '.wxml', '.wxss',
             '.vue', '.html', '.htm', '.scss', '.less', '.css', '.sass',
             '.json', '.yaml', '.yml', '.toml', '.ini', '.properties', '.conf', '.sh', '.bash',
             '.txt', '.lua', '.scala', '.sql', '.r', '.m', '.pl', '.pm',
             '.dart', '.ex', '.exs', '.erl', '.hs', '.clj', '.elm',
             '.v', '.sv', '.vhd', '.vhdl', '.xml', '.md'}

# 压缩包过滤关键词
ARCHIVE_SKIP_DIRS = ('__pycache__', 'node_modules', '.git/',
                     'dist/', 'build/', '.venv', 'venv/',
                     '.DS_Store', 'Thumbs.db')

# 代码长度限制
MAX_WXML_CODE_LENGTH = 50000

# 其他
PRINT_SEPARATOR_LEN = 50

MIN_ESTIMATED_LINES = 5
MIN_ESTIMATED_SIZE_ADDITION = 1024

# 检测服务配置
SCANNER_URL = os.environ.get('SCANNER_URL', 'http://localhost:8620/scan')
SCANNER_API_KEY = os.environ.get("SCANNER_API_KEY") or os.environ.get("XINPECT_API_KEY", "")
# 门房服务（支付+用户权限中心）
MENFANG_BASE_URL = os.environ.get('MENFANG_BASE_URL', 'http://127.0.0.1:8612')

# 每日检测次数限制（v5.4.3 取消免费版次数限制，让用户无门槛使用）
# 免费版无次数、无文件数限制，纯规则引擎零边际成本，用得越多越有利于转化
# 2026-12-26：额度现在会真正强制执行（超限 429）。默认值保持「不限制」，
# 需要限额时用环境变量配置，不必改代码重新发布。
def _daily_limit_env(name, default):
    try:
        return int(os.environ.get(name, '') or default)
    except (TypeError, ValueError):
        return default


DAILY_LIMIT_FREE = _daily_limit_env('XINPECT_DAILY_LIMIT_FREE', 999999)
DAILY_LIMIT_REGISTERED = _daily_limit_env('XINPECT_DAILY_LIMIT_REGISTERED', 999999)

# ============================================================
# 积分制配置（v1.5）
# ============================================================

# 订阅档位每月积分赠送
SUBSCRIPTION_CREDITS = {
    'monthly':   {'name': '月卡',   'monthly_credits': 300,  'days': 30,  'total_credits': 300},
    'quarterly': {'name': '季卡',   'monthly_credits': 300,  'days': 90,  'total_credits': 900},
    'half_year': {'name': '半年卡', 'monthly_credits': 300,  'days': 180, 'total_credits': 1800},
    'yearly':    {'name': '年卡',   'monthly_credits': 300,  'days': 365, 'total_credits': 3600},
}

# 注册赠送积分（v1.5暂不使用，免费版纯次数限制，不送积分）
# SIGNUP_BONUS_CREDITS = 50

# 积分包商品（5档）
CREDIT_PACKS = {
    'credit-100':   {'name': '100积分',   'credits': 100,   'amount': 49,   'mf_plan': 'credit-100'},
    'credit-500':   {'name': '500积分',   'credits': 500,   'amount': 199,  'mf_plan': 'credit-500'},
    'credit-2000':  {'name': '2000积分',  'credits': 2000,  'amount': 599,  'mf_plan': 'credit-2000'},
    'credit-5000':  {'name': '5000积分',  'credits': 5000,  'amount': 1299, 'mf_plan': 'credit-5000'},
    'credit-15000': {'name': '15000积分', 'credits': 15000, 'amount': 2999, 'mf_plan': 'credit-15000'},
}

# 扫描消耗配置（v1.5 按代码行数计费，简化版）
# 定价模型：成本驱动 + 67%毛利率锁定
# 公式：总百行数 × 百行单价，不足100行按100行算（无起步费）
SCAN_COST_BASE_FEE = 0               # 起步费（积分，0=无起步费）
SCAN_COST_PER_100_LINES_BASIC = 0     # 基础版完全免费 # 基础版百行单价（规则引擎，成本极低）
SCAN_COST_PER_100_LINES_FULL = 0.3     # 完整版百行单价（AI全增强）

# ============================================================
# 检测能力定义（对齐扫描器真实引擎：7 大规则引擎 E1-E7 + AI 语义分析 + PoC 验证）
# 权威依据：/opt/xinpect-scanner-green/engine/parallel_runner.py 的 BRAIN_MODULES
# 对外命名铁律：统一 E1-E7，禁用 B 编号表述
# ============================================================

BRAINS = [
    {'id': '1', 'code': 'E1', 'name': '语法与AST分析', 'icon': '📐', 'desc': 'AST 级语法解析：语法错误、编码规范、命名规范、语言惯用法一致性检查。'},
    {'id': '2', 'code': 'E2', 'name': '安全检测', 'icon': '🔒', 'desc': '注入攻击、硬编码密钥、敏感信息泄露、越权、支付安全、资源与操作配对、事务一致性等安全漏洞检测。'},
    {'id': '3', 'code': 'E3', 'name': '性能与可靠性', 'icon': '⚡', 'desc': '低效循环、冗余计算、内存泄漏风险，以及并发安全（竞态条件、死锁、忙等待）检测。'},
    {'id': '4', 'code': 'E4', 'name': '代码质量与可观测性', 'icon': '📊', 'desc': '圈复杂度、函数长度、重复代码等可维护性指标，以及日志完整性、错误栈缺失、监控埋点遗漏等可观测性短板。'},
    {'id': '5', 'code': 'E5', 'name': '架构与部署', 'icon': '🏗', 'desc': '积木架构五原则审计、模块耦合度、分层架构、循环依赖、接口结构规范等架构健康度检测。'},
    {'id': '6', 'code': 'E6', 'name': '组件合规', 'icon': '🧩', 'desc': '前端组件契约合规、小程序跨文件连接完整性，以及 Docker/Helm/K8s 等部署配置的安全与合规检测。'},
    {'id': '7', 'code': 'E7', 'name': 'AI应用健康检测', 'icon': '🩺', 'desc': 'AI 应用专项：准确性与幻觉、Token 成本、缓存策略、安全护栏、数据质量等健康度检测。'},
    {'id': 'ai', 'code': 'AI', 'name': 'AI语义分析', 'icon': '🧠', 'desc': '基于 AST 的语义深度分析：未定义变量、异常静默、逻辑死代码等规则引擎难以覆盖的深层缺陷。'},
    {'id': 'poc', 'code': 'PoC', 'name': 'PoC自动验证', 'icon': '🧪', 'desc': '对检出的安全漏洞自动生成 PoC 载荷，在隔离沙箱中实弹验证真伪，输出确认/可疑/排除三级结论，降低误报。'},
]

# 三层分组 - 积木架构评级体系
TIERS = [
    {
        'key': 'spec',
        'name': '规范层',
        'subtitle': '代码骨架',
        'brain_ids': ['1', '4', '5', '6'],  # E1 语法 + E4 代码质量 + E5 架构 + E6 组件合规
        'weights': {'1': 0.25, '4': 0.25, '5': 0.25, '6': 0.25},
        'desc': '代码的骨架是否规范、整洁、符合标准',
    },
    {
        'key': 'quality',
        'name': '质量层',
        'subtitle': '代码血肉',
        'brain_ids': ['3', '7', 'ai'],  # E3 性能与可靠性 + E7 AI应用健康 + AI语义分析
        'weights': {'3': 0.4, '7': 0.3, 'ai': 0.3},
        'desc': '代码的逻辑是否健壮、高效、可靠',
    },
    {
        'key': 'security',
        'name': '防护层',
        'subtitle': '代码皮肤',
        'brain_ids': ['2', 'poc'],  # E2 安全检测 + PoC自动验证
        'weights': {'2': 0.6, 'poc': 0.4},
        'desc': '代码的安全防护是否到位，能否抵御攻击',
    },
]
TIERS_MAP = {t['key']: t for t in TIERS}

BRAINS_MAP = {b['id']: b for b in BRAINS}

# 扫描器槽位 -> 对外引擎身份。
# 槽位 "8" 跑的是 engine.e7_deployment_readiness，而它报出的规则 ID 是
# E5-ARCH-DEPLOY-*，本来就属于 E5「架构与部署」。对外不存在「第 8 个引擎」，
# 所以它的标签一律归并到 E5 —— 否则报告「检测维度」会显示成一个裸数字 8。
# 这里只影响显示，不动 _BRAIN_CATEGORY 的问题分类与评分口径。
_BRAIN_ID_ALIAS = {"8": "5"}


def brain_label(brain_id):
    """引擎对外显示名（铁律：统一 E1-E7 编号，禁用 B 编号表述）

    '3'  -> 'E3 性能与可靠性'
    'ai' -> 'AI语义分析'（名称已含代号则不重复）
    '8'  -> 'E5 架构与部署'（扫描器槽位，实属 E5，见 _BRAIN_ID_ALIAS）
    未知 id 原样返回，绝不编造名称。
    """
    _key = str(brain_id)
    _b = BRAINS_MAP.get(_BRAIN_ID_ALIAS.get(_key, _key))
    if not _b:
        return str(brain_id)
    _code = _b.get('code', '') or ''
    _name = _b.get('name', '') or ''
    if _code and not _name.upper().startswith(_code.upper()):
        return ('%s %s' % (_code, _name)).strip()
    return _name or _code or str(brain_id)



# ==================== P0: 自定义阈值配置 ====================

DEFAULT_THRESHOLDS_WEB = {
    'code_quality': {
        'max_function_lines': 50,
        'max_file_lines': 500,
        'max_function_params': 5,
        'max_nesting_depth': 4,
        'max_class_methods': 20,
    },
    'complexity': {
        'max_cyclomatic_complexity': 10,
        'max_cognitive_complexity': 15,
    },
    'architecture': {
        'warn_file_lines': 300,
        'red_file_lines': 500,
        'warn_func_lines': 50,
        'red_func_lines': 75,
        'max_module_dependencies': 10,
        'max_import_depth': 3,
    },
    'naming': {
        'min_variable_length': 2,
        'max_variable_length': 40,
        'max_function_length': 40,
    },
}

ALLOWED_THRESHOLD_KEYS = {
    'code_quality': {'max_function_lines', 'max_file_lines', 'max_function_params', 'max_nesting_depth', 'max_class_methods'},
    'complexity': {'max_cyclomatic_complexity', 'max_cognitive_complexity'},
    'architecture': {'warn_file_lines', 'red_file_lines', 'warn_func_lines', 'red_func_lines', 'max_module_dependencies', 'max_import_depth'},
    'naming': {'min_variable_length', 'max_variable_length', 'max_function_length'},
}
