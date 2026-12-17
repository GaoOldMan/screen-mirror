# -*- coding: utf-8 -*-
"""文件拖拽悬浮窗：把文件拖进窗口即发送到手机。

依赖 tkinterdnd2（pip install tkinterdnd2）。未安装时 DropWindow 可创建但
仅显示提示，不影响投屏主流程。
"""
import threading

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    import tkinter as tk
    _DND_OK = True
except Exception:
    _DND_OK = False


def available() -> bool:
    return _DND_OK


class DropWindow:
    """独立线程跑 Tk 主循环；拖入文件回调 on_file(path)。

    必须在非主线程创建 Tk？不行——Tk 必须在创建它的线程里跑 mainloop，
    所以整个窗口（含 mainloop）都在同一个后台线程里完成。
    """

    def __init__(self, on_file):
        self._on_file = on_file
        self._thread = threading.Thread(target=self._run, name="filedrop", daemon=True)
        self._thread.start()

    def _run(self):
        try:
            if _DND_OK:
                root = TkinterDnD.Tk()
            else:
                root = tk.Tk()
            root.title("ScreenMirror 文件传输")
            root.geometry("260x88+40+120")
            root.attributes("-topmost", True)
            root.configure(bg="#1e2a36")
            label = tk.Label(
                root, text=("⬇ 把文件拖到这里\n发给手机 (Download/ScreenMirror)" if _DND_OK
                            else "未安装 tkinterdnd2\npip install tkinterdnd2 后重启可拖拽"),
                bg="#1e2a36", fg="#d8e6f0", font=("Microsoft YaHei UI", 10),
                justify="center",
            )
            label.pack(expand=True, fill="both")

            if _DND_OK:
                def _drop(event):
                    # event.data 形如 "{C:/a b.txt} C:/c.txt"（带空格路径加大括号）
                    paths = root.tk.splitlist(event.data)
                    for p in paths:
                        try:
                            self._on_file(p)
                        except Exception:
                            pass
                root.drop_target_register(DND_FILES)
                root.dnd_bind("<<Drop>>", _drop)
            root.protocol("WM_DELETE_WINDOW", root.withdraw)  # 关闭仅隐藏，不退出进程
            root.mainloop()
        except Exception:
            pass  # 无显示环境（CI/SSH）下窗口起不来：静默放弃，投屏不受影响
