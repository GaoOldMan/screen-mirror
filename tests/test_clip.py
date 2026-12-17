# -*- coding: utf-8 -*-
"""双向剪贴板测试：协议往返、PC 接收写入、PC 发送与防回环。

运行: python test_clip.py
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import (T_CLIP, T_HELLO, T_WELCOME, TYPE_NAMES,
                      MAX_CLIP_SIZE, StreamParser, pack, pack_json)  # noqa: E402
import server as server_mod  # noqa: E402
from server import MirrorServer  # noqa: E402

PORT = 9797

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("[PASS] %s" % name)
    else:
        FAIL.append(name)
        print("[FAIL] %s %s" % (name, detail))


def read_until(sock, parser, want_type, timeout=3.0):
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


def handshake(sock, parser):
    hello = pack_json(T_HELLO, {"device": "clip-test", "w": 100, "h": 200,
                                "fps": 30, "quality": 80, "ts": int(time.time() * 1000)})
    sock.sendall(hello)
    payload = read_until(sock, parser, T_WELCOME)
    assert payload is not None, "握手失败：未收到 WELCOME"


def test_protocol_roundtrip():
    text = "你好 screen mirror ✅"
    frame = pack(T_CLIP, text.encode("utf-8"))
    parser = StreamParser()
    msgs = parser.feed(frame)
    ok = len(msgs) == 1 and msgs[0][0] == T_CLIP and msgs[0][1].decode("utf-8") == text
    check("T_CLIP 打包/解析往返", ok)
    check("TYPE_NAMES 含 CLIP", TYPE_NAMES.get(T_CLIP) == "CLIP")
    # 超长限制在应用层（send_clip_text > MAX_CLIP_SIZE 返回 False）
    server = MirrorServer(port=PORT, service_name="clip-oversize")
    server.start()
    time.sleep(0.2)
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=3)
    parser = StreamParser()
    handshake(sock, parser)
    time.sleep(0.1)
    big = "x" * (MAX_CLIP_SIZE + 1)
    check("超长剪贴板应用层拒绝", server.send_clip_text(big) is False)
    sock.close()
    server.stop()


def test_pc_receives_clip():
    """手机 -> 电脑：server 应把文本写入本机剪贴板（mock 验证）。"""
    written = []
    orig_set = server_mod.clipboard_api.set_text
    server_mod.clipboard_api.set_text = lambda t: written.append(t) or True
    try:
        server = MirrorServer(port=PORT, service_name="clip-test-recv")
        server.start()
        time.sleep(0.2)
        sock = socket.create_connection(("127.0.0.1", PORT), timeout=3)
        parser = StreamParser()
        handshake(sock, parser)
        sock.sendall(pack(T_CLIP, "来自手机的文本".encode("utf-8")))
        time.sleep(0.4)
        ok = written and written[-1] == "来自手机的文本"
        note = server.clip_note()
        check("PC 收到 T_CLIP 并写入剪贴板", ok, "written=%r" % written)
        check("clip_note 记录方向/摘要", bool(note) and "手机 → 电脑" in note[0])
        # 防回环：最后收到的文本不应再被发回手机
        check("防回环记录 _clip_last_in", server._clip_last_in == "来自手机的文本")
        sock.close()
        server.stop()
    finally:
        server_mod.clipboard_api.set_text = orig_set


def test_pc_sends_clip():
    """电脑 -> 手机：send_clip_text 应把 T_CLIP 发到连接中的手机。"""
    server = MirrorServer(port=PORT, service_name="clip-test-send")
    server.start()
    time.sleep(0.2)
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=3)
    parser = StreamParser()
    handshake(sock, parser)
    time.sleep(0.1)
    ok = server.send_clip_text("来自电脑的文本")
    payload = read_until(sock, parser, T_CLIP)
    check("send_clip_text 返回 True", ok)
    check("手机收到 T_CLIP", payload is not None and payload.decode("utf-8") == "来自电脑的文本")
    check("防回环记录 _clip_last_out", server._clip_last_out == "来自电脑的文本")
    # 未连接时发送应返回 False 而不是抛异常
    server2 = MirrorServer(port=PORT + 1, service_name="clip-test-noclient")
    server2.start()
    time.sleep(0.2)
    check("无客户端时静默返回 False", server2.send_clip_text("x") is False)
    server2.stop()
    sock.close()
    server.stop()


def main():
    test_protocol_roundtrip()
    test_pc_receives_clip()
    test_pc_sends_clip()
    print("\n剪贴板测试: %d 通过, %d 失败" % (len(PASS), len(FAIL)))
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
