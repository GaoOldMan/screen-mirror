# -*- coding: utf-8 -*-
"""音频播放器：接收手机端 AudioPlaybackCapture 的 PCM（16bit 单声道 48kHz）并实时播放。

依赖 sounddevice（PortAudio）。未安装时 AudioPlayer 创建失败返回 False，
调用方静默禁用音频，投屏视频不受影响。

缓冲策略：ring buffer 上限约 150ms。网络抖动时宁可丢音频也不积累延迟
（音频滞后于画面超过 150ms 就会"声画不同步"，丢了它反而更一致）。
"""
import collections
import threading

SAMPLE_RATE = 48000
BYTES_PER_SAMPLE = 2           # int16 单声道
MAX_BUFFER_BYTES = SAMPLE_RATE * BYTES_PER_SAMPLE * 150 // 1000   # 150ms


class AudioPlayer:

    def __init__(self):
        self._buf = collections.deque()
        self._lock = threading.Lock()
        self._stream = None
        self._started = False
        self.dropped_bytes = 0

    def start(self) -> bool:
        """打开输出设备；失败返回 False（无声卡/无 sounddevice）。"""
        try:
            import sounddevice as sd
            self._stream = sd.RawOutputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                blocksize=960,   # 20ms
                callback=self._callback)
            self._stream.start()
            self._started = True
            return True
        except Exception:
            self._stream = None
            return False

    def feed(self, pcm: bytes):
        """喂入一段 PCM 数据（收流线程调用，非阻塞）。"""
        if not self._started:
            return
        with self._lock:
            self._buf.append(pcm)
            total = sum(len(b) for b in self._buf)
            # 超过 150ms 就丢最旧的，保实时
            while total > MAX_BUFFER_BYTES and self._buf:
                drop = self._buf.popleft()
                total -= len(drop)
                self.dropped_bytes += len(drop)

    def _callback(self, outdata, frames, time_info, status):
        need = frames * BYTES_PER_SAMPLE
        with self._lock:
            data = bytearray()
            while self._buf and len(data) < need:
                take = self._buf.popleft()
                data.extend(take)
        if len(data) < need:
            # 不足时补零（静音）：宁可出短静音也不播放旧数据
            data.extend(b"\x00" * (need - len(data)))
        outdata[:] = bytes(data[:need])

    def stats(self):
        """(缓冲字节数, 丢弃字节数)。display OSD 用。"""
        with self._lock:
            return sum(len(b) for b in self._buf), self.dropped_bytes

    def stop(self):
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            pass
        self._stream = None
        self._started = False
