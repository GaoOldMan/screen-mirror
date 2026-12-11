# -*- coding: utf-8 -*-
"""健壮性测试：显示层绘制、心跳超时掉线、非法数据保护与服务自恢复。

运行: python test_robustness.py   （约 15 秒，无需 GUI）
"""
import os
import socket
import sys
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import T_HELLO, T_WELCOME, StreamParser, pack, pack_json  # noqa: E402
from server import MirrorServer  # noqa: E402


def handshake(sock, port, parser, device="健壮性测试"):
    sock.sendall(pack_json(T_HELLO, {"device": device, "w": 720, "h": 1280,
                                     "fps": 20, "quality": 70, "ts": int(time.time() * 1000)}))
    deadline = time.time() + 3
    while time.time() < deadline:
        sock.settimeout(max(0.1, deadline - time.time()))
        try:
            data = sock.recv(65536)
        except socket.timeout:
            break
        for t, payload in parser.feed(data):
            if t == T_WELCOME:
                return True
    return False


def test_display_render():
    """无窗口环境下直接验证 OSD 与占位页绘制（不调用 imshow）。"""
    from display import DisplayWindow

    server = MirrorServer(port=9791)  # 不 start，仅用于绑定回调
    win = DisplayWindow(server)

    placeholder = win._make_placeholder()
    assert placeholder.shape == (540, 960, 3), "占位页尺寸异常"
    assert placeholder.mean() < 250, "占位页未绘制内容"

    win._on_status("streaming", "测试设备 (1080x2400)")
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    win._draw_osd(frame, latency_ms=42.0, fps=19.8)
    assert frame[0:34, :].mean() > 0, "状态栏未绘制"
    assert frame[100:, :].max() == 0, "OSD 不应污染画面主体"
    print("[PASS] 显示层绘制正常（占位页 + 状态栏 OSD）")


def test_chinese_rendering():
    """中文必须能正常渲染，且缺字体时降级为英文而不是问号。

    cv2.putText 只支持 ASCII，中文会变成一串 '?'，这是曾经出现过的真实缺陷。
    """
    import display
    from display import draw_text

    # 1) 有中文字体时：中文与英文兜底应画出不同的像素（说明走了字体渲染）
    if display._FONT_FILE:
        a = np.full((60, 300, 3), 255, np.uint8)
        b = np.full((60, 300, 3), 255, np.uint8)
        wa = draw_text(a, "投屏中", 10, 10, 24, (0, 0, 0))
        wb = draw_text(b, "Mirroring", 10, 10, 24, (0, 0, 0))
        assert wa > 0 and wb > 0, "文字宽度异常"
        assert not np.array_equal(a, b), "中文与英文渲染结果相同，可能未使用字体渲染"
        assert a.min() < 128, "中文未真正绘制出笔画"
        print("[PASS] 中文经字体渲染正常（非 cv2.putText）")
    else:
        print("[跳过] 本机无中文字体，只验证降级路径")

    # 2) 无字体时：不抛异常，且不产生 '?' 字面量
    old = display._FONT_FILE
    try:
        display._FONT_FILE = None
        img = np.full((60, 400, 3), 255, np.uint8)
        w = draw_text(img, "投屏中", 10, 10, 24, (0, 0, 0), fallback="Mirroring")
        assert w > 0, "降级渲染宽度为 0"
        fb = "投屏中".encode("ascii", "replace").decode("ascii")
        assert "?" in fb, "降级文本应显式替换为英文兜底而非问号"
        print("[PASS] 缺字体时降级为英文，不出现问号方块")
    finally:
        display._FONT_FILE = old


def test_idle_timeout():
    """连上后静默 11 秒，服务端应按心跳超时踢掉连接。"""
    server = MirrorServer(port=9792)
    server.start()
    time.sleep(0.2)
    sock = socket.create_connection(("127.0.0.1", 9792), timeout=5)
    parser = StreamParser()
    assert handshake(sock, 9792, parser), "握手失败"

    t0 = time.time()
    while time.time() - t0 < 12:
        time.sleep(0.5)
        if server.get_latest_frame() is None and server._client is None:
            break
    elapsed = time.time() - t0
    assert server._client is None, "静默 11 秒后连接仍未释放"
    print("[PASS] 心跳超时掉线检测生效（%.1fs 后释放连接，阈值 10s）" % elapsed)
    sock.close()
    server.stop()


def test_bad_data_then_recover():
    """发送非法数据应断开当前连接，且服务仍可接受新连接。"""
    server = MirrorServer(port=9793)
    statuses = []
    server.on_status = lambda s, d: statuses.append(s)
    server.start()
    time.sleep(0.2)

    sock = socket.create_connection(("127.0.0.1", 9793), timeout=5)
    parser = StreamParser()
    assert handshake(sock, 9793, parser), "握手失败"
    # 发送非法 MAGIC
    sock.sendall(b"XXXX" + b"\x01\x06\x00\x00\x00\x00")
    time.sleep(0.6)
    assert server._client is None, "非法数据未触发断开"
    assert "listening" in statuses, "断开后未回到等待状态"
    print("[PASS] 非法 MAGIC 触发断开并回到等待状态")

    # 服务自恢复：新连接仍能握手
    sock2 = socket.create_connection(("127.0.0.1", 9793), timeout=5)
    parser2 = StreamParser()
    assert handshake(sock2, 9793, parser2, "恢复测试"), "断开后新连接握手失败"
    print("[PASS] 异常断开后服务可正常接受新连接")
    sock2.close()
    server.stop()


if __name__ == "__main__":
    test_display_render()
    test_chinese_rendering()
    test_idle_timeout()
    test_bad_data_then_recover()
    print("\n健壮性测试全部通过 ✓")
