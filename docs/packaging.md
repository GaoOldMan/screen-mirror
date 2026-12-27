# 电脑端安装包构建说明

面向「把接收端发给别人，对方电脑不需要 Python / 开发环境」的场景。当前发布版本为 **v1.4.0**。

## 产物

| 文件 | 说明 |
|---|---|
| `ScreenMirror-Setup-1.4.0.exe` | 单文件安装包（约 115 MB / 120,475,648 字节），双击即装 |
| 安装位置 | `%LOCALAPPDATA%\Programs\ScreenMirror`（不需要管理员权限） |
| 桌面 / 开始菜单 | 「手机投屏(接收端)」快捷方式 |
| 卸载入口 | 设置 → 应用 → 手机投屏接收端 ScreenMirror（或安装目录下 `uninstall.bat`） |

安装包内含：PyInstaller 打出的完整运行时（Python 3.15 + OpenCV 5.1 + NumPy 2.5 + zeroconf + Pillow +
v1.4 新增的 PyAV 19.1、cryptography 51、sounddevice 0.5、tkinterdnd2 0.7、pyautogui 0.9 及其依赖，以及 tkinter / tcl-tk）、
卸载脚本、`readme.txt`。目标机 **不需要** Python、VC++ 运行库或任何开发工具。

> v1.3.0 的安装包（约 77 MB，Python 3.13，只带 OpenCV / NumPy / zeroconf / Pillow）仍可从 Releases 的 v1.3.0 页面下载；
> v1.4.0 安装包可直接覆盖安装 1.3.0。

## 对目标机的要求

- Windows 10 / 11，64 位
- 与手机处在同一局域网（同一 Wi-Fi / 手机热点）
- 首次启动时 Windows 防火墙会询问是否放行，勾选「专用网络」并允许；
  若当时没点允许，右键以管理员身份运行安装目录下的 `allow-firewall.bat`

## 构建步骤（在本机重做一次）

```bash
# 1. 独立虚拟环境（放在 D 盘，不污染系统 Python；v1.4.0 是用 Python 3.15 构建的）
python -m venv D:\ScreenMirrorBuild\pcpack\venv
D:\ScreenMirrorBuild\pcpack\venv\Scripts\python.exe -m pip install ^
    -r <项目>\screen-mirror\pc-receiver\requirements.txt pyinstaller

# 2. PyInstaller 打成免安装目录（注意 --icon 必须给绝对路径，否则会去 workpath 里找）
#    v1.4 起不要再 --exclude-module tkinter：文件拖拽悬浮窗（tkinterdnd2）要用它；
#    新依赖（av / cryptography / sounddevice / tkinterdnd2 / pyautogui）由 PyInstaller 按导入自动收集，
#    若某个没被收进去，可加 --collect-all <包名> 或 --hidden-import。
cd D:\ScreenMirrorBuild\pcpack
venv\Scripts\pyinstaller.exe --noconfirm --clean --onedir --console ^
    --name ScreenMirror --icon D:\ScreenMirrorBuild\pcpack\icon.ico ^
    --exclude-module unittest --exclude-module pydoc ^
    --distpath D:\ScreenMirrorBuild\pcpack\dist ^
    --workpath D:\ScreenMirrorBuild\pcpack\build ^
    --paths <项目>\screen-mirror\pc-receiver ^
    <项目>\screen-mirror\pc-receiver\main.py

# 3. 封成单文件安装包（内含 IExpress 调用）
D:\ScreenMirrorBuild\pcpack\venv\Scripts\python.exe tools\build_pc_installer.py
```

`tools/build_pc_installer.py` 做四件事：把卸载脚本与说明放进程序目录 → 打 `app.zip`
（顶层目录必须是 `ScreenMirror`）→ 生成 IExpress 的 `.sed` → 调用 `iexpress.exe /N /Q` 出包，最后打印 SHA-256。

发新版本前记得改 `tools/build_pc_installer.py` 里的 `VERSION`（当前 `"1.4.0"`）：脚本会同时把它写进
`payload/install.ps1` 的 `$Version`（"设置 → 应用"里显示的版本号）和产物文件名。

## 几个踩过的坑

| 现象 | 原因 | 处理 |
|---|---|---|
| 安装时报「创建进程 Command.com /c install.bat 时出错」 | IExpress 对**批处理**会用 16 位的 `Command.com` 启动，64 位系统上不存在 | `.sed` 里 `AppLaunched=cmd.exe /c install.bat` |
| 脚本中文变乱码 | PowerShell 5.1 只对**带 BOM** 的 UTF-8 文件按 UTF-8 解析 | 构建脚本对 `install.ps1` / `uninstall.ps1` 补 BOM；`.bat` 保持纯 ASCII |
| 安装后「设置 → 应用」里版本号还是旧的 | `install.ps1` 里写死的 `$Version` 没跟着 `VERSION` 一起改 | `sync_installer_version()` 每次构建自动改写 `$Version` |
| 卸载后目录残留 | 删除程序目录时，正在运行的 `.bat` 还占着文件 | 卸载脚本复制到 `%TEMP%` 执行，目录交给延迟 2 秒的后台 `cmd` 删除 |
| 卸载脚本里 `timeout /t 2` 报错 | PATH 里若有 GNU `timeout` 会被抢走 | 改用 `ping -n 3 127.0.0.1 >nul` 延时 |
| 体积变大 | v1.4 多了 PyAV（自带 ffmpeg 库）、cryptography、sounddevice、tcl/tk、pyautogui 等 | 未安装目录约 292 MB，`app.zip` 压缩后约 115 MB；OpenCV 的 ffmpeg 组件删了进程会直接退出，**不可删** |

## 已知限制

- 安装包**未做代码签名**：首次运行时 Windows SmartScreen 会提示「未知发布者」，
  需点「更多信息 → 仍要运行」。要消除提示需购买代码签名证书。
- 只支持 64 位 Windows；32 位系统无法运行（Python 3.15 已不支持 32 位）。
- 安装包体积主要来自 OpenCV、PyAV（ffmpeg）与 tcl/tk；若日后裁剪依赖，可显著减小。
- 防火墙规则只对「专用/域」网络放行；公共网络配置文件下仍需手动放行。