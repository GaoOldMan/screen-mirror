# -*- coding: utf-8 -*-
"""协议层单元测试：组帧/切帧/粘包/半包/异常保护。运行: python test_protocol.py"""
import sys
import os
import struct
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "pc-receiver"))

from protocol import (  # noqa: E402
    MAGIC, HEADER, HEADER_SIZE, MAX_FRAME_SIZE, T_BYE, T_CTRL, T_FRAME,
    T_HELLO, T_HEARTBEAT, T_WELCOME, ProtocolError, StreamParser, pack, pack_frame,
    pack_json, parse_frame, unpack_json,
)


class TestProtocol(unittest.TestCase):

    def test_roundtrip_single(self):
        raw = pack(T_CTRL, b'{"quality":80}')
        p = StreamParser()
        msgs = p.feed(raw)
        self.assertEqual([(T_CTRL, b'{"quality":80}')], msgs)

    def test_json_helpers(self):
        obj = {"device": "测试机", "w": 1080, "ts": 12345}
        p = StreamParser()
        msgs = p.feed(pack_json(T_HELLO, obj))
        t, payload = msgs[0]
        self.assertEqual(t, T_HELLO)
        self.assertEqual(unpack_json(payload), obj)

    def test_multiple_messages_in_one_feed(self):
        """粘包：三条消息一次喂入应全部切出。"""
        raw = pack(T_BYE) + pack(T_HEARTBEAT, b'{}') + pack(T_CTRL, b'{"fps":30}')
        p = StreamParser()
        msgs = p.feed(raw)
        self.assertEqual([m[0] for m in msgs], [T_BYE, T_HEARTBEAT, T_CTRL])

    def test_byte_by_byte(self):
        """半包：逐字节喂入，最终能拼出完整帧。"""
        raw = pack_frame(1234567890, b"\xff\xd8fake-jpeg")
        p = StreamParser()
        got = []
        for b in raw:
            got.extend(p.feed(bytes([b])))
        self.assertEqual(len(got), 1)
        t, payload = got[0]
        self.assertEqual(t, T_FRAME)
        ts, jpeg = parse_frame(payload)
        self.assertEqual(ts, 1234567890)
        self.assertEqual(jpeg, b"\xff\xd8fake-jpeg")

    def test_bad_magic(self):
        p = StreamParser()
        bad = b"XXXX" + HEADER.pack(MAGIC, 1, T_BYE, 0)[4:]
        with self.assertRaises(ProtocolError):
            p.feed(bad)

    def test_bad_version(self):
        p = StreamParser()
        with self.assertRaises(ProtocolError):
            p.feed(HEADER.pack(MAGIC, 99, T_BYE, 0))

    def test_oversize_frame(self):
        p = StreamParser()
        with self.assertRaises(ProtocolError):
            p.feed(HEADER.pack(MAGIC, 1, T_FRAME, MAX_FRAME_SIZE + 1))

    def test_partial_then_rest(self):
        """先喂一半，再喂剩余，应只解析出一条。"""
        raw = pack_json(T_WELCOME, {"server_time": 111, "client_time": 222})
        p = StreamParser()
        self.assertEqual(p.feed(raw[:7]), [])
        msgs = p.feed(raw[7:])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(unpack_json(msgs[0][1])["server_time"], 111)

    def test_header_size(self):
        self.assertEqual(HEADER_SIZE, 10)
        self.assertEqual(HEADER.format, "!4sBBI")


if __name__ == "__main__":
    unittest.main(verbosity=2)
