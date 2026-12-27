# -*- coding: utf-8 -*-
"""ScreenMirror 电脑端 TCP 服务：连接管理、协议处理、最新帧缓冲、统计。

性能要点（v1.2）：
  - 接受连接后立刻开 TCP_NODELAY：否则鼠标点击的 T_INPUT 小包会被 Nagle 攒着，
    最多等 40ms~200ms 才发出去，"点了没反应"很大一部分来自这里。
  - 接收用 recv_into + 复用缓冲，避免每个 64KB 数据块都新建一个 bytes（30fps 下是每秒几十 MB 垃圾）。
  - 每帧递增 frame_seq 并用条件变量通知显示线程：显示层可以"来一帧画一帧"，
    不必每 30ms 醒来重新解码同一张图。
  - 记录最近 240 帧的延迟分布，OSD 展示 p50 / p95（p95 才是用户真正感知的卡顿）。
"""
import json
import os
import queue
import socket
import ssl
import struct
import sys
import threading
import time
from collections import deque

from protocol import (
    T_AUDIO, T_BYE, T_CLIP, T_CTRL, T_FILE_DATA, T_FILE_META, T_FRAME, T_HELLO,
    T_HEARTBEAT, T_INPUT, T_INPUT_ACK, T_STAT, T_WELCOME,
    FILE_CHUNK_DELAY, FILE_CHUNK_SIZE, MAX_CLIP_SIZE,
    ProtocolError, StreamParser, pack, pack_json, parse_frame, unpack_json,
)
import clipboard as clipboard_api
import h264_decoder

IDLE_TIMEOUT = 10.0          # 超过该时长无任何数据判定掉线（秒）
                             # 心跳的方向是「手机每 3s 发、电脑原样回显」：
                             # 电脑端只需要检测 last_rx，不必主动发包，
                             # 这样链路上始终有数据，双方的 socket 超时都能被喂饱。
HANDSHAKE_TIMEOUT = 6.0      # 连上后必须在此时间内完成握手，否则断开并释放连接位
                             # （浏览器探测、端口扫描会连上却不握手，不设超时会让
                             #  窗口一直显示"已连接，等待画面"，还挡住真正的客户端）
ZOMBIE_TIMEOUT = 5.0         # 旧连接静默超过此时长即视为僵尸，允许新连接抢占
                             # （手机端心跳 3s 一次，5s 无数据基本可以判定已死）
RCVBUF_BYTES = 1 << 20       # 1MB 内核接收缓冲：吸收 60fps 大帧的突发，避免 recv 排队
LATENCY_WINDOW = 240         # 延迟统计窗口（约 4~8 秒的历史）
INPUT_QUEUE_MAX = 64         # 控制指令待发队列上限（每条只有几十字节）
INPUT_QUEUE_TIMEOUT = 0.5    # 发送线程取队列的超时（用于响应 stop）


class ClientSession:
    """一个已连接的手机客户端会话。"""

    def __init__(self, addr):
        self.addr = addr
        self.device = "unknown"
        self.width = 0
        self.height = 0
        self.connected_at = time.time()
        self.last_rx = time.time()
        # 手机端每秒上报的 STAT（编码耗时 / 实际发送帧率 / 丢帧数）
        self.enc_ms = 0.0
        self.send_fps = 0.0
        self.dropped = 0
        self.stat_at = 0.0
        # 写锁：心跳线程 / CTRL 下发 / WELCOME 应答可能并发写同一 socket，
        # 不串行化会导致字节交错成非法帧，手机端解析失败掉线
        self.send_lock = threading.Lock()

    def send(self, data: bytes):
        """线程安全地发送一整条消息。"""
        with self.send_lock:
            self.sock.sendall(data)


class MirrorServer:
    """TCP 服务端。UI/显示层通过回调获取状态与帧。

    回调（均在服务端线程调用，显示层需自行加锁/复制）：
      on_status(status: str, detail: str)   连接状态变化
    显示层通过 get_latest_frame() 轮询获取最新帧 (jpeg, latency_ms, fps)。
    """

    def __init__(self, host="0.0.0.0", port=9700, on_status=None, service_name=None,
                 audio_enabled=True, pairing_code=None):
        self.host = host
        self.port = port
        self.on_status = on_status or (lambda s, d: None)
        # mDNS 服务实例名，默认由主机名生成；测试可用它避免同机多实例重名
        self._service_name = service_name

        self._lock = threading.Lock()
        self._frame_cond = threading.Condition(self._lock)   # 与 _lock 共用同一把锁
        self._latest_frame = None      # (jpeg, latency_ms, fps)
        self._frame_seq = 0            # 单调递增帧号：显示层据此跳过重复解码
        self._lat_hist = deque(maxlen=LATENCY_WINDOW)
        self._last_ack = None          # (动作, 结果, 时刻)：手机回传的手势执行结果
        self._client = None            # ClientSession
        self._stop = threading.Event()
        self._send_fps = 60            # 期望帧率（下发给手机）；60 为最高档
        self._send_quality = 90        # 期望 JPEG 质量；90 为高画质档（上限 95）
        self._sock = None
        self._accept_thread = None
        self._client_thread = None
        self._zc = None                # zeroconf 广播句柄（未装 zeroconf 时为空）
        self._zc_info = None
        self.advertising = False

        # 控制指令队列：鼠标回调（GUI 线程）只入队，由独立线程发出去。
        # 直接在回调里 sendall 的话，一旦网络拥塞导致 socket 写阻塞，
        # 整个预览窗口会跟着卡死（鼠标、键盘、重绘全部停摆）。
        self._input_q = queue.Queue(maxsize=INPUT_QUEUE_MAX)
        self._input_thread = None
        self._ctrl_sent = 0            # 已下发的控制指令数（诊断用）
        self._ctrl_dropped = 0         # 队列满被丢弃的条数（拥塞信号）

        # 双向剪贴板同步
        self._clip_last_out = None     # 最近一次发往手机的文本（防回环）
        self._clip_last_in = None      # 最近一次从手机收到的文本（防回环）
        self._clip_note = None         # (方向描述, 摘要, 时刻)：display 轮询显示
        self._clip_thread = None
        self._file_note = None         # (文件名, 大小, 是否成功, 时刻)
        self._audio_player = None      # AudioPlayer（sounddevice 未装/失败时为 None）
        self._audio_enabled = audio_enabled
        # 配对码鉴权：非 None 时手机必须在 HELLO 里带上相同码值才能投屏
        self.pairing_code = pairing_code
        self._tls_ctx = None
        self._codec = "jpeg"           # 当前协商的编码（jpeg | h264），握手时确定

    # ---------- 对外接口 ----------

    def start(self):
        """监听端口并开始接受连接。端口被占用时抛 OSError。"""
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # 注意：Windows 上 SO_REUSEADDR 允许「抢占」已被监听的端口（Linux 才是安全复用），
        # 因此只在 POSIX 上设置，保证 Windows 下端口被占用时能如实报错。
        if os.name != "nt":
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._sock.bind((self.host, self.port))
        except OSError as e:
            self._sock.close()
            raise OSError(
                "监听 %s:%d 失败（%s）。端口可能被占用，可用 --port 换端口，"
                "或检查防火墙/其他程序占用。" % (self.host, self.port, e)
            ) from e
        self._sock.listen(2)
        self._sock.settimeout(0.5)
        # TLS：证书生成失败时退回明文（老手机端仍可用）
        if self.pairing_code:
            import tls_cert
            paths = tls_cert.get_or_create_cert()
            if paths:
                import ssl
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(*paths)
                self._tls_ctx = ctx
        self._accept_thread = threading.Thread(target=self._accept_loop, name="accept", daemon=True)
        self._accept_thread.start()
        self._input_thread = threading.Thread(target=self._input_loop, name="ctrl-send", daemon=True)
        self._input_thread.start()
        if clipboard_api.available():
            self._clip_thread = threading.Thread(target=self._clip_monitor, name="clip-sync", daemon=True)
            self._clip_thread.start()
        if self._audio_enabled:
            try:
                from audio_player import AudioPlayer
                player = AudioPlayer()
                if player.start():
                    self._audio_player = player
                    self.on_status("listening", "%s:%d (audio on)" % (self._local_ip(), self.port))
                else:
                    print("[提示] 音频设备不可用，已跳过音频播放（仅视频投屏）")
            except ImportError:
                print("[提示] 未安装 sounddevice，已跳过音频播放；pip install sounddevice 启用")
        self.on_status("listening", "%s:%d" % (self._local_ip(), self.port))
        self._start_advertising()

    # ---------- 局域网自动发现（mDNS / DNS-SD，供手机端 NSD 扫描） ----------

    def _start_advertising(self):
        """以 _smirror._tcp 广播自身地址，手机端打开 App 即可在列表里看到本机。

        zeroconf 未安装时自动降级：不报错，手机手动输入 IP 仍可连接。
        """
        try:
            from zeroconf import ServiceInfo, Zeroconf
        except ImportError:
            self.advertising = False
            print("[提示] 未安装 zeroconf，已跳过自动发现（手机端请手动输入 IP）")
            print("       需要自动发现请执行: pip install zeroconf")
            return
        ip = self._local_ip()
        host = socket.gethostname().replace(" ", "-")
        try:
            self._zc = Zeroconf()
            # 服务名默认用主机名；同一台电脑再开一个实例会重名，
            # allow_name_change=True 让 zeroconf 自动追加后缀（如 "(2)"），
            # 否则第二个实例的广播会直接失败、手机扫描不到。
            info = ServiceInfo(
                "_smirror._tcp.local.",
                "%s._smirror._tcp.local." % (self._service_name or ("ScreenMirror on %s" % host)),
                addresses=[socket.inet_aton(ip)],
                port=self.port,
                properties={"device": "pc", "version": "1", "port": str(self.port)},
                server="%s.local." % host,
            )
            self._zc.register_service(info, allow_name_change=True)
            self._zc_info = info
            self.advertising = True
            print("[提示] 已开启自动发现（%s:%d），手机端可直接扫描到本机"
                  % (ip, self.port))
        except Exception as e:  # noqa: BLE001 - 广播失败不影响主功能
            self.advertising = False
            reason = str(e) or e.__class__.__name__
            if e.__class__.__name__ == "NonUniqueNameException":
                reason = "同名服务已在广播，可能有另一个接收端在运行"
            print("[提示] 自动发现开启失败（%s），手机端请手动输入 IP %s" % (reason, ip))
        finally:
            if not self.advertising:
                try:
                    if self._zc is not None:
                        self._zc.close()
                except Exception:
                    pass
                self._zc = None

    def stop(self):
        self._stop.set()
        if self._audio_player is not None:
            self._audio_player.stop()
            self._audio_player = None
        # 撤销 mDNS 广播
        if self._zc is not None:
            try:
                if self._zc_info is not None:
                    self._zc.unregister_service(self._zc_info)
                self._zc.close()
            except Exception:
                pass
            self._zc = None
        with self._lock:
            c = self._client
        if c is not None:
            try:
                c.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        # Linux 上在另一个线程 close() 正在阻塞 accept() 的监听套接字，不会立刻释放端口：
        # 阻塞在 select/poll 里的 accept() 要等超时（0.5s）才返回，期间内核仍占着监听套接字，
        # 紧接着再 start() 会报 EADDRINUSE（Windows 上 close 会立刻打断 accept，所以此前没暴露）。
        # 这里等 accept / 客户端线程真正退出，保证 stop() 返回时端口已经可重新绑定。
        cur = threading.current_thread()
        for t in (self._accept_thread, self._client_thread):
            if t is not None and t is not cur and t.is_alive():
                t.join(timeout=1.5)
        self._accept_thread = None
        self._client_thread = None

    def get_latest_frame(self):
        """显示层轮询取最新帧。返回 (jpeg, latency_ms, fps) 或 None。"""
        with self._lock:
            return self._latest_frame

    def get_frame(self):
        """取最新帧 + 帧号。返回 (jpeg, latency_ms, fps, seq) 或 None。

        带帧号是给显示层去重用的：同一张图连续解码两次纯属浪费，
        30fps 流在 1ms 轮询下会重复解码约 1/3 的帧。
        """
        with self._lock:
            f = self._latest_frame
            return None if f is None else (f[0], f[1], f[2], self._frame_seq)

    @property
    def frame_seq(self):
        return self._frame_seq

    def wait_for_frame(self, seq, timeout=0.5):
        """等到帧号变化（或超时）。返回 True 表示有新帧。"""
        with self._lock:
            if self._frame_seq != seq:
                return True
            self._frame_cond.wait(timeout)
            return self._frame_seq != seq

    def latency_stats(self):
        """最近若干帧的延迟分布，返回 (p50, p95, max)。无样本时全 0。"""
        with self._lock:
            if not self._lat_hist:
                return 0.0, 0.0, 0.0
            xs = sorted(self._lat_hist)
        def pick(p):
            idx = min(len(xs) - 1, int(len(xs) * p))
            return float(xs[idx])
        return pick(0.50), pick(0.95), float(xs[-1])

    def phone_stats(self):
        """手机端自报的链路指标 (编码ms, 发送fps, 丢帧)。未连接/未上报时为 None。"""
        with self._lock:
            c = self._client
        if c is None or c.stat_at == 0.0:
            return None
        return (c.enc_ms, c.send_fps, c.dropped)

    def set_quality(self, quality: int):
        """调整画质（30-95），立即下发 CTRL 给当前连接的手机。"""
        self._send_quality = max(30, min(95, int(quality)))
        self._send_ctrl()

    def set_fps(self, fps: int):
        """调整期望帧率（1-60），立即下发 CTRL。"""
        self._send_fps = max(1, min(60, int(fps)))
        self._send_ctrl()

    # 只读属性：供显示层初始化自己的按键状态、以及 OSD 展示
    @property
    def quality(self):
        return self._send_quality

    @property
    def fps(self):
        return self._send_fps

    def _send_ctrl(self):
        with self._lock:
            c = self._client
        if c is not None:
            try:
                c.send(pack_json(T_CTRL, {"fps": self._send_fps, "quality": self._send_quality}))
            except OSError:
                pass  # 断线由心跳超时/recv 处理

    def send_input(self, obj):
        """下发一条反向控制指令给手机（T_INPUT）。

        obj 形如：
          {"a": "tap",   "x": 0.5, "y": 0.3}
          {"a": "swipe", "x1": .., "y1": .., "x2": .., "y2": .., "d": 240}
          {"a": "key",   "k": "back"}
        坐标为归一化值（0.0~1.0），手机端乘真实分辨率后再注入。
        手机未连接或未开启无障碍服务时静默忽略 —— 控制失败不该中断投屏。

        **非阻塞**：只做序列化 + 入队（微秒级），真正的 socket 写在独立线程里。
        这样鼠标回调永远不会被网络阻塞，点击的响应延迟与投屏帧率互不影响。
        队列满时丢最旧的一条 —— 一个 200ms 前就该执行的点击，现在发出去只会
        在新位置误触，不如直接丢弃。
        """
        with self._lock:
            c = self._client
        if c is None:
            return False
        payload = pack_json(T_INPUT, obj)
        try:
            self._input_q.put_nowait((c, payload))
        except queue.Full:
            try:
                self._input_q.get_nowait()      # 丢最旧
                self._ctrl_dropped += 1
            except queue.Empty:
                pass
            try:
                self._input_q.put_nowait((c, payload))
            except queue.Full:
                return False
        return True

    def input_ack(self):
        """最近一次手势执行回执 (动作, 结果, 电脑时钟时刻)；没有则为 None。

        结果取值：ok 已执行 / cancel 被系统取消 / reject 被拒绝 / error:xxx 异常。
        显示层用它把 OSD 上的"已送达"升级成"真的执行了"。
        """
        with self._lock:
            return self._last_ack

    def _input_loop(self):
        """控制指令发送线程：从队列取，串行写到当前会话。"""
        while not self._stop.is_set():
            try:
                session, payload = self._input_q.get(timeout=INPUT_QUEUE_TIMEOUT)
            except queue.Empty:
                continue
            with self._lock:
                alive = self._client is session
            if not alive:
                continue        # 会话已换人，这条指令作废（不能点到新设备上）
            try:
                session.send(payload)
                self._ctrl_sent += 1
            except OSError:
                pass            # 断线由心跳/recv 统一处理

    @property
    def ctrl_stats(self):
        """(已下发条数, 因拥塞丢弃条数)。用于诊断控制链路是否被卡住。"""
        return self._ctrl_sent, self._ctrl_dropped

    # ---------- 双向剪贴板同步 ----------

    def send_clip_text(self, text: str) -> bool:
        """把 PC 剪贴板文本发给手机（T_CLIP）。由剪贴板监控线程调用。"""
        if not text:
            return False
        data = text.encode("utf-8")
        if len(data) > MAX_CLIP_SIZE:
            return False
        with self._lock:
            c = self._client
        if c is None:
            return False
        try:
            c.send(pack(T_CLIP, data))
        except OSError:
            return False
        self._clip_last_out = text
        self._clip_note = ("电脑 → 手机", text[:40], time.time())
        return True

    def clip_note(self):
        """最近一次剪贴板同步 (方向, 文本摘要, 时刻)；无则为 None。display 轮询显示。"""
        return self._clip_note

    # ---------- 文件传输（电脑 -> 手机） ----------

    def send_file(self, path: str):
        """把本地文件发给手机（T_FILE_META + 分块 T_FILE_DATA）。

        分块发送并逐块限速：文件块与投屏帧共用一条 TCP，若一口气写完，
        60fps 的画面会饿死几秒；5ms/64KB（≈12MB/s）足以快速传完且不卡画面。
        返回 (是否成功, 提示文本)。
        """
        try:
            size = os.path.getsize(path)
        except OSError as e:
            return False, "读不到文件: %s" % e
        if size <= 0:
            return False, "空文件"
        name = os.path.basename(path)
        with self._lock:
            c = self._client
        if c is None:
            return False, "手机未连接"
        try:
            c.send(pack_json(T_FILE_META, {"name": name, "size": size}))
            sent = 0
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(FILE_CHUNK_SIZE)
                    if not chunk:
                        break
                    c.send(pack(T_FILE_DATA, chunk))
                    sent += len(chunk)
                    time.sleep(FILE_CHUNK_DELAY)
            ok = sent == size
            self._file_note = (name, size, ok, time.time())
            return ok, ("%d 字节已发送" % sent if ok else "发送中断")
        except OSError as e:
            self._file_note = (name, size, False, time.time())
            return False, "发送失败: %s" % e

    def file_note(self):
        """最近一次文件传输 (文件名, 大小, 是否成功, 时刻)；无则为 None。"""
        return self._file_note

    def _clip_monitor(self):
        """PC 剪贴板监控线程：序列号变化即把新文本同步到手机。

        Windows 用 GetClipboardSequenceNumber 免读文本探测变化；
        其他平台退化为每秒比较文本。防回环：刚发出去/刚收到的文本不再外发。
        """
        last_seq = clipboard_api.get_seq()
        last_text = clipboard_api.get_text()
        is_win = clipboard_api.get_seq() != -1 and last_seq is not None and sys.platform == "win32"
        while not self._stop.is_set():
            time.sleep(0.6)
            try:
                seq = clipboard_api.get_seq()
                if is_win and seq == last_seq:
                    continue        # Windows：序列号没变，内容必然没变
                text = clipboard_api.get_text()
                last_seq = seq
                if not text or text == last_text:
                    continue
                last_text = text
                if text == self._clip_last_out or text == self._clip_last_in:
                    continue        # 自己刚发/刚收的内容，避免无限回环
                self.send_clip_text(text)
            except Exception:
                continue            # 剪贴板被其他进程占用等瞬时错误，下轮重试

    # ---------- 内部实现 ----------

    @staticmethod
    def local_ips():
        """枚举本机所有 IPv4 地址，按「最可能是手机能连到的」排序。

        为什么不能只用 _local_ip()：装了 VMware / Docker / WSL / 虚拟网卡时，
        默认路由常常落在虚拟网卡上（实测取到过 172.17.x.x），
        用户照抄这个地址永远连不上。这里把候选全部列出来，让用户挑。
        """
        ips = set()
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ips.add(info[4][0])
        except OSError:
            pass
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))      # 不实际发包，仅取默认路由的源地址
            ips.add(s.getsockname()[0])
        except OSError:
            pass
        finally:
            s.close()
        ips = {ip for ip in ips
               if ip != "127.0.0.1" and not ip.startswith("169.254.")}

        def rank(ip):
            """家用/办公网段优先；172.17.x 多为 Docker 网桥，排最后。"""
            if ip.startswith("192.168."):
                return 0
            if ip.startswith("10."):
                return 1
            if ip.startswith("172."):
                try:
                    second = int(ip.split(".")[1])
                except ValueError:
                    return 5
                if 16 <= second <= 31:
                    return 4 if second == 17 else 2
            return 3

        return sorted(ips, key=lambda ip: (rank(ip), ip))

    @staticmethod
    def _local_ip():
        """探测本机局域网 IP（供手机端手动填写）。"""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))  # 不实际发包，仅取路由源地址
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"
        finally:
            s.close()

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                sock, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            # TLS 包装：失败（证书无效/对端不是 TLS）直接断开
            if self._tls_ctx is not None:
                try:
                    sock = self._tls_ctx.wrap_socket(sock, server_side=True)
                except (ssl.SSLError, OSError):
                    try: sock.close()
                    except OSError: pass
                    continue
            with self._lock:
                old = self._client
            if old is not None:
                # 单连接模型：已有客户端在线时拒绝新连接。
                # 但如果旧连接已经静默超过 ZOMBIE_TIMEOUT，它几乎肯定是僵尸会话
                # （手机崩溃/换网/进程被杀，TCP 半开还没被内核回收）。此时若仍然
                # 拒绝，手机重启后最多要等 IDLE_TIMEOUT(10s) 才能连上，表现为
                # "重开 App 半天连不上"。所以让新连接抢占，并踢掉旧会话。
                if time.time() - old.last_rx > ZOMBIE_TIMEOUT:
                    try:
                        old.sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    with self._lock:
                        if self._client is old:
                            self._client = None
                else:
                    try:
                        sock.sendall(pack(T_BYE, b"busy"))
                    except OSError:
                        pass
                    sock.close()
                    continue
            session = ClientSession(addr)
            session.sock = sock
            with self._lock:
                self._client = session
            self._client_thread = threading.Thread(target=self._client_loop, args=(session,), name="client", daemon=True)
            self._client_thread.start()

    def _client_loop(self, session: ClientSession):
        """单个客户端连接的收发处理。"""
        sock = session.sock
        parser = StreamParser()
        # 复用接收缓冲：每个 recv 都新建 bytes 会在 60fps 下制造大量垃圾
        rbuf = bytearray(262144)
        try:
            # 关键：关闭 Nagle。鼠标点击只有几十字节，Nagle 会等 ACK 才发，
            # 在局域网里表现为"点一下要等一会儿手机才动"。
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RCVBUF_BYTES)
            except OSError:
                pass   # 部分系统限制上限，失败不影响功能
            sock.settimeout(0.5)
            self.on_status("connected", "%s:%s" % session.addr)
            first = True
            handshaked = False
            connected_at = time.time()
            frame_count = 0
            fps_window_start = connected_at
            while not self._stop.is_set():
                # 掉线检测：IDLE_TIMEOUT 内无任何数据
                if time.time() - session.last_rx > IDLE_TIMEOUT:
                    raise ConnectionError("heartbeat timeout")
                # 握手超时：连上却不说话的（浏览器/扫描器）尽快释放连接位
                if not handshaked and time.time() - connected_at > HANDSHAKE_TIMEOUT:
                    raise ConnectionError("握手超时（对方未发送投屏握手包）")
                try:
                    n = sock.recv_into(rbuf)
                except socket.timeout:
                    continue
                if not n:
                    raise ConnectionError("peer closed")
                data = memoryview(rbuf)[:n]
                # 识别浏览器/HTTPS 探测，给出人类可读的原因而不是 "bad magic"
                head = data[:5]
                if head[:4] in (b"GET ", b"POST", b"HEAD", b"OPTI") or head[:2] == b"\x16\x03":
                    raise ProtocolError("收到网页/HTTPS 请求，本端口不是 HTTP 服务（手机端请用 App 连接）")
                session.last_rx = time.time()
                for msg_type, payload in parser.feed(data):
                    if msg_type == T_HELLO:
                        info = unpack_json(payload)
                        # 配对码校验：码错/未带码一律拒绝（防同网未授权设备）
                        if self.pairing_code:
                            import tls_cert
                            if not tls_cert.verify_code(info.get("code"), self.pairing_code):
                                try:
                                    session.send(pack(T_BYE, b"auth failed"))
                                except OSError:
                                    pass
                                raise ConnectionError("配对码错误或未输入")
                        handshaked = True
                        session.device = info.get("device", "unknown")
                        session.width = info.get("w", 0)
                        session.height = info.get("h", 0)
                        # WELCOME 回应，实现简单时钟同步（protocol.md 第3节）
                        # 编码协商：手机申请 h264，PC 端 PyAV 可用则接受；
                        # 否则回 jpeg，手机保持 JPEG 路径（老兼容）
                        want_codec = info.get("codec", "jpeg")
                        self._codec = "h264" if (want_codec == "h264" and
                                                 h264_decoder.available()) else "jpeg"
                        reply = {"server_time": int(time.time() * 1000),
                                 "client_time": info.get("ts", 0),
                                 "fps": self._send_fps, "quality": self._send_quality,
                                 "codec": self._codec}
                        session.send(pack_json(T_WELCOME, reply))
                        self.on_status("streaming", "%s (%dx%d)" % (session.device, session.width, session.height))
                    elif msg_type == T_FRAME:
                        ts_ms = struct.unpack("!Q", payload[:8])[0] if len(payload) >= 8 else 0
                        # 延迟：帧时间戳已被手机换算到本机时钟域（握手同步），
                        # 且取的是编码器输出时刻 —— 含采集排队与编码耗时
                        latency = max(0.0, (time.time() * 1000 - ts_ms))
                        frame_count += 1
                        now = time.time()
                        if now - fps_window_start >= 1.0:
                            fps = frame_count / (now - fps_window_start)
                            frame_count = 0
                            fps_window_start = now
                            # 低于 0.5 视为刚重连/采样不足，保留上一次统计避免显示 0.0 fps
                            if fps >= 0.5:
                                with self._lock:
                                    if self._latest_frame:
                                        self._latest_frame = (self._latest_frame[0], self._latest_frame[1], fps)
                        if self._codec == "h264":
                            # H.264 NALU 流：实时解码为 BGR ndarray（PyAV）
                            bgr = h264_decoder.decode(payload[8:])
                            latest = bgr[-1] if bgr else None
                        else:
                            # JPEG 路径（老版手机端 / PyAV 不可用）：保持 bytes，
                            # 显示层用 cv2.imdecode 解码
                            latest = payload[8:] if len(payload) > 8 else None
                        if latest is not None:
                            with self._lock:
                                self._latest_frame = (latest, latency,
                                                      self._latest_frame[2] if self._latest_frame else 0.0)
                                self._lat_hist.append(latency)
                                self._frame_seq += 1
                                self._frame_cond.notify_all()   # 立刻叫醒显示线程
                        first = False
                    elif msg_type == T_STAT:
                        # 手机端每秒自报：编码耗时 / 实际发送帧率 / 丢帧
                        try:
                            st = unpack_json(payload)
                        except (ValueError, UnicodeDecodeError):
                            continue
                        session.enc_ms = float(st.get("enc", 0.0))
                        session.send_fps = float(st.get("fps", 0.0))
                        session.dropped = int(st.get("drop", 0))
                        session.stat_at = time.time()
                    elif msg_type == T_INPUT_ACK:
                        # 手势执行回执：区分"发到手机了"和"手机真的执行了"。
                        # 没有这条消息时（老手机端），OSD 只能显示"已送达"。
                        try:
                            ack = unpack_json(payload)
                        except (ValueError, UnicodeDecodeError):
                            continue
                        with self._lock:
                            self._last_ack = (str(ack.get("a", "?")),
                                              str(ack.get("r", "?")), time.time())
                    elif msg_type == T_CLIP:
                        # 手机 -> 电脑 剪贴板文本：写入本机剪贴板
                        try:
                            text = payload.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                        if clipboard_api.set_text(text):
                            self._clip_last_in = text
                            self._clip_note = ("手机 → 电脑", text[:40], time.time())
                    elif msg_type == T_AUDIO:
                        # 手机 -> 电脑 音频帧（PCM 16bit 单声道 48kHz）
                        if self._audio_player is not None:
                            self._audio_player.feed(payload)
                    elif msg_type == T_HEARTBEAT:
                        # 心跳：回显给对方，双向保活（走会话写锁，避免与 CTRL 交错）
                        try:
                            session.send(pack(T_HEARTBEAT, payload) if payload else pack(T_HEARTBEAT))
                        except OSError:
                            pass
                    elif msg_type == T_BYE:
                        raise ConnectionError("peer said bye")
        except (ConnectionError, ProtocolError, OSError, json.JSONDecodeError) as e:
            reason = str(e) or e.__class__.__name__
            if first:
                self.on_status("listening", "连接中断: %s" % reason)
            else:
                self.on_status("listening", "投屏断开(%s)，等待重连..." % reason)
        finally:
            with self._lock:
                if self._client is session:
                    self._client = None
                    self._latest_frame = None
                    self._lat_hist.clear()
                    # 唤醒等在条件变量上的显示线程，避免它睡满超时才发现没帧了
                    self._frame_cond.notify_all()
            try:
                sock.close()
            except OSError:
                pass
