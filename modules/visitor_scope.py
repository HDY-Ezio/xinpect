"""真人访客口径的唯一定义。

**这个模块不许 import 任何东西**，也不许有任何副作用。
理由：`scripts/visitor_report.py` 要在不起 Flask 的前提下读这些常量
（`modules/__init__` 会把整个 app 拉起来，报表只要一个字符串）。
所以它按文件路径直接加载本文件，跟读 `modules/limits.py` 是同一个手法。

## 为什么需要「自检流量」这一档

2026-11-18 实测：报表说每天 1000~2000 个独立访客，但同一时段真人扫描为 0。
查 UA 发现主力是这些：

    xinpect-uptime-sv/1.0      1140 次/天   在线监控
    xp-consistency-guard/1.0    348 次/天   一致性守卫
    xp-growth-guard/1.0          84 次/天   增长守卫
    xinpect-audit/1.0            72 次/天   审计脚本

全是我们自己的工具。它们没命中 `_BOT_RE`（因为这些 UA 里没有 bot/spider
这类词——名字是我们自己起的，起得还挺像客户端），于是被算进了「真人访客」。

**这不是爬虫问题，是「我们把自己数成了客户」。**
后果比没有数据更糟：它让人得出「有人来过但没转化」的错误结论，
而真相是「根本没人来过」。

## 为什么还需要「一次一换 cookie 的机器」这一档

2026-11-24 实测：11-23 报表 56 个独立访客，其中 43 个来自 `66.249.64.1/.8/.9/.14/.15`
（Google 爬虫段），11-21 报表 97 个里有 58 个来自 `93.123.109.103`。
它们的共同特征不是 UA（UA 伪装成正常 Chrome/Android），而是：
**同一个 IP 一天来 N 次，每次 vid 都不一样**。

判据就写在这条线上：**真浏览器一定带 cookie，因此同一个 vid 会重复出现；
不带 cookie 的机器每个请求都领一张新 vid，于是独立访客数等于请求数。**

这条规则是**通用**的，不认具体 UA、不认 IP 归属、不需要维护任何名单：
将来任何新爬虫、任何代理池、任何拨测，只要它不存 cookie，就自动命中。

## 判据为什么用 UA 前缀，而不加具体 UA 白名单

我们的工具都出自同一个命名空间：`xinpect-*` 和 `xp-*`。真人浏览器绝不会
发这种 UA（UA 的语法规定以产品名开头，`xinpect-` 不是任何真实产品）。
所以「以这两个前缀开头 = 我们自己的工具」是一条**通用规则**，
将来新写的监控脚本自动适用，不需要回来改表。

反过来，如果写成 EXACT_UA = {'xinpect-uptime-sv/1.0', ...}，就变成白名单：
每加一个脚本就要改一次代码，漏一个就再脏一次——那才是治标。
"""

# 我们自己的工具 UA 前缀。判定只看开头，不看全串。
INTERNAL_UA_PREFIXES = ('xinpect-', 'xp-')

# 真人访客的判据。**任何统计都必须引用这一句**，不许自己写 `is_bot = 0`
# ——同一判据散在十几个 SQL 里，改一处漏一处，账面就会有两个数。
VISITOR_FILTER = 'is_bot = 0 AND is_internal = 0'

# 老库还没补 is_internal 列时的降级口径（只可能出现在迁移未生效的窗口里）。
VISITOR_FILTER_LEGACY = 'is_bot = 0'

# ---- 一次一换 cookie 的机器 ----
# 命中条件（同一窗口内、同一 IP）：vid 数 >= 5，且「只出现过一次的 vid」占比 >= 0.9。
#
# 为什么是 5：真人清 cookie 一天清 5 次几乎不可能；而爬虫一天随便就 5 次。
# 为什么是 0.9 而不是 1.0：留一点余量，机器偶尔也可能复用一次 cookie
# （比如它被分配了固定会话），没必要因此整段漏掉。
#
# **已知误杀边界**（写在这里，不许假装没有）：公司/学校共用出口 IP、
# 同型号同系统版本的 5 个真人当天各只来一次，vid 数 5、单次占比 1.0，会被判成机器。
# 站点日活 5~40，撞上这个形状的概率极低；真撞上了，报表会明确写出
# 「已剔除 X 个 id」，看得见、可以追问，不会被悄悄抹掉。
SUSPECT_MIN_VIDS = 5
SUSPECT_SINGLE_HIT_RATIO = 0.9


def is_internal_ua(ua):
    """UA 是否来自我们自己的工具。空 UA 不算（那是另一种情况，交给 is_bot）。"""
    if not ua:
        return False
    return ua.strip().lower().startswith(INTERNAL_UA_PREFIXES)


def suspect_ips_sql(days, extra_filter=''):
    """返回一段 SQL 子查询：窗口内「一次一换 cookie」的 IP。

    用法（同一判据只有这一处出处，别在自己那里重写）：
        sub = suspect_ips_sql(7, VISITOR_FILTER)
        ... WHERE ... AND ip NOT IN ({sub})      # 剔除
        ... WHERE ... AND ip IN ({sub})          # 只为统计剔除了多少

    `days` 只允许整数（这里自己转 int，不接受外部拼串）；
    `extra_filter` 传 `VISITOR_FILTER`，避免把我们自己的监控 IP 也算成机器。
    """
    d = int(days)
    extra = f' AND {extra_filter}' if extra_filter else ''
    return (
        'SELECT ip FROM ('
        '  SELECT ip, vid, count(*) AS hits FROM visitor_events'
        f"  WHERE created_at >= datetime('now','localtime','-{d} day'){extra}"
        '  GROUP BY ip, vid'
        ') '
        'GROUP BY ip '
        f'HAVING count(*) >= {SUSPECT_MIN_VIDS} '
        '   AND 1.0 * sum(CASE WHEN hits = 1 THEN 1 ELSE 0 END) / count(*) '
        f'       >= {SUSPECT_SINGLE_HIT_RATIO}'
    )


# ---- 一次一个 IP、抓完就走的分布式扫描器 ----
#
# 为什么还要加这一档（2026-12-04 实测）：
# 上面 `suspect_ips_sql` 是按 IP 聚合的，前提是「机器在同一个 IP 上换 vid」。
# 但真实情况是相反的：它每次请求换一个 IP。
#
#   2026-12-04 当天 20 个「真人访客」，IP 分别是
#   43.153.x / 43.157.x / 43.162.x / 43.131.x / 170.106.x（云厂商段），
#   UA 全部是 `iPhone OS 13_2_3` —— 一个 2019 年 12 月的系统版本。
#   全月这个 UA 横跨 181 个 IP、276 个 vid，其中做过试扫的：0 个。
#
# 每个 IP 只来一次 → 上面那条按 IP 数的判据永远不会命中。
#
# 判据（不认 IP、不认 UA 值，只认访问形状）：
#   **这个 vid 全站只产生过 1 次页面访问，那个页面不是首页，且没有 referer。**
#
# 为什么这三条必须一起：
#   - 真人第一次来一定落在首页；从外链进来一定带 referer；
#   - 只有 1 条记录 = 没点任何链接，也没加载第二页；
#   - 空 referer 直达深页，真人只有「手输网址」和「收藏夹」两种情况。
# 三个同时成立，是「批量抓取已知路径」的形状，不是浏览的形状。
#
# 已知误杀边界（写在明处）：把某一页存成书签、下次直接打开、看完就走的人，
# 会被算进来。这种人不产生转化，误杀代价可接受；而且报表会把这个数单独写出来，
# 不悄悄抹掉 —— 看得见，才能被追问。
SUSPECT_SINGLE_PAGE_MAX = 1


def suspect_vids_sql(days, extra_filter=''):
    """返回一段 SQL 子查询：窗口内「一目了然是抓取器」的 vid。

    用法与 suspect_ips_sql 相同：
        sub = suspect_vids_sql(1, VISITOR_FILTER)
        ... AND vid NOT IN ({sub})   # 只要真人
        ... AND vid IN ({sub})       # 只想数剔了多少

    返回的是「vid 列表」，所以这里用 count(*) 而不是 count(distinct vid)。
    """
    d = int(days)
    extra = f' AND {extra_filter}' if extra_filter else ''
    return (
        'SELECT vid FROM visitor_events'
        f" WHERE created_at >= datetime('now','localtime','-{d} day'){extra}"
        '   AND kind = \'page\''
        ' GROUP BY vid'
        f'HAVING count(*) <= {SUSPECT_SINGLE_PAGE_MAX}'
        '   AND sum(CASE WHEN path <> \'/\' '
        '                AND COALESCE(referer, \'\') = \'\' THEN 1 ELSE 0 END) = 1'
    )


# 真人口径（严）：在 VISITOR_FILTER 之上，再剔掉单页零深度的机器。
# 2026-12-17 实测：12-04 的「单页 + 非首页 + 无 referer」挡不住改打首页或
# 带 referer 的机器 —— 12-11~12-17 每天 100+ 个「真人」里 940 个 vid 只看了
# 1 个页面（538 个打首页），零翻页零试扫；多页的 20 来个是同一秒多 IP 同 UA
# 的代理池。真人至少翻 2 页或产生一个 event（try.submit / try.ok 等）。
# 日报和漏斗报表一律用这一条 —— 报一个掺了机器的数，比不报更糟。
REAL_VISITOR_STRICT = (
    'is_bot = 0 AND is_internal = 0'
    ' AND vid NOT IN (SELECT vid FROM visitor_events'
    "   WHERE created_at >= datetime('now','localtime','-{days} day')"
    '   GROUP BY vid'
    "   HAVING sum(CASE WHEN kind = 'page' THEN 1 ELSE 0 END) <= 1"
    "      AND sum(CASE WHEN kind = 'event' THEN 1 ELSE 0 END) = 0)"
)


def real_visitor_filter(days):
    """把窗口天数填进严格口径。days 自己转 int，不接受外部拼串。"""
    return REAL_VISITOR_STRICT.replace('{days}', str(int(days)))
