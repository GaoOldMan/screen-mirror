# -*- coding: utf-8 -*-
"""音频链路测试：T_AUDIO 接收入队/播放器缓冲/丢帧策略。

sounddevice 未必可用（CI 无声卡），全部用 mock 验证逻辑。
运行: python test_audio.py
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import (T_AUDIO, T_HELLO, T_WELCOME, pack, pack_json,
                      StreamParser)  # noqa: E402
import server as server_mod  # noqa: E402
from audio_player import AudioPlayer, MAX_BUFFER_BYTES  # noqa: E402
from server import MirrorServer  # noqa: E402

PORT = 9801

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


def main():
    # 1) AudioPlayer 缓冲上限：塞满 500ms 数据，缓冲应被裁到 ~150ms 并丢旧
    p = AudioPlayer()
    p._started = True              # 不开真实声卡，仅测试缓冲逻辑
    fed = b"\x00" * 19200          # 200ms @ 48k mono int16 = 19200 字节
    for _ in range(3):
        p.feed(fed)
    buffered, dropped = p.stats()
    check("缓冲不超过 150ms 上限", buffered <= MAX_BUFFER_BYTES + len(fed),
          "buffered=%d" % buffered)
    check("超额数据被丢弃", dropped > 0, "dropped=%d" % dropped)
    # 2) 未 start 时 feed 静默（不喂也不抛）
    q = AudioPlayer()
    q.feed(b"\x00\x00")
    check("未 start 时 feed 静默", q.stats() == (0, 0))

    # 3) server 收 T_AUDIO 应喂给音频播放器（mock）
    fed_all = []
    fake = AudioPlayer()
    fake._started = True          # 直接标记已启动（不开真设备）
    fake.feed = lambda b: fed_all.append(b)
    server = MirrorServer(port=PORT, service_name="audio-test")
    server._audio_player = fake   # 注入 mock，绕开真实声卡
    server.start()
    time.sleep(0.2)

    sock = socket.create_connection(("127.0.0.1", PORT), timeout=3)
    parser = StreamParser()
    sock.sendall(pack_json(T_HELLO, {"device": "audio-test-phone", "w": 100, "h": 200,
                                     "fps": 30, "quality": 80, "ts": int(time.time() * 1000)}))
    read_until(sock, parser, T_WELCOME)
    pcm = b"\x01\x02" * 4800      # 100ms
    sock.sendall(pack(T_AUDIO, pcm))
    time.sleep(0.4)
    check("server 把 T_AUDIO 喂给播放器", fed_all and fed_all[-1] == pcm,
          "fed=%d 块" % len(fed_all))
    sock.close()
    server.stop()
    check("stop 后音频播放器释放", server._audio_player is None)

    print("\n音频测试: %d 通过, %d 失败" % (len(PASS), len(FAIL)))
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
