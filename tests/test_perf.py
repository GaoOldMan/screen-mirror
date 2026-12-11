# -*- coding: utf-8 -*-
"""性能基准测试：把"延迟/帧率/画质"的每一段拆开量一遍。

为什么需要它：
  投屏的总延迟 = 采集(手机GPU) + 编码(手机CPU) + 传输(网络) + 解码(电脑CPU) + 显示。
  这段代码只能测后三段（电脑侧），手机侧的编码耗时由 App 每秒用 STAT 上报。
  做基准的目的是**发现回归** —— 例如有人把 waitKey(30) 改回来、把队列改成 10 帧、
  或者把 recv 缓冲区改回每次新建 bytes，这里的数字会立刻掉下去。

运行: python test_perf.py
"""
import os
import socket
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "pc-receiver"))

from protocol import StreamParser, T_HELLO, pack_frame, pack_json  # noqa: E402
from server import MirrorServer  # noqa: E402

PORT = 9796

# 目标工作点：1440x3168 的机器按长边 1600 缩放 → 727x1600
FRAME_W, FRAME_H = 727, 1600


def _sample_image(w=FRAME_W, h=FRAME_H):
    """造一张"像屏幕"的图：渐变背景 + 若干色块 + 细线条。

    不用随机噪声 —— 噪声几乎不可压缩，JPEG 体积会偏大 3~5 倍，
    基准结果会严重偏离真实的屏幕截图。
    """
    x = np.linspace(0, 255, w, dtype=np.float32)
    img = np.tile(x, (h, 1))
    img = np.dstack([img, np.full((h, w), 200, np.float32), 255 - img]).astype(np.uint8)
    for i in range(0, h, 120):
        img[i:i + 3, :] = (40, 40, 40)
    for j in range(0, w, 160):
        img[:, j:j + 2] = (250, 250, 250)
    return img


def bench_encode():
    import cv2
    img = _sample_image()
    params = [int(cv2.IMWRITE_JPEG_QUALITY), 90]
    for _ in range(3):
        ok, buf = cv2.imencode(".jpg", img, params)
    n = 15
    t0 = time.perf_counter()
    for _ in range(n):
        ok, buf = cv2.imencode(".jpg", img, params)
    dt = (time.perf_counter() - t0) / n
    kb = len(buf) / 1024.0
    print("[编码] %dx%d Q90: %.2f ms/帧, %.0f KB/帧 → 单线程上限 %.0f fps"
          % (FRAME_W, FRAME_H, dt * 1000, kb, 1.0 / dt))
    assert ok and kb > 5, "编码结果异常"
    # 手机 CPU 比这台电脑慢 2~4 倍，这里给一个宽松下限
    assert dt < 0.030, "编码过慢（%.1f ms），检查是否用了原分辨率" % (dt * 1000)
    return dt, kb


def bench_decode():
    import cv2
    img = _sample_image()
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    data = buf.tobytes()
    arr = np.frombuffer(data, dtype=np.uint8)
    for _ in range(3):
        cv2.imdecode(arr, cv2.IMREAD_COLOR)
    n = 15
    t0 = time.perf_counter()
    for _ in range(n):
        out = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    dt = (time.perf_counter() - t0) / n
    print("[解码] %dx%d: %.2f ms/帧 → 单线程上限 %.0f fps"
          % (out.shape[1], out.shape[0], dt * 1000, 1.0 / dt))
    assert out is not None and out.shape[:2] == (FRAME_H, FRAME_W)
    assert dt < 0.030, "解码过慢（%.1f ms）" % (dt * 1000)
    return dt


def bench_parser():
    """协议切帧吞吐：60fps × 90KB ≈ 5.4 MB/s，必须有大量余量。"""
    payload = pack_frame(0, b"\x00" * (90 * 1024))
    chunk = payload * 20
    parser = StreamParser()
    t0 = time.perf_counter()
    count = 0
    for _ in range(10):
        count += len(parser.feed(chunk))
    dt = time.perf_counter() - t0
    mb = len(chunk) * 10 / (1024.0 * 1024.0)
    print("[切帧] %.1f MB/s（%d 帧，%.0f KB/帧）" % (mb / dt, count, len(payload) / 1024))
    assert count == 200, "切帧数量不对: %d" % count
    assert mb / dt > 20, "切帧吞吐过低（%.1f MB/s），检查是否退化成逐字节处理" % (mb / dt)
    return mb / dt


def bench_socket():
    """端到端（本地回环）：服务端能吞下多高的帧率，收帧延迟多少。"""
    server = MirrorServer(port=PORT)
    server.start()
    time.sleep(0.2)
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.sendall(pack_json(T_HELLO, {"device": "perf", "w": FRAME_W, "h": FRAME_H,
                                     "fps": 60, "quality": 90, "ts": int(time.time() * 1000)}))
    sock.settimeout(3)
    try:
        sock.recv(65536)   # WELCOME
    except socket.timeout:
        pass

    # 无压缩的假帧：只测"网络 + 切帧 + 入缓冲"这段，不含 JPEG 解码
    body = b"\x00" * (90 * 1024)
    n = 240
    lats = []
    t0 = time.perf_counter()
    for i in range(n):
        ts = int(time.time() * 1000)
        sock.sendall(pack_frame(ts, body))
        # 轻微读一下，避免服务端 recv 缓冲被上游压满导致数据堆积而虚高吞吐
        item = server.get_latest_frame()
        if item is not None:
            lats.append(item[1])
    dt = time.perf_counter() - t0
    # 等最后几帧落地
    time.sleep(0.2)
    item = server.get_latest_frame()
    fps = n / dt
    p50, p95, mx = server.latency_stats()
    print("[回环] 灌入 %d 帧 %.0f KB：%.0f fps 吞吐，收帧延迟 p50 %.0f / p95 %.0f / 最大 %.0f ms"
          % (n, len(body) / 1024, fps, p50, p95, mx))
    sock.close()
    server.stop()
    assert fps > 100, "回环吞吐过低（%.0f fps），检查接收循环是否被 sleep/小缓冲拖累" % fps
    assert p95 < 120, "回环 p95 延迟过高（%.0f ms）" % p95
    return fps, p50, p95


def main():
    print("=" * 62)
    print("ScreenMirror 性能基准（电脑侧可测部分）")
    print("=" * 62)
    enc_dt, kb = bench_encode()
    dec_dt = bench_decode()
    parser_mbps = bench_parser()
    fps, p50, p95 = bench_socket()

    print("\n" + "-" * 62)
    print("单帧预算推算（目标工作点 %dx%d，Q90，约 %.0f KB/帧）" % (FRAME_W, FRAME_H, kb))
    print("-" * 62)
    budget = {
        "手机编码（本机 CPU × 2.5 估算）": enc_dt * 1000 * 2.5,
        "局域网传输（Wi-Fi 6 实测常见）": 6.0,
        "电脑解码": dec_dt * 1000,
        "显示与后端": 3.0,
    }
    for k, v in budget.items():
        print("  %-28s %6.1f ms" % (k, v))
    total = sum(budget.values())
    print("  %-28s %6.1f ms" % ("合计（估算）", total))
    print("  可支撑帧率上限：编码 %.0f fps / 解码 %.0f fps / 切帧 %.0f fps"
          % (1000 / (enc_dt * 1000 * 2.5), 1 / dec_dt, parser_mbps * 1024 / kb))
    if total > 33:
        print("  提示：单帧预算 > 33ms，60fps 需要降档位（f 键）或换 5GHz 网络")
    print("\n[PASS] 性能基准完成")
    print("  （手机侧真实编码耗时请看电脑端 OSD 的 enc 值，或手机 App 日志里的『编码 x.xms』）")


if __name__ == "__main__":
    main()
