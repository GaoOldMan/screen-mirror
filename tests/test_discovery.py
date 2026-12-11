# -*- coding: utf-8 -*-
"""设备发现测试：验证电脑端 mDNS/DNS-SD 广播能被扫描到（手机端 NSD 即用此协议）。

运行: python test_discovery.py   （需 pip install zeroconf）
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pc-receiver"))

from server import MirrorServer  # noqa: E402

PORT = 9795


def main():
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
    except ImportError:
        print("[SKIP] 未安装 zeroconf，跳过设备发现测试（pip install zeroconf）")
        return

    found = []

    class Listener(ServiceListener):
        def add_service(self, zc, type_, name):
            info = zc.get_service_info(type_, name)
            if info:
                found.append(info)

        def update_service(self, zc, type_, name):
            pass

        def remove_service(self, zc, type_, name):
            pass

    # 用唯一服务名，避免与用户正在运行的实例抢同一个 mDNS 名字（否则会偶发失败）
    SERVICE_NAME = "ScreenMirrorTest-%d" % PORT
    server = MirrorServer(port=PORT, service_name=SERVICE_NAME)
    server.start()
    assert server.advertising, "电脑端未开启广播"
    print("[PASS] 电脑端已开启 mDNS 广播")

    zc = Zeroconf()
    ServiceBrowser(zc, "_smirror._tcp.local.", Listener())
    # 同机可能有别的接收端在广播（例如用户正开着 9700），
    # 只认领服务名等于本测试实例的那个，结果才确定。
    deadline = time.time() + 10
    mine = None
    while time.time() < deadline:
        for info in found:
            if info.name.startswith(SERVICE_NAME):
                mine = info
                break
        if mine:
            break
        time.sleep(0.3)

    assert mine is not None, ("扫描到 %d 个服务，但没有本实例 %s（可能是同名冲突导致广播失败）"
                              % (len(found), SERVICE_NAME))
    addrs = [socket.inet_ntoa(a) for a in mine.addresses]
    print("[PASS] 扫描到本实例: %s" % mine.name)
    print("       地址: %s  端口: %d" % (", ".join(addrs), mine.port))
    # 广播出的地址必须是本机可用地址（手机照着它才能连上）
    assert addrs and any(a.startswith("127.") is False for a in addrs), "广播地址异常: %s" % addrs

    zc.close()
    server.stop()
    time.sleep(0.5)
    print("\n设备发现测试通过 ✓（手机端 NSD 扫描到该服务后可直接连接）")


if __name__ == "__main__":
    main()
