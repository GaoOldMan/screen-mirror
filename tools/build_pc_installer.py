# -*- coding: utf-8 -*-
"""把 PyInstaller 产物做成可分发安装包的构建脚本（Windows）。

用法:
    D:\\ScreenMirrorBuild\\pcpack\\venv\\Scripts\\python.exe tools\\build_pc_installer.py

流程：
  1) 检查 dist/ScreenMirror 是否存在（PyInstaller 已经产出）
  2) 把 uninstall.bat / uninstall.ps1 / readme.txt 放进程序目录
  3) 打成 app.zip（顶层目录名必须是 ScreenMirror）
  4) 用 IExpress 把 app.zip + 安装脚本封成单个 Setup.exe
  5) 输出 sha256

产物：
  D:\\ScreenMirrorBuild\\pcpack\\out\\ScreenMirror-Setup-<ver>.exe
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = os.environ.get("SM_PACK_ROOT", r"D:\ScreenMirrorBuild\pcpack")
DIST_APP = os.path.join(ROOT, "dist", "ScreenMirror")
PAYLOAD = os.path.join(ROOT, "payload")
OUT_DIR = os.path.join(ROOT, "out")
VERSION = "1.4.0"


def die(msg):
    print("[错误] " + msg)
    sys.exit(1)


def sync_installer_version():
    """把版本号写进安装脚本。

    之前只改了 uninstall 脚本，install.ps1 里写死的 $Version 没跟着变，
    结果是「应用列表」里显示的还是上一个版本的号（装的是新程序，标签是旧的）。
    """
    path = os.path.join(PAYLOAD, "install.ps1")
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    new = re.sub(r"(\$Version\s*=\s*)'[^']*'", r"\g<1>'%s'" % VERSION, text, count=1)
    if new == text:
        die("install.ps1 里找不到 $Version 赋值，版本号未能同步")
    with open(path, "w", encoding="utf-8", newline="\r\n") as f:
        f.write(new)
    ensure_bom(path)
    print("[0/4] install.ps1 版本号同步为 %s" % VERSION)


def copy_support_files():
    """卸载脚本和说明必须跟着程序一起安装（卸载入口指向它们）。"""
    for name in ("uninstall.bat", "uninstall.ps1"):
        src = os.path.join(PAYLOAD, name)
        if not os.path.exists(src):
            die("缺少 %s" % src)
        shutil.copy2(src, os.path.join(DIST_APP, name))
    shutil.copy2(os.path.join(PAYLOAD, "readme.txt"),
                 os.path.join(DIST_APP, "readme.txt"))


def ensure_bom(path):
    """PowerShell 5.1 只有见到 BOM 才按 UTF-8 读脚本，否则中文全乱。"""
    with open(path, "rb") as f:
        data = f.read()
    if not data.startswith(b"\xef\xbb\xbf"):
        with open(path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + data)


def make_zip():
    app_zip = os.path.join(PAYLOAD, "app.zip")
    if os.path.exists(app_zip):
        os.remove(app_zip)
    count = 0
    with zipfile.ZipFile(app_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for base, _dirs, files in os.walk(DIST_APP):
            for fn in files:
                full = os.path.join(base, fn)
                rel = os.path.relpath(full, DIST_APP)
                zf.write(full, os.path.join("ScreenMirror", rel))
                count += 1
    print("[2/4] app.zip: %d 个文件, %.1f MB"
          % (count, os.path.getsize(app_zip) / 1048576.0))
    return app_zip


def build_setup():
    os.makedirs(OUT_DIR, exist_ok=True)
    target = os.path.join(OUT_DIR, "ScreenMirror-Setup-%s.exe" % VERSION)
    if os.path.exists(target):
        os.remove(target)
    sed = os.path.join(ROOT, "build_setup.sed")
    with open(sed, "w", encoding="ascii", newline="\r\n") as f:
        f.write("""[Version]
Class=IEXPRESS
SEDVersion=3
[Options]
PackagePurpose=InstallApp
ShowInstallProgramWindow=1
HideExtractAnimation=1
UseLongFileName=1
InsideCompressed=0
CAB_FixedSize=0
CAB_ResvCodeSigning=0
RebootMode=N
InstallPrompt=
DisplayLicense=
FinishMessage=
TargetName=%s
FriendlyName=ScreenMirror Setup %s
AppLaunched=cmd.exe /c install.bat
PostInstallCmd=<None>
AdminQuietInstCmd=
UserQuietInstCmd=
SourceFiles=SourceFiles
[Strings]
FILE0="app.zip"
FILE1="install.bat"
FILE2="install.ps1"
FILE3="readme.txt"
[SourceFiles]
SourceFiles0=%s\\
[SourceFiles0]
%%FILE0%%=
%%FILE1%%=
%%FILE2%%=
%%FILE3%%=
""" % (target, VERSION, PAYLOAD))
    # IExpress 的进度窗口会挡住自动化，用 /Q 静默构建
    r = subprocess.run([os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                                     "System32", "iexpress.exe"), "/N", "/Q", sed],
                       capture_output=True)
    if not os.path.exists(target):
        print(r.stdout.decode("mbcs", "replace"))
        die("IExpress 未能生成安装包")
    print("[4/4] 安装包: %s (%.1f MB)" % (target, os.path.getsize(target) / 1048576.0))
    return target


def main():
    if not os.path.isdir(DIST_APP):
        die("先运行 PyInstaller 生成 dist\\ScreenMirror")
    sync_installer_version()
    copy_support_files()
    print("[1/4] 已放入卸载脚本与说明")
    for name in ("install.ps1", "uninstall.ps1"):
        ensure_bom(os.path.join(PAYLOAD, name))
    make_zip()
    print("[3/4] 载荷就绪: %s" % PAYLOAD)
    target = build_setup()
    h = hashlib.sha256(open(target, "rb").read()).hexdigest()
    print("\nSHA256: %s" % h)


if __name__ == "__main__":
    main()
