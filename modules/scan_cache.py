# -*- coding: utf-8 -*-
"""扫描结果缓存（第一阶段提速）——文件级 issues 缓存与版本失效口径。

两层缓存：
  ① 整包同内容缓存：命中「同用户 + 同内容哈希 + 同版本」的已完成扫描时直接
     回结果（判定在 modules/api.py，本模块只提供版本口径）。
  ② 文件级缓存（本模块）：key = user_id + 文件内容指纹 + cache_version。
     分片扫描时命中文件不再送引擎，只把未命中文件送去检测，合并后照常计分。

版本口径（cache_version）：
    v1|<规则版本>|<引擎版本>|<阈值指纹>
  · 规则版本：XINPECT_RULE_VERSION 环境变量，缺省 RULE_VERSION。
    本侧规则集或引擎规则改动时改这一处（或设环境变量），全站缓存整批失效。
  · 引擎版本：扫描器 /scan 响应里的 version，由 modules/scanner.py 在每次
    成功调用后记录；启动探活 /health 也会记录一次。引擎升级后版本自然变化，
    旧缓存行读不到，不需要删数据。
  · 阈值指纹：用户自定义阈值（scan_thresholds）参与检测，改了阈值必须失效。

缓存是纯优化，不是事实来源：
  · 任何缓存读写失败都只记日志、降级为「这次不命中」，绝不影响扫描主流程；
  · 缓存不跨用户（主键含 user_id，查询强制按 user_id 过滤）；
  · 只缓存整文件片（行窗切片是文件片段，结论不能代表整文件，不落缓存）；
  · 键是「内容」不是「路径」：同内容换文件名会复用结论（issues 的 file 在
    命中时改写为本次文件名）。按目录/文件名判定的路径敏感规则因此可能给出
    与重新扫描不同的结论，这是按内容哈希缓存的已知边界，第一阶段接受。

开关：SCAN_FILE_CACHE=off 可整体关闭文件级缓存（回滚用，不需要改代码）。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime

from .constants import logger

# 缓存结构版本：本模块表结构/语义变化时 +1，旧行自然失效
CACHE_SCHEMA = 'v1'

# 规则/引擎缓存版本（本侧）。改规则、改引擎版本口径时同步修改或设环境变量。
RULE_VERSION = os.environ.get('XINPECT_RULE_VERSION') or '2026-12-30.r1'

# 扫描器最近一次自报的版本；未知时用 unknown（同一进程内口径仍然一致）
_ENGINE_VERSION = {'value': ''}

DDL = '''
CREATE TABLE IF NOT EXISTS scan_file_cache (
    user_id INTEGER NOT NULL,
    file_hash TEXT NOT NULL,
    cache_version TEXT NOT NULL,
    language TEXT DEFAULT '',
    file_name TEXT DEFAULT '',
    issues_json TEXT NOT NULL DEFAULT '[]',
    style_json TEXT NOT NULL DEFAULT '[]',
    issue_count INTEGER NOT NULL DEFAULT 0,
    hits INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now','localtime')),
    last_hit_at TEXT,
    PRIMARY KEY (user_id, file_hash, cache_version)
);
CREATE INDEX IF NOT EXISTS idx_scan_file_cache_user
    ON scan_file_cache(user_id, cache_version);
CREATE INDEX IF NOT EXISTS idx_scan_file_cache_created
    ON scan_file_cache(created_at);
'''


def _now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def enabled():
    """文件级缓存总开关（SCAN_FILE_CACHE=off 回滚）。"""
    return (os.environ.get('SCAN_FILE_CACHE', 'on').strip().lower()
            not in ('off', '0', 'false', 'no'))


def observe_engine_version(version):
    """记录扫描器自报版本（每次成功调用 / 启动探活都会调）。

    只记录非空且非 unknown 的版本：引擎某次响应缺字段时不能把已知版本
    冲成 unknown，否则缓存版本会来回抖、命中率莫名其妙掉到 0。
    """
    value = str(version or '').strip()
    if value and value.lower() != 'unknown':
        _ENGINE_VERSION['value'] = value


def engine_version():
    return _ENGINE_VERSION['value'] or 'unknown'


def _threshold_token(thresholds):
    if not thresholds:
        return '-'
    try:
        raw = json.dumps(thresholds, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        raw = str(thresholds)
    return hashlib.md5(raw.encode('utf-8', 'ignore')).hexdigest()[:12]


def cache_version(thresholds=None):
    """当前缓存版本串。版本一变，旧缓存行全部读不到（自然失效）。"""
    return '%s|%s|%s|%s' % (CACHE_SCHEMA, RULE_VERSION,
                            engine_version(), _threshold_token(thresholds))


def file_digest(language, content):
    """文件内容指纹：语言 + 内容。同一段代码换个语言检测结论可能不同。"""
    h = hashlib.sha256()
    h.update(str(language or 'auto').encode('utf-8', 'ignore'))
    h.update(b'\x00')
    h.update((content if isinstance(content, str) else '').encode(
        'utf-8', 'ignore'))
    return h.hexdigest()


def ensure_tables(conn):
    """建表（幂等）。由 modules/db.py 初始化时统一调用。"""
    conn.executescript(DDL)


def lookup(db, user_id, files, version, language='auto'):
    """按文件查缓存。

    返回 (issues, style_issues, miss_files, stats)：
      issues/style_issues：命中文件的历史结论（file 已改写为本次提交的文件名）
      miss_files：未命中的文件（要继续送引擎的那部分）
      stats：{'hit_files', 'scanned_files', 'total_files'}
    """
    issues, style_issues = [], []
    miss_files = {}
    hit_hashes = []
    for name, content in (files or {}).items():
        if not isinstance(content, str):
            miss_files[name] = content
            continue
        digest = file_digest(language, content)
        row = db.execute(
            "SELECT issues_json, style_json FROM scan_file_cache "
            "WHERE user_id=? AND file_hash=? AND cache_version=?",
            (user_id, digest, version)).fetchone()
        if row is None:
            miss_files[name] = content
            continue
        hit_hashes.append(digest)
        try:
            for rec in json.loads(row[0] or '[]'):
                if isinstance(rec, dict):
                    rec = dict(rec)
                    rec['file'] = name      # 同内容换文件名，路径要跟着改
                    issues.append(rec)
            for rec in json.loads(row[1] or '[]'):
                if isinstance(rec, dict):
                    rec = dict(rec)
                    rec['file'] = name
                    style_issues.append(rec)
        except (TypeError, ValueError):
            # 坏行当未命中处理，不影响这次扫描
            miss_files[name] = content
            hit_hashes.pop()
    if hit_hashes:
        marks = ','.join('?' * len(hit_hashes))
        db.execute(
            "UPDATE scan_file_cache SET hits=hits+1, last_hit_at=? "
            "WHERE user_id=? AND cache_version=? AND file_hash IN (%s)" % marks,
            tuple([_now_str(), user_id, version] + hit_hashes))
    return issues, style_issues, miss_files, {
        'hit_files': len(hit_hashes),
        'scanned_files': len(miss_files),
        'total_files': len(files or {}),
    }


def store(db, user_id, files, issues, style_issues, version, language='auto'):
    """把一次引擎检测的结论按文件落缓存（连同「没问题」的空结论一起存）。

    只应该对整文件片调用（行窗片段不能代表整文件）。
    """
    by_file = {}
    for rec in issues or []:
        if isinstance(rec, dict) and rec.get('file') in (files or {}):
            by_file.setdefault(rec['file'], ([], []))[0].append(rec)
    for rec in style_issues or []:
        if isinstance(rec, dict) and rec.get('file') in (files or {}):
            by_file.setdefault(rec['file'], ([], []))[1].append(rec)

    stored = 0
    for name, content in (files or {}).items():
        if not isinstance(content, str):
            continue
        own_issues, own_style = by_file.get(name, ([], []))
        digest = file_digest(language, content)
        db.execute(
            "INSERT INTO scan_file_cache "
            "(user_id, file_hash, cache_version, language, file_name, "
            " issues_json, style_json, issue_count, hits, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?) "
            "ON CONFLICT(user_id, file_hash, cache_version) DO UPDATE SET "
            "language=excluded.language, file_name=excluded.file_name, "
            "issues_json=excluded.issues_json, style_json=excluded.style_json, "
            "issue_count=excluded.issue_count, created_at=excluded.created_at",
            (user_id, digest, version, language or 'auto', name,
             json.dumps(own_issues, ensure_ascii=False),
             json.dumps(own_style, ensure_ascii=False),
             len(own_issues), _now_str()))
        stored += 1
    return stored


def purge_expired(db, days=30, limit=5000):
    """清掉过期缓存行。缓存只是加速，过期直接删，不需要归档。"""
    try:
        days = max(1, int(days))
        cur = db.execute(
            "DELETE FROM scan_file_cache WHERE rowid IN ("
            "SELECT rowid FROM scan_file_cache "
            "WHERE created_at < datetime('now','localtime', ?) LIMIT ?)",
            ('-%d days' % days, int(limit)))
        db.commit()
        return cur.rowcount or 0
    except Exception as e:
        logger.warning('scan_file_cache 过期清理失败: %s', e)
        return 0
