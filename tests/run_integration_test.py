# -*- coding: utf-8 -*-
"""进程内端到端集成测试：启动 MirrorServer，模拟客户端推流，断言收帧/延迟/BYE。

运行: python run_integration_test.py （无需 OpenCV/GUI）
"""
import os
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import T_BYE, T_FRAME, T_HELLO, T_WELCOME, StreamParser, pack, pack_json, unpack_json  # noqa: E402
from server import MirrorServer  # noqa: E402


def fake_jpeg(size_kb=8):
    # 最小合法 JPEG 不重要——PC 端 server 层不解码 JPEG，只透传字节
    return b"\xff\xd8" + os.urandom(size_kb * 1024) + b"\xff\xd9"


def main():
    statuses = []
    server = MirrorServer(port=9781, on_status=lambda s, d: statuses.append((s, d)))
    server.start()
    time.sleep(0.3)
    assert statuses, "server 未进入监听状态"
    print("[PASS] 服务启动并监听:", statuses[-1])

    sock = socket.create_connection(("127.0.0.1", 9781), timeout=5)
    sock.settimeout(5)
    parser = StreamParser()

    # 1) 握手
    hello = {"device": "集成测试", "w": 720, "h": 1280, "fps": 20, "quality": 70,
             "ts": int(time.time() * 1000)}
    sock.sendall(pack_json(T_HELLO, hello))
    welcome = None
    while welcome is None:
        for t, payload in parser.feed(sock.recv(65536)):
            if t == T_WELCOME:
                welcome = unpack_json(payload)
    offset = welcome["server_time"] - int(time.time() * 1000)
    print("[PASS] 握手 WELCOME，时钟偏移 %+d ms" % offset)

    # 2) 推 30 帧（20fps 节奏），断言服务端收到最新帧且延迟合理
    for i in range(30):
        now = int(time.time() * 1000)
        payload = struct.pack("!Q", (now + offset) & 0xFFFFFFFFFFFFFFFF) + fake_jpeg(6)
        sock.sendall(pack(T_FRAME, payload))
        time.sleep(0.05)
    time.sleep(0.3)
    item = server.get_latest_frame()
    assert item is not None, "服务端未收到帧"
    jpeg, latency, fps = item
    assert len(jpeg) == 6 * 1024 + 4, "帧字节不一致"
    assert 0 <= latency < 500, "延迟异常: %.0f ms" % latency
    print("[PASS] 收到最新帧 %d 字节, 端到端延迟 %.0f ms, 统计 fps %.1f" % (len(jpeg), latency, fps))

    # 3) BYE 主动断开 → 服务端应回到等待状态
    sock.sendall(pack(T_BYE))
    time.sleep(0.5)
    assert server.get_latest_frame() is None, "BYE 后服务端应清空帧缓冲"
    last = statuses[-1]
    assert last[0] == "listening", "BYE 后未回到 listening: %s" % str(last)
    print("[PASS] BYE 后回到等待状态:", last)

    # 4) 重连（模拟手机端断线重连）
    sock2 = socket.create_connection(("127.0.0.1", 9781), timeout=5)
    sock2.settimeout(5)
    parser2 = StreamParser()
    hello2 = dict(hello, ts=int(time.time() * 1000))
    sock2.sendall(pack_json(T_HELLO, hello2))
    got = False
    for _ in range(20):
        for t, payload in parser2.feed(sock2.recv(65536)):
            if t == T_WELCOME:
                got = True
        if got:
            break
        time.sleep(0.1)
    assert got, "重连握手失败"
    for i in range(10):
        now = int(time.time() * 1000)
        payload = struct.pack("!Q", (now + offset) & 0xFFFFFFFFFFFFFFFF) + fake_jpeg(6)
        sock2.sendall(pack(T_FRAME, payload))
        time.sleep(0.05)
    time.sleep(0.3)
    assert server.get_latest_frame() is not None, "重连后未收到帧"
    print("[PASS] 断线重连后恢复收帧")

    server.stop()
    print("\n全部集成测试通过 ✓")


if __name__ == "__main__":
    main()
