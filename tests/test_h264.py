# -*- coding: utf-8 -*-
"""H.264 链路测试：解码器可用性、流式解码、server 端到端协商与收帧。

运行: python test_h264.py
"""
import os
import socket
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import T_FRAME, T_HELLO, T_WELCOME, StreamParser, pack_json, pack_frame  # noqa: E402
import h264_decoder  # noqa: E402
from server import MirrorServer  # noqa: E402

PORT = 9805

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("[PASS] %s" % name)
    else:
        FAIL.append(name)
        print("[FAIL] %s %s" % (name, detail))


def generate_h264_stream(frames=30, w=160, h=288):
    """用 PyAV 编码一段 H.264 Annex-B 流（移动的彩条，模拟屏幕内容）。"""
    import av
    out = os.path.join(tempfile.gettempdir(), "sm_test.h264")
    container = av.open(out, "w")
    stream = container.add_stream("h264", rate=30)
    stream.width = w
    stream.height = h
    stream.pix_fmt = "yuv420p"
    stream.options = {"crf": "28"}
    for i in range(frames):
        img = np.zeros((h, w, 3), dtype=np.uint8)
        x = int((i * 4) % w)
        img[:, max(0, x - 8):x] = (255, 128, 0)
        img[:, x:min(w, x + 8)] = (0, 128, 255)
        frame = av.VideoFrame.from_ndarray(img, format="bgr24")
        for packet in stream.encode(frame):
            container.mux(packet)
    for packet in stream.encode():
        container.mux(packet)
    container.close()
    with open(out, "rb") as f:
        data = f.read()
    os.unlink(out)
    return data, w, h


def main():
    check("PyAV 可用", h264_decoder.available())

    # 1) 流式解码：整段一次喂入
    stream, w, h = generate_h264_stream()
    check("测试流生成", len(stream) > 1000, "len=%d" % len(stream))
    frames = h264_decoder.decode(stream)
    check("解码出帧", len(frames) >= 10, "frames=%d" % len(frames))
    check("帧尺寸正确", bool(frames) and frames[0].shape[1] == w and frames[0].shape[0] == h,
          "shape=" + str(frames[0].shape if frames else None))

    # 2) 分块喂入（模拟网络分片）
    h264_decoder._codec = None     # 重置解码器状态
    chunks = [stream[i:i + 4096] for i in range(0, len(stream), 4096)]
    total = 0
    for c in chunks:
        total += len(h264_decoder.decode(c))
    check("分块喂入解码", total >= 10, "frames=%d" % total)

    # 3) server 端到端：HELLO 申请 h264 -> WELCOME 确认 -> 发 NALU -> 收到 ndarray 帧
    h264_decoder._codec = None
    server = MirrorServer(port=PORT, service_name="h264-test")
    server.start()
    time.sleep(0.2)
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    parser = StreamParser()
    sock.sendall(pack_json(T_HELLO, {"device": "h264-phone", "w": w, "h": h,
                                     "fps": 30, "quality": 80,
                                     "ts": int(time.time() * 1000), "codec": "h264"}))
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
                import json
                welcome = json.loads(payload.decode("utf-8"))
    check("WELCOME 协商为 h264", bool(welcome) and welcome.get("codec") == "h264",
          "welcome=%r" % welcome)

    # 发送整段 NALU（模拟手机连续推流）
    sock.sendall(pack_frame(int(time.time() * 1000), stream))
    time.sleep(1.0)
    item = server.get_latest_frame()
    check("server 收到解码后的 ndarray 帧", item is not None and isinstance(item[0], np.ndarray),
          "type=%s" % (type(item[0]).__name__ if item else None))
    check("端到端帧尺寸一致", bool(item) and isinstance(item[0], np.ndarray)
          and item[0].shape[1] == w and item[0].shape[0] == h)
    sock.close()
    server.stop()

    print("\nH.264 测试: %d 通过, %d 失败" % (len(PASS), len(FAIL)))
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
