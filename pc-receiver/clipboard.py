# -*- coding: utf-8 -*-
"""跨平台剪贴板读写（用于 ScreenMirror 双向剪贴板同步）。

设计原则：
  - Windows 用 ctypes 直接调 Win32 API（无第三方依赖，打包干净）；
  - macOS/Linux 尝试命令行工具（pbcopy/pbpaste、xclip/xsel）；
  - 全都不可用时 available() 返回 False，调用方静默禁用该功能，绝不影响投屏。
"""
import subprocess
import sys

try:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        _u32 = ctypes.WinDLL("user32", use_last_error=True)
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002

        _u32.OpenClipboard.argtypes = [wintypes.HWND]
        _u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        _u32.GetClipboardData.argtypes = [wintypes.UINT]
        _u32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        _u32.GlobalLock.restype = wintypes.LPVOID
        _u32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        _u32.GlobalAlloc.restype = wintypes.HGLOBAL
except Exception:  # 非 Windows 或 ctypes 不可用
    _u32 = None

_CLIPBOARD_TOOLS = {
    "darwin": (["pbpaste"], ["pbcopy"]),
    "linux": (["xclip", "-selection", "clipboard", "-o"],
              ["xclip", "-selection", "clipboard"]),
}


def available() -> bool:
    """当前平台能否读写剪贴板。"""
    if sys.platform == "win32":
        return _u32 is not None
    tools = _CLIPBOARD_TOOLS.get(sys.platform)
    if not tools:
        return False
    try:
        subprocess.run(tools[0], capture_output=True, timeout=1)
        return True
    except Exception:
        return False


def get_seq() -> int:
    """剪贴板序列号：内容变化则递增。Windows 专用（用于免轮询文本比较）。

    非 Windows 返回 0，调用方应退化为直接比较文本内容。
    """
    if sys.platform == "win32" and _u32 is not None:
        try:
            return int(_u32.GetClipboardSequenceNumber())
        except Exception:
            return 0
    return 0


def get_text():
    """读取剪贴板文本；空/失败/非文本内容返回 None。"""
    try:
        if sys.platform == "win32" and _u32 is not None:
            if not _u32.OpenClipboard(None):
                return None
            try:
                h = _u32.GetClipboardData(CF_UNICODETEXT)
                if not h:
                    return None
                p = _u32.GlobalLock(h)
                if not p:
                    return None
                try:
                    return ctypes.wstring_at(p)
                finally:
                    _u32.GlobalUnlock(h)
            finally:
                _u32.CloseClipboard()
        else:
            tools = _CLIPBOARD_TOOLS.get(sys.platform)
            if not tools:
                return None
            r = subprocess.run(tools[0], capture_output=True, timeout=2)
            return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None
    except Exception:
        return None


def set_text(text: str) -> bool:
    """写入剪贴板文本；成功返回 True。"""
    if not isinstance(text, str):
        return False
    try:
        if sys.platform == "win32" and _u32 is not None:
            if not _u32.OpenClipboard(None):
                return False
            try:
                _u32.EmptyClipboard()
                buf = ctypes.create_unicode_buffer(text)
                size = ctypes.sizeof(buf)
                h = _u32.GlobalAlloc(GMEM_MOVEABLE, size)
                if not h:
                    return False
                p = _u32.GlobalLock(h)
                if not p:
                    return False
                ctypes.memmove(p, buf, size)
                _u32.GlobalUnlock(h)
                if not _u32.SetClipboardData(CF_UNICODETEXT, h):
                    return False
                return True
            finally:
                _u32.CloseClipboard()
        else:
            tools = _CLIPBOARD_TOOLS.get(sys.platform)
            if not tools:
                return False
            r = subprocess.run(tools[1], input=text.encode("utf-8"),
                               capture_output=True, timeout=2)
            return r.returncode == 0
    except Exception:
        return False
