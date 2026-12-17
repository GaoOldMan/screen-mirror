# -*- coding: utf-8 -*-
"""TLS + 配对码鉴权测试：证书生成、码校验、TLS 握手、错误码拒绝。

运行: python test_auth.py
"""
import os
import socket
import ssl
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from protocol import T_BYE, T_HELLO, T_WELCOME, pack, pack_json, unpack_json  # noqa: E402
import tls_cert  # noqa: E402
from server import MirrorServer  # noqa: E402

PORT = 9803

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("[PASS] %s" % name)
    else:
        FAIL.append(name)
        print("[FAIL] %s %s" % (name, detail))


def main():
    # 1) 证书生成
    paths = tls_cert.get_or_create_cert()
    check("自签证书生成", paths is not None and all(os.path.exists(p) for p in paths))
    paths2 = tls_cert.get_or_create_cert()
    check("证书复用（不重复生成）", paths == paths2)

    # 2) 配对码校验
    code = tls_cert.new_pairing_code()
    check("配对码为 6 位数字", len(code) == 6 and code.isdigit())
    check("正确码通过", tls_cert.verify_code(code, code))
    check("错误码拒绝", not tls_cert.verify_code("000000", code))
    check("空码拒绝", not tls_cert.verify_code(None, code) and not tls_cert.verify_code("", code))

    # 3) TLS 连接 + 错误配对码拒绝
    server = MirrorServer(port=PORT, service_name="auth-test", pairing_code=code)
    server.start()
    time.sleep(0.2)

    # 客户端（信任一切证书，模拟 Android 端 trust-all）
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    def tls_connect():
        raw = socket.create_connection(("127.0.0.1", PORT), timeout=4)
        tls = ctx.wrap_socket(raw, server_hostname="localhost")
        return tls, ssl.SSLContext  # noqa: 返回 tls socket

    # 错误码：应被拒（BYE auth failed）且连接被断开
    try:
        tls, _ = tls_connect()
        parser = ""
        tls.sendall(pack_json(T_HELLO, {"device": "bad", "w": 1, "h": 1,
                                        "fps": 30, "quality": 80,
                                        "ts": int(time.time() * 1000), "code": "000000"}))
        tls.settimeout(3)
        got_bye, closed = False, False
        try:
            data = tls.recv(4096)
            for t, payload in __import__("protocol").StreamParser().feed(data):
                if t == T_BYE and b"auth" in payload:
                    got_bye = True
        except (ssl.SSLEOFError, ConnectionError, socket.timeout):
            closed = True
        check("错误配对码收到 BYE(auth) 或被断开", got_bye or closed)
        tls.close()
    except Exception as e:
        check("错误配对码收到 BYE(auth) 或被断开", False, repr(e))

    # 正确码：应完成握手拿到 WELCOME
    try:
        tls, _ = tls_connect()
        from protocol import StreamParser
        parser = StreamParser()
        tls.sendall(pack_json(T_HELLO, {"device": "good", "w": 100, "h": 200,
                                        "fps": 30, "quality": 80,
                                        "ts": int(time.time() * 1000), "code": code}))
        welcome = None
        tls.settimeout(3)
        for _ in range(3):
            data = tls.recv(4096)
            for t, payload in parser.feed(data):
                if t == T_WELCOME:
                    welcome = unpack_json(payload)
                    break
            if welcome:
                break
        check("正确配对码完成 TLS 握手", welcome is not None and "server_time" in welcome)
        # 不带码（老客户端）也应被拒绝
        tls.close()
    except Exception as e:
        check("正确配对码完成 TLS 握手", False, repr(e))

    server.stop()

    # 4) TLS 加密下手机推帧、PC 收帧（端到端加密验证）
    server2 = MirrorServer(port=PORT + 1, service_name="auth-e2e", pairing_code=code)
    server2.start()
    time.sleep(0.2)
    try:
        from protocol import pack_frame, parse_frame, StreamParser
        raw2 = socket.create_connection(("127.0.0.1", PORT + 1), timeout=4)
        tls2 = ctx.wrap_socket(raw2, server_hostname="localhost")
        parser2 = StreamParser()
        tls2.sendall(pack_json(T_HELLO, {"device": "e2e", "w": 100, "h": 200,
                                         "fps": 30, "quality": 80,
                                         "ts": int(time.time() * 1000), "code": code}))
        tls2.settimeout(3)
        for _ in range(3):
            data = tls2.recv(4096)
            if any(t == T_WELCOME for t, _p in parser2.feed(data)):
                break
        jpeg = b"\xff\xd8fake" * 40
        tls2.sendall(pack_frame(int(time.time() * 1000), jpeg))
        time.sleep(0.5)
        item = server2.get_latest_frame()
        check("TLS 加密链路收到视频帧", item is not None and item[0] == jpeg)
        tls2.close()
    except Exception as e:
        check("TLS 加密链路收到视频帧", False, repr(e))
    server2.stop()

    print("\n鉴权/加密测试: %d 通过, %d 失败" % (len(PASS), len(FAIL)))
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
