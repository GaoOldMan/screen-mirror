# -*- coding: utf-8 -*-
"""文件传输测试：T_FILE_META + T_FILE_DATA 分块发送与接收重组。

运行: python test_file.py
"""
import hashlib
import os
import socket
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import (T_FILE_DATA, T_FILE_META, T_HELLO, T_WELCOME,
                      StreamParser, pack_json, unpack_json)  # noqa: E402
from server import MirrorServer  # noqa: E402

PORT = 9799

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("[PASS] %s" % name)
    else:
        FAIL.append(name)
        print("[FAIL] %s %s" % (name, detail))


def read_all_until_size(sock, parser, total_bytes, timeout=30.0):
    """持续读取，直到收满指定字节数的 DATA 块；返回 (meta, data_bytes)。"""
    deadline = time.time() + timeout
    meta = None
    chunks = bytearray()
    while time.time() < deadline and len(chunks) < total_bytes:
        sock.settimeout(1.0)
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        if not data:
            break
        for t, payload in parser.feed(data):
            if t == T_FILE_META and meta is None:
                meta = unpack_json(payload)
            elif t == T_FILE_DATA:
                chunks.extend(payload)
    return meta, bytes(chunks)


def main():
    # 准备一个 1.5MB 的测试文件（跨越多个 64KB 块）
    content = os.urandom(1024 * 1536)
    fd, path = tempfile.mkstemp(suffix=".bin")
    with os.fdopen(fd, "wb") as f:
        f.write(content)

    server = MirrorServer(port=PORT, service_name="file-test")
    server.start()
    time.sleep(0.2)

    sock = socket.create_connection(("127.0.0.1", PORT), timeout=5)
    parser = StreamParser()
    sock.sendall(pack_json(T_HELLO, {"device": "file-test-phone", "w": 100, "h": 200,
                                     "fps": 30, "quality": 80, "ts": int(time.time() * 1000)}))
    deadline = time.time() + 3
    welcome = None
    while time.time() < deadline and welcome is None:
        sock.settimeout(1.0)
        data = sock.recv(65536)
        for t, payload in parser.feed(data):
            if t == T_WELCOME:
                welcome = payload
    assert welcome is not None, "握手失败"
    time.sleep(0.1)

    # 后台线程持续读取：否则 1.5MB 数据会塞满内核接收缓冲，send_all 阻塞超时
    import threading
    result = {}

    def reader():
        result["meta"], result["data"] = read_all_until_size(sock, parser, len(content))

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    ok, msg = server.send_file(path)
    t.join(timeout=30)
    check("send_file 返回成功", ok, msg)

    meta, received = result.get("meta"), result.get("data", b"")
    check("收到 T_FILE_META", meta is not None and meta.get("size") == len(content),
          "meta=%r" % meta)
    check("文件名与原文件一致",
          bool(meta) and os.path.basename(meta.get("name", "")) == os.path.basename(path))
    check("数据完整性 (sha256)", hashlib.sha256(received).digest() == hashlib.sha256(content).digest())
    note = server.file_note()
    check("file_note 记录成功", bool(note) and note[2] is True)

    # 异常路径：不存在的文件
    ok2, msg2 = server.send_file(os.path.join(tempfile.gettempdir(), "no_such_file_zzz.bin"))
    check("文件不存在返回 False", ok2 is False and "读不到" in msg2)

    sock.close()
    server.stop()
    os.unlink(path)

    print("\n文件传输测试: %d 通过, %d 失败" % (len(PASS), len(FAIL)))
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
