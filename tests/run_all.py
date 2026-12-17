# -*- coding: utf-8 -*-
"""一键跑完全部自动化测试。运行: python run_all.py

包含：协议单元测试、进程内集成测试、控制面测试、健壮性测试、Android 静态检查。
（真机联调需按 docs/test-plan.md 第3层手动执行）
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SUITES = [
    ("协议单元测试", "test_protocol.py"),
    ("进程内集成测试", "run_integration_test.py"),
    ("控制面测试", "test_control.py"),
    ("反向控制测试", "test_input.py"),
    ("健壮性测试", "test_robustness.py"),
    ("双向剪贴板测试", "test_clip.py"),
    ("文件传输测试", "test_file.py"),
    ("音频测试", "test_audio.py"),
    ("鉴权/加密测试", "test_auth.py"),
    ("H.264 测试", "test_h264.py"),
    ("PC 发送端测试", "test_sender.py"),
    ("设备发现测试", "test_discovery.py"),
    ("前置检查测试", "test_preflight.py"),
    ("性能基准", "test_perf.py"),
    ("Android 静态检查", "check_android_static.py"),
]


def main():
    results = []
    for name, script in SUITES:
        print("\n" + "=" * 60, flush=True)
        print(">>> %s (%s)" % (name, script), flush=True)
        print("=" * 60, flush=True)
        proc = subprocess.run([sys.executable, "-u", os.path.join(HERE, script)], cwd=HERE)
        results.append((name, proc.returncode == 0))

    print("\n" + "=" * 60, flush=True)
    print("汇总")
    print("=" * 60, flush=True)
    for name, ok in results:
        print("  %s  %s" % ("✓ 通过" if ok else "✗ 失败", name))
    failed = [n for n, ok in results if not ok]
    if failed:
        print("\n失败项: %s" % ", ".join(failed))
        sys.exit(1)
    print("\n全部 %d 个测试套件通过 ✓" % len(results))


if __name__ == "__main__":
    main()
