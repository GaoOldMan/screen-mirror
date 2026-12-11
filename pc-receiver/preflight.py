#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动前置检查：确认当前 Python 解释器具备运行条件。

比 `import cv2` 更严格的一点：会检查 OpenCV 是否真的能开窗口。
`opencv-python-headless` 也能 import 成功，但一调 imshow 就报错，
这正是「双击脚本后只打印统计、不弹画面」的典型原因。

退出码：
    0  就绪
    1  缺少必需的 Python 包（cv2 / numpy）
    3  cv2 可用但无窗口能力（装的是 headless 版）
    4  其他异常（如 cv2 导入时崩溃）

zeroconf 缺失只警告不阻断——没有它只是无法自动发现，手机手输 IP 照样能投。
"""

import sys

# 退出码约定（与 start.bat 保持一致）
RC_OK = 0
RC_MISSING_PKG = 1
RC_NO_GUI = 3
RC_ERROR = 4


def _gui_backend(cv2_mod):
    """从 build information 中提取 GUI 后端名，无法判断时返回 None。"""
    try:
        info = cv2_mod.getBuildInformation()
    except Exception:
        return None
    for line in info.splitlines():
        s = line.strip()
        if s.startswith("GUI:"):
            return s.split(":", 1)[1].strip() or None
    return None


def _probe_window(cv2_mod):
    """真正尝试创建/销毁一个窗口，作为后端信息不可靠时的兜底判断。"""
    try:
        cv2_mod.namedWindow("__preflight__", cv2_mod.WINDOW_NORMAL)
        cv2_mod.destroyWindow("__preflight__")
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, "%s: %s" % (e.__class__.__name__, e)


def main(argv):
    require_gui = not ("--no-gui" in argv or "--headless" in argv)

    print("[检查] 解释器: %s" % sys.executable)
    print("[检查] 版本  : %s" % sys.version.split()[0])

    if sys.version_info < (3, 8):
        print("[错误] 需要 Python 3.8 及以上，当前 %s" % sys.version.split()[0])
        return RC_ERROR

    # numpy：协议解析与图像处理都要用
    try:
        import numpy
        print("[通过] numpy %s" % numpy.__version__)
    except Exception as e:  # noqa: BLE001
        print("[缺失] numpy（%s）" % e)
        return RC_MISSING_PKG

    # opencv
    try:
        import cv2
    except Exception as e:  # noqa: BLE001
        print("[缺失] opencv-python（%s）" % e)
        return RC_MISSING_PKG

    print("[通过] opencv %s" % cv2.__version__)

    if require_gui:
        backend = _gui_backend(cv2)
        # 后端信息可信时直接判断，避免无谓地弹窗
        if backend is not None and backend.upper() == "NONE":
            ok, detail = False, "build information 显示 GUI: NONE"
        else:
            ok, detail = _probe_window(cv2)
        if ok:
            print("[通过] 窗口能力: %s" % (backend or "可用"))
        else:
            print("[失败] 窗口能力不可用（%s）" % detail)
            print("       原因: 当前解释器装的是 opencv-python-headless（无窗口版本）")
            print("       修复: %s -m pip install -U opencv-python" % sys.executable)
            print("       说明: 若想无窗口调试，加 --headless 参数运行 main.py")
            return RC_NO_GUI
    else:
        print("[跳过] 无窗口模式，不检查 GUI 能力")

    # zeroconf：可选，只影响自动发现
    try:
        import zeroconf
        print("[通过] zeroconf %s" % getattr(zeroconf, "__version__", "?"))
    except Exception:
        print("[警告] zeroconf 未安装 —— 手机端将无法自动发现本机，需手动输入 IP")
        print("       如需自动发现: %s -m pip install zeroconf" % sys.executable)

    # pillow：可选，只影响窗口内中文显示
    try:
        import PIL
        print("[通过] pillow %s" % getattr(PIL, "__version__", "?"))
    except Exception:
        print("[警告] pillow 未安装 —— 窗口内的中文提示会退化为英文（不影响投屏）")
        print("       如需中文: %s -m pip install pillow" % sys.executable)

    print("[结果] 前置检查通过")
    return RC_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
