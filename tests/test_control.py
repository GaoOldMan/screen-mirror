# -*- coding: utf-8 -*-
"""控制面测试：CTRL 下发（画质/帧率）、单连接占用拒绝、端口占用报错。

运行: python test_control.py
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import (T_BYE, T_CTRL, T_HELLO, T_INPUT_ACK, T_WELCOME,
                      StreamParser, pack_json, unpack_json)  # noqa: E402
from server import MirrorServer  # noqa: E402

PORT = 9787


def read_until(sock, parser, want_type, timeout=3.0):
    """等待指定类型的消息，返回 payload。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        sock.settimeout(max(0.1, deadline - time.time()))
        try:
            data = sock.recv(65536)
        except socket.timeout:
            break
        if not data:
            break
        for t, payload in parser.feed(data):
            if t == want_type:
                return payload
    return None


def main():
    server = MirrorServer(port=PORT)
    server.start()
    time.sleep(0.2)

    # ---------- 1. 握手后接收 CTRL ----------
    c1 = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    p1 = StreamParser()
    c1.sendall(pack_json(T_HELLO, {"device": "控制测试", "w": 720, "h": 1280,
                                   "fps": 20, "quality": 70, "ts": int(time.time() * 1000)}))
    welcome = read_until(c1, p1, T_WELCOME)
    assert welcome is not None, "未收到 WELCOME"
    print("[PASS] 握手 WELCOME，初始设定:", unpack_json(welcome)["quality"])

    # PC 端调画质 -> 手机端应收到 CTRL
    server.set_quality(40)
    ctrl = read_until(c1, p1, T_CTRL)
    assert ctrl is not None, "未收到 CTRL"
    obj = unpack_json(ctrl)
    assert obj["quality"] == 40, "画质未下发: %s" % obj
    print("[PASS] 画质下发成功: quality=%d" % obj["quality"])

    # PC 端调帧率 -> 手机端应收到 CTRL
    server.set_fps(30)
    ctrl2 = read_until(c1, p1, T_CTRL)
    assert ctrl2 is not None, "未收到第二次 CTRL"
    obj2 = unpack_json(ctrl2)
    assert obj2["fps"] == 30, "帧率未下发: %s" % obj2
    print("[PASS] 帧率下发成功: fps=%d" % obj2["fps"])

    # 边界值裁剪：quality 传 999 应被限制到 95
    server.set_quality(999)
    c3 = read_until(c1, p1, T_CTRL)
    assert unpack_json(c3)["quality"] == 95, "画质上限未裁剪"
    print("[PASS] 越界参数裁剪: quality 999 -> 95")

    # ---------- 1.5 手势执行回执（T_INPUT_ACK）----------
    # 手机端把 dispatchGesture 的结果回传，电脑端据此区分"已送达"与"被系统取消"。
    assert server.input_ack() is None, "初始状态不应有回执"
    c1.sendall(pack_json(T_INPUT_ACK, {"a": "tap", "r": "cancel"}))
    ack = None
    for _ in range(40):
        ack = server.input_ack()
        if ack is not None:
            break
        time.sleep(0.05)
    assert ack is not None, "未收到手势回执"
    assert ack[0] == "tap" and ack[1] == "cancel", "回执内容不对: %r" % (ack,)
    print("[PASS] 手势回执解析正确: %s -> %s" % (ack[0], ack[1]))

    # ---------- 2. 已有连接时，第二个客户端应被拒绝 ----------
    c2 = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    p2 = StreamParser()
    bye = read_until(c2, p2, T_BYE, timeout=2.0)
    assert bye is not None, "第二个客户端未被拒绝"
    print("[PASS] 单连接模型：第二个客户端收到 BYE(%r) 并被断开" % bye.decode(errors="replace"))
    c2.close()

    c1.close()
    time.sleep(0.5)

    # ---------- 3. 端口占用应给出明确提示 ----------
    server2 = MirrorServer(port=PORT)
    try:
        server2.start()
        raise AssertionError("同一端口重复监听未报错")
    except OSError as e:
        assert "--port" in str(e), "端口占用提示不够明确: %s" % e
        print("[PASS] 端口占用提示明确:", str(e).split("。")[0])

    server.stop()
    print("\n控制面测试全部通过 ✓")


if __name__ == "__main__":
    main()
