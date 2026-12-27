#!/bin/bash
# 煋鉴最小 CI：语法编译 + 不依赖 8620/8621/8622 的离线单元测试
# 用法：bash scripts/ci_unit_tests.sh
# 退出码：0=通过，非 0=失败（PR 门禁即用此退出码）
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON=${PYTHON:-python3}

# modules.constants 在 import 时校验 XINPECT_SECRET（>=32 位），未配置直接拒绝启动。
# CI/本地临时跑用一次性随机值，不落盘、不写进仓库。
export XINPECT_SECRET=${XINPECT_SECRET:-$("$PYTHON" -c 'import secrets; print(secrets.token_hex(32))')}
# 指向临时库，避免测试读写仓库内 xinpect.db（也避免本机环境变量把测试引到生产库）
CI_TMP=$(mktemp -d)
trap 'rm -rf "$CI_TMP"' EXIT
export XINPECT_DB_PATH="$CI_TMP/ci.db"

echo "== 1/2 py_compile =="
"$PYTHON" -m compileall -q \
    app.py data_migrate.py daily_inspection.py weekly_inspection.py \
    critical_path_monitor.py xinpect_daily_monitor.py \
    modules monitoring ops

echo "== 2/2 offline unit tests =="
# 只收当前沙箱可完全离线通过的用例：不连 8620/8621/8622，不读 /opt、/etc 生产路径。
# 新增用例必须先在本机无服务状态下跑通再往这里加。
TESTS=(
    tests/test_scan_chunk_store.py
    tests/test_multi_chunk_heartbeat.py
    tests/test_product_policy_batch.py
    tests/test_lang_detect.py
    tests/test_blocking_not_style.py
    tests/test_style_not_scored.py
    tests/test_severity_semantics.py
    tests/test_scoring_single_source.py
    tests/test_grade_risk_cap.py
    tests/test_grade_sample_cap.py
    tests/test_scan_cache_retention.py
    tests/test_scan_cost_report.py
    tests/test_dispatcher_import_safety.py
    tests/test_payment_reconcile.py
    tests/test_paid_fulfillment.py
    tests/test_membership_renewal.py
    tests/test_membership_reminder.py
    tests/test_outreach_policy.py
    tests/test_health_check_budget.py
    tests/test_selfcheck_alerts.py
    tests/test_safe_write_contract.py
    tests/test_template_attr_blocks.py
    tests/test_mobile_responsive.py
    tests/test_dashboard_mobile.py
    tests/test_narrow_toolbar_wrap.py
    tests/test_orders_hide.py
    tests/test_visitor_no_cookie.py
    tests/test_upgrade_url_is_reachable.py
    tests/test_scenario_checklist.py
    tests/test_report_export.py
    tests/test_beian.py
    tests/test_outbound_numbers.py
    tests/test_engine_coverage.py
)

# 逐个文件独立进程执行：这些用例会在 import 时改写 XINPECT_DB_PATH / init_db，
# 同进程混跑会互相污染（实测 test_orders_hide 与 test_product_policy_batch 冲突）。
FAILED=()
for t in "${TESTS[@]}"; do
    echo "--- $t"
    if ! "$PYTHON" -m pytest -q -p no:cacheprovider "$t"; then
        FAILED+=("$t")
    fi
done

if [ ${#FAILED[@]} -gt 0 ]; then
    echo "== 失败文件 =="
    printf '  %s\n' "${FAILED[@]}"
    exit 1
fi
echo "== 全部通过（${#TESTS[@]} 个文件）=="
