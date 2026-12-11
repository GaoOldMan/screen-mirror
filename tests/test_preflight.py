#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""preflight.py 回归测试：确保环境检查逻辑本身不会崩、退出码符合约定。

不依赖本机是否装了 GUI 版 OpenCV——用 --no-gui 绕过窗口检查，
这样在无桌面环境（CI / 服务器）里也能跑。
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PC_DIR = os.path.join(HERE, "..", "pc-receiver")
PREFLIGHT = os.path.join(PC_DIR, "preflight.py")

VALID_CODES = {0, 1, 3, 4}
passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print("[PASS] %s" % name)
    else:
        failed += 1
        print("[FAIL] %s %s" % (name, detail))


def run(args):
    p = subprocess.run([sys.executable, PREFLIGHT] + args,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=60)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main():
    print("=== preflight.py 回归测试 ===")

    code, out = run(["--no-gui"])
    check("脚本可执行且退出码在约定集合内", code in VALID_CODES,
          "实际退出码 %d" % code)
    check("打印了解释器路径", "解释器" in out and sys.executable.lower()[:6] in out.lower(),
          "输出片段: %s" % out[:80].replace("\n", " "))
    check("打印了 Python 版本", "版本" in out)

    if code == 0:
        check("--no-gui 模式应跳过窗口检查", "跳过" in out, out[-120:])
        check("依赖齐全时会给出通过结论", "前置检查通过" in out)
    else:
        # 缺包时也应给出可读的缺失项，而不是抛异常
        check("缺依赖时给出明确缺失项", ("[缺失]" in out) or ("[失败]" in out), out[-120:])

    # 未知参数不应导致崩溃
    code2, _ = run(["--no-gui", "--port", "12345", "--headless"])
    check("忽略与自身无关的参数且不崩溃", code2 in VALID_CODES,
          "实际退出码 %d" % code2)

    print()
    print("共 %d 项检查，失败 %d 项" % (passed + failed, failed))
    if failed:
        print("前置检查测试未通过 ✗")
        return 1
    print("前置检查测试通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
