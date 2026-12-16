import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
DATA_DIR = PROJECT_DIR / "data"
DATA_DIR.mkdir(mode=0o700, exist_ok=True)
PID_FILE = DATA_DIR / ".fund_cockpit_web.pid"
LOG_FILE = DATA_DIR / ".fund_cockpit_web.log"


def _write_log_config():
    log_config = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "()": "uvicorn.logging.DefaultFormatter",
                "fmt": "%(asctime)s - %(levelprefix)s %(message)s",
                "datefmt": "%Y-%m-%d %H:%M:%S",
            },
            "access": {
                "()": "uvicorn.logging.AccessFormatter",
                "fmt": "%(asctime)s - %(levelprefix)s %(client_addr)s - %(request_line)s %(status_code)s",
                "datefmt": "%Y-%m-%d %H:%M:%S",
            },
        },
        "handlers": {
            "default": {"formatter": "default", "class": "logging.StreamHandler", "stream": "ext://sys.stderr"},
            "access": {"formatter": "access", "class": "logging.StreamHandler", "stream": "ext://sys.stdout"},
        },
        "loggers": {
            "uvicorn": {"handlers": ["default"], "level": "INFO"},
            "uvicorn.error": {"level": "INFO"},
            "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
        },
    }
    log_config_file = DATA_DIR / "log_config.json"
    with open(log_config_file, "w") as f:
        json.dump(log_config, f)
    return log_config_file


def build_command(host: str, port: int, reload_mode: bool, ssl: bool, workers: int = 1):
    log_config_file = _write_log_config()
    cert_file = PROJECT_DIR / "cert.pem"
    key_file = PROJECT_DIR / "key.pem"
    # ssl=True 时缺证书直接拒启,不再静默降级 HTTP——HTTP 下 cookie secure=False 会让登录 token 明文过线
    if ssl and (not cert_file.exists() or not key_file.exists()):
        sys.stderr.write("[拒绝启动] cert.pem / key.pem 不存在,HTTPS 模式无法启动。\n")
        sys.stderr.write("           运行 scripts/install.sh 生成自签证书,或显式 --no-ssl 走 HTTP(仅本地调试)。\n")
        sys.exit(2)
    has_ssl = ssl and cert_file.exists() and key_file.exists()

    # 反代部署时通过 FC_TRUSTED_PROXIES 列出可信反代 IP(逗号分隔),让 ASGI 层读取
    # X-Forwarded-Proto/Host/For 重写 request.url.scheme / request.client.host;
    # 否则 cookie 的 secure 标志、CSRF 的 Origin 校验、登录限速 IP 维度都会错位。
    # 默认空 = 不额外传参:uvicorn 自身默认仍开启 proxy headers 且只信任 127.0.0.1 的转发头,直连公网时
    # 外部对端不是 127.0.0.1、伪造头不生效;反代不在本机时显式设置(如 "10.0.0.0/8")。
    trusted_proxies = os.environ.get("FC_TRUSTED_PROXIES", "").strip()

    use_gunicorn = workers > 1 and not reload_mode
    if use_gunicorn:
        command = [
            sys.executable, "-m", "gunicorn",
            "web.main:app",
            "-w", str(workers),
            "-k", "uvicorn.workers.UvicornWorker",
            "--bind", f"{host}:{port}",
            "--chdir", str(PROJECT_DIR),
            "--access-logfile", "-",
            "--error-logfile", "-",
        ]
        if has_ssl:
            command.extend(["--keyfile", str(key_file), "--certfile", str(cert_file)])
        if trusted_proxies:
            # gunicorn 把 proxy headers 透传给 UvicornWorker;通过 forwarded_allow_ips 控制可信源
            command.extend(["--forwarded-allow-ips", trusted_proxies])
    else:
        command = [
            sys.executable, "-m", "uvicorn",
            "web.main:app",
            "--host", host,
            "--port", str(port),
            "--app-dir", str(PROJECT_DIR),
            "--log-config", str(log_config_file),
            # F-003：禁用 uvicorn 自带的 server 头（暴露 ASGI 实现），由 SecurityHeadersMiddleware 统一覆盖
            "--no-server-header",
        ]
        if has_ssl:
            command.extend(["--ssl-keyfile", str(key_file), "--ssl-certfile", str(cert_file)])
        if reload_mode:
            command.append("--reload")
        if trusted_proxies:
            command.extend(["--proxy-headers", "--forwarded-allow-ips", trusted_proxies])
    return command


def read_pid():
    if not PID_FILE.exists():
        return None
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def is_running(pid: int):
    try:
        subprocess.run(["kill", "-0", str(pid)], check=True, capture_output=True)
        return True
    except Exception:
        return False


def _write_pid_atomic(pid: int) -> None:
    """原子写 PID 文件：临时文件 + os.replace"""
    tmp = PID_FILE.with_suffix(PID_FILE.suffix + ".tmp")
    tmp.write_text(str(pid), encoding="utf-8")
    os.replace(tmp, PID_FILE)


def stop_server():
    pid = read_pid()
    if not pid:
        print("No running server record found.")
        return
    if not is_running(pid):
        print(f"Recorded PID {pid} is not running.")
        PID_FILE.unlink(missing_ok=True)
        return
    # SIGTERM → 轮询 → SIGKILL
    # 先读取进程启动时间作为身份印记，避免轮询期间 PID 被回收重用后误杀新进程
    start_token = _pid_identity(pid)

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        PID_FILE.unlink(missing_ok=True)
        print(f"PID {pid} already gone.")
        return
    except PermissionError:
        print(f"[错误] 无权限终止 PID {pid}，请以正确用户运行。")
        return

    # 最多等 10s 优雅退出
    for _ in range(20):
        time.sleep(0.5)
        if not is_running(pid) or _pid_identity(pid) != start_token:
            break
    else:
        # 仍然存活且身份未变 → 强杀
        if _pid_identity(pid) == start_token:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    PID_FILE.unlink(missing_ok=True)
    print(f"Stopped server PID {pid}.")


def _pid_identity(pid: int):
    """读取 /proc/<pid>/stat 的启动时间字段，作为 PID 身份印记。"""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
            parts = f.read().split()
        # 第 22 个字段是 starttime（0 基索引 21），跨 /proc 文件系统稳定
        return parts[21] if len(parts) > 21 else None
    except (FileNotFoundError, PermissionError, OSError):
        return None


def start_server(host: str, port: int, reload_mode: bool, background: bool, ssl: bool, workers: int = 1, allow_multi_worker: bool = False):
    if workers > 1 and not allow_multi_worker:
        print(f"[拒绝] 多 Worker({workers}) 会打破进程内锁与内存缓存的共享：登录限速、funds.json 写保护、")
        print("       cache 合并写都无法跨进程。如果你确实要多进程部署，请先改用共享存储（Redis/文件锁），")
        print("       再用 --allow-multi-worker 明示绕过本检查。")
        sys.exit(2)
    if workers > 1:
        print(f"[警告] 多 Worker 模式({workers}) 由 --allow-multi-worker 强制启用；数据一致性由部署方自负。")
    command = build_command(host, port, reload_mode, ssl, workers=workers)
    if background:
        with LOG_FILE.open("a", encoding="utf-8") as log:
            process = subprocess.Popen(
                command,
                cwd=PROJECT_DIR,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        # 成活探测:端口被占 / 证书路径错 / 模块 import 失败时 uvicorn 会退出。
        # 不探测就会把已死的 PID 写进文件,用户以为启动成功,下次 stop/restart 才看到 "PID already gone"。
        # 注意 uvicorn 0.30+ 的 lifespan 顺序是先跑应用 startup 再 bind 端口,
        # bind 失败要 ~2s 后才反映到 process.poll();为容忍冷启动 import 慢,轮询 6s。
        # 任意时刻发现子进程已退出即认定失败;窗口结束仍存活才视为启动成功。
        for _ in range(12):
            time.sleep(0.5)
            exit_code = process.poll()
            if exit_code is not None:
                sys.stderr.write(f"[启动失败] 子进程退出码 {exit_code},日志见 {LOG_FILE}\n")
                sys.stderr.write("           常见原因:端口被占 / 证书路径错 / 依赖未装。\n")
                sys.exit(1)
        _write_pid_atomic(process.pid)
        print(f"Started in background: PID {process.pid}")
        if ssl:
            print(f"HTTPS: https://{host}:{port}")
        else:
            print(f"HTTP: http://{host}:{port}")
        print(f"Log: {LOG_FILE}")
        return
    subprocess.run(command, cwd=PROJECT_DIR, check=False)


def restart_server(host: str, port: int, reload_mode: bool, background: bool, ssl: bool, workers: int = 1, allow_multi_worker: bool = False):
    stop_server()
    time.sleep(1)
    start_server(host, port, reload_mode, background, ssl, workers=workers, allow_multi_worker=allow_multi_worker)


def main():
    parser = argparse.ArgumentParser(description="Run Fund Cockpit local web server")
    parser.add_argument("action", nargs="?", default="start", choices=["start", "stop", "restart"], help="server action")
    # 默认 127.0.0.1:本地直连场景下不暴露到 LAN/公网,避免无 ssl 时明文登录可被同网段嗅探
    # 需要 LAN 访问显式加 --public(等价 --host 0.0.0.0),systemd 部署在 unit 里硬写 0.0.0.0 不受此影响
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--public", action="store_true", help="监听 0.0.0.0(允许 LAN/公网访问),与 --host 互斥优先级低")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--reload", action="store_true")
    parser.add_argument("--background", action="store_true")
    # SSL 默认开:HTTP 下 cookie secure=False,登录 token 明文过线;开发要明示 --no-ssl
    parser.add_argument("--ssl", dest="ssl", action="store_true", default=True, help="启用 HTTPS（默认开,缺证书会拒启）")
    parser.add_argument("--no-ssl", dest="ssl", action="store_false", help="关闭 HTTPS,仅本地调试用(cookie 将不带 secure 标志)")
    parser.add_argument("--workers", type=int, default=1, help="worker 数量 (Linux gunicorn，默认 1；>1 需 --allow-multi-worker)")
    parser.add_argument("--allow-multi-worker", action="store_true", help="明示绕过单 worker 强制检查（仅当部署具备共享锁/缓存时使用）")
    args = parser.parse_args()

    # --public 显式 opt-in 0.0.0.0;若同时给了 --host 则尊重 --host
    host = args.host
    if args.public and host == "127.0.0.1":
        host = "0.0.0.0"

    if args.action == "stop":
        stop_server()
    elif args.action == "restart":
        restart_server(host, args.port, args.reload, args.background, args.ssl, workers=args.workers, allow_multi_worker=args.allow_multi_worker)
    else:
        start_server(host, args.port, args.reload, args.background, args.ssl, workers=args.workers, allow_multi_worker=args.allow_multi_worker)


if __name__ == "__main__":
    os.umask(0o077)
    main()
