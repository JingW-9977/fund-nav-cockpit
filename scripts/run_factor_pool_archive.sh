#!/bin/sh
# 因子采样与展示归档顺序执行、独立记状态；任一步失败都不能报整体成功。
# 可选位置参数仅供隔离验证：项目目录、日志文件、实例、生命周期初始化批次。
set -u
umask 077
root=${1:-/opt/fund-cockpit}
log=${2:-/var/log/fund-cockpit/factor_pool_shadow.log}
instance=${3:-prod}
epoch=${4:-factorpool-archive-v1}
sh "$root/scripts/cron_run.sh" factor_pool_shadow "$log" --     "$root/.venv/bin/python" "$root/scripts/factor_pool_shadow.py" --execute
factor_rc=$?
sh "$root/scripts/cron_run.sh" forward_display_archive "$log" --     "$root/.venv/bin/python" "$root/scripts/archive_forward_display.py"     --instance "$instance" --epoch "$epoch" --execute
archive_rc=$?
printf 'factor_rc=%s archive_rc=%s\n' "$factor_rc" "$archive_rc"
if [ "$factor_rc" -ne 0 ]; then exit "$factor_rc"; fi
exit "$archive_rc"
