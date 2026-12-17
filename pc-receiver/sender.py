# -*- coding: utf-8 -*-
"""ScreenMirror PC 发送端：把电脑屏幕投到手机上查看/控制。

复用同一套 SMIR 协议，方向反转：
  - PC 是「采集 + 发送」端（JPEG 帧走 T_FRAME，时间戳为 PC 时钟）；
  - 手机是「接收 + 控制」端：点屏幕 -> T_INPUT（归一化坐标）-> PC 用 pyautogui 注入。

运行: python sender.py [--port 9701] [--fps 15] [--quality 70]
依赖：pillow（抓屏）；pyautogui 可选（未安装时画面可看、控制不可用）。
"""
import argparse
import json
import socket
import ssl
import struct
import threading
import time

from protocol import (
    T_BYE, T_CTRL, T_FRAME, T_HELLO, T_HEARTBEAT, T_INPUT, T_WELCOME,
    ProtocolError, StreamParser, pack, pack_json,
)

import io
try:
    from PIL import ImageGrab, Image
except ImportError:
    raise SystemExit("缺少 pillow：pip install pillow")


class ScreenSender:
    """单客户端模型的屏幕推流服务端。"""

    def __init__(self, host="0.0.0.0", port=9701, fps=15, quality=70,
                 pairing_code=None, allow_control=True):
        self.host = host
        self.port = port
        self._fps = fps
        self._quality = quality
        self.pairing_code = pairing_code
        self.allow_control = allow_control
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._client = None            # (sock, send_lock, addr, device)
        self._tls_ctx = None
        self.status_cb = lambda s, d: None

    # ---------- 抓屏与编码 ----------

    def grab_jpeg(self, quality):
        img = ImageGrab.grab()                       # 全屏 RGBA
        img = img.convert("RGB")
        w, h = img.size
        # 长边缩到 1600 以内：4K 屏原始帧太大，手机上看不清还费流量
        if max(w, h) > 1600:
            scale = 1600 / max(w, h)
            img = img.resize((round(w * scale), round(h * scale)), Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue(), img.size[0], img.size[1]

    # ---------- 网络 ----------

    def start(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.settimeout(0.5)
        self._sock.bind((self.host, self.port))
        self._sock.listen(1)
        if self.pairing_code:
            import tls_cert
            paths = tls_cert.get_or_create_cert()
            if paths:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(*paths)
                self._tls_ctx = ctx
        threading.Thread(target=self._accept_loop, name="accept", daemon=True).start()
        threading.Thread(target=self._pump_loop, name="pump", daemon=True).start()
        self.status_cb("listening", "%s:%d" % (self.host, self.port))

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                sock, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self._tls_ctx is not None:
                try:
                    sock = self._tls_ctx.wrap_socket(sock, server_side=True)
                except (ssl.SSLError, OSError):
                    try: sock.close()
                    except OSError: pass
                    continue
            sock.settimeout(15)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self._session, args=(sock, addr),
                             name="client", daemon=True).start()

    def _session(self, sock, addr):
        """单个手机客户端：握手 -> 推流由 pump 线程做 -> 这里收控制消息。"""
        parser = StreamParser()
        send_lock = threading.Lock()
        device = "unknown"
        try:
            # 握手：收 HELLO，回 WELCOME
            deadline = time.time() + 6
            handshaked = False
            while time.time() < deadline and not handshaked:
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    break
                for t, payload in parser.feed(data):
                    if t == T_HELLO:
                        info = json.loads(payload.decode("utf-8"))
                        if self.pairing_code:
                            import tls_cert
                            if not tls_cert.verify_code(info.get("code"), self.pairing_code):
                                with send_lock:
                                    sock.sendall(pack(T_BYE, b"auth failed"))
                                return
                        device = info.get("device", "phone")
                        with send_lock:
                            sock.sendall(pack_json(T_WELCOME, {
                                "server_time": int(time.time() * 1000),
                                "client_time": info.get("ts", 0),
                                "fps": self._fps, "quality": self._quality,
                                "codec": "jpeg",
                            }))
                        handshaked = True
                        break
            if not handshaked:
                return
            self.status_cb("connected", device)
            self._client = (sock, send_lock, addr, device)
            # 收消息循环：CTRL / INPUT / 心跳 / BYE
            while not self._stop.is_set():
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue        # 手机 3s 心跳；15s 静默靠 recv 超时兜底
                if not data:
                    break
                for t, payload in parser.feed(data):
                    if t == T_CTRL:
                        try:
                            c = json.loads(payload.decode("utf-8"))
                        except ValueError:
                            continue
                        if c.get("fps", 0) > 0:
                            self._fps = max(1, min(30, int(c["fps"])))
                        if c.get("quality", 0) > 0:
                            self._quality = max(30, min(95, int(c["quality"])))
                    elif t == T_INPUT:
                        self._do_input(payload)
                    elif t == T_BYE:
                        return
                    # T_HEARTBEAT：无需回应（手机以收帧为准）
        except (ConnectionError, ProtocolError, OSError, json.JSONDecodeError):
            pass
        finally:
            self._client = None
            try:
                sock.close()
            except OSError:
                pass
            self.status_cb("listening", "等待手机连接...")

    def _do_input(self, payload):
        """手机 -> PC 控制注入（pyautogui 可选）。坐标为归一化值。"""
        if not self.allow_control:
            return
        try:
            import pyautogui
        except ImportError:
            return
        try:
            a = json.loads(payload.decode("utf-8"))
            sw, sh = pyautogui.size()
            action = a.get("a")
            if action == "tap":
                pyautogui.click(a.get("x", 0) * sw, a.get("y", 0) * sh)
            elif action == "swipe":
                pyautogui.moveTo(a.get("x1", 0) * sw, a.get("y1", 0) * sh, duration=0.05)
                pyautogui.dragTo(a.get("x2", 0) * sw, a.get("y2", 0) * sh,
                                 duration=(a.get("d", 240) / 1000.0))
        except Exception:
            pass        # 控制失败不影响投屏

    def _pump_loop(self):
        """推流线程：按 fps 抓屏 -> JPEG -> 发给当前客户端。"""
        interval = 1.0
        while not self._stop.is_set():
            interval = 1.0 / self._fps
            start = time.time()
            c = self._client
            if c is None:
                time.sleep(0.2)
                continue
            try:
                jpeg, w, h = self.grab_jpeg(self._quality)
                frame = pack(T_FRAME,
                             struct.pack("!Q", int(time.time() * 1000)) + jpeg)
                with c[1]:
                    c[0].sendall(frame)
            except OSError:
                time.sleep(0.2)
                continue
            except Exception:
                time.sleep(0.2)
                continue
            elapsed = time.time() - start
            if interval > elapsed:
                time.sleep(interval - elapsed)


def main():
    ap = argparse.ArgumentParser(description="ScreenMirror PC 发送端（电脑屏幕 -> 手机）")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=9701, help="监听端口，默认 9701")
    ap.add_argument("--fps", type=int, default=15)
    ap.add_argument("--quality", type=int, default=70)
    ap.add_argument("--no-auth", action="store_true", help="关闭配对码鉴权与 TLS")
    ap.add_argument("--no-control", action="store_true", help="禁用手机反向控制电脑")
    args = ap.parse_args()

    import tls_cert
    code = None if args.no_auth else tls_cert.new_pairing_code()

    sender = ScreenSender(port=args.port, fps=args.fps, quality=args.quality,
                          pairing_code=code, allow_control=not args.no_control)
    sender.status_cb = lambda s, d: print("[状态] %s | %s" % (s, d))
    try:
        sender.start()
    except OSError as e:
        print("[错误] %s" % e)
        sys.exit(1)

    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if info[4][0] not in ips:
                ips.append(info[4][0])
    except OSError:
        pass
    print("手机端「查看电脑」模式下填：%s（端口 %d）" % (ips[0] if ips else "?", args.port))
    if code:
        print("[安全] 配对码 %s（手机端输入；已启用 TLS 加密）" % code)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        sender.stop()
        print("\n已退出")


if __name__ == "__main__":
    import sys
    main()
