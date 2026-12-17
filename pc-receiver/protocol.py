# -*- coding: utf-8 -*-
"""ScreenMirror 传输协议 v1 实现（Python 端参考实现）。

帧格式: MAGIC(4) + VER(1) + TYPE(1) + LENGTH(4,大端) + PAYLOAD(N)
详见 docs/protocol.md
"""
import json
import struct

MAGIC = b"SMIR"
VERSION = 1
HEADER = struct.Struct("!4sBBI")
HEADER_SIZE = HEADER.size  # 10

# 消息类型
T_HELLO = 0x01      # 手机->电脑  握手（设备信息、分辨率、初始画质）
T_WELCOME = 0x02    # 电脑->手机  握手应答（时钟同步、服务端画质设定）
T_HEARTBEAT = 0x03  # 双向        心跳
T_FRAME = 0x04      # 手机->电脑  视频帧（8字节采集时间戳 + JPEG）
T_CTRL = 0x05       # 电脑->手机  控制（fps / quality）
T_BYE = 0x06        # 双向        主动断开
T_INPUT = 0x07      # 电脑->手机  反向控制（点击 / 滑动 / 按键），JSON + 归一化坐标
T_STAT = 0x08       # 手机->电脑  每秒链路自报（编码耗时 / 发送帧率 / 丢帧数），可选消息
                    #            老版本接收端不认识该类型会直接忽略，向前兼容
T_INPUT_ACK = 0x09  # 手机->电脑  单条控制指令的执行结果回执（诊断用），可选消息
                    #            {"a":"tap","r":"ok"|"cancel"|"reject"|"error:xxx"}
                    #            老电脑端忽略即可；没有它时电脑端仍显示"已送达"
T_CLIP = 0x0A       # 双向        剪贴板文本同步。payload = UTF-8 文本：
                    #            手机收到 => 写入手机剪贴板；电脑收到 => 写入电脑剪贴板。
                    #            老版本两端都会忽略未知类型，向前兼容
T_AUDIO = 0x0B      # 手机->电脑  音频帧（预留，见 v1.4）
T_FILE_META = 0x0C  # 电脑->手机  文件传输开始：JSON {"name":"a.png","size":12345}
T_FILE_DATA = 0x0D  # 电脑->手机  文件数据块：原始字节，按序拼接；收满 size 即完成

MAX_FRAME_SIZE = 32 * 1024 * 1024  # 32MB 超大帧保护
MAX_CLIP_SIZE = 4 * 1024 * 1024    # 剪贴板单条 4MB 上限
FILE_CHUNK_SIZE = 64 * 1024        # 文件传输每块 64KB（块间限速避免饿死投屏帧）
FILE_CHUNK_DELAY = 0.005           # 每块间隔 5ms（≈12MB/s 上限，足够又不妨碍投屏）
FRAME_TS_SIZE = 8  # FRAME payload 前缀：采集时间戳 ms（大端 uint64）

TYPE_NAMES = {
    T_HELLO: "HELLO", T_WELCOME: "WELCOME", T_HEARTBEAT: "HEARTBEAT",
    T_FRAME: "FRAME", T_CTRL: "CTRL", T_BYE: "BYE", T_INPUT: "INPUT", T_STAT: "STAT",
    T_INPUT_ACK: "INPUT_ACK", T_CLIP: "CLIP", T_AUDIO: "AUDIO",
    T_FILE_META: "FILE_META", T_FILE_DATA: "FILE_DATA",
}


class ProtocolError(Exception):
    """协议层错误（非法 MAGIC、超长帧等），调用方应断开连接。"""


def pack(msg_type: int, payload: bytes = b"") -> bytes:
    """把一条消息打包为完整字节帧。"""
    if not 0 <= msg_type <= 0xFF:
        raise ValueError("msg_type out of range")
    if len(payload) > MAX_FRAME_SIZE:
        raise ProtocolError("payload too large")
    return HEADER.pack(MAGIC, VERSION, msg_type, len(payload)) + payload


def pack_json(msg_type: int, obj: dict) -> bytes:
    return pack(msg_type, json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def unpack_json(payload: bytes) -> dict:
    return json.loads(payload.decode("utf-8"))


def pack_frame(ts_ms: int, jpeg: bytes) -> bytes:
    """打包一个视频帧：8 字节采集时间戳 + JPEG 数据。"""
    return pack(T_FRAME, struct.pack("!Q", ts_ms & 0xFFFFFFFFFFFFFFFF) + jpeg)


def parse_frame(payload: bytes):
    """返回 (采集时间戳ms, jpeg bytes)。"""
    if len(payload) < FRAME_TS_SIZE:
        raise ProtocolError("frame payload too short")
    ts = struct.unpack("!Q", payload[:FRAME_TS_SIZE])[0]
    return ts, payload[FRAME_TS_SIZE:]


class StreamParser:
    """流式切帧器：喂入任意长度的 TCP 字节流，吐出完整消息。

    解决 TCP 粘包/半包问题。出现协议错误时抛 ProtocolError。
    """

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data: bytes):
        """追加新收到的字节，返回本次解析出的 [(msg_type, payload), ...]。"""
        self._buf.extend(data)
        messages = []
        while True:
            if len(self._buf) < HEADER_SIZE:
                break
            magic, ver, msg_type, length = HEADER.unpack_from(self._buf, 0)
            if magic != MAGIC:
                raise ProtocolError("bad magic: %r" % magic)
            if ver != VERSION:
                raise ProtocolError("unsupported version: %d" % ver)
            if length > MAX_FRAME_SIZE:
                raise ProtocolError("frame too large: %d" % length)
            total = HEADER_SIZE + length
            if len(self._buf) < total:
                break  # 半包，等更多数据
            payload = bytes(self._buf[HEADER_SIZE:total])
            del self._buf[:total]
            messages.append((msg_type, payload))
        return messages
