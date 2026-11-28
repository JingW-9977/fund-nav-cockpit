#!/bin/bash
# Fund Cockpit Web Server 启动脚本
# 适用于 macOS / Linux / Ubuntu

# 注意:此脚本是交互菜单(read 选项),case 分支退出码不影响 set -e;但 cd / 路径检查失败需立即停
# 不开 -u(未引用变量),交互 read 后用户直接回车 $choice 会是空字符串,没必要在那里炸
set -eo pipefail

cd "$(dirname "$0")/.." || exit 1

PYTHON=".venv/bin/python"
if [ ! -x "$PYTHON" ]; then
    echo "[错误] 未找到 .venv/bin/python，请先运行 scripts/install.sh"
    exit 1
fi

echo "===================================="
echo "  Fund Cockpit Web Server"
echo "===================================="
echo ""
echo "启动方式:"
echo "  1. 后台启动 (推荐)"
echo "  2. 前台启动 (调试)"
echo "  3. 重启服务"
echo "  4. 停止服务"
echo "  5. 查看日志"
echo "  6. 退出"
echo ""
read -p "请选择 [1-6]: " choice

case $choice in
    1)
        echo "正在后台启动 HTTPS 服务(监听 0.0.0.0,允许 LAN/手机访问)..."
        # m29: 默认 --public 让脚本和打印的访问地址一致;run_server.py 不带 --public 默认 127.0.0.1
        "$PYTHON" run_server.py start --background --ssl --public
        echo ""
        # 取本机第一块非 loopback 的 IPv4 给手机/LAN 用
        LAN_IP=$(ifconfig 2>/dev/null | awk '/inet / && $2 != "127.0.0.1" {print $2; exit}' || hostname -I 2>/dev/null | awk '{print $1}')
        echo "访问地址:"
        echo "  本机:  https://127.0.0.1:8765"
        if [ -n "$LAN_IP" ]; then
            echo "  LAN:   https://$LAN_IP:8765"
        fi
        echo ""
        ;;
    2)
        echo "正在前台启动服务(监听 0.0.0.0)..."
        "$PYTHON" run_server.py start --ssl --public
        ;;
    3)
        echo "正在重启服务(监听 0.0.0.0)..."
        "$PYTHON" run_server.py restart --background --ssl --public
        echo "服务已重启"
        ;;
    4)
        echo "正在停止服务..."
        "$PYTHON" run_server.py stop
        echo "服务已停止"
        ;;
    5)
        echo "最近日志:"
        tail -50 data/.fund_cockpit_web.log
        ;;
    6)
        exit 0
        ;;
    *)
        echo "无效选择"
        ;;
esac
