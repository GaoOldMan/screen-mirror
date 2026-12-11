# -*- coding: utf-8 -*-
"""模拟手机端的推流器：生成合成画面，按完整协议流程发送。

用途：无 Android 真机时验证电脑端全链路（详见 docs/test-plan.md 第2层）。

用法:
  python fake_sender.py --host 127.0.0.1 --port 9700 --fps 20 --duration 30
  python fake_sender.py --drop-after 40 --reconnect      # 模拟断线重连
  python fake_sender.py --heartbeat-thread --duration 15 # 复现真机双线程写场景
"""
import argparse
import io
import json
import os
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import (  # noqa: E402
    T_BYE, T_CTRL, T_FRAME, T_HEARTBEAT, T_HELLO, T_WELCOME, StreamParser,
    pack, pack_json, unpack_json,
)

try:
    import numpy as np
    from PIL import Image, ImageDraw

    HAS_PIL = True
except ImportError:
    HAS_PIL = False


def make_frame(w, h, tick, quality=70):
    """生成合成画面：渐变背景 + 移动色块 + 时间水印，返回 JPEG 字节。"""
    if not HAS_PIL:
        raise SystemExit("fake_sender 需要 Pillow 和 numpy: pip install pillow numpy")
    x = int((tick * 7) % (w - 120))
    y = int((tick * 3) % (h - 120))
    base = np.zeros((h, w, 3), dtype=np.uint8)
    base[:, :, 0] = np.linspace(30, 220, w, dtype=np.uint8)[None, :]  # 横向红渐变
    base[:, :, 2] = np.linspace(60, 180, h, dtype=np.uint8)[:, None]  # 纵向蓝渐变
    base[y:y + 120, x:x + 120] = (0, 255, 120)                        # 移动绿色块
    img = Image.fromarray(base)
    ImageDraw.Draw(img).text((20, 20), "tick=%d %s" % (tick, time.strftime("%H:%M:%S")),
                             fill=(255, 255, 0))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


class Sender:
    """模拟手机端：负责握手、推帧、心跳、断线重连。

    与 Android 端实现保持一致：所有写操作共用一把锁（真机曾因双线程写同一
    输出流导致字节交错，电脑端报 bad magic 掉线）。
    """

    def __init__(self, host, port, fps, quality, duration, drop_after, do_reconnect,
                 heartbeat_thread=False, hb_interval=3.0):
        self.host, self.port = host, port
        self.fps, self.quality = fps, quality
        self.duration = duration
        self.drop_after = drop_after
        self.do_reconnect = do_reconnect
        self.heartbeat_thread = heartbeat_thread
        self.hb_interval = hb_interval

        self.sock = None
        self.parser = StreamParser()
        self.send_lock = threading.Lock()
        self.stop_hb = threading.Event()
        self.offset = 0
        self.frame_no = 0
        self.session = 1
        self.errors = 0

    # ---- 线程安全的写 ----
    def send(self, data: bytes):
        with self.send_lock:
            self.sock.sendall(data)

    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=5)
        self.sock.settimeout(10)
        self.parser = StreamParser()

    def handshake(self):
        hello = {"device": "FakeSender(模拟手机)", "w": 720, "h": 1280,
                 "fps": self.fps, "quality": self.quality, "ts": int(time.time() * 1000)}
        self.send(pack_json(T_HELLO, hello))
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                raise SystemExit("未收到 WELCOME，电脑端未响应（检查端口/防火墙）")
            if not data:
                raise SystemExit("电脑端关闭连接")
            for t, payload in self.parser.feed(data):
                if t == T_WELCOME:
                    w = unpack_json(payload)
                    self.offset = w["server_time"] - int(time.time() * 1000)
                    # 真机在握手后会采纳服务端下发的参数，模拟器保持一致，
                    # 否则测试看到的是脚本自己的默认值，掩盖下发是否真的生效
                    self.fps = w.get("fps", self.fps)
                    self.quality = w.get("quality", self.quality)
                    print("[会话%d] 握手成功，时钟偏移 %+dms, 采纳服务端设定 fps=%d quality=%d"
                          % (self.session, self.offset, self.fps, self.quality),
                          flush=True)
                    return
                elif t == T_CTRL:
                    c = unpack_json(payload)
                    self.quality = c.get("quality", self.quality)
                    self.fps = c.get("fps", self.fps)
        raise SystemExit("握手超时")

    def start_heartbeat(self):
        if not self.heartbeat_thread:
            return
        self.stop_hb.clear()

        def loop():
            while not self.stop_hb.is_set():
                if self.stop_hb.wait(self.hb_interval):
                    return
                try:
                    self.send(pack_json(T_HEARTBEAT, {"t": int(time.time() * 1000)}))
                except OSError:
                    return  # 断线由主循环处理

        threading.Thread(target=loop, daemon=True, name="fake-hb").start()

    def run(self):
        self.connect()
        self.handshake()
        self.start_heartbeat()
        print("[会话%d] 开始推流 720x1280 @%dfps, quality=%d%s"
              % (self.session, self.fps, self.quality,
                 ", 独立心跳线程" if self.heartbeat_thread else ""), flush=True)
        start = time.time()
        try:
            while True:
                loop_start = time.time()
                if self.duration and time.time() - start >= self.duration:
                    break
                self.frame_no += 1
                jpeg = make_frame(720, 1280, self.frame_no, self.quality)
                now_ms = int(time.time() * 1000)
                payload = struct.pack("!Q", (now_ms + self.offset) & 0xFFFFFFFFFFFFFFFF) + jpeg
                self.send(pack(T_FRAME, payload))
                if self.frame_no % self.fps == 0:
                    print("\r[会话%d] 已发 %d 帧, 当前帧 %.0fKB"
                          % (self.session, self.frame_no, len(jpeg) / 1024), end="", flush=True)

                # 模拟断线
                if self.drop_after and self.frame_no >= self.drop_after:
                    if not self.do_reconnect or self.session >= 2:
                        break
                    print("\n[会话%d] 模拟断线，3 秒后重连" % self.session, flush=True)
                    self.stop_hb.set()
                    try:
                        self.send(pack(T_BYE))
                    except OSError:
                        pass
                    self.sock.close()
                    time.sleep(3)
                    self.session += 1
                    self.frame_no = 0
                    self.connect()
                    self.handshake()
                    self.start_heartbeat()
                    print("[会话%d] 重连成功，继续推流" % self.session, flush=True)
                    continue

                delay = (1.0 / self.fps) - (time.time() - loop_start)
                if delay > 0:
                    time.sleep(delay)
        except (ConnectionError, BrokenPipeError) as e:
            self.errors += 1
            print("\n[会话%d] 连接断开: %s" % (self.session, e), flush=True)
        finally:
            self.stop_hb.set()
            try:
                self.sock.sendall(pack(T_BYE))
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            print("\n[结束] 会话 %d 共发 %d 帧" % (self.session, self.frame_no))
        return self.errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9700)
    ap.add_argument("--fps", type=int, default=20)
    ap.add_argument("--quality", type=int, default=70)
    ap.add_argument("--duration", type=int, default=30, help="秒，0=一直发")
    ap.add_argument("--drop-after", type=int, default=0, help="发 N 帧后断线")
    ap.add_argument("--reconnect", action="store_true", help="断线后模拟重连")
    ap.add_argument("--heartbeat-thread", action="store_true",
                    help="用独立线程发心跳（复现真机双线程写场景）")
    ap.add_argument("--hb-interval", type=float, default=3.0, help="心跳间隔秒")
    args = ap.parse_args()
    s = Sender(args.host, args.port, args.fps, args.quality, args.duration,
               args.drop_after, args.reconnect, args.heartbeat_thread, args.hb_interval)
    sys.exit(1 if s.run() else 0)


if __name__ == "__main__":
    main()
