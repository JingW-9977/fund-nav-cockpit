#!/usr/bin/env bash
#
# 把 docs/DEPLOY.md §3.1 的手动清单固化成可复跑脚本,消除「前端改了页面没变」
# 这类靠记忆补 rsync 的漏推(=本批 #4):前端 dist 由脚本机器化构建 + 推送,
# 绝不靠人肉记忆。
#
# 安全红线(刻进脚本):
#   - 绝不在脚本里 git push / git commit / 改远端 git —— 只 rsync 构建产物与源码;
#   - rsync 一律 --exclude .git / node_modules / __pycache__,不把本地脏东西带上去;
#   - 推到远端的文件一律 root:root、去掉组/其他写权限(--no-owner --no-group --chmod=Dgo-w,Fgo-w,
#     --backend 时再对 core/web/scripts/frontend 做一次 chown/chmod 归一):本地 WSL DrvFs 常是
#     166 个文件 other 可写、属主 admin);
#   - 不碰远端 data/ cert.pem key.pem 与 nginx(数据、证书、反代配置线上独立维护,模板见 scripts/nginx/);
#   - /etc/systemd/system 只管理本项目 unit 与 <service>.service.d/override.conf(⑥0 快照后覆盖),
#     不碰其它 drop-in。
#
# 用法:
#   bash scripts/deploy.sh                 # 纯前端:release verify(内含一次 build)+ 推 dist
#   bash scripts/deploy.sh --backend       # 连带推 core/web/scripts + 根级运行时文件 + 按 requirements.lock 装依赖 + restart
#   bash scripts/deploy.sh --assume-verified # 校验 commit/tree/dist 后复用已验证产物,不测试、不 build
#   bash scripts/deploy.sh --skip-verify   # 跳过 verify_all、仍重新 build(应急 hotfix,不推荐常用)
#
# 端点 / IP / 路径都是脚本顶部变量,可被环境变量覆盖,例:
#
# 注意:本脚本只在 WSL / Linux 跑(Windows 专用入口已于 2026-10 删除,本地开发只在 WSL)。

set -euo pipefail

# ── 可覆盖配置(环境变量 > 默认值)──────────────────────────────
FC_DEPLOY_HOST="${FC_DEPLOY_HOST:?请显式设置目标 SSH 主机 FC_DEPLOY_HOST}"
FC_DEPLOY_DIR="${FC_DEPLOY_DIR:-/opt/fund-cockpit}"        # 远端部署目录
FC_SERVICE="${FC_SERVICE:-fund-cockpit}"                   # systemd 服务名
# 远端健康探活地址(curl 在远端跑,故走 127.0.0.1;-k 容自签证书)
# v1.6.34 #8:默认切到 /readyz —— readiness 端点会校验 SPA dist + 用户 funds.json +
# data/ 可写,可发现「dist 上传失败仍 200 → 误报部署成功」(旧 /healthz 只看进程活着,
# 见已删的旧 Windows 部署脚本自承的坑)。仍可经 env 覆写,如需回退 liveness 语义可设
# FC_HEALTH_URL=https://127.0.0.1:8765/healthz。
FC_HEALTH_URL="${FC_HEALTH_URL:-https://127.0.0.1:8765/readyz}"
# v1.6.34 codex 轮2 P2 #1 + 轮3 P1:同源 fallback liveness URL,兼容首次升级
# v1.6.33→v1.6.34 默认纯前端模式(不推后端)场景 —— 线上后端仍是旧版无 /readyz,
# pre-v1.6.34 SPA catch-all 把未登录 /readyz 重定向到 /login → 实际返 303(不是
# 轮2 误以为的 404),step ⑧ 健康检查 303(校验 Location: /login)或 404 都触发
# 自动降级探 /healthz(只要后端进程活就放行)。pre-deploy 取 version 永远走 fallback URL
# (liveness 兼容性最好,version 字段两端都有)。
FALLBACK_HEALTH_URL="${FC_HEALTH_URL%/*}/healthz"
# v1.10.16(T05)就绪等待预算:restart 后 uvicorn 冷启动 ≈77s(v1.10.12 实测),旧的 5×1s 探活
# 连续两版都在启动中就判 502 失败、靠人工复查。改为总时长预算(含每次 curl --max-time),
# 到期仍非 200 才失败退出;失败时区分「最后一次仍是连接失败/502/503 = 可能仍在启动」与
# 「其它状态码 = 真正失败」,回滚指引不变。用 env 覆写:FC_READY_BUDGET_SECONDS / FC_READY_INTERVAL_SECONDS。
FC_READY_BUDGET_SECONDS="${FC_READY_BUDGET_SECONDS:-180}"
FC_READY_INTERVAL_SECONDS="${FC_READY_INTERVAL_SECONDS:-3}"
FC_READY_CURL_TIMEOUT_SECONDS="${FC_READY_CURL_TIMEOUT_SECONDS:-5}"

# 仓库根 = 本脚本(scripts/deploy.sh)的父目录的父目录,锚定后不随 cwd 漂移
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VERIFY_STAMP="$REPO_ROOT/data/.release-verified.json"
RELEASE_ARTIFACT="$REPO_ROOT/scripts/release_artifact.py"
NODE_COPYFILE_POLYFILL="$REPO_ROOT/scripts/node-copyfile-polyfill.cjs"

enable_node_copyfile_polyfill() {
  [ -f "$NODE_COPYFILE_POLYFILL" ] || return 0
  case " ${NODE_OPTIONS:-} " in
    *"--require=$NODE_COPYFILE_POLYFILL"*|*"--require $NODE_COPYFILE_POLYFILL"*) return 0 ;;
  esac
  export NODE_OPTIONS="${NODE_OPTIONS:+$NODE_OPTIONS }--require=$NODE_COPYFILE_POLYFILL"
}

enable_node_copyfile_polyfill

# ── 参数解析 ────────────────────────────────────────────────
DEPLOY_BACKEND=0   # --backend:连带后端代码 + 远端 restart
SKIP_VERIFY=0      # --skip-verify:跳过 verify_all,但仍重新 build(应急用)
ASSUME_VERIFIED=0  # --assume-verified:严格复用 release_verify 的 commit/tree/dist
for arg in "$@"; do
  case "$arg" in
    --backend)         DEPLOY_BACKEND=1 ;;
    --skip-verify)     SKIP_VERIFY=1 ;;
    --assume-verified) ASSUME_VERIFIED=1 ;;
    -h|--help)
      grep -E '^#( |!)' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "未知参数:$arg(支持 --backend / --assume-verified / --skip-verify / --help)" >&2
      exit 2
      ;;
  esac
done
if [ "$SKIP_VERIFY" -eq 1 ] && [ "$ASSUME_VERIFIED" -eq 1 ]; then
  echo "✗ --skip-verify 与 --assume-verified 不能同时使用" >&2
  exit 2
fi
# v1.10.16 Review P3 / 增量 P2:FC_READY_* 只接受「无前导零、≤5 位」的正整数秒 —— 值会原样内插进
# 远端 sh 的 $((...)):非数字直接报错、前导零按八进制(dash 对 08 报错、010 变 8)、超长数字溢出,
# 任一情况都让就绪循环失去退出条件或算错 deadline;这里先挡在本地(上限 99999s ≈ 27.7h,足够)。
for _v in FC_READY_BUDGET_SECONDS FC_READY_INTERVAL_SECONDS FC_READY_CURL_TIMEOUT_SECONDS; do
  _val="${!_v}"
  case "$_val" in
    ''|0*|*[!0-9]*) echo "✗ $_v 须为不带前导零的正整数秒(当前:'$_val')" >&2; exit 2 ;;
  esac
  if [ "${#_val}" -gt 5 ]; then echo "✗ $_v 过大(当前:$_val,上限 99999 秒)" >&2; exit 2; fi
done

# venv python(linux:.venv/bin/python),给 verify_all 用
VENV_PY="$REPO_ROOT/.venv/bin/python"

# prod 无 .git,后端只能靠部署时写入 FC_VERSION。backend 发布必须来自 HEAD 上唯一的
# annotated SemVer tag；这同时挡住本地漏 fetch tag 后生成 vX.Y.Z-N-gHASH 的非精确版本串。
if [ "$DEPLOY_BACKEND" -eq 1 ]; then
  if [ ! -x "$VENV_PY" ]; then
    echo "✗ 找不到 venv python:$VENV_PY(无法执行 release tag guard)" >&2
    exit 2
  fi
  FC_VERSION_VAL="$("$VENV_PY" "$REPO_ROOT/scripts/release_tag_guard.py" exact-head --repo "$REPO_ROOT")"
else
  FC_VERSION_VAL="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" describe --tags --always 2>/dev/null || echo unknown)"
fi
# ★ 防注入:即使 backend 已收紧到 SemVer，纯前端描述符仍走统一白名单净化。
FC_VERSION_VAL="$(printf '%s' "$FC_VERSION_VAL" | tr -cd 'A-Za-z0-9._+-')"
[ -n "$FC_VERSION_VAL" ] || FC_VERSION_VAL="unknown"

say() { printf '\n=== %s ===\n' "$1"; }

# 后端回滚命令:执行 ⑥0 留在远端的快照脚本(scripts/backend_snapshot.sh 的副本)restore 模式。
#   ⑥a–⑥c 中途失败(EXIT trap)与 ⑨ 健康校验失败都打印同一份。
backend_rollback_hint() {
  local base="${BACKEND_BACKUP_BASE:-<⑥0 备份前缀>}"
  echo "" >&2
  echo "  # ${1:-}后端回滚:用第⑥0步快照还原部署前的代码、依赖版本、unit/drop-in、cron/logrotate 与 FC_VERSION,再重启" >&2
  echo "  #   (先校验归档与依赖清单再动线上;中途失败不重启,排除原因后可原样重跑)" >&2
  echo "  ssh $FC_DEPLOY_HOST \"sh '$base.snapshot.sh' restore '$base' '$FC_DEPLOY_DIR' '$FC_SERVICE'\"" >&2
}

check_release_verify_stamp() {
  if [ ! -x "$VENV_PY" ]; then
    echo "✗ 找不到 venv python:$VENV_PY(无法校验发布产物)" >&2
    exit 2
  fi
  if ! "$VENV_PY" "$RELEASE_ARTIFACT" verify \
    --repo "$REPO_ROOT" \
    --dist "$REPO_ROOT/frontend/dist" \
    --stamp "$VERIFY_STAMP"; then
    echo "  --assume-verified 已停止；请重新运行 bash scripts/release_verify.sh" >&2
    exit 1
  fi
}

say "target"
echo "  Host:    $FC_DEPLOY_HOST"
echo "  Dir:     $FC_DEPLOY_DIR"
echo "  Backend: $([ "$DEPLOY_BACKEND" -eq 1 ] && echo yes || echo 'no(纯前端,不重启 uvicorn)')"

# ── ⓪ v1.15.3(11-10 审查 P2):--skip-verify 也要求要推上线的路径是干净工作区(含未跟踪文件)——
#   rsync 推的是工作区文件,脏改动会被一并带上线。完整门禁(verify_all --release 的 clean tree)与
#   --assume-verified(验证戳绑定干净 tree)已各自硬查,应急跳过门禁时由这里兜住。
if [ "$SKIP_VERIFY" -eq 1 ]; then
  DEPLOY_PATHS=(core web scripts frontend run_server.py requirements.txt requirements.lock requirements.prod-pins.txt README.md)
  if ! DIRTY_PATHS="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" status --porcelain --untracked-files=all -- "${DEPLOY_PATHS[@]}")"; then
    echo "✗ 无法检查工作区状态(git status 失败),部署中止" >&2
    exit 2
  fi
  if [ -n "$DIRTY_PATHS" ]; then
    echo "✗ 要部署的路径有未提交改动或未跟踪文件,部署中止(先提交或移走;--skip-verify 也不放行):" >&2
    printf '%s\n' "$DIRTY_PATHS" | head -20 >&2
    exit 2
  fi
fi

# ── ① 本地验证或已验证产物复用(失败即中止部署)──────────────
BUILD_REQUIRED=0
if [ "$SKIP_VERIFY" -eq 1 ]; then
  say "step ① verify_all —— 已用 --skip-verify 跳过(应急,仍会重新 build)"
  BUILD_REQUIRED=1
elif [ "$ASSUME_VERIFIED" -eq 1 ]; then
  say "step ① verify_all/build —— 校验并复用 release_verify 产物"
  check_release_verify_stamp
else
  say "step ① verify_all --release(完整门禁内只 build 一次,失败即中止)"
  if [ ! -x "$VENV_PY" ]; then
    echo "✗ 找不到 venv python:$VENV_PY(先建 .venv 再跑)" >&2
    exit 2
  fi
  "$VENV_PY" "$REPO_ROOT/scripts/verify_all.py" --release
fi

# ── ② 产物就绪:普通模式复用本轮 build;assume 复用摘要绑定产物;skip 才重建 ──
if [ "$BUILD_REQUIRED" -eq 1 ]; then
  say "step ② frontend npm run build(--skip-verify 应急模式仍产最新 dist)"
  ( cd "$REPO_ROOT/frontend" && npm run build )
elif [ "$ASSUME_VERIFIED" -eq 1 ]; then
  say "step ② frontend build —— 已复用摘要校验通过的 dist,不重新 build"
else
  say "step ② frontend build —— 已由 verify_all --release 完成,不重复 build"
fi
if [ ! -f "$REPO_ROOT/frontend/dist/index.html" ]; then
  echo "✗ frontend/dist/index.html 不存在,部署中止" >&2
  exit 1
fi

# ── ③ 部署前记录线上当前 version(回滚提示用)──────────────────
say "step ③ 记录部署前线上 version(回滚锚)"
# v1.6.34 codex 轮2:pre-deploy 走 fallback /healthz(liveness)拿 version
# —— 不参与 deploy 决策,只为回滚对照,且永远兼容老/新后端(/readyz 与 /healthz 都返 version)。
PRE_VERSION="$(ssh "$FC_DEPLOY_HOST" \
  "curl -sk --max-time 5 '$FALLBACK_HEALTH_URL' 2>/dev/null" || true)"
echo "  pre-deploy $FALLBACK_HEALTH_URL: ${PRE_VERSION:-<取不到,远端可能未起>}"

# ③s 只读预检在任何远端 staging / 代码替换前运行；旧 writer 须先全部停下并显式迁移。
if [ "$DEPLOY_BACKEND" -eq 1 ]; then
  say "step ③s 远端存储布局只读预检(代码替换前)"
  if ! ssh "$FC_DEPLOY_HOST" "
set -eu
root='$FC_DEPLOY_DIR'
if [ -e \"\$root\" ] && [ ! -d \"\$root\" ]; then
  echo '✗ 部署目录不是目录' >&2
  exit 3
fi
if [ -d \"\$root\" ]; then
  data=\"\$root/data\"
  if [ -e \"\$data/valuation_ledger.rollback-state.json\" ]; then
    echo '✗ 证据账本回滚未完成；停全部 writer 后使用原回滚命令恢复' >&2
    exit 3
  fi
  if [ -e \"\$data/quant_cache.migrating\" ]; then
    echo '✗ 估值缓存迁移未完成；停全部 writer 后使用原 --resume 命令续跑' >&2
    exit 3
  fi
  if [ -e \"\$data/quant_cache.rollbacking\" ]; then
    echo '✗ 估值缓存回滚未完成；停全部 writer 后使用原 --rollback 命令续跑' >&2
    exit 3
  fi
  if [ -e \"\$data/quant_engine_cache.json\" ] || [ -e \"\$data/valuation_replay_ledger.json\" ]; then
    echo '✗ 检测到旧版估值缓存或证据账本单文件' >&2
    exit 3
  fi
  if [ -e \"\$data/quant_cache\" ] && {
       [ ! -d \"\$data/quant_cache\" ] ||
       [ ! -f \"\$data/quant_cache/_manifest.json\" ] ||
       [ ! -d \"\$data/quant_cache/entries\" ]; }; then
    echo '✗ 缓存 v6 分片目录缺少 manifest/entries 或类型异常' >&2
    exit 3
  fi
  if [ -e \"\$data/valuation_ledger\" ] && {
       [ ! -d \"\$data/valuation_ledger\" ] ||
       [ ! -f \"\$data/valuation_ledger/_meta.json\" ] ||
       [ ! -d \"\$data/valuation_ledger/funds\" ]; }; then
    echo '✗ 账本 v3 分片目录缺少 meta/funds 或类型异常' >&2
    exit 3
  fi
fi
"; then
    echo "✗ 远端布局预检失败，尚未改动远端代码；停全部服务/cron/shadow/维护 writer，先分别运行显式迁移脚本。" >&2
    echo "  在远端运行候选版本脚本（将 /path/candidate 替换为候选代码目录）:" >&2
    echo "  '$FC_DEPLOY_DIR/.venv/bin/python' /path/candidate/scripts/migrate_quant_cache_layout.py --cache-file '$FC_DEPLOY_DIR/data/quant_engine_cache.json' --execute --writers-stopped" >&2
    echo "  '$FC_DEPLOY_DIR/.venv/bin/python' /path/candidate/scripts/migrate_valuation_ledger_v3.py --path '$FC_DEPLOY_DIR/data/valuation_replay_ledger.json' --execute --writers-stopped" >&2
    exit 1
  fi
fi

# ── ④ 远端 tar 备份当前 dist + 准备 staging(全程不碰 live dist)──────────
say "step ④ 远端备份当前 dist → 带时间戳 tgz + 准备 staging"
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP_TGZ="/root/fc-dist-backup-${TS}.tgz"
STAGING_DIR="$FC_DEPLOY_DIR/frontend/dist.staging"
# dist 不存在(首次部署)则跳过备份,不报错。staging 每次清空重建,绝不动 live dist。
# codex P2:远端 set -e + tar 单列成行(不接 && echo)—— tar 备份失败(如 /root 满/不可写)
#   即非零退出,绝不在「无有效回滚锚」下继续动 staging/live;失败外层捕获并中止。
if ! ssh "$FC_DEPLOY_HOST" "
set -e
if [ -d '$FC_DEPLOY_DIR/frontend/dist' ]; then
  tar czf '$BACKUP_TGZ' -C '$FC_DEPLOY_DIR/frontend' dist
  echo '  已备份 → $BACKUP_TGZ'
else
  echo '  远端无 dist(首次部署),跳过备份'
fi
rm -rf '$STAGING_DIR'
mkdir -p '$STAGING_DIR'
"; then
  echo "✗ 远端备份 / staging 准备失败(可能 /root 满或不可写)—— 未触碰 live dist,部署中止。" >&2
  exit 1
fi

# rsync 公共排除项:绝不把 .git / node_modules / __pycache__ 带上去
RSYNC_EXCLUDES=(--exclude '.git' --exclude 'node_modules' --exclude '__pycache__')
# 远端落地权限:属主取接收端(root),去掉组/其他写(本地 DrvFs 0777 不外溢到 prod)。
RSYNC_PERMS=(--no-owner --no-group --chmod=Dgo-w,Fgo-w)

# ── ⑤ rsync 前端 dist 到远端 staging(live 不动)────────
# codex P2:绝不直写 / 先清 live dist —— 传输中断(SSH 断/磁盘满/通配)会把线上弄成残缺
#   或空态,且 set -e 会跳过 ⑧ 回滚提示。改为先全量同步到 dist.staging(live 全程不动),
#   成功后 ⑤b 再原子切换。rsync 失败 → live 仍是部署前版本,无需回滚(显式提示而非静默中止)。
say "step ⑤ rsync frontend/dist → 远端 staging(dist.staging,live 不动)"
if ! rsync -az --delete "${RSYNC_EXCLUDES[@]}" "${RSYNC_PERMS[@]}" \
       "$REPO_ROOT/frontend/dist/" \
       "$FC_DEPLOY_HOST:$STAGING_DIR/"; then
  echo "" >&2
  echo "✗ rsync 到 staging 失败 —— 线上 dist【未被触碰】,仍是部署前版本,无需回滚。" >&2
  echo "  排查网络/磁盘后重跑 scripts/deploy.sh 即可。" >&2
  ssh "$FC_DEPLOY_HOST" "rm -rf '$STAGING_DIR'" 2>/dev/null || true
  exit 1
fi

# ── ⑥(可选 --backend)推后端(目录 + 根级运行时文件)+ 装依赖 + restart ──
# codex P2:后端【先于】⑦ 的 dist 切换 —— 绝不在后端尚未起好/装好依赖时就把新 UI 切上线
#   (否则新前端打旧/半截后端)。任一后端步失败 → 远端 set -e 非零 → 外层中止,此时 dist 仍停在
#   staging、live 仍是上一版,线上保持一致旧态。
if [ "$DEPLOY_BACKEND" -eq 1 ]; then
  # ⑥p 依赖差异闸:动线上代码【之前】,只读比对远端 venv 与本次 requirements.lock。
  #   lock 的全部包按 prod 实测版本钉齐(requirements.prod-pins.txt),部署时仍重新核对漂移;
  #   有差异默认中止,确认后 FC_ALLOW_DEP_CHANGES=1 重跑。
  PRECHECK_DIR="/root/fc-deploy-precheck-${TS}"
  say "step ⑥p 远端依赖差异预检(venv vs requirements.lock,只读)"
  # 传输与比对分开取退出码:只有 lock_diff 本身返回的 3 才算「有差异」,
  #   传输失败(rsync 也有退出码 3)一律中止,FC_ALLOW_DEP_CHANGES 放行不了。
  precheck_stage="传输"
  precheck_rc=0
  if ssh "$FC_DEPLOY_HOST" "mkdir -p '$PRECHECK_DIR'" \
     && rsync -az "${RSYNC_PERMS[@]}" "$REPO_ROOT/scripts/lock_diff.py" "$REPO_ROOT/requirements.lock" \
          "$FC_DEPLOY_HOST:$PRECHECK_DIR/"; then
    precheck_stage="比对"
    ssh "$FC_DEPLOY_HOST" "
cd '$FC_DEPLOY_DIR' || exit 2
if [ ! -x .venv/bin/python ]; then
  echo '✗ 远端 .venv/bin/python 不存在 —— 先在远端跑 scripts/install.sh 建环境' >&2
  exit 2
fi
.venv/bin/python '$PRECHECK_DIR/lock_diff.py' '$PRECHECK_DIR/requirements.lock'
" || precheck_rc=$?
  else
    precheck_rc=$?
  fi
  ssh "$FC_DEPLOY_HOST" "rm -rf '$PRECHECK_DIR'" 2>/dev/null || true
  if [ "$precheck_stage" = "比对" ] && [ "$precheck_rc" -eq 3 ] && [ "${FC_ALLOW_DEP_CHANGES:-0}" = "1" ]; then
    echo "  FC_ALLOW_DEP_CHANGES=1:已确认上述依赖差异,继续按 lock 安装"
  elif [ "$precheck_rc" -ne 0 ]; then
    if [ "$precheck_stage" = "比对" ] && [ "$precheck_rc" -eq 3 ]; then
      echo "✗ 按 lock 安装将改动远端依赖(见上方差异)—— 未触碰线上代码,部署中止。" >&2
      echo "  确认差异可接受后:FC_ALLOW_DEP_CHANGES=1 bash scripts/deploy.sh --backend ..." >&2
    else
      echo "✗ 远端依赖预检${precheck_stage}失败(rc=$precheck_rc)—— 未触碰线上代码,部署中止。" >&2
    fi
    ssh "$FC_DEPLOY_HOST" "rm -rf '$STAGING_DIR'" 2>/dev/null || true
    exit 1
  fi
  # ⑥0 后端回滚锚(W-A10):rsync 覆盖前用 scripts/backend_snapshot.sh 留存线上代码、依赖清单
  #   (pip freeze)、⑥c 会覆盖的 unit / drop-in / cron.d / logrotate.d 与原 FC_VERSION 行。
  #   rsync 不是整树原子,中途失败会留下新旧混合代码;有这份快照才能一次回到部署前
  #   (回滚命令见 backend_rollback_hint)。快照脚本本身也拷到 /root,回滚删 scripts/ 不影响它。
  BACKEND_BACKUP_BASE="/root/fc-backend-backup-${TS}"
  say "step ⑥0 远端快照当前后端(代码 / 依赖清单 / systemd·cron·logrotate / FC_VERSION)→ $BACKEND_BACKUP_BASE.*"
  if ! rsync -az "${RSYNC_PERMS[@]}" "$REPO_ROOT/scripts/backend_snapshot.sh" "$FC_DEPLOY_HOST:$BACKEND_BACKUP_BASE.snapshot.sh" \
     || ! ssh "$FC_DEPLOY_HOST" "sh '$BACKEND_BACKUP_BASE.snapshot.sh' save '$BACKEND_BACKUP_BASE' '$FC_DEPLOY_DIR' '$FC_SERVICE'"; then
    echo "✗ 远端后端快照失败(/root 满或不可写,或 .venv 缺 pip)—— 未触碰线上后端代码,部署中止。" >&2
    ssh "$FC_DEPLOY_HOST" "rm -rf '$STAGING_DIR'" 2>/dev/null || true
    exit 1
  fi
  # ⑥a–⑥c 任一步失败(set -e 直接退出)时也打印后端回滚命令:此刻线上后端可能是新旧混合态。
  trap 'deploy_rc=$?; if [ "$deploy_rc" -ne 0 ]; then echo "" >&2; echo "✗ 后端推送 / 装依赖 / restart 失败(rc=$deploy_rc)—— dist 仍停在 staging;切换代码目录之前失败时线上后端未动,之后失败则线上后端可能处于新旧混合态。" >&2; backend_rollback_hint; fi' EXIT
  # v1.15.3(11-10 审查 P2):先把新代码完整推到部署目录内的候选目录 .release-candidate/(线上代码不动),
  #   ⑥c 停服后一次换上(同一文件系统内 rename),不再边 rsync 边让运行中的服务 / cron 读到新旧混合代码。
  #   --link-dest 以线上同名目录为基准,没变的文件硬链接过去,只传变化部分。
  say "step ⑥a rsync 后端 core/ web/ scripts/ → 远端候选目录 .release-candidate/(线上代码不动)"
  ssh "$FC_DEPLOY_HOST" "rm -rf '$FC_DEPLOY_DIR/.release-candidate' && mkdir -p '$FC_DEPLOY_DIR/.release-candidate'"
  # DEPLOY.md §3.1 坑 #1:多源 + 单目标 + 尾斜杠会 flatten,必须逐目录、目标带子目录名
  for d in core web scripts; do
    echo "  $d/"
    rsync -az --delete --link-dest="$FC_DEPLOY_DIR/$d/" "${RSYNC_EXCLUDES[@]}" "${RSYNC_PERMS[@]}" \
      "$REPO_ROOT/$d/" \
      "$FC_DEPLOY_HOST:$FC_DEPLOY_DIR/.release-candidate/$d/"
  done
  # 根级运行时文件:改了 requirements.txt / run_server.py 的后端发布若只推 core/web/scripts 就
  #   restart,远端仍是旧 venv + 旧根文件,新增 import 一调即崩。根文件用 多文件→目录 形式且【不 --delete】(避免误删目标目录其它文件)。
  say "step ⑥b rsync 根级运行时文件(run_server.py / requirements.txt / requirements.lock / README.md)→ 远端候选目录"
  rsync -az "${RSYNC_EXCLUDES[@]}" "${RSYNC_PERMS[@]}" \
    "$REPO_ROOT/run_server.py" "$REPO_ROOT/requirements.txt" "$REPO_ROOT/requirements.lock" \
    "$REPO_ROOT/requirements.prod-pins.txt" "$REPO_ROOT/README.md" \
    "$FC_DEPLOY_HOST:$FC_DEPLOY_DIR/.release-candidate/"
  say "step ⑥c 远端:权限归一 + 按 lock 装依赖(uv 优先,回退 .venv/bin/python -m pip)+ 同步 service/drop-in + restart $FC_SERVICE"
  # 远端 set -e:依赖装失败 / restart 失败即非零退出 → 外层中止(dist 未切,线上仍旧版)。
  #   pip -q 已抑制 already-satisfied 噪音,故不接 grep —— 避免 grep 退码吞掉 pip 真失败(已删旧 Windows 部署脚本踩过的坑)。
  ssh "$FC_DEPLOY_HOST" "
set -e
cd '$FC_DEPLOY_DIR'
if [ ! -x .venv/bin/python ]; then
  echo '✗ 远端 .venv/bin/python 不存在 —— 先在远端跑 scripts/install.sh 建环境' >&2
  exit 2
fi
# v1.15.3 整目录切换(RELEASE_SWAP_BEGIN):候选目录齐全才动线上;停服后三个代码目录与根级文件一次换上,
#   旧版挪进 .release-prev/(部署成功后删掉;回滚仍走 ⑥0 快照)。
for d in core web scripts; do
  if [ ! -d \".release-candidate/\$d\" ]; then
    echo \"✗ 候选目录不完整(缺 \$d/),线上代码未动\" >&2
    exit 2
  fi
done
# 与定时任务互斥(Review R1~R4):
#   ① 先拿部署锁的排他锁 —— cron_run.sh 跑任务时持共享锁,这里等已在跑的任务结束(最多 30 分钟,超时不动线上),
#      之后新任务排队到本段远端脚本结束;
#   ② 拿到锁之后才动 cron.d:上次中断遗留的 .deploy-paused 收归本次管理,其余本项目的 fund-cockpit-* 配置改名加
#      .deploy-paused 暂停(cron 不读名字带点的文件)—— 任何版本的任务包装都不会再启动新任务;
#   ③ 退出处理按阶段(HUP / INT / TERM 同样走这里):还没动线上(prepare)或全部完成(done)→ 恢复本次管理的暂停
#      (同名配置已被重装就删掉暂停的那份);切换中(switching)失败 → 保持暂停,先按回滚命令还原、确认服务正常再恢复。
exec 9>>/run/lock/fund-cockpit-deploy.lock
if ! flock -x -w 1800 9; then
  echo '✗ 等定时任务结束超时(30 分钟),线上代码未动' >&2
  exit 2
fi
cron_dir=/etc/cron.d
pause_suffix=.deploy-paused
deploy_phase=prepare
inherited=0
paused_files=''
resume_cron() {
  for p in \$paused_files; do
    orig=\"\${p%.deploy-paused}\"
    if [ -e \"\$orig\" ]; then rm -f \"\$p\"; elif [ -e \"\$p\" ]; then mv \"\$p\" \"\$orig\"; fi
  done
}
# Review R5:接手了上次遗留的暂停(上次操作可能停在半切换)时,只有本次完整成功(done)才恢复;
#   没接手遗留、且还没动代码(prepare)就失败 → 恢复本次暂停的;其余一律保持暂停。
on_exit() {
  if [ \"\$deploy_phase\" = done ] || { [ \"\$deploy_phase\" = prepare ] && [ \"\$inherited\" -eq 0 ]; }; then
    resume_cron
  else
    echo '⚠ 部署没有完整成功:本项目定时任务保持暂停。先按下面的回滚命令还原并确认服务正常(还原成功会恢复它们);' >&2
    echo \"  不还原而要手动恢复:把 \$cron_dir 下 fund-cockpit-*.deploy-paused 去掉 .deploy-paused 后缀\" >&2
  fi
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
for p in \"\$cron_dir\"/fund-cockpit-*.deploy-paused; do
  # 先置 inherited 再登记(Review R6):两步之间收到信号也不会把遗留暂停当成本次的恢复掉
  if [ -e \"\$p\" ]; then inherited=1; paused_files=\"\$paused_files \$p\"; fi
done
# ⑥c 后面重装的三份模板先写成暂停名(见下),这里先登记,完整成功后随其它暂停一起启用
for n in calendar refresh backup-prune; do
  paused_files=\"\$paused_files \$cron_dir/fund-cockpit-\$n\$pause_suffix\"
done
for f in \"\$cron_dir\"/fund-cockpit-*; do
  case \"\${f##*/}\" in *.*) continue ;; esac   # 只看文件名(目录名 cron.d 本身带点)
  if [ -f \"\$f\" ]; then
    # 先登记再改名(Review R5):两步之间收到信号,清理照样知道这一份;没改成的(原名还在)清理时自然跳过
    paused_files=\"\$paused_files \$f\$pause_suffix\"
    mv \"\$f\" \"\$f\$pause_suffix\"
  fi
done
# 第一次升级到带部署锁的版本时(Review R2):线上旧的任务包装脚本还不拿锁,上面的排他锁等不到它们 ——
#   按进程等它们全部跑完(最多 30 分钟;定时任务已暂停,不会再有新的)。pgrep 用正则写法,不让本段脚本自己的
#   命令行被匹配到;pgrep 本身出错(返回 2 以上)也中止(Review R3)。
cron_wrapper=scripts/cron_run
if ! grep -q 'fund-cockpit-deploy.lock' \"\$cron_wrapper.sh\"; then
  waited=0
  while :; do
    prc=0
    pgrep -f '/scripts/cron_run[.]sh ' >/dev/null || prc=\$?
    if [ \"\$prc\" -eq 1 ]; then break; fi
    if [ \"\$prc\" -ne 0 ]; then
      echo '✗ 查定时任务进程失败,线上代码未动' >&2
      exit 2
    fi
    if [ \"\$waited\" -ge 1800 ]; then
      echo '✗ 旧版定时任务 30 分钟内没跑完,线上代码未动' >&2
      exit 2
    fi
    sleep 5
    waited=\$((waited + 5))
  done
fi
# 停服失败或没停下来就不切换(Review R1):不能让仍在运行的服务读到新旧混合代码。
if ! systemctl stop '$FC_SERVICE'; then
  echo '✗ 停服失败,线上代码未动' >&2
  exit 2
fi
if systemctl is-active --quiet '$FC_SERVICE'; then
  echo '✗ 服务没有停下来,线上代码未动' >&2
  exit 2
fi
deploy_phase=switching
rm -rf .release-prev
mkdir .release-prev
for d in core web scripts; do
  mv \"\$d\" \".release-prev/\$d\"
  mv \".release-candidate/\$d\" \"\$d\"
done
for f in run_server.py requirements.txt requirements.lock requirements.prod-pins.txt README.md; do
  if [ -e \".release-candidate/\$f\" ]; then mv -f \".release-candidate/\$f\" \"\$f\"; fi
done
rm -rf .release-candidate
# RELEASE_SWAP_END
# 权限归一(W-A11):代码与前端统一 root:root、去掉组/其他写;部署目录本身同理。
#   服务继续以 root 运行,但任何非 root 账号/进程(如 www-data、admin)都不能再改它执行的代码。
chown root:root . && chmod go-w .
chown -R root:root core web scripts frontend
chmod -R go-w core web scripts frontend
# .venv 同为 root 执行的代码:-h 不跟随符号链接(bin/python → 系统解释器),只改链接本身。
chown -hR root:root .venv
chmod -R go-w .venv
for f in run_server.py requirements.txt requirements.lock requirements.prod-pins.txt README.md; do
  [ -e \"\$f\" ] && chown root:root \"\$f\" && chmod go-w \"\$f\"
done
# rsync 排除 __pycache__,--delete 因而看不到已删源码留下的旧 pyc。只清理能反解到同目录
#   .py 且源码已不存在的 CPython 缓存;先验证部署根与三个代码根,不跟随目录/文件符号链接。
# ORPHAN_PYC_CLEANUP_BEGIN
.venv/bin/python - '$FC_DEPLOY_DIR' <<'PY'
import os
import re
import stat
import sys
from pathlib import Path


def fail(message):
    print(f'✗ 孤儿 pyc 清理拒绝执行:{message}', file=sys.stderr)
    raise SystemExit(2)


raw_root = Path(sys.argv[1])
if not raw_root.is_absolute() or raw_root.is_symlink():
    fail(f'部署根须为非符号链接绝对目录:{raw_root}')
try:
    root = raw_root.resolve(strict=True)
    cwd = Path.cwd().resolve(strict=True)
except OSError as exc:
    fail(f'部署根无法解析:{exc}')
if root == Path(root.anchor) or root != cwd:
    fail(f'部署根与当前目录不一致或范围过宽:root={root},cwd={cwd}')

scan_roots = tuple(root / name for name in ('core', 'web', 'scripts'))
for scan_root in scan_roots:
    try:
        scan_stat = scan_root.lstat()
        resolved = scan_root.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        fail(f'代码目录无法安全解析:{scan_root}:{exc}')
    if stat.S_ISLNK(scan_stat.st_mode) or not stat.S_ISDIR(scan_stat.st_mode):
        fail(f'代码目录不是普通目录:{scan_root}')

cache_name = re.compile(r'(?P<module>.+)\.cpython-\d+[a-z]*(?:\.opt-[A-Za-z0-9]+)?\.pyc\Z')
removed = 0
for scan_root in scan_roots:
    for current, dirnames, filenames in os.walk(scan_root, topdown=True, followlinks=False):
        current_path = Path(current)
        safe_dirs = []
        for dirname in dirnames:
            child = current_path / dirname
            try:
                child_stat = child.lstat()
            except OSError as exc:
                fail(f'目录状态读取失败:{child}:{exc}')
            if not stat.S_ISLNK(child_stat.st_mode) and stat.S_ISDIR(child_stat.st_mode):
                safe_dirs.append(dirname)
        dirnames[:] = safe_dirs
        if current_path.name != '__pycache__':
            continue
        for filename in filenames:
            match = cache_name.fullmatch(filename)
            if match is None:
                continue
            candidate = current_path / filename
            try:
                candidate.relative_to(scan_root)
                candidate_stat = candidate.lstat()
            except (OSError, ValueError) as exc:
                fail(f'缓存文件无法安全解析:{candidate}:{exc}')
            if not stat.S_ISREG(candidate_stat.st_mode):
                continue
            module_name = match.group('module')
            source = current_path.parent / (module_name + '.py')
            if os.path.lexists(source):
                continue
            try:
                candidate.unlink()
            except OSError as exc:
                fail(f'孤儿缓存删除失败:{candidate}:{exc}')
            removed += 1
print(f'  已清理孤儿 pyc:{removed} 个')
PY
# ORPHAN_PYC_CLEANUP_END
# 依赖按 requirements.lock 精确安装(带 hash,与 CI 同版本);不再「升到约束内最新」,
#   升级走改 requirements.prod-pins.txt → 重编 lock → Review + Gate。
if [ ! -f requirements.lock ]; then
  echo '✗ 远端缺 requirements.lock,拒绝按版本范围装依赖' >&2
  exit 2
fi
# 无 uv 时用解释器模块入口:venv 整体挪过目录后(prod 2026-10 由 .venv-new 改名),控制台脚本
#   .venv/bin/pip 的 shebang 仍写死旧绝对路径 → bad interpreter;.venv/bin/python 是解释器符号链接，
#   按 pyvenv.cfg 定位本 venv 的 site-packages,不受挪动影响(v1.12.53 / v1.12.54 部署实证)。
if command -v uv >/dev/null 2>&1; then
  uv pip install --python .venv/bin/python --require-hashes --compile-bytecode -r requirements.lock -q
else
  .venv/bin/python -m pip install --require-hashes -r requirements.lock -q
fi
# 预编译字节码:ProtectSystem=strict 下服务进程写不了代码目录的 __pycache__,每次冷启动都要重编译。
.venv/bin/python -m compileall -q core web >/dev/null 2>&1 || true
# 日历只读巡检:当前年未覆盖(上游 + 覆盖层)、覆盖层不合法或探测失败即中止(不再自动升级,年度维护走 lock 发布)。
calendar_rc=0
.venv/bin/python scripts/refresh_calendar.py --check || calendar_rc=\$?
if [ "\$calendar_rc" -ne 0 ]; then
  echo '✗ 中国交易日历覆盖检查失败(当前年未覆盖、覆盖层不合法或探测失败),远端部署中止' >&2
  exit 1
fi
install -d -m 0755 /var/log/fund-cockpit /etc/cron.d /etc/logrotate.d
# 三份 cron 模板先写成暂停名(Review R5):重启成功(done)后由退出处理统一启用,失败时保持暂停、不提前生效
sed -e 's#/opt/fund-cockpit#$FC_DEPLOY_DIR#g' \
    -e 's#systemctl restart fund-cockpit#systemctl restart $FC_SERVICE#g' \
    scripts/calendar-refresh.cron > /etc/cron.d/fund-cockpit-calendar\$pause_suffix
chmod 0644 /etc/cron.d/fund-cockpit-calendar\$pause_suffix
install -m 0644 scripts/calendar-refresh.logrotate /etc/logrotate.d/fund-cockpit-calendar
# v1.8.18 方案A:定时刷新触发 cron(修访问驱动无人时段盲区,详见 scheduled-refresh.cron)
sed -e 's#/opt/fund-cockpit#$FC_DEPLOY_DIR#g' \
    scripts/scheduled-refresh.cron > /etc/cron.d/fund-cockpit-refresh\$pause_suffix
chmod 0644 /etc/cron.d/fund-cockpit-refresh\$pause_suffix
install -m 0644 scripts/scheduled-refresh.logrotate /etc/logrotate.d/fund-cockpit-refresh
# v1.12.56:/root 部署回滚备份定时清理(每类保留最新 10 套 + 近 7 天 + .keep 钉住,详见 root-backup-prune.cron)
sed -e 's#/opt/fund-cockpit#$FC_DEPLOY_DIR#g' \
    scripts/root-backup-prune.cron > /etc/cron.d/fund-cockpit-backup-prune\$pause_suffix
chmod 0644 /etc/cron.d/fund-cockpit-backup-prune\$pause_suffix
install -m 0644 scripts/root-backup-prune.logrotate /etc/logrotate.d/fund-cockpit-backup-prune
# codex P2:service unit 拷贝是【必需】步(与 ps1 一致)—— 不吞错,失败即 set -e 中止,
#   绝不在 systemd 配置陈旧下 restart 旧 unit 还报成功。chmod 是可选打磨,容失败。
cp scripts/fund-cockpit.service /etc/systemd/system/
# 本项目 drop-in(nginx 前置拓扑:127.0.0.1:8766 + proxy-headers)入仓管理:有变化时打印 diff 再覆盖
#   (旧文件已在 ⑥0 快照到 /root,不在 .service.d 里留 .bak —— 那里的文件名 systemd 不认,只会堆积);
#   不碰同目录其它 drop-in。
dropin_dir=/etc/systemd/system/$FC_SERVICE.service.d
install -d -m 0755 \"\$dropin_dir\"
sed -e 's#/opt/fund-cockpit#$FC_DEPLOY_DIR#g' scripts/systemd/override.conf > \"\$dropin_dir/override.conf.new\"
if [ -f \"\$dropin_dir/override.conf\" ] && ! cmp -s \"\$dropin_dir/override.conf\" \"\$dropin_dir/override.conf.new\"; then
  echo \"  drop-in 有变化(部署前副本在 ⑥0 快照 $BACKEND_BACKUP_BASE.sys.*):\"
  diff -u \"\$dropin_dir/override.conf\" \"\$dropin_dir/override.conf.new\" || true
fi
chmod 0644 \"\$dropin_dir/override.conf.new\"
mv -f \"\$dropin_dir/override.conf.new\" \"\$dropin_dir/override.conf\"
chmod +x scripts/start.sh scripts/install.sh scripts/prod_scheduled_refresh.sh scripts/cron_run.sh 2>/dev/null || true
# a1 影子 env 与主 env 同为 0600(OPS-1);文件不存在时忽略。
[ -f /etc/fund-cockpit/a1-shadow-v1.env ] && chmod 0600 /etc/fund-cockpit/a1-shadow-v1.env || true
# §三:把本次版本写进 canonical EnvironmentFile(systemd EnvironmentFile=- 读它),
#   只替换 FC_VERSION 行、保留文件里其它 env(代理/日志级别等)。并清掉 v1.6.30 临时
#   drop-in version.conf,消除「drop-in 与 env 双设、合并顺序致版本号歧义」(DEPLOY.md §10)。
#   注:只删 version.conf,不动 nginx :8766 的 override.conf 等其它 drop-in。
mkdir -p /etc/fund-cockpit
# ★ 写新 env(安全加固):
#   - umask 077 让 .new 落地即 0600,消除 temp 文件先 0644(含代理/OAuth 密钥)再 chmod 的竞态窗口;
#   - 仅当原文件存在才 grep 保留其它 env(读不到时不误丢全部 env);grep 无非匹配行返 1 属正常 → || true;
#   - FC_VERSION 行单引号:本地展开 \$FC_VERSION_VAL 后,远端单引号防二次展开(净化已剥元字符,双保险)。
( umask 077
  {
    if [ -f /etc/fund-cockpit/fund-cockpit.env ]; then
      grep -v '^FC_VERSION=' /etc/fund-cockpit/fund-cockpit.env || true
    fi
    echo 'FC_VERSION=$FC_VERSION_VAL'
  } > /etc/fund-cockpit/fund-cockpit.env.new
)
# 原文件若是运维自定的非 0600 mode 则对齐之;失败/首部署保持 umask 的 0600。chmod 不致命(|| true,不触 set -e)。
chmod --reference=/etc/fund-cockpit/fund-cockpit.env /etc/fund-cockpit/fund-cockpit.env.new 2>/dev/null || true
mv /etc/fund-cockpit/fund-cockpit.env.new /etc/fund-cockpit/fund-cockpit.env
rm -f /etc/systemd/system/fund-cockpit.service.d/version.conf
echo \"  FC_VERSION → $FC_VERSION_VAL(写入 /etc/fund-cockpit/fund-cockpit.env,清旧 drop-in version.conf)\"
systemctl daemon-reload
systemctl reset-failed '$FC_SERVICE' 2>/dev/null || true
systemctl restart '$FC_SERVICE'
deploy_phase=done
rm -rf .release-prev
rm -f data/.calendar_refresh_restart_pending
sleep 2
systemctl status '$FC_SERVICE' --no-pager -l | head -12
"
  trap - EXIT
else
  say "step ⑥ 纯前端部署,跳过后端推送与 restart(uvicorn 按请求读盘 dist)"
fi

# ── ⑦ 远端原子切换 dist.staging → dist(后端已就绪后才发布新前端)────────
# codex P2:切换放在 ⑥ 之后 —— 后端(若 --backend)已 rsync + 装依赖 + restart 成功,此刻才把新
#   dist 切上线。两次 mv rename,微秒级窗口;切换失败立即从 dist.prev 还原 → live 要么旧版要么新版,绝不残缺。
say "step ⑦ 远端原子切换 dist.staging → dist(后端就绪后发布)"
if ! ssh "$FC_DEPLOY_HOST" "
set -e
cd '$FC_DEPLOY_DIR/frontend'
chown -R root:root dist.staging && chmod -R go-w dist.staging
rm -rf dist.prev
if [ -d dist ]; then mv dist dist.prev; fi
if ! mv dist.staging dist; then
  echo '✗ 切换失败,从 dist.prev 还原上一版' >&2
  [ -d dist.prev ] && mv dist.prev dist
  exit 1
fi
rm -rf dist.prev
"; then
  echo "" >&2
  echo "✗ dist 原子切换失败 —— 已尝试还原上一版。请登远端核对 $FC_DEPLOY_DIR/frontend/(dist / dist.prev / dist.staging)。" >&2
  echo "  若 live dist 异常,从备份解回:" >&2
  echo "    ssh $FC_DEPLOY_HOST \"rm -rf '$FC_DEPLOY_DIR/frontend/dist' && mkdir -p '$FC_DEPLOY_DIR/frontend' && tar xzf '$BACKUP_TGZ' -C '$FC_DEPLOY_DIR/frontend'\"" >&2
  exit 1
fi

# ── ⑧ 部署后健康校验:curl FC_HEALTH_URL 校 200(默认 /readyz,v1.6.34 #8)──
# v1.6.34 codex 轮3 P1+P2(覆盖轮2 P2 #1):
# P1 — 旧后端 SPA catch-all 把未登录 /readyz 重定向到 /login,实际返 303(不是 404)。
#      fallback 兼容 303/404 两种,且 303 时校验 Location 是 /login 防误判其它重定向。
# P2 — fallback 只在 DEPLOY_BACKEND=0(纯前端模式)允许。--backend 模式刚推新后端,
#      /readyz 缺失 = 真异常,不该被 /healthz 200 掩盖部署失败。
say "step ⑧ 部署后健康校验(curl 远端 $FC_HEALTH_URL)"
# 本地预先决定是否启用 fallback,远端 shell 直接读字面值(避免重端 shell 跨步骤传变量)
if [ "$DEPLOY_BACKEND" -eq 1 ]; then
  HEALTH_FALLBACK_ENABLED="0"
else
  HEALTH_FALLBACK_ENABLED="1"
fi
# v1.10.16(T05):有界总时长预算(默认 180s),覆盖 restart 后冷启动窗口(纯前端通常一次即过;
# --backend 冷启动 ≈77s)。Review P2 改为绝对 deadline:每次请求(主 /readyz、303 Location 探测、
# /healthz fallback)前按剩余预算收紧 --max-time,到期不再发请求,墙钟最多超预算 1s(date 秒粒度);
# 任何一次 200 都算就绪(哪怕落在边界上)。到期仍非 200 → 非零退出并区分「仍在启动」与「真正失败」。
HEALTH_SCRIPT='
ok=0
tmp=$(mktemp)
budget='"$FC_READY_BUDGET_SECONDS"'
interval='"$FC_READY_INTERVAL_SECONDS"'
curl_timeout='"$FC_READY_CURL_TIMEOUT_SECONDS"'
start=$(date +%s)
deadline=$((start + budget))
i=0
code="000"
phase="未发出请求"
elapsed=0
# 剩余预算(秒)→ 单次请求超时 = min(配置值, 剩余),预算到期(剩余 ≤ 0)时不再发请求
while :; do
  rem=$((deadline - $(date +%s)))
  [ "$rem" -gt 0 ] || break
  i=$((i + 1))
  mt=$curl_timeout; [ "$mt" -gt "$rem" ] && mt=$rem
  code=$(curl -sk --max-time "$mt" -o "$tmp" -w "%{http_code}" '"$FC_HEALTH_URL"' 2>/dev/null) || code="000"
  elapsed=$(( $(date +%s) - start ))
  if [ "$code" = "200" ]; then
    over=""; [ "$elapsed" -gt "$budget" ] && over="(超预算 $((elapsed - budget))s 后就绪,仍算成功)"
    echo "[OK] try=$i elapsed=${elapsed}s code=$code body=$(cat "$tmp")$over"
    ok=1; break
  fi
  # codex 轮3 P1+P2:仅 DEPLOY_BACKEND=0 时,303/404 触发 fallback;303 须 Location=/login
  if [ '"$HEALTH_FALLBACK_ENABLED"' = "1" ] && { [ "$code" = "303" ] || [ "$code" = "404" ]; }; then
    do_fallback=1
    if [ "$code" = "303" ]; then
      # 旧 SPA catch-all 未登录 → RedirectResponse(/login, 303);校验 Location 防其它偶发 303 误触
      rem=$((deadline - $(date +%s))); mt=3; [ "$mt" -gt "$rem" ] && mt=$rem
      if [ "$rem" -gt 0 ]; then
        loc=$(curl -sk --max-time "$mt" -o /dev/null -w "%{redirect_url}" '"$FC_HEALTH_URL"' 2>/dev/null)
        case "$loc" in
          */login|*/login\?*) : ;;
          *) echo "[try $i] code=303 但 Location=$loc 非 /login,不 fallback"; do_fallback=0 ;;
        esac
      else
        do_fallback=0
      fi
    fi
    if [ "$do_fallback" = "1" ]; then
      rem=$((deadline - $(date +%s))); mt=3; [ "$mt" -gt "$rem" ] && mt=$rem
      fcode="000"
      if [ "$rem" -gt 0 ]; then
        fcode=$(curl -sk --max-time "$mt" -o "$tmp" -w "%{http_code}" '"$FALLBACK_HEALTH_URL"' 2>/dev/null) || fcode="000"
      fi
      if [ "$fcode" = "200" ]; then
        elapsed=$(( $(date +%s) - start ))
        echo "[OK-fallback] '"$FC_HEALTH_URL"' code=$code(线上仍是旧后端) → '"$FALLBACK_HEALTH_URL"' 200 elapsed=${elapsed}s"
        echo "  提示:下次跑 --backend 推后端补 /readyz,可获完整 readiness 检查(SPA dist + data 写权限)"
        ok=1; break
      fi
    fi
  fi
  case "$code" in
    000) phase="连接失败/未监听(可能仍在启动)" ;;
    502|503) phase="网关未就绪(可能仍在启动)" ;;
    *) phase="非预期状态码(可能已失败)" ;;
  esac
  rem=$((deadline - $(date +%s)))
  [ "$rem" -gt 0 ] || break
  nap=$interval; [ "$nap" -gt "$rem" ] && nap=$rem
  echo "[try $i] code=$code($phase) elapsed=${elapsed}s/${budget}s, retry in ${nap}s..."
  sleep "$nap"
done
if [ "$ok" -ne 1 ]; then
  elapsed=$(( $(date +%s) - start ))
  echo "[FAIL] 就绪等待超预算 ${budget}s:try=$i elapsed=${elapsed}s last_code=$code($phase)"
  case "$code" in
    000|502|503)
      echo "  判定:最后一次仍是「$phase」—— 服务可能仍在启动,不等于部署失败。"
      echo "  下一步:journalctl -u '"$FC_SERVICE"' -n 50 --no-pager 看是否仍在 startup;"
      echo "        启动完成后手动复查 curl -sk '"$FC_HEALTH_URL"';需要更长预算可设 FC_READY_BUDGET_SECONDS。" ;;
    *)
      echo "  判定:非 200/502/503/连接失败 —— 更像真正失败(启动异常 / 路由异常 / 依赖缺失)。"
      echo "  下一步:journalctl -u '"$FC_SERVICE"' -n 100 --no-pager 找异常栈,按下方回滚指引处理。" ;;
  esac
fi
rm -f "$tmp"
[ "$ok" -eq 1 ] || exit 1
'
if ssh "$FC_DEPLOY_HOST" "$HEALTH_SCRIPT"; then
  say "deploy done ✓"
  echo "  pre-deploy version: ${PRE_VERSION:-<未知>}"
  echo "  备份(回滚锚):     $BACKUP_TGZ"
  [ -n "${BACKEND_BACKUP_BASE:-}" ] && echo "  后端快照:         $BACKEND_BACKUP_BASE.*(回滚:sh $BACKEND_BACKUP_BASE.snapshot.sh restore ...)"
  exit 0
fi

# ── ⑨ 健康校验失败 → 打印明确回滚命令并非零退出 ─────────────
say "step ⑨ 健康校验失败 —— 回滚指引"
echo "部署后 $FC_HEALTH_URL 在 ${FC_READY_BUDGET_SECONDS}s 预算内未返回 200(上方 [FAIL] 行已区分「可能仍在启动」" >&2
echo "与「真正失败」;仍在启动时先看 journalctl,别急着回滚)。线上可能处于异常态。回滚步骤:" >&2
echo "" >&2
echo "  # 1. 用第④步备份解回上一版 dist(--delete 等价语义:先清后解)" >&2
echo "  ssh $FC_DEPLOY_HOST \"rm -rf '$FC_DEPLOY_DIR/frontend/dist' && \\" >&2
echo "    mkdir -p '$FC_DEPLOY_DIR/frontend' && \\" >&2
echo "    tar xzf '$BACKUP_TGZ' -C '$FC_DEPLOY_DIR/frontend'\"" >&2
if [ "$DEPLOY_BACKEND" -eq 1 ]; then
  backend_rollback_hint "2. "
fi
echo "" >&2
echo "  # 3. 复查(应回 {\"status\":\"ok\",\"version\":...}):" >&2
echo "  ssh $FC_DEPLOY_HOST \"curl -sk '$FC_HEALTH_URL'\"" >&2
echo "" >&2
echo "  部署前线上 version 为:${PRE_VERSION:-<未知>}" >&2
exit 1
