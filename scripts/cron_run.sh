#!/bin/sh


set -u
umask 077

if [ "$#" -lt 4 ] || [ "$3" != "--" ]; then
  echo "用法: cron_run.sh <任务名> <日志文件> -- <命令> [参数...]" >&2
  exit 2
fi
name=$1
log=$2
shift 3

case "$name" in
  ''|*[!A-Za-z0-9_.-]*) echo "cron_run.sh: 任务名只允许 [A-Za-z0-9_.-]: '$name'" >&2; exit 2 ;;
esac

mkdir -p "$(dirname "$log")" 2>/dev/null || true
start=$(date +%s)
printf '%s [cron_run] start %s\n' "$(date '+%F %T')" "$name" >> "$log"
# v1.15.3(Review R1):与部署互斥 —— 任务运行期间持部署锁的共享锁;deploy.sh 切换代码目录、backend_snapshot.sh
#   还原时持排他锁。部署进行中新任务在这里排队(最多 FC_DEPLOY_LOCK_WAIT 秒,默认 1800),等不到记 FAIL rc=75,
#   不在半切换的代码上跑。没有 flock 或锁文件打不开也记 FAIL rc=75 不跑(Review R2:隔离不能静默失效);
#   开发机 / 测试环境要绕过时显式设 FC_DEPLOY_LOCK_OPTIONAL=1。
#   v1.16.6(Review):锁路径上只能是普通文件或什么都没有;锁文件只打开一次,验类型和加锁用的是同一个文件描述符。
#   - 用读写方式打开(9<>)。路径上是没有读端的命名管道时,追加方式(9>>)会一直等下去,任务还没开始就卡在这里,
#     后面的 flock -w 超时管不到;读写方式在 Linux 上不会等。`command exec` 让打开失败时脚本不退出。
#   - 打开之后在这个描述符上核对(/dev/fd/9):它是普通文件;路径本身不是符号链接;路径现在指的还是它
#     (检查与打开之间被人换掉也看得出来)。不满足就关掉,按「锁文件打不开」处理。
#   - sh 里没法「不跟符号链接地打开」:打开前先看路径是不是符号链接(是就不打开),打开后再核一遍。
#   需要 /dev/fd(Linux 上是 /proc/self/fd);没有时同样按「锁文件打不开」处理。
rc=0
lock_file=${FC_DEPLOY_LOCK:-/run/lock/fund-cockpit-deploy.lock}
lock_ready=0
if command -v flock >/dev/null 2>&1 && [ ! -L "$lock_file" ] && { command exec 9<>"$lock_file"; } 2>/dev/null; then
  if [ -f /dev/fd/9 ] && [ ! -L "$lock_file" ] && [ "$lock_file" -ef /dev/fd/9 ]; then
    lock_ready=1
  else
    exec 9>&-
  fi
fi
if [ "$lock_ready" -eq 1 ]; then
  if ! flock -s -w "${FC_DEPLOY_LOCK_WAIT:-1800}" 9; then
    printf '%s [cron_run] %s 等部署锁超时,本次没跑\n' "$(date '+%F %T')" "$name" >> "$log"
    rc=75
  fi
elif [ "${FC_DEPLOY_LOCK_OPTIONAL:-0}" != "1" ]; then
  printf '%s [cron_run] %s 拿不到部署锁(没有 flock 或锁文件打不开:%s),本次没跑\n' "$(date '+%F %T')" "$name" "$lock_file" >> "$log"
  rc=75
fi
if [ "$rc" -eq 0 ]; then
  "$@" >> "$log" 2>&1
  rc=$?
fi
duration=$(( $(date +%s) - start ))
if [ "$rc" -eq 0 ]; then status=ok; else status=FAIL; fi
line="$(date '+%F %T') [cron_run] end $name status=$status rc=$rc duration=${duration}s"
printf '%s\n' "$line" >> "$log"

status_dir=${FC_CRON_STATUS_DIR:-/var/log/fund-cockpit/cron-status}
if mkdir -p "$status_dir" 2>/dev/null; then
  printf '%s\n' "$line" > "$status_dir/$name.last.tmp" 2>/dev/null \
    && mv -f "$status_dir/$name.last.tmp" "$status_dir/$name.last" 2>/dev/null
fi
exit "$rc"
