# -*- coding: utf-8 -*-
"""H.264 硬编码流解码（PyAV / FFmpeg）。

手机端 MediaCodec 输出 Annex-B NALU 流（含 SPS/PPS 与 IDR 关键帧），
本模块把 NALU 流实时解码为 BGR ndarray，供 OpenCV 显示。

available() 为 False 时（未安装 av）server 自动回退 JPEG 路径。
"""
import numpy as np

_codec = None
_failed = False


def available() -> bool:
    """PyAV 是否可用（惰性导入，失败只记一次）。"""
    global _failed
    if _failed:
        return False
    try:
        import av  # noqa: F401
        return True
    except ImportError:
        _failed = True
        return False


def decode(nalu: bytes):
    """解码一段 H.264 Annex-B 字节流，返回本段产生的 BGR 帧列表（可能为空）。

    流式解码器跨调用保持状态：SPS/PPS 只需出现在码流开头（Android
    MediaCodec 的 BUFFER_FLAG_CODEC_CONFIG 帧就满足这一点）。
    解码异常返回 []（丢这一段，不清空解码器状态，等下一个 IDR 自愈）。
    """
    global _codec
    if not nalu:
        return []
    try:
        import av
        if _codec is None:
            _codec = av.CodecContext.create("h264", "r")
        packets = _codec.parse(nalu)
        frames = []
        for pkt in packets:
            for f in _codec.decode(av.Packet(bytes(pkt))):
                frames.append(f.to_ndarray(format="bgr24"))
        return frames
    except Exception:
        # 残包/丢包时抛错：返回空帧列表，等下一个关键帧自动恢复画面
        return []
