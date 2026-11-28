#!/bin/sh


set -eu

modes='save|restore|lock-path|policy'
if [ "$#" -ne 4 ]; then
  echo "用法: snapshot.sh $modes <备份前缀> <部署目录> <服务名>" >&2
  exit 2
fi
mode=$1
base=$2
dir=$3
service=$4
for path in "$base" "$dir"; do
  case "$path" in
    /*) ;;
    *) echo "备份前缀与部署目录都须是绝对路径:'$path'" >&2; exit 2 ;;
  esac
done
case "$service" in
  ''|[-.]*|*[!a-zA-Z0-9_@.:-]*) echo "服务名须是单个 unit 名称:'$service'" >&2; exit 2 ;;
esac
root=${FC_SNAPSHOT_ROOT:-}
sandbox=0
systemctl_cmd=systemctl
deploy_lock=/run/lock/fund-cockpit-deploy.lock

# deploy.sh ⑥c 覆盖的系统文件;序号即备份后缀。⑥c 增删安装目标时同步这里。
system_files() {
  printf '%s\n' \
    "$root/etc/systemd/system/fund-cockpit.service" \
    "$root/etc/systemd/system/$service.service.d/override.conf" \
    "$root/etc/systemd/system/fund-cockpit.service.d/version.conf" \
    "$root/etc/cron.d/fund-cockpit-calendar" \
    "$root/etc/cron.d/fund-cockpit-refresh" \
    "$root/etc/logrotate.d/fund-cockpit-calendar" \
    "$root/etc/logrotate.d/fund-cockpit-refresh" \
    "$root/etc/cron.d/fund-cockpit-backup-prune" \
    "$root/etc/logrotate.d/fund-cockpit-backup-prune"
}

refuse_test_mode() {
  echo "FC_SNAPSHOT_ROOT='$root' 表示测试模式,但$1;拒绝执行(真实还原不要设这个变量)" >&2
  exit 2
}

# 按文件系统顺序解析每一段(含符号链接后的 ..)。系统文件清单按行传递,目录须能放在一行。
physical_dir() (
  CDPATH= cd -P "$1" 2>/dev/null || exit 1
  case "$PWD" in *'
'*) exit 1 ;; esac
  printf '%s\n' "$PWD"
)

check_test_dir() {
  checked_dir=$(physical_dir "$1") || refuse_test_mode "目录不存在或无法解析:'$1'"
  case "$checked_dir/" in
    "$root"/*) ;;
    *) refuse_test_mode "目录不在测试区里:'$checked_dir'" ;;
  esac
}

# 核对父目录后重组路径。文件自身是否允许存在、能否执行,由调用点按用途检查。
check_test_file_path() {
  case "$1" in /*) ;; *) refuse_test_mode "文件路径须为绝对路径:'$1'" ;; esac
  case "${1##*/}" in ''|.|..|*'
'*) refuse_test_mode "文件名无效:'$1'" ;; esac
  parent=${1%/*}
  check_test_dir "${parent:-/}"
  checked_file="$checked_dir/${1##*/}"
}

check_regular_or_missing() {
  if [ -L "$1" ] || { [ -e "$1" ] && [ ! -f "$1" ]; }; then
    refuse_test_mode "目标须是普通文件或尚未创建:'$1'"
  fi
}

if [ -n "$root" ]; then
  case "$root" in /*) ;; *) refuse_test_mode "它不是绝对路径" ;; esac
  root_real=$(physical_dir "$root") || refuse_test_mode "它不是可用的目录"
  [ ! "$root_real" -ef / ] || refuse_test_mode "它就是真实系统的根目录"
  root=$root_real
  check_test_dir "$dir"
  dir=$checked_dir
  check_test_file_path "$base"
  base=$checked_file
  for output in "$base.tgz" "$base.freeze.txt" "$base.fc_version" "$base.freeze.install.txt"; do
    check_regular_or_missing "$output"
  done
  i=0
  system_files | while IFS= read -r f; do
    i=$((i + 1))
    check_regular_or_missing "$base.sys.$i"
  done
  if [ -e "$root/etc" ] || [ -L "$root/etc" ]; then
    if [ -L "$root/etc" ] || [ ! -d "$root/etc" ] || [ "$root/etc" -ef /etc ]; then
      refuse_test_mode "测试区下的 etc 须是独立的普通目录"
    fi
    links=$(find "$root/etc" -type l -print) || refuse_test_mode "无法完整检查测试区的 etc"
    [ -z "$links" ] || refuse_test_mode "测试区的 etc 里有符号链接"
  fi
  fake=${FC_SNAPSHOT_SYSTEMCTL:-}
  [ -n "$fake" ] || refuse_test_mode "没有用 FC_SNAPSHOT_SYSTEMCTL 给出假的服务控制器"
  check_test_file_path "$fake"
  systemctl_cmd=$checked_file
  if [ -L "$systemctl_cmd" ] || [ ! -f "$systemctl_cmd" ] || [ ! -x "$systemctl_cmd" ]; then
    refuse_test_mode "FC_SNAPSHOT_SYSTEMCTL 须是可执行的普通文件:'$systemctl_cmd'"
  fi
  check_test_file_path "${FC_DEPLOY_LOCK:-$root/fund-cockpit-deploy.lock}"
  check_regular_or_missing "$checked_file"
  # 锁文件尚未创建时,用父目录和文件名判断;已存在时也核对是否为同一文件。
  if [ "$checked_file" -ef "$deploy_lock" ] || {
    [ "${checked_file##*/}" = "${deploy_lock##*/}" ] && [ "$checked_dir" -ef "${deploy_lock%/*}" ]
  }; then
    refuse_test_mode "测试锁与生产部署锁是同一个文件"
  fi
  deploy_lock=$checked_file
  sandbox=1
fi
env_file="$root/etc/fund-cockpit/fund-cockpit.env"

# 拿不到部署锁时能不能照样还原:只有测试模式下显式设了 FC_DEPLOY_LOCK_OPTIONAL=1 才行(打印 1);
# 真实还原拿不到固定的那把锁(没有 flock、锁文件打不开、等超时)一律不还原(打印 0)。
deploy_lock_optional() {
  if [ "$sandbox" -eq 1 ] && [ "${FC_DEPLOY_LOCK_OPTIONAL:-0}" = "1" ]; then
    printf '1\n'
  else
    printf '0\n'
  fi
}

# 只打印、不做任何事:这次运行会按什么口径对待上面几个开关(给测试与排查用)。
policy() {
  printf 'sandbox=%s\n' "$sandbox"
  printf 'deploy_lock=%s\n' "$deploy_lock"
  printf 'lock_optional=%s\n' "$(deploy_lock_optional)"
  printf 'systemctl=%s\n' "$systemctl_cmd"
}

save() {
  cd "$dir"
  files=''
  for f in core web scripts run_server.py requirements.txt requirements.lock requirements.prod-pins.txt README.md; do
    if [ -e "$f" ]; then files="$files $f"; fi
  done
  # shellcheck disable=SC2086  # 文件名来自上面的固定白名单
  tar czf "$base.tgz" --exclude=__pycache__ $files
  .venv/bin/python -m pip freeze --all > "$base.freeze.txt"
  grep '^FC_VERSION=' "$env_file" > "$base.fc_version" 2>/dev/null || : > "$base.fc_version"
  i=0
  system_files | while IFS= read -r f; do
    i=$((i + 1))
    if [ -f "$f" ]; then cp -a "$f" "$base.sys.$i"; fi
  done
  ls -1 "$base".* | sed 's/^/  已备份 → /'
}

restore() {

  tar tzf "$base.tgz" > /dev/null
  [ -f "$base.freeze.txt" ] && [ -s "$base.freeze.txt" ] \
    || { echo "依赖清单不是非空普通文件:$base.freeze.txt" >&2; exit 1; }


  install_list="$base.freeze.install.txt"
  if [ -e "$install_list" ] && [ ! -f "$install_list" ]; then
    echo "过滤后依赖清单路径不是普通文件:$install_list" >&2
    exit 1
  fi
  install_tmp=$(mktemp "$install_list.tmp.XXXXXX") \
    || { echo "无法创建过滤后依赖清单临时文件:$install_list" >&2; exit 1; }
  grep_rc=0
  grep -vE '^(-e |[^#]* @ file://|pkg[-_]resources==0\.0\.0)' "$base.freeze.txt" > "$install_tmp" \
    || grep_rc=$?
  if [ "$grep_rc" -ne 0 ]; then
    rm -f -- "$install_tmp"
    if [ "$grep_rc" -eq 1 ]; then
      echo "依赖清单过滤后无可恢复条目(grep 无匹配,rc=1):$base.freeze.txt" >&2
    else
      echo "过滤依赖清单失败(grep rc=$grep_rc):$base.freeze.txt" >&2
    fi
    exit 1
  fi
  if [ ! -f "$install_tmp" ] || [ ! -s "$install_tmp" ]; then
    rm -f -- "$install_tmp"
    echo "过滤后依赖清单不是非空普通文件:$install_list" >&2
    exit 1
  fi
  mv -fT -- "$install_tmp" "$install_list"
  [ -f "$install_list" ] && [ -s "$install_list" ] \
    || { echo "过滤后依赖清单不是非空普通文件:$install_list" >&2; exit 1; }
  cd "$dir"
  # v1.15.3(Review R1~R4):与 deploy.sh 同一把部署锁 —— 等已在跑的定时任务结束,还原期间新任务排队;
  #   拿不到锁(没有 flock / 锁文件打不开 / 等超时)就不还原。v1.16.6(Review):只有测试模式下显式设
  #   FC_DEPLOY_LOCK_OPTIONAL=1 才绕过;真实还原拿不到固定的那把锁一律不还原。
  lock_optional=$(deploy_lock_optional)
  if [ "$sandbox" -eq 0 ]; then
    if [ -n "${FC_DEPLOY_LOCK:-}" ] || [ -n "${FC_DEPLOY_LOCK_OPTIONAL:-}" ] || [ -n "${FC_SNAPSHOT_SYSTEMCTL:-}" ]; then
      echo "  注意:FC_DEPLOY_LOCK / FC_DEPLOY_LOCK_OPTIONAL / FC_SNAPSHOT_SYSTEMCTL 只在测试模式下生效;" >&2
      echo "  本次还原用 $deploy_lock 与真实的 systemctl,拿不到这把锁就不还原" >&2
    fi
  fi
  if command -v flock >/dev/null 2>&1 && ( : 9>>"$deploy_lock" ) 2>/dev/null; then
    exec 9>>"$deploy_lock"
    flock -x -w 1800 9 || { echo "等定时任务结束超时(30 分钟),未还原" >&2; exit 1; }
  elif [ "$lock_optional" != "1" ]; then
    echo "拿不到部署锁(没有 flock 或锁文件打不开:$deploy_lock),未还原" >&2
    exit 1
  fi
  # 拿到锁之后才暂停本项目的定时任务(cron.d 文件加 .deploy-paused,cron 不读带点的名字);遗留的暂停文件(如部署切换
  #   中途失败留下的)收归本次管理,还原成功后一并恢复。退出处理按阶段:还没动代码 / 全部完成 → 恢复本次管理的暂停;
  #   还原中途失败 → 保持暂停(旧版任务包装不拿锁,不能让它们在半还原的代码上跑)。HUP / INT / TERM 同样走这里。
  cron_dir="$root/etc/cron.d"
  restore_phase=prepare
  inherited=0
  # 只登记文件名,用不可能出现在文件名里的 / 分隔,保留空格和通配符原样。
  paused_files=''
  remember_pause() {
    paused_files="$paused_files${1##*/}/"
  }
  resume_cron() {
    while [ -n "$paused_files" ]; do
      p="$cron_dir/${paused_files%%/*}"
      paused_files=${paused_files#*/}
      orig="${p%.deploy-paused}"
      if [ -e "$orig" ]; then rm -f "$p"; elif [ -e "$p" ]; then mv "$p" "$orig"; fi
    done
  }
  # Review R5:接手了遗留暂停(如部署切换中途失败留下的)时,只有还原完整成功(done)才恢复;没接手遗留、且还没动代码
  #   (prepare)就失败 → 恢复本次暂停的;其余保持暂停。
  on_exit() {
    if [ "$restore_phase" = done ] || { [ "$restore_phase" = prepare ] && [ "$inherited" -eq 0 ]; }; then
      resume_cron
    else
      echo "还原没有完整成功:本项目定时任务保持暂停;排除原因后重跑还原(成功后会恢复),或手动把 $cron_dir 下 fund-cockpit-*.deploy-paused 去掉后缀" >&2
    fi
  }
  trap on_exit EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  for p in "$cron_dir"/fund-cockpit-*.deploy-paused; do
    # 先置 inherited 再登记(Review R6):两步之间收到信号也不会把遗留暂停当成本次的恢复掉
    if [ -e "$p" ]; then inherited=1; remember_pause "$p"; fi
  done
  # 快照管的 cron 文件还原时先写成暂停名(见下),这里先登记,完整成功后随其它暂停一起启用
  while IFS= read -r f; do
    case "$f" in "$cron_dir"/*) remember_pause "$f.deploy-paused" ;; esac
  done <<EOF
$(system_files)
EOF
  for f in "$cron_dir"/fund-cockpit-*; do
    case "${f##*/}" in *.*) continue ;; esac   # 只看文件名(目录名 cron.d 本身带点)
    if [ -f "$f" ]; then
      # 先登记再改名(Review R5):两步之间收到信号,清理照样知道这一份
      remember_pause "$f.deploy-paused"
      mv "$f" "$f.deploy-paused"
    fi
  done

  if ! grep -q 'fund-cockpit-deploy.lock' "scripts/cron_run.sh" 2>/dev/null; then
    waited=0
    while :; do
      prc=0
      pgrep -f '/scripts/cron_run[.]sh ' >/dev/null || prc=$?
      [ "$prc" -eq 1 ] && break
      [ "$prc" -eq 0 ] || { echo "查定时任务进程失败,未还原" >&2; exit 1; }
      [ "$waited" -lt 1800 ] || { echo "旧版定时任务 30 分钟内没跑完,未还原" >&2; exit 1; }
      sleep 5
      waited=$((waited + 5))
    done
  fi
  # 先停服并确认停下(Review R2):不能让仍在运行的服务读到正在被替换的代码目录
  "$systemctl_cmd" stop "$service" || { echo "停服失败,未还原" >&2; exit 1; }
  if "$systemctl_cmd" is-active --quiet "$service"; then
    echo "服务没有停下来,未还原" >&2
    exit 1
  fi
  echo "  还原代码 core/ web/ scripts/ 与根级运行时文件"
  restore_phase=restoring
  rm -rf core web scripts
  tar xzf "$base.tgz"
  if [ "$(id -u)" -eq 0 ]; then       # 部署前的属主/权限可能不安全,与 deploy.sh ⑥c 同样归一
    chown -R root:root core web scripts
    chmod -R go-w core web scripts
    for f in run_server.py requirements.txt requirements.lock requirements.prod-pins.txt README.md; do
      if [ -e "$f" ]; then chown root:root "$f"; chmod go-w "$f"; fi
    done
  fi
  echo "  按 $base.freeze.txt 装回部署前的依赖版本"
  .venv/bin/python -m pip install --no-deps -q -r "$base.freeze.install.txt"
  # 解包清掉了 __pycache__,ProtectSystem=strict 下服务写不回,预编译一次免得冷启动变慢。
  .venv/bin/python -m compileall -q core web > /dev/null 2>&1 || true
  echo "  还原 unit / drop-in / cron.d / logrotate.d"
  i=0
  system_files | while IFS= read -r f; do
    i=$((i + 1))
    # cron.d 里的先写成暂停名(Review R5):还原完整成功后由退出处理统一启用,失败时不提前生效
    case "$f" in "$cron_dir"/*) dest="$f.deploy-paused"; rm -f "$f" ;; *) dest="$f" ;; esac
    if [ -f "$base.sys.$i" ]; then
      mkdir -p "$(dirname "$dest")"
      cp -a "$base.sys.$i" "$dest"
    else
      rm -f "$dest"
    fi
  done
  if [ -f "$env_file" ]; then
    echo "  还原 FC_VERSION"
    (
      umask 077
      { grep -v '^FC_VERSION=' "$env_file" || true; cat "$base.fc_version"; } > "$env_file.new"
    )
    chmod --reference="$env_file" "$env_file.new" 2>/dev/null || true
    mv "$env_file.new" "$env_file"
  fi
  "$systemctl_cmd" daemon-reload
  "$systemctl_cmd" reset-failed "$service" 2>/dev/null || true
  "$systemctl_cmd" restart "$service"
  restore_phase=done
  echo "  已还原并重启 $service"
}

case "$mode" in
  save) save ;;
  restore) restore ;;
  lock-path) printf '%s\n' "$deploy_lock" ;;
  policy) policy ;;
  *) echo "未知模式:$mode(支持 $modes)" >&2; exit 2 ;;
esac
