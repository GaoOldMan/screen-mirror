# -*- coding: utf-8 -*-
"""ScreenMirror 电脑端入口。

用法:
  python main.py [--port 9700] [--host 0.0.0.0] [--headless]
  --headless  不弹预览窗口，仅接收并打印统计（用于自动化测试/无桌面环境）
"""
import argparse
import sys
import time


def main():
    ap = argparse.ArgumentParser(description="ScreenMirror 电脑端接收程序")
    ap.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0")
    ap.add_argument("--port", type=int, default=9700, help="监听端口，默认 9700")
    ap.add_argument("--headless", action="store_true", help="无窗口模式（自动化测试用）")
    ap.add_argument("--quality", type=int, default=90,
                    help="JPEG 画质 30-95，默认 90（高画质）")
    ap.add_argument("--fps", type=int, default=60,
                    help="期望帧率 1-60，默认 60（最高档；网络吃不住时按 f 降档）")
    ap.add_argument("--no-auth", action="store_true",
                    help="关闭配对码鉴权与 TLS 加密（老手机端兼容；不建议公网/办公网使用）")
    args = ap.parse_args()

    from server import MirrorServer
    import tls_cert

    def on_status(status, detail):
        print("[状态] %s | %s" % (status, detail))

    pairing_code = None if args.no_auth else tls_cert.new_pairing_code()
    server = MirrorServer(host=args.host, port=args.port, on_status=on_status,
                          pairing_code=pairing_code)
    # 命令行指定的画质/帧率作为初始值，握手时下发给手机
    server.set_quality(args.quality)
    server.set_fps(args.fps)
    try:
        server.start()
    except OSError as e:
        print("[错误] %s" % e)
        sys.exit(1)

    # 列出所有候选地址：装了 Docker/VMware/虚拟网卡时，默认路由那条往往是虚拟网卡，
    # 只显示一条会把用户带偏（手机照着填永远连不上）。全部列出来让其挑能连通的那条。
    ips = server.local_ips()
    if ips:
        print("[提示] 手机端可填的本机地址（优先试第一个）：")
        for idx, ip in enumerate(ips):
            print("         %s%s" % (ip, "   ← 推荐" if idx == 0 else ""))
        if len(ips) > 1:
            print("       若第一个连不上，换下面几个试；端口 %d" % args.port)
    else:
        print("[提示] 未探测到局域网地址，请用 ipconfig 查看本机 IP，端口 %d" % args.port)

    if pairing_code:
        print("[安全] 配对码 %s —— 手机端首次连接请输入此码；已启用 TLS 加密" % pairing_code)

    if args.headless:
        # 无窗口：轮询帧并统计，Ctrl+C 退出
        try:
            frames = 0
            t0 = time.time()
            while True:
                item = server.get_latest_frame()
                if item is not None:
                    frames += 1
                    if frames % 50 == 0:
                        _, latency, fps = item
                        p50, p95, _mx = server.latency_stats()
                        print("[统计] 收帧 %d | %.1f fps | 延迟 %.0f ms (p50 %.0f / p95 %.0f)"
                              % (frames, fps or 0, latency, p50, p95))
                time.sleep(0.03)
        except KeyboardInterrupt:
            p50, p95, mx = server.latency_stats()
            print("\n[退出] 共收帧 %d，运行 %.1fs，延迟 p50 %.0f ms / p95 %.0f ms / 最大 %.0f ms"
                  % (frames, time.time() - t0, p50, p95, mx))
        finally:
            server.stop()
    else:
        from display import DisplayWindow
        win = DisplayWindow(server)
        try:
            win.run()
        except KeyboardInterrupt:
            pass
        except Exception as e:  # noqa: BLE001
            name = e.__class__.__name__
            msg = str(e)
            if "cv2" in type(e).__module__ or "GUI" in msg or "display" in msg.lower():
                print("\n[错误] 当前安装的 OpenCV 不支持窗口显示（可能是 opencv-python-headless）。")
                print("       当前解释器: %s" % sys.executable)
                print("       修复: %s -m pip install -U opencv-python" % sys.executable)
                print("       临时替代: python main.py --headless")
                sys.exit(3)   # 3 = OpenCV 无窗口能力，供启动脚本识别
            else:
                print("\n[错误] 显示窗口启动失败: %s: %s" % (name, msg))
                sys.exit(4)   # 4 = 其他显示故障
        finally:
            server.stop()


if __name__ == "__main__":
    # Windows 控制台中文输出兼容
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace") if hasattr(sys.stdout, "reconfigure") else None
    main()
