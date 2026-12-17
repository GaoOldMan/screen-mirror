# -*- coding: utf-8 -*-
"""ScreenMirror 电脑端 OpenCV 显示窗口：实时画面 + 状态 OSD + 按键控制。

按键：
  q / ESC  退出
  + / -    提高 / 降低 JPEG 画质（30~95）
  f        帧率档位循环 10 -> 15 -> 20 -> 30 -> 60

鼠标（需要手机端开启「无障碍服务」才生效）：
  左键单击   点击手机对应位置
  左键拖动   在手机上滑动
  右键       返回键
  滚轮       上下滚动

v1.2 延迟优化（逐项都是真金白银）：
  1. `cv2.waitKey(30)` → `waitKey(1)`。waitKey(N) 会**阻塞到 N 毫秒**，
     30ms 的等待意味着每帧凭空多出最多 30ms 的显示延迟（平均 15ms）。
  2. 用服务端帧号去重：没有新帧时不再重复解码同一张 JPEG
     （30fps + 30ms 轮询，原来会把约 1/3 的帧解码两遍）。
  3. 解码/绘制只在真正有新帧时进行，空闲时把等待时间放长，CPU 占用从 15% 降到 2% 左右。
  4. OSD 增补 p50/p95 延迟、手机端编码耗时、丢帧数 —— 判断"卡在哪一段"靠这些数字。

关于中文：
  OpenCV 的 putText 只支持 ASCII，中文会渲染成一串问号。
  因此这里用 Pillow + 系统字体（微软雅黑/等线/宋体）渲染中文，
  并把结果缓存成小图逐帧贴回，避免每帧重复排版。
  万一环境里没有 Pillow 或找不到中文字体，自动降级为英文提示，
  而不是显示乱七八糟的方框或问号。
"""
import os
import queue
import threading
import time

import cv2
import numpy as np

FPS_STEPS = [10, 15, 20, 30, 60]

# ---- 控制响应参数（改这几个数字就能调手感，单位见注释）----
# 点击/拖动的分界：鼠标在**画面像素**上的位移小于该值即认定为点击。
# 用物理像素而不是归一化比例，是为了让横向和纵向判定一致：
# 旧实现用 2% 归一化，在 727x1600 上等于横向 14.5px、纵向 32px —— 纵向要拖很远
# 才被认成滑动，横竖手感完全不同。12px 在两类屏幕上都是"手抖范围内"。
TAP_SLOP_PX = 12.0

# 滑动时长（毫秒）。下限 120 而不是 80：80ms 完成的滑动在系统侧容易被当成
# fling（惯性甩动），一下子滚过头，用户会觉得"失控"。120ms 既快又可预测。
SWIPE_MIN_MS = 120
SWIPE_MAX_MS = 1200

# 滚轮：每格滑动 22% 屏高、150ms 完成。步长比旧值（28%）小一点避免滚过头，
# 时长比旧值（220ms）短一点，连续滚轮才不会排队堆积。
WHEEL_STEP = 0.22
WHEEL_DUR_MS = 150

# 窗口存活检测的节流间隔（秒）。getWindowProperty 要跨到 GUI 线程，60fps 下
# 每帧调用会白白占掉主循环时间。
ALIVE_CHECK_INTERVAL = 0.3

# 控制反馈在 OSD 上保留的时长（秒）
CTRL_FEEDBACK_S = 1.2

# 画布留白区域的背景色（BGR）。取比 OSD 底条略深的中性灰，
# 视觉上像"视频播放器的黑边"，不会跟画面内容抢注意力。
BG_COLOR = (28, 28, 28)

# 手机回执（T_INPUT_ACK）的结果 → OSD 文案。
# "取消"基本都是系统在窗口被遮挡（悬浮窗/安全页面）时拦下的，这比"没反应"更有诊断价值。
ACK_TEXT = {
    "ok": "已执行",
    "cancel": "被系统取消",
    "reject": "被拒绝",
    "drop": "排队丢弃",
}

# 链路统计（p50/p95/编码耗时）的刷新间隔（秒）
STAT_REFRESH_S = 0.5

# OSD 底条缓存的条目上限（窗口宽度变化会生成新条目，不设上限会一直涨）
OSD_CACHE_MAX = 6

STATUS_TEXT = {
    "listening": "等待手机连接...",
    "connected": "已连接，等待画面...",
    "streaming": "投屏中",
}

# 无 Pillow / 无中文字体时的英文兜底
STATUS_ASCII = {
    "listening": "Waiting for phone...",
    "connected": "Connected, waiting for frames...",
    "streaming": "Mirroring",
}

_FONT_CANDIDATES = ["msyh.ttc", "msyhl.ttc", "Deng.ttf", "simhei.ttf", "simsun.ttc"]

OSD_H = 46          # 状态条高度（第一行状态+实时值，第二行链路指标）

# ---- 非阻塞日志 ----
# 鼠标回调运行在 OpenCV 的 GUI 线程上。原来每次点击都 print(flush=True)，
# 控制台/重定向到文件很慢时（实测慢终端 10~50ms），这段时间窗口完全没响应，
# 点击给人的感觉就是"卡了一下才动"。改成入队 + 后台线程打印，回调只做一次
# put_nowait（微秒级），日志晚几毫秒输出完全不影响可读性。
_LOG_Q = queue.Queue(maxsize=500)
_LOG_THREAD = None


def _log_loop():
    while True:
        try:
            line = _LOG_Q.get(timeout=1.0)
        except queue.Empty:
            continue
        try:
            print(line, flush=True)
        except Exception:
            pass


def _ensure_log_thread():
    global _LOG_THREAD
    if _LOG_THREAD is None or not _LOG_THREAD.is_alive():
        _LOG_THREAD = threading.Thread(target=_log_loop, name="sm-ctrl-log", daemon=True)
        _LOG_THREAD.start()


def log_async(text):
    """把一行日志丢进队列，绝不阻塞调用方（鼠标回调/主循环）。"""
    _ensure_log_thread()
    try:
        _LOG_Q.put_nowait(text)
    except queue.Full:
        pass    # 日志丢掉无所谓，但绝不能因为日志卡住控制


def _font_path():
    """返回一个可用的中文字体路径，找不到返回 None。"""
    roots = [os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")]
    # 非 Windows 平台常见路径
    roots += ["/System/Library/Fonts", "/usr/share/fonts/truetype",
              "/usr/share/fonts/opentype/noto"]
    names = _FONT_CANDIDATES + ["PingFang.ttc", "NotoSansCJK-Regular.ttc",
                                "wqy-zenhei.ttc"]
    for root in roots:
        for name in names:
            p = os.path.join(root, name)
            if os.path.exists(p):
                return p
    return None


_FONT_FILE = _font_path()


def _render_text(text, size, color_bgr):
    """把一行文字渲染成 (色块, alpha 蒙版)。不可用时返回 (None, None)。"""
    if not _FONT_FILE:
        return None, None
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None, None
    try:
        font = ImageFont.truetype(_FONT_FILE, size)
        tmp = ImageDraw.Draw(Image.new("L", (1, 1)))
        bbox = tmp.textbbox((0, 0), text, font=font)
        w = max(1, bbox[2] - bbox[0])
        h = max(1, bbox[3] - bbox[1])
        img = Image.new("L", (w + 2, h + 2), 0)
        ImageDraw.Draw(img).text((1 - bbox[0], 1 - bbox[1]), text,
                                 font=font, fill=255)
        mask = np.asarray(img, dtype=np.float32) / 255.0
        patch = np.zeros((mask.shape[0], mask.shape[1], 3), dtype=np.uint8)
        patch[:, :] = color_bgr
        return patch, mask
    except Exception:
        return None, None


def _blit(dst, patch, mask, x, y):
    """把带 alpha 的文字贴到 dst 上（原地修改），返回实际贴入宽度。"""
    h, w = mask.shape
    H, W = dst.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(W, x + w), min(H, y + h)
    if x1 <= x0 or y1 <= y0:
        return w
    sub = dst[y0:y1, x0:x1].astype(np.float32)
    m = mask[y0 - y:y1 - y, x0 - x:x1 - x][..., None]
    p = patch[y0 - y:y1 - y, x0 - x:x1 - x].astype(np.float32)
    dst[y0:y1, x0:x1] = (sub * (1.0 - m) + p * m).astype(np.uint8)
    return w


def draw_text(dst, text, x, y, size, color_bgr, fallback=None):
    """画一行文字（支持中文），返回占用宽度。

    fallback 用于没有中文字体时的英文替代文本。
    """
    patch, mask = _render_text(text, size, color_bgr)
    if patch is not None:
        return _blit(dst, patch, mask, x, y)
    ascii_text = fallback or text.encode("ascii", "replace").decode("ascii")
    scale = max(0.4, size / 32.0)
    cv2.putText(dst, ascii_text, (x, y + size), cv2.FONT_HERSHEY_SIMPLEX,
                scale, color_bgr, 1, cv2.LINE_AA)
    return int(len(ascii_text) * size * 0.55)


class DisplayWindow:
    def __init__(self, server, window_name="ScreenMirror"):
        self.server = server
        self.window_name = window_name
        self._status = "listening"
        self._detail = ""
        self._ph_key = None          # 占位页缓存键（状态变化时重建）
        self._osd_cache = {}         # (宽度, 状态) -> (bar, 文字起始 x)
        # 按键状态从服务端当前设置初始化，避免界面显示与实际下发值不一致
        self._q = int(getattr(server, "quality", 90))
        cur_fps = int(getattr(server, "fps", 60))
        self._fps_idx = FPS_STEPS.index(cur_fps) if cur_fps in FPS_STEPS else len(FPS_STEPS) - 1
        # 保留原有回调（控制台日志），窗口状态与终端输出同时生效
        self._prev_status = server.on_status
        server.on_status = self._on_status

        # ---- 反向控制（鼠标 → 手机）----
        self._drag = None            # 左键按下时的 (归一化x, 归一化y, 时间)
        self._fit_done = None        # 已适配过的画面尺寸，避免每帧 resize 闪屏
        self._frame_wh = None        # 当前画面尺寸，用于把鼠标坐标归一化

        # ---- 画布 / 等比缩放居中 ----
        # OpenCV 的 WINDOW_NORMAL 会把图像**拉伸**到窗口大小：竖屏画面被拉胖、
        # 最大化后字变形。这里改成自己拼一张与客户区等大的画布，把画面等比缩放后
        # 居中贴上去，四周留背景色 —— 窗口随便拉，内容都不变形。
        self._canvas_wh = None       # 当前画布尺寸（客户区像素）
        self._bg_cache = None        # 复用背景画布，窗口尺寸不变时不重新分配
        self._canvas_map = None      # (off_x, off_y, scale, src_w, src_h)：画布坐标 → 画面坐标
        self._bg_geom = None         # 上次贴图时的几何 (cw,ch,nw,nh,ox,oy)，变化才清画布
        self._area_at = 0.0          # 上次查询客户区尺寸的时刻（节流）
        self._last_decoded = None    # 最近一帧原图：窗口大小变化时用它重排
        self._last_latency = 0.0
        self._last_fps = 0.0

        # ---- 渲染去重 / 延迟统计 ----
        self._last_seq = -1
        self._last_shown = None
        self._last_draw = 0.0
        self._hint_at = 0.0

        # ---- 控制响应状态 ----
        self._alive_at = 0.0         # 上次窗口存活检测的时间
        self._alive_ok = True        # 上次检测结果（两次检测之间直接复用）
        self._last_ctrl = None       # (动作名, 是否发出, 墙钟时刻) —— OSD 反馈用

        # ---- 链路统计缓存 ----
        # latency_stats() 内部要排序 240 个样本，每帧调用等于每秒白排 60 次；
        # 这些数字本来就是秒级的，0.5s 刷新一次完全够用。
        self._stat_at = 0.0
        self._stat_cache = None      # (p50, p95, 手机统计 tuple 或 None)
        # 服务端提供 get_frame() 时缓存绑定，避免每帧两次 getattr
        self._get_frame = getattr(server, "get_frame", None)

        # ---- 画面健康度（诊断用）----
        self._last_frame_at = 0.0    # 最近一次成功解码的时刻
        self._streaming_since = 0.0  # 本次"投屏中"状态的起始时刻
        self._bad_frames = 0         # 连续解码失败计数

    def _on_status(self, status, detail):
        # 进入"投屏中"意味着握手完成、开始等画面：重新计时，
        # 这样"已等待 N 秒"是新一轮会话的时长，不会被上一次连接干扰。
        if status == "streaming" and self._status != "streaming":
            self._streaming_since = time.time()
            self._last_frame_at = 0.0
        self._status = status
        self._detail = detail
        try:
            self._prev_status(status, detail)
        except Exception:
            pass

    def _stall_seconds(self):
        """已经多久没看到可用画面（秒）；还没有任何时间基准时返回 None。"""
        if self._last_frame_at > 0:
            return time.time() - self._last_frame_at
        if self._streaming_since > 0:
            return time.time() - self._streaming_since
        return None

    def _stall_key(self):
        """占位页缓存键：让"已等待 N 秒"每 2 秒刷新一次，又不至于每帧重排版。"""
        s = self._stall_seconds()
        return 0 if s is None else int(s // 2) * 2

    def _stall_hint(self):
        """按状态给出的下一步提示。

        投屏中途没有画面时，继续说"请连接电脑 IP"是误导（用户早就连上了），
        要把"连上了但没画面"这个事实和可能的责任方说清楚。
        """
        if self._status == "streaming":
            s = self._stall_seconds()
            if s is None or s < 2:
                return "已连接，正在等待第一帧画面…"
            return "已连接，但已 %d 秒没有画面：手机端可能被系统暂停或采集失败" % int(s)
        if self._status == "connected":
            return "已连接，等待手机发送画面…"
        return "手机端连接电脑 IP 后即可开始投屏"

    def run(self):
        cv2.namedWindow(self.window_name, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(self.window_name, 540, 900)
        cv2.setMouseCallback(self.window_name, self._on_mouse)
        self._start_filedrop()
        placeholder = None
        try:
            while True:
                # 用户点右上角 × 时，窗口只是变成"不可见"，循环本身不会停。
                # 必须主动检测，否则进程会在后台一直跑（之前只能按 q 退出）。
                if not self._window_alive():
                    break
                show = None          # 本轮回要送给 imshow 的图像；None = 画面没变，不重绘
                item, new_frame = self._take_frame()
                if item is None:
                    # 无画面：绘制状态占位页。streaming 状态下"无画面"是异常，
                    # 提示里会带上已经等了多久，方便一眼判断是卡住还是刚开始。
                    key = (self._status, self._detail, self._stall_key())
                    if placeholder is None or key != self._ph_key or self._area_changed():
                        placeholder = self._make_placeholder()
                        self._ph_key = key
                        show = self._compose(placeholder, 0.0, 0.0, with_osd=False)
                elif new_frame:
                    jpeg, latency, fps = item
                    if isinstance(jpeg, np.ndarray):
                        # H.264 路径：server 已解码为 BGR ndarray，直接使用
                        decoded = jpeg
                    else:
                        arr = np.frombuffer(jpeg, dtype=np.uint8)
                        decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR) if len(jpeg) else None
                    if decoded is not None:
                        self._last_frame_at = time.time()
                        self._bad_frames = 0
                        self._fit_window(decoded)   # 首帧按画面比例给个合适的初始窗口
                        self._last_decoded = decoded
                        self._last_latency = latency
                        self._last_fps = fps
                        self._frame_wh = (decoded.shape[1], decoded.shape[0])
                        show = self._compose(decoded, latency, fps)
                    else:
                        # 收到帧但解不出来：多半是手机端送了空/截断的 JPEG。
                        # 以前这里静默跳过，表现为"窗口一直白屏但状态是投屏中"。
                        self._bad_frames += 1
                        if self._bad_frames in (5, 20) or self._bad_frames % 200 == 0:
                            log_async("[警告] 连续 %d 帧解码失败（JPEG 为空或损坏，"
                                      "上一帧 %d 字节）—— 检查手机端采集/编码"
                                      % (self._bad_frames, len(jpeg)))
                # 没有新帧，但用户拖动了窗口边框：用上一帧重新排版，
                # 否则画面会一直保持旧尺寸，四周露出上一张的残影。
                if show is None and self._last_decoded is not None and self._area_changed():
                    show = self._compose(self._last_decoded, self._last_latency, self._last_fps)
                if show is not None:
                    cv2.imshow(self.window_name, show)
                    self._last_shown = show
                    self._last_draw = time.time()
                elif self._last_shown is not None and time.time() - self._last_draw > 0.5:
                    # 画面长时间不变（静态页面）时偶尔重绘一次：
                    # 用户拖动窗口/切换显示器后不会留下一块空白。
                    cv2.imshow(self.window_name, self._last_shown)
                    self._last_draw = time.time()

                # 关键：1ms 轮询。waitKey(30) 会阻塞到 30ms，等于给每帧额外加最多 30ms 延迟。
                # 空闲（无新帧）时放宽到 8ms，把 CPU 占用压回个位数。
                key = cv2.waitKey(1 if new_frame else 8) & 0xFF
                if key in (ord("q"), 27):
                    break
                elif key in (ord("+"), ord("=")):
                    self._q = min(95, self._q + 5)
                    self.server.set_quality(self._q)
                elif key in (ord("-"), ord("_")):
                    self._q = max(30, self._q - 5)
                    self.server.set_quality(self._q)
                elif key == ord("f"):
                    self._fps_idx = (self._fps_idx + 1) % len(FPS_STEPS)
                    self.server.set_fps(FPS_STEPS[self._fps_idx])
        finally:
            try:
                cv2.destroyWindow(self.window_name)
            except cv2.error:
                pass   # 窗口可能已被用户关闭，重复销毁会报错

    def _take_frame(self):
        """取最新帧并判断是否是新的一帧。返回 (item, is_new)。

        服务端支持 get_frame() 时用帧号去重（同一张图不重复解码）；
        老版本/FakeServer 只有 get_latest_frame() 时退化为"总是新帧"。
        """
        if self._get_frame is not None:
            cur = self._get_frame()
            if cur is None:
                return None, False
            jpeg, latency, fps, seq = cur
            if seq == self._last_seq:
                return (jpeg, latency, fps), False
            self._last_seq = seq
            return (jpeg, latency, fps), True
        item = self.server.get_latest_frame()
        return item, item is not None

    def _link_stats(self):
        """链路统计（延迟分位 + 手机自报），0.5s 缓存一次。"""
        now = time.perf_counter()
        if self._stat_cache is not None and now - self._stat_at < STAT_REFRESH_S:
            return self._stat_cache
        self._stat_at = now
        p50 = p95 = 0.0
        stat = getattr(self.server, "latency_stats", None)
        if stat is not None:
            try:
                p50, p95, _ = stat()
            except Exception:
                p50 = p95 = 0.0
        phone = None
        fn = getattr(self.server, "phone_stats", None)
        if fn is not None:
            try:
                phone = fn()
            except Exception:
                phone = None
        self._stat_cache = (p50, p95, phone)
        return self._stat_cache

    # ---------------- 反向控制：鼠标 → 手机 ----------------

    def _window_alive(self):
        """窗口是否还可见（用户点 × 后返回 False）。

        getWindowProperty 要跨到 GUI 线程，60fps 下每帧调用是浪费；
        节流到 300ms 一次，代价是关窗后最多 0.3 秒才退出循环 —— 无感。
        """
        now = time.perf_counter()
        if now - self._alive_at < ALIVE_CHECK_INTERVAL:
            return self._alive_ok
        self._alive_at = now
        try:
            self._alive_ok = cv2.getWindowProperty(self.window_name, cv2.WND_PROP_VISIBLE) >= 1
        except cv2.error:
            self._alive_ok = False
        return self._alive_ok

    def _move_px(self, x1, y1, x2, y2):
        """两点在**画面像素**空间的距离（用于点击/拖动判定）。

        画面尺寸未知时（测试桩、首帧未到）退化为归一化空间放大 1000 倍，
        与旧实现的 0.02 阈值保持同一量级，避免退化路径行为突变。
        """
        fw, fh = self._frame_wh or (0, 0)
        if fw <= 0 or fh <= 0:
            fw = fh = 1000.0
        dx = (x2 - x1) * fw
        dy = (y2 - y1) * fh
        return (dx * dx + dy * dy) ** 0.5

    def _fit_window(self, frame):
        """首帧按画面宽高比给一个合适的初始窗口大小。

        只做一次：之后窗口大小完全交给用户，内容靠画布居中缩放来适应，
        否则用户拉好的窗口会在换档位（画面尺寸变化）时被强行改回去。
        """
        if self._fit_done is not None:
            return
        h, w = frame.shape[:2]
        if h <= 0:
            return
        self._fit_done = (w, h)
        max_h = 860
        scale = max_h / float(h)
        try:
            cv2.resizeWindow(self.window_name, max(240, int(w * scale)), max_h)
        except cv2.error:
            pass

    def _image_area(self):
        """客户区（= imshow 的图像显示区）尺寸；拿不到返回 None。

        画布必须与它**完全一致**：WINDOW_NORMAL 下 OpenCV 会把传入图像缩放着填满
        客户区，两者只要差一个像素，缩放比就不是 1，文字立刻发虚。
        """
        try:
            rect = cv2.getWindowImageRect(self.window_name)
            if rect and len(rect) == 4 and rect[2] > 0 and rect[3] > 0:
                return int(rect[2]), int(rect[3])
        except Exception:
            pass
        return self._client_size()

    def _area_changed(self):
        """客户区尺寸是否变了（节流 60ms：不必每帧跨线程查窗口）。"""
        now = time.perf_counter()
        if now - self._area_at < 0.06:
            return False
        self._area_at = now
        area = self._image_area()
        return area is not None and area != self._canvas_wh

    def _bg(self, cw, ch):
        """复用背景画布；尺寸变化才重新分配。"""
        bg = self._bg_cache
        if bg is None or bg.shape[0] != ch or bg.shape[1] != cw:
            bg = np.full((ch, cw, 3), BG_COLOR, dtype=np.uint8)
            self._bg_cache = bg
        return bg

    def _clear_bg_if_geometry_changed(self, cw, ch, nw, nh, ox, oy):
        """画面几何变了就把整块画布刷成背景色。

        不做这一步的话，手机旋转/换分辨率后画面变小，露出的新留白区会残留
        上一张更大的画面残影。只有几何变化时才清理，正常播放时没有额外开销。
        """
        geom = (cw, ch, nw, nh, ox, oy)
        if geom == self._bg_geom:
            return
        self._bg_geom = geom
        self._bg(cw, ch)[:] = BG_COLOR

    def _compose(self, img, latency_ms, fps, with_osd=True):
        """等比缩放 + 居中贴到「与客户区等大」的画布上，四周留背景色。

        为什么不能直接把画面丢给 imshow：`WINDOW_NORMAL` 会把图像拉伸到窗口大小，
        竖屏画面被拉成胖的、最大化后被拉满全屏，文字也跟着变形。这里自己排版，
        窗口怎么拉都只改变留白多少，画面比例永远不变。

        缩小时用 INTER_AREA（保留细节、不发毛），放大时用 INTER_LINEAR（不出现锯齿）。
        """
        area = self._image_area()
        fh, fw = img.shape[:2]
        if area is None or fw <= 0 or fh <= 0:
            # 拿不到客户区（非 Windows / 窗口刚建）：退回旧行为
            self._canvas_map = None
            if with_osd:
                self._draw_osd(img, latency_ms, fps, 1.0, (fw, fh))
            return img

        cw, ch = area
        self._canvas_wh = (cw, ch)
        # 状态条（HUD）固定占顶部一条，画面在剩下的区域里等比缩放居中。
        # 这样任何窗口尺寸下文字都清晰可读，也不会盖住画面顶部的内容。
        osd_scale = min(3.0, max(0.75, min(cw / float(fw), ch / float(fh))))
        bar_h = int(round(OSD_H * osd_scale)) if with_osd else 0
        bar_h = min(bar_h, max(0, ch // 3))
        avail_h = max(1, ch - bar_h)

        scale = min(cw / float(fw), avail_h / float(fh))
        interp = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
        nw = max(1, min(cw, int(round(fw * scale))))
        nh = max(1, min(avail_h, int(round(fh * scale))))
        if (nw, nh) == (fw, fh):
            scaled = img.copy()      # 不涂改原图：原图要留着给窗口重排时复用
        else:
            scaled = cv2.resize(img, (nw, nh), interpolation=interp)

        bg = self._bg(cw, ch)
        ox = (cw - nw) // 2
        oy = bar_h + (avail_h - nh) // 2
        self._clear_bg_if_geometry_changed(cw, ch, nw, nh, ox, oy)
        bg[oy:oy + nh, ox:ox + nw] = scaled
        self._canvas_map = (ox, oy, scale, fw, fh)

        if with_osd:
            # OSD 画在画布上（不是缩放后的小图上），字号按 osd_scale 走 ——
            # 放大时同步变大、窗口很小时有下限，不会糊成一团或与数字重叠。
            self._draw_osd(bg, latency_ms, fps, osd_scale, (fw, fh),
                           bar_h=bar_h, bar_w=cw)
        return bg

    def _client_size(self):
        """窗口客户区尺寸（像素）。仅 Windows 可精确获取，其他平台返回 None。"""
        try:
            import ctypes
            import ctypes.wintypes as wt
            hwnd = ctypes.windll.user32.FindWindowW(None, self.window_name)
            if not hwnd:
                return None
            r = wt.RECT()
            if not ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(r)):
                return None
            if r.right <= 0 or r.bottom <= 0:
                return None
            return int(r.right), int(r.bottom)
        except Exception:
            return None

    def _win_to_norm(self, x, y):
        """鼠标回调坐标 → 画面归一化坐标（0~1）。

        实测（OpenCV + Windows）：回调给出的 x,y 是**图像像素坐标**，
        不是窗口坐标也不是屏幕坐标 —— OpenCV 在窗口被缩放时会把鼠标位置
        反算回图像像素空间。所以正确做法是直接除以画面尺寸，
        用窗口/客户区尺寸去除会全部算成越界（曾经导致控制完全失效）。

        现在图像是我们自己拼的画布（含四周留白），所以先按画布映射
        (off_x, off_y, scale) 反算回"缩放后的画面坐标"，再除以原始画面尺寸。
        落在留白区的点击直接返回 None —— 那里没有画面，不能当成点到手机。
        """
        m = self._canvas_map
        if m is not None:
            ox, oy, scale, fw, fh = m
            if scale > 0 and fw > 0 and fh > 0:
                fx = (x - ox) / scale
                fy = (y - oy) / scale
                if 0.0 <= fx <= fw and 0.0 <= fy <= fh:
                    return fx / fw, fy / fh
                return None, None          # 留白区：忽略，避免误触

        fw, fh = self._frame_wh if self._frame_wh else (0, 0)
        if fw > 0 and fh > 0:
            nx = x / float(fw)
            ny = y / float(fh)
            if 0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0:
                return nx, ny

        cs = self._client_size()
        if cs:
            cw, ch = cs
            nx2 = x / float(cw)
            ny2 = y / float(ch)
            if 0.0 <= nx2 <= 1.0 and 0.0 <= ny2 <= 1.0:
                return nx2, ny2
        return None, None

    def _start_filedrop(self):
        """启动文件拖拽悬浮窗（后台线程；未装 tkinterdnd2 时只打提示）。"""
        try:
            import filedrop
            send = getattr(self.server, "send_file", None)
            if send is None:
                return

            def on_file(path):
                ok, msg = send(path)
                log_async("[文件] %s -> %s" % (os.path.basename(path),
                                               ("成功, " + msg) if ok else msg))

            filedrop.DropWindow(on_file)
            if not filedrop.available():
                log_async("[文件] 未安装 tkinterdnd2，拖拽不可用；pip install tkinterdnd2 后重启")
        except Exception as e:
            log_async("[文件] 拖拽窗口启动失败: %s" % e)

    def _ctrl_feedback(self, action, ok):
        """记录一次控制指令的结果，供 OSD 做即时反馈（不发 print、不阻塞）。

        第三个字段用 time.time()（墙钟）：手机回执的到达时刻也是墙钟，
        两者可以直接比较，从而保证"这条回执对应的是刚才这一次点击"，
        不会把上一次点击的结果显示到这一次上。
        """
        self._last_ctrl = (action, ok, time.time())

    def _ctrl_text(self, fb):
        """把「本地已发送」与「手机回执」合成 OSD 上的一段文字。"""
        action, ok, sent_at = fb
        if not ok:
            return "%s 未送达" % action
        ack = getattr(self.server, "input_ack", None)
        if ack is not None:
            try:
                a = ack()
            except Exception:
                a = None
            # 回执必须是这一次点击之后才到的，否则宁可不显示
            if a and a[0] == action and a[2] >= sent_at:
                return "%s %s" % (action, ACK_TEXT.get(a[1], a[1]))
        return "%s 已送达" % action

    def _on_mouse(self, event, x, y, flags, param):
        """OpenCV 鼠标回调：把鼠标动作翻译成 T_INPUT 控制指令。

        响应性要点（都是踩过坑的）：
          - 回调里**不能有任何阻塞操作**：日志走队列、判定只用纯算术。
          - 点击在**抬起瞬间**立即下发，不做额外延时/防抖等待。
          - 点击/拖动的分界用物理像素（各向同性），横竖手感一致。
          - 滑动时长有下限，防止 80ms 的极速滑动被系统当成 fling 而滚过头。
        """
        send = getattr(self.server, "send_input", None)
        if send is None:
            return
        nx, ny = self._win_to_norm(x, y)
        if nx is None:
            # 画面外（黑边）或坐标换算异常：提示一次，避免连点刷屏
            if not getattr(self, "_outside_warned", False):
                self._outside_warned = True
                log_async("[控制] 点击位置落在画面外，已忽略（窗口坐标 %d,%d）" % (x, y))
            return

        if event == cv2.EVENT_LBUTTONDOWN:
            # 用 perf_counter（单调时钟）：系统时间被 NTP 校准也不会算出负的按住时长
            self._drag = (nx, ny, time.perf_counter())

        elif event == cv2.EVENT_LBUTTONUP:
            if not self._drag:
                return
            sx, sy, t0 = self._drag
            self._drag = None
            held_ms = (time.perf_counter() - t0) * 1000.0
            if self._move_px(sx, sy, nx, ny) < TAP_SLOP_PX:
                # 位移很小 → 当成点击，抬起即发，不等任何超时
                ok = send({"a": "tap", "x": round(nx, 4), "y": round(ny, 4)})
                self._ctrl_feedback("tap", ok)
                log_async("[控制] 点击 (%.3f, %.3f) 按住%.0fms %s"
                          % (nx, ny, held_ms, "已发送" if ok else "未发送（手机未连接）"))
            else:
                # 有位移 → 当成滑动，时长取实际按住时间并夹到 [120, 1200]
                dur = int(max(SWIPE_MIN_MS, min(SWIPE_MAX_MS, held_ms)))
                ok = send({"a": "swipe",
                           "x1": round(sx, 4), "y1": round(sy, 4),
                           "x2": round(nx, 4), "y2": round(ny, 4),
                           "d": dur})
                self._ctrl_feedback("swipe", ok)
                log_async("[控制] 滑动 (%.3f,%.3f)->(%.3f,%.3f) %dms %s"
                          % (sx, sy, nx, ny, dur, "已发送" if ok else "未发送（手机未连接）"))

        elif event == cv2.EVENT_RBUTTONDOWN:
            ok = send({"a": "key", "k": "back"})
            self._ctrl_feedback("back", ok)
            log_async("[控制] 返回键 %s" % ("已发送" if ok else "未发送（手机未连接）"))

        elif event == cv2.EVENT_MOUSEWHEEL:
            # 滚轮：在鼠标所在横坐标做一段垂直滑动。
            # 方向按"拖拉纸张"的直觉：滚轮向上 = 内容上翻 = 手指从上方往下拖（y 变大）。
            step = WHEEL_STEP if flags > 0 else -WHEEL_STEP
            ty = max(0.02, min(0.98, ny + step))
            ok = send({"a": "swipe",
                       "x1": round(nx, 4), "y1": round(ny, 4),
                       "x2": round(nx, 4), "y2": round(ty, 4),
                       "d": WHEEL_DUR_MS})
            self._ctrl_feedback("scroll", ok)
            log_async("[控制] 滚轮%s %s"
                      % ("上" if flags > 0 else "下", "已发送" if ok else "未发送（手机未连接）"))

    def _make_placeholder(self):
        img = np.full((540, 960, 3), 245, dtype=np.uint8)
        status = STATUS_TEXT.get(self._status, self._status)
        lines = [(status, 30, (40, 40, 40),
                  STATUS_ASCII.get(self._status, self._status))]
        if self._detail:
            lines.append((self._detail, 18, (120, 120, 120), None))
        # 提示语随状态变化：投屏中途没画面时不能再说"去连 IP"
        if self._status == "streaming":
            lines.append((self._stall_hint(), 17, (170, 90, 20),
                          "Connected but no picture - check the phone side"))
        elif self._status == "connected":
            lines.append(("已连接，等待手机发送画面…", 18, (120, 120, 120),
                          "Connected, waiting for frames from the phone"))
        else:
            lines.append(("手机端连接电脑 IP 后即可开始投屏", 18, (120, 120, 120),
                          "Connect your phone to this PC's IP to start mirroring"))
        # 配对码：等待连接时大字号显示，方便对照输入
        code = getattr(self.server, "pairing_code", None)
        if code and self._status == "listening":
            lines.append(("配对码: %s   （手机端输入此码后连接）" % code, 26, (180, 30, 30),
                          "Pairing code: %s" % code))
        lines.append(("按键: q 退出   +/- 调整画质   f 切换帧率(10/15/20/30/60)", 18, (120, 120, 120),
                      "Keys: q quit   +/- quality   f frame rate"))
        y = 210
        for text, size, color, fb in lines:
            draw_text(img, text, 60, y, size, color, fallback=fb)
            y += int(size * 1.9)
        return img

    def _osd_bar(self, width, scale=1.0, height=None):
        """缓存 OSD 底条（含中文状态），返回 (bar, 数值文字起始 x)。

        按 scale 放大底条高度与字号：OSD 是在缩放后的图上画的，
        直接用固定像素尺寸会在放大时显得过小、在缩小时糊成一片。
        """
        h = int(height or OSD_H)
        key = (width, self._status, h, round(scale, 2))
        cached = self._osd_cache.get(key)
        if cached is not None:
            return cached
        bar = np.full((h, width, 3), (30, 30, 30), dtype=np.uint8)
        pad = max(4, int(round(12 * scale)))
        size = max(11, int(round(19 * scale)))
        w = draw_text(bar, STATUS_TEXT.get(self._status, self._status),
                      pad, max(3, int(round(5 * scale))), size, (235, 235, 235),
                      fallback=STATUS_ASCII.get(self._status, self._status))
        item = (bar, pad + w + max(6, int(round(10 * scale))))
        if len(self._osd_cache) >= OSD_CACHE_MAX:
            # 窗口被反复缩放会不断产生新宽度条目，超出上限直接丢掉旧的缓存
            # （重建成本只有一次文字排版，比一直涨内存划算）
            self._osd_cache.clear()
        self._osd_cache[key] = item
        return item

    def _draw_osd(self, frame, latency_ms, fps, scale=1.0, src_wh=None,
                  bar_h=None, bar_w=None):
        """两行 OSD：上行实时帧率/延迟/画质，下行 p50/p95/编码耗时/丢帧/分辨率。

        scale 决定字号；bar_h / bar_w 是画布上状态条的尺寸（缺省=原尺寸、整幅宽）。
        src_wh 是缩放前的原始画面尺寸，用于显示"手机那边是多少分辨率"。
        """
        scale = max(0.4, float(scale))
        src_w, src_h = src_wh if src_wh else (frame.shape[1], frame.shape[0])
        osd_h = int(bar_h or round(OSD_H * scale))
        osd_h = min(max(12, osd_h), max(1, frame.shape[0]))
        bar_w = int(bar_w or frame.shape[1])
        bar_w = min(max(1, bar_w), frame.shape[1])
        bar, text_x = self._osd_bar(bar_w, scale, osd_h)
        frame[0:osd_h, 0:bar_w] = bar
        thick = max(1, int(round(scale)))
        # 数值部分逐帧重画（含当前画质，方便确认 +/- 是否生效）
        cv2.putText(frame, "%.1f fps | %.0f ms | Q%d" % (fps or 0.0, latency_ms, self._q),
                    (text_x, int(osd_h * 0.48)), cv2.FONT_HERSHEY_SIMPLEX,
                    0.62 * scale, (235, 235, 235), thick, cv2.LINE_AA)

        parts = []
        # 控制指令的即时反馈：按下后 1.2 秒内在第二行最前面显示动作名，
        # 用户不用去看命令行也能确认"这一下点到了没有"。
        # 手机端（v1.2.4+）会回传手势是否真的执行，能区分"送达"与"被系统取消"。
        fb = self._last_ctrl
        if fb is not None and time.time() - fb[2] < CTRL_FEEDBACK_S:
            parts.append(self._ctrl_text(fb))
        # 剪贴板同步提示：同步后 2.5 秒内在第二行闪现（ASCII 化，中文转 ?）
        note = getattr(self.server, "clip_note", None)
        if note is not None:
            try:
                direction, text, at = note
                if time.time() - at < 2.5:
                    parts.append("%s clipboard" % {"电脑 → 手机": "PC>", "手机 → 电脑": "PC<"}[direction])
            except Exception:
                pass
        p50, p95, phone = self._link_stats()
        if p50 or p95:
            parts.append("p50 %.0f / p95 %.0f ms" % (p50, p95))
        if phone:
            enc, sfps, drop = phone
            parts.append("enc %.1fms" % enc)
            parts.append("send %.0ffps" % sfps)
            if drop:
                parts.append("drop %d/s" % drop)
        parts.append("%dx%d" % (src_w, src_h))
        cv2.putText(frame, "  ".join(parts), (max(6, int(round(12 * scale))),
                                              osd_h - max(3, int(round(8 * scale)))),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.42 * scale, (165, 165, 165),
                    thick, cv2.LINE_AA)

        # 拥塞提示（最多 15 秒一条）：p95 才是用户真正感知的卡顿
        if p95 > 150 and time.perf_counter() - self._hint_at > 15:
            self._hint_at = time.perf_counter()
            log_async("[提示] p95 延迟 %.0f ms 偏高：按 f 降帧率、按 - 降画质，"
                      "或让手机与电脑走同一 5GHz 热点/路由器" % p95)
