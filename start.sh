#!/usr/bin/env bash
# ScreenMirror 电脑端启动脚本（macOS / Linux）
cd "$(dirname "$0")/pc-receiver" || exit 2

if ! command -v python3 >/dev/null 2>&1; then
  echo "[错误] 未找到 python3，请先安装 Python 3.8+"
  exit 1
fi

MIRROR="https://mirrors.aliyun.com/pypi/simple/"

echo "[1/2] 检查运行环境..."
python3 preflight.py "$@"
RC=$?

if [ "$RC" -eq 1 ]; then
  echo "[2/2] 缺少依赖，正在安装..."
  python3 -m pip install -r requirements.txt -i "$MIRROR" || {
    echo "[错误] 安装失败，请手动执行: python3 -m pip install -r requirements.txt"
    exit 1
  }
elif [ "$RC" -eq 3 ]; then
  echo "[2/2] OpenCV 无窗口能力（headless 版），正在替换..."
  python3 -m pip install -U opencv-python -i "$MIRROR" || {
    echo "[错误] 安装失败，请手动执行: python3 -m pip install -U opencv-python"
    exit 1
  }
  python3 -m pip install -U zeroconf -i "$MIRROR" >/dev/null 2>&1
elif [ "$RC" -ne 0 ]; then
  echo "[错误] 环境检查失败，退出码 $RC"
  exit "$RC"
fi

if [ "$RC" -ne 0 ]; then
  echo "[复检] 重新检查..."
  python3 preflight.py "$@"
  RC=$?
  if [ "$RC" -ne 0 ]; then
    echo "[错误] 自动修复后仍不可用，退出码 $RC"
    exit "$RC"
  fi
fi

echo "============================================================"
echo " 投屏接收端已启动，请让手机连接下面显示的本机 IP"
echo " 窗口操作: q 退出  +/- 调画质  f 切换帧率"
echo "============================================================"
python3 main.py "$@"
RC=$?
echo "[EXIT] Receiver stopped. Exit code: $RC"
exit "$RC"
