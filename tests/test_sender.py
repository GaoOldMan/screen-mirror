# -*- coding: utf-8 -*-
"""PC 发送端测试：握手、推帧、CTRL/INPUT 接收（mock 抓屏）。运行: python test_sender.py"""
import io
import json
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import (T_CTRL, T_FRAME, T_HELLO, T_INPUT, T_WELCOME,
                      StreamParser, pack, pack_json)  # noqa: E402
import numpy as np  # noqa: E402

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("[PASS] %s" % name)
    else:
        FAIL.append(name)
        print("[FAIL] %s %s" % (name, detail))


def main():
    import cv2
    import sender as sender_mod
    from sender import ScreenSender

    # mock 抓屏：固定 240x100 测试图（CI 无桌面也能跑）
    img = np.zeros((100, 240, 3), dtype=np.uint8)
    img[40:60, 100:140] = (255, 128, 0)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    fake_jpeg = buf.tobytes()
    sender_mod.ScreenSender.grab_jpeg = lambda self, q: (fake_jpeg, 240, 100)

    input_calls = []
    sender_mod.pyautogui_available = True

    class FakePyAuto:
        @staticmethod
        def size():
            return (1920, 1080)
        @staticmethod
        def click(x, y):
            input_calls.append(("tap", x, y))
        @staticmethod
        def moveTo(x, y, duration=0):
            input_calls.append(("move", x, y))
        @staticmethod
        def dragTo(x, y, duration=0):
            input_calls.append(("drag", x, y))
    sys.modules["pyautogui"] = FakePyAuto

    sender = ScreenSender(port=9811, fps=15, quality=70)
    statuses = []
    sender.status_cb = lambda s, d: statuses.append((s, d))
    sender.start()
    time.sleep(0.2)

    sock = socket.create_connection(("127.0.0.1", 9811), timeout=5)
    parser = StreamParser()
    sock.sendall(pack_json(T_HELLO, {"device": "view-test-phone", "w": 0, "h": 0,
                                     "fps": 15, "quality": 70,
                                     "ts": int(time.time() * 1000), "role": "viewer"}))
    welcome = None
    sock.settimeout(3)
    deadline = time.time() + 3
    while time.time() < deadline and welcome is None:
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        for t, payload in parser.feed(data):
            if t == T_WELCOME:
                welcome = json.loads(payload.decode("utf-8"))
    check("sender 握手回 WELCOME", welcome is not None and "server_time" in welcome)
    check("sender 协商为 jpeg", bool(welcome) and welcome.get("codec") == "jpeg")

    # 收帧（sender fps=15，给 1.5s 应收到 >= 3 帧）
    got = 0
    deadline = time.time() + 2.5
    first_jpeg = None
    while time.time() < deadline and got < 3:
        sock.settimeout(1.0)
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        for t, payload in parser.feed(data):
            if t == T_FRAME and len(payload) > 8:
                got += 1
                if first_jpeg is None:
                    first_jpeg = bytes(payload[8:])
    check("sender 持续推帧", got >= 3, "frames=%d" % got)
    check("帧内容可解码且尺寸正确", first_jpeg is not None and
          (lambda d: d is not None and d.shape[1] == 240 and d.shape[0] == 100)
          (cv2.imdecode(np.frombuffer(first_jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)))

    # CTRL 下发：PC 应接受 fps 调整
    sock.sendall(pack_json(T_CTRL, {"fps": 10, "quality": 50}))
    time.sleep(0.3)
    check("CTRL 调整 fps", sender._fps == 10, "fps=%s" % sender._fps)

    # INPUT 下发：pyautogui mock 应被调用
    sock.sendall(pack_json(T_INPUT, {"a": "tap", "x": 0.5, "y": 0.5}))
    time.sleep(0.5)
    check("INPUT 注入 pyautogui", any(c[0] == "tap" and abs(c[1] - 960) < 2 for c in input_calls),
          "calls=%r" % input_calls)

    sock.close()
    sender.stop()
    print("\nPC 发送端测试: %d 通过, %d 失败" % (len(PASS), len(FAIL)))
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
