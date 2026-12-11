# -*- coding: utf-8 -*-
"""反向控制链路测试。

覆盖两段：
  1. 协议层：电脑端 send_input() 能否把 T_INPUT 正确发到"手机"（用 socket 模拟）
  2. 显示层：鼠标的点击 / 拖动 / 右键 / 滚轮能被正确翻译成控制指令

不依赖真实窗口（用 FakeServer 桩 + 替换坐标换算），所以可在无界面环境跑。
"""
import json
import os
import socket
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "pc-receiver"))

from protocol import StreamParser, T_HELLO, T_INPUT, T_WELCOME, pack_json  # noqa: E402
from server import MirrorServer                                              # noqa: E402


class FakeServer:
    """DisplayWindow 的最小替身：只记录发出去的控制指令。"""

    def __init__(self):
        self.on_status = lambda s, d: None
        self.quality = 90
        self.fps = 30
        self.sent = []

    def get_latest_frame(self):
        return None

    def set_quality(self, q):
        self.quality = q

    def set_fps(self, f):
        self.fps = f

    def send_input(self, obj):
        self.sent.append(obj)
        return True


def _read_until(parser, sock, want_type, timeout=5.0):
    """从 socket 连续读，直到拿到指定类型的消息。返回 (type, payload) 或 None。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            return None
        if not data:
            return None
        for t, payload in parser.feed(data):
            if t == want_type:
                return t, payload
    return None


def test_send_input_over_tcp():
    """T_INPUT 能从服务端发出、并被对端正确解析。"""
    port = 9707
    srv = MirrorServer(port=port)
    srv.start()
    time.sleep(0.3)

    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.settimeout(2)
    parser = StreamParser()

    now = int(time.time() * 1000)
    sock.sendall(pack_json(T_HELLO, {
        "device": "控制测试", "w": 1080, "h": 2400,
        "fps": 30, "quality": 90, "ts": now,
    }))
    assert _read_until(parser, sock, T_WELCOME) is not None, "握手未收到 WELCOME"

    assert srv.send_input({"a": "tap", "x": 0.25, "y": 0.5}) is True, "send_input 返回失败"

    got = _read_until(parser, sock, T_INPUT)
    sock.close()
    srv.stop()

    assert got is not None, "对端没有收到 T_INPUT"
    msg = json.loads(got[1].decode("utf-8"))
    assert msg == {"a": "tap", "x": 0.25, "y": 0.5}, "指令内容不一致: %r" % (msg,)
    print("[PASS] T_INPUT 能正确下发并解析")


def test_send_input_no_client():
    """没有手机连接时发送应返回 False，且不抛异常（不能影响投屏）。"""
    srv = MirrorServer(port=9708)
    srv.start()
    time.sleep(0.2)
    ok = srv.send_input({"a": "key", "k": "back"})
    srv.stop()
    assert ok is False, "无客户端时 send_input 应返回 False"
    print("[PASS] 无客户端时静默忽略，不抛异常")


def test_mouse_translation():
    """鼠标动作 → 控制指令的翻译规则。"""
    import cv2
    from display import DisplayWindow

    srv = FakeServer()
    win = DisplayWindow(srv)
    # 绕开真实窗口，把坐标换算固定成简单线性映射
    win._win_to_norm = lambda x, y: (min(1.0, x / 1000.0), min(1.0, y / 1000.0))

    # 1) 单击（位移极小）→ tap
    srv.sent.clear()
    win._on_mouse(cv2.EVENT_LBUTTONDOWN, 500, 300, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONUP, 502, 302, 0, None)
    assert srv.sent and srv.sent[-1]["a"] == "tap", "单击未翻译成 tap: %r" % (srv.sent,)

    # 2) 拖动（位移大）→ swipe，起终点要对得上
    srv.sent.clear()
    win._on_mouse(cv2.EVENT_LBUTTONDOWN, 200, 800, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONUP, 800, 200, 0, None)
    m = srv.sent[-1]
    assert m["a"] == "swipe", "拖动未翻译成 swipe: %r" % (m,)
    assert (m["x1"], m["y1"], m["x2"], m["y2"]) == (0.2, 0.8, 0.8, 0.2), \
        "滑动起终点不对: %r" % (m,)
    assert 60 <= m["d"] <= 2000, "滑动时长越界: %r" % (m,)

    # 3) 右键 → 返回键
    srv.sent.clear()
    win._on_mouse(cv2.EVENT_RBUTTONDOWN, 500, 500, 0, None)
    assert srv.sent[-1] == {"a": "key", "k": "back"}, "右键未翻译成返回: %r" % (srv.sent,)

    # 4) 滚轮向上 → 内容上翻：手指应从屏幕上方往下拖（y 变大）
    srv.sent.clear()
    win._on_mouse(cv2.EVENT_MOUSEWHEEL, 500, 500, 120, None)
    m = srv.sent[-1]
    assert m["a"] == "swipe" and m["y2"] > m["y1"], \
        "滚轮向上应产生向下拖的手势（内容上翻）: %r" % (m,)

    # 5) 滚轮向下 → 内容下翻：手指应从屏幕下方往上拖（y 变小）
    srv.sent.clear()
    win._on_mouse(cv2.EVENT_MOUSEWHEEL, 500, 500, -120, None)
    m = srv.sent[-1]
    assert m["y2"] < m["y1"], "滚轮向下应产生向上拖的手势（内容下翻）: %r" % (m,)

    # 6) 点在画面外的黑边上 → 不发指令（否则会误触边缘区域）
    srv.sent.clear()
    win._win_to_norm = lambda x, y: (None, None)
    win._on_mouse(cv2.EVENT_LBUTTONDOWN, 5, 5, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONUP, 5, 5, 0, None)
    assert not srv.sent, "黑边上的操作不应发指令"

    print("[PASS] 鼠标动作翻译正确（单击/拖动/右键/双向滚轮/黑边忽略）")


def test_normalized_range():
    """所有指令的坐标必须落在 0~1，否则手机会把点击注入到屏幕外。"""
    import cv2
    from display import DisplayWindow

    srv = FakeServer()
    win = DisplayWindow(srv)
    win._win_to_norm = lambda x, y: (min(1.0, x / 1000.0), min(1.0, y / 1000.0))

    win._on_mouse(cv2.EVENT_LBUTTONDOWN, 0, 0, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONUP, 0, 0, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONDOWN, 1000, 1000, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONUP, 1000, 1000, 0, None)
    win._on_mouse(cv2.EVENT_MOUSEWHEEL, 500, 999, -120, None)   # 底边再往下滚

    for m in srv.sent:
        for k in ("x", "y", "x1", "y1", "x2", "y2"):
            if k in m:
                assert 0.0 <= m[k] <= 1.0, "坐标越界: %s=%s in %r" % (k, m[k], m)
    print("[PASS] 所有下发坐标均在 0~1 范围内")


def test_window_coord_mapping():
    """鼠标回调坐标 → 归一化坐标。

    回归重点：OpenCV 回调给的 x,y 是**画面像素坐标**（实测 x=681，而客户区
    只有 540 宽），必须除以画面尺寸。曾经误用窗口/客户区尺寸做除法，
    导致所有点击都被判为"画面外"并丢弃，控制完全失效。
    """
    from display import DisplayWindow

    srv = FakeServer()
    win = DisplayWindow(srv)

    # 场景 1：画面 720x1280，窗口被缩放到 540x900
    win._frame_wh = (720, 1280)
    win._client_size = lambda: (540, 900)

    nx, ny = win._win_to_norm(360, 640)              # 画面正中心
    assert abs(nx - 0.5) < 0.01 and abs(ny - 0.5) < 0.01, \
        "画面中心应映射到 (0.5,0.5)，实际 (%.3f,%.3f)" % (nx, ny)

    # 这是真实日志里出现过的值：681 > 客户区宽度 540，但 < 画面宽度 720
    nx, ny = win._win_to_norm(681, 139)
    assert nx is not None, "681 是合法画面坐标，不应被判为画面外"
    assert abs(nx - 681 / 720.0) < 0.01, "换算应除以画面宽度，实际 %.3f" % nx

    nx, ny = win._win_to_norm(0, 0)                  # 左上角
    assert nx == 0.0 and ny == 0.0, "左上角应为 (0,0)，实际 (%r,%r)" % (nx, ny)

    # 场景 2：拿不到画面尺寸时，退化为按客户区换算
    win._frame_wh = None
    win._client_size = lambda: (540, 900)
    nx, ny = win._win_to_norm(270, 450)
    assert abs(nx - 0.5) < 0.01 and abs(ny - 0.5) < 0.01, \
        "兜底分支应正确换算，实际 (%.3f,%.3f)" % (nx, ny)

    # 两种方式都越界 → 丢弃
    assert win._win_to_norm(9999, 9999) == (None, None), "越界坐标应被丢弃"

    print("[PASS] 鼠标坐标归一化正确（画面像素优先 / 窗口坐标兜底 / 越界丢弃）")


def test_tap_slop_isotropic():
    """点击/拖动的分界必须是"物理像素等距"，横竖手感一致（回归点）。

    旧实现用归一化距离 0.02 判定：在 727x1600 的画面上等于横向 14.5px、
    纵向 32px —— 上下拖动要拖很远才生效，横向却又容易误判成拖动。
    """
    import cv2
    from display import DisplayWindow, TAP_SLOP_PX

    srv = FakeServer()
    win = DisplayWindow(srv)
    win._frame_wh = (727, 1600)
    win._win_to_norm = lambda x, y: (x / 727.0, y / 1600.0)

    # 1) 轻微手抖（≤5px）横向 / 纵向都仍算点击
    for dx, dy in ((5, 0), (0, 5), (3, 3)):
        srv.sent.clear()
        win._on_mouse(cv2.EVENT_LBUTTONDOWN, 300, 800, 0, None)
        win._on_mouse(cv2.EVENT_LBUTTONUP, 300 + dx, 800 + dy, 0, None)
        assert srv.sent and srv.sent[-1]["a"] == "tap", \
            "位移 (%d,%d) 只有几像素，应判为点击，实际 %r" % (dx, dy, srv.sent)

    # 2) 超过阈值（20px）横向 / 纵向都判为滑动 —— 纵向不再需要拖 32px
    for dx, dy in ((20, 0), (0, 20)):
        srv.sent.clear()
        win._on_mouse(cv2.EVENT_LBUTTONDOWN, 300, 800, 0, None)
        win._on_mouse(cv2.EVENT_LBUTTONUP, 300 + dx, 800 + dy, 0, None)
        assert srv.sent and srv.sent[-1]["a"] == "swipe", \
            "位移 (%d,%d) 超过 %.0fpx，应判为滑动，实际 %r" % (dx, dy, TAP_SLOP_PX, srv.sent)

    print("[PASS] 点击/拖动阈值各向同性（横竖都是 %.0fpx）" % TAP_SLOP_PX)


def test_swipe_duration_floor():
    """快速拖动也要有最小执行时长，否则系统按 fling 处理会滚过头。"""
    import cv2
    from display import DisplayWindow, SWIPE_MIN_MS, SWIPE_MAX_MS

    srv = FakeServer()
    win = DisplayWindow(srv)
    win._frame_wh = (727, 1600)
    win._win_to_norm = lambda x, y: (x / 727.0, y / 1600.0)

    # 瞬间拖完（按住时间≈0）
    srv.sent.clear()
    win._on_mouse(cv2.EVENT_LBUTTONDOWN, 300, 400, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONUP, 300, 900, 0, None)
    d = srv.sent[-1]["d"]
    assert SWIPE_MIN_MS <= d <= SWIPE_MAX_MS, \
        "滑动时长应在 %d~%dms，实际 %dms" % (SWIPE_MIN_MS, SWIPE_MAX_MS, d)
    print("[PASS] 快速拖动被抬到 %dms，不会退化成 fling" % d)


def test_wheel_parameters():
    """滚轮：步长与时长适中，连续滚动才不会堆积。"""
    import cv2
    from display import DisplayWindow, WHEEL_STEP, WHEEL_DUR_MS

    srv = FakeServer()
    win = DisplayWindow(srv)
    win._frame_wh = (727, 1600)
    win._win_to_norm = lambda x, y: (x / 727.0, y / 1600.0)

    srv.sent.clear()
    win._on_mouse(cv2.EVENT_MOUSEWHEEL, 360, 800, 120, None)
    m = srv.sent[-1]
    assert m["a"] == "swipe" and m["d"] == WHEEL_DUR_MS, \
        "滚轮时长应为 %dms: %r" % (WHEEL_DUR_MS, m)
    assert abs((m["y2"] - m["y1"]) - WHEEL_STEP) < 1e-3, \
        "滚轮步长应为 %.2f 屏高: %r" % (WHEEL_STEP, m)
    print("[PASS] 滚轮参数：步长 %.2f 屏高 / %dms" % (WHEEL_STEP, WHEEL_DUR_MS))


def test_ctrl_callback_non_blocking():
    """控制回调里不能有阻塞 I/O：日志必须入队，且要留下反馈状态。"""
    import cv2
    import display

    srv = FakeServer()
    win = display.DisplayWindow(srv)
    win._win_to_norm = lambda x, y: (0.5, 0.5)

    win._on_mouse(cv2.EVENT_LBUTTONDOWN, 500, 500, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONUP, 500, 500, 0, None)

    assert srv.sent and srv.sent[-1]["a"] == "tap", "点击未下发"
    assert win._last_ctrl is not None, "未记录控制反馈状态（OSD 无法显示 tap ok）"
    assert win._last_ctrl[0] == "tap" and win._last_ctrl[1] is True, \
        "反馈状态不正确: %r" % (win._last_ctrl,)
    assert display._LOG_Q.maxsize > 0, "日志队列未初始化"
    print("[PASS] 控制回调非阻塞（日志入队 / 反馈状态就绪）")


def test_without_send_input():
    """老服务端没有 send_input 时，鼠标回调应静默跳过而不是崩。"""
    import cv2
    from display import DisplayWindow

    class OldServer:
        on_status = staticmethod(lambda s, d: None)
        quality = 90
        fps = 30

        def get_latest_frame(self):
            return None

    win = DisplayWindow(OldServer())
    win._win_to_norm = lambda x, y: (0.5, 0.5)
    win._on_mouse(cv2.EVENT_LBUTTONDOWN, 500, 500, 0, None)
    win._on_mouse(cv2.EVENT_LBUTTONUP, 500, 500, 0, None)
    print("[PASS] 服务端不支持控制时静默跳过")


def test_letterbox_mapping():
    """画布留白下的坐标换算：内容等比居中后，鼠标位置要能反算回画面。

    回归重点：为了不把竖屏画面拉变形，画面被缩放后贴在画布中央，四周是留白。
    回调给的是**画布坐标**，必须先减去偏移、再除以缩放比；点在留白区要忽略，
    否则用户点到黑边也会在手机上乱点一下。
    """
    from display import DisplayWindow

    win = DisplayWindow(FakeServer())
    # 画布 800x1000：画面 400x400 放大 2 倍 = 800x800，水平刚好铺满，
    # 垂直居中 → 上下各留 100 像素背景。
    win._canvas_map = (0, 100, 2.0, 400, 400)
    win._frame_wh = (400, 400)

    nx, ny = win._win_to_norm(400, 500)      # 画面正中心
    assert abs(nx - 0.5) < 0.001 and abs(ny - 0.5) < 0.001, \
        "留白画布下画面中心应映射到 (0.5,0.5)，实际 (%.3f,%.3f)" % (nx, ny)

    nx, ny = win._win_to_norm(0, 100)         # 内容左上角
    assert nx == 0.0 and ny == 0.0, "内容左上角应为 (0,0)，实际 (%r,%r)" % (nx, ny)

    # 上方留白（y=10 < 偏移 100）不属于画面，必须丢弃
    nx, ny = win._win_to_norm(400, 10)
    assert nx is None and ny is None, "留白区点击应被忽略，实际 (%r,%r)" % (nx, ny)

    # 画面内右下角（x=799 在 0~800 之间）
    nx, ny = win._win_to_norm(799, 899)
    assert nx is not None and abs(nx - 799 / 2.0 / 400) < 0.01, \
        "画面内右下角应可换算，实际 %r" % (nx,)


def main():
    test_send_input_over_tcp()
    test_send_input_no_client()
    test_mouse_translation()
    test_normalized_range()
    test_window_coord_mapping()
    test_letterbox_mapping()
    test_tap_slop_isotropic()
    test_swipe_duration_floor()
    test_wheel_parameters()
    test_ctrl_callback_non_blocking()
    test_without_send_input()
    print("\n反向控制 11 项测试全部通过 ✓")


if __name__ == "__main__":
    main()
