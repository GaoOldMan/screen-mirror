# ScreenMirror —— 手机屏幕实时投屏到电脑

[![CI](https://github.com/GaoOldMan/screen-mirror/actions/workflows/ci.yml/badge.svg)](https://github.com/GaoOldMan/screen-mirror/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Platform](https://img.shields.io/badge/platform-Android%20%7C%20Windows%20%7C%20macOS%20%7C%20Linux-blue)

一套自研的「手机发起投屏 + 电脑接收显示」实时投屏方案：

- **手机端**：Android App（Kotlin），基于 MediaProjection 抓取屏幕，JPEG / H.264（v1.4）编码后经 TCP 推流；
- **电脑端**：Python 接收程序，OpenCV 窗口实时显示，支持画质/帧率动态调节、延迟统计、断连提示；v1.4 起支持音频播放、双向剪贴板、拖拽传文件、TLS 配对码与「查看电脑」。

## 零、怎么下载、三步上手（只想用的看这里）

**你需要**：一台 Android 8.0 及以上的手机 + 一台电脑，两者连**同一个 Wi-Fi**。

**第 1 步 · 下载（都在 [Releases · v1.4.0](https://github.com/GaoOldMan/screen-mirror/releases/tag/v1.4.0) 页面里）**

| 装在哪 | 下载文件 | 说明 |
|---|---|---|
| 电脑（Windows 10/11 64 位） | [ScreenMirror-Setup-1.4.0.exe](https://github.com/GaoOldMan/screen-mirror/releases/download/v1.4.0/ScreenMirror-Setup-1.4.0.exe) | 双击安装，**不需要装 Python**（已内置全部新依赖）；装完桌面会有「手机投屏(接收端)」快捷方式 |
| 手机（Android 8.0+） | [ScreenMirror-1.4.0.apk](https://github.com/GaoOldMan/screen-mirror/releases/download/v1.4.0/ScreenMirror-1.4.0.apk) | 传到手机上点开安装（需允许「安装未知来源应用」） |
| 打包下载 | [ScreenMirror-1.4.0-Package.zip](https://github.com/GaoOldMan/screen-mirror/releases/download/v1.4.0/ScreenMirror-1.4.0-Package.zip) | 上面两个文件 + `使用说明.txt` 打成一个压缩包 |

**第 2 步 · 启动电脑端**：双击桌面的「手机投屏(接收端)」→ 弹出预览窗口，窗口里会显示本机 IP、端口（默认 `9700`）以及 6 位配对码。Windows 防火墙首次询问时勾选「专用网络」并允许。

**第 3 步 · 手机连接**：打开手机上的 ScreenMirror → 会自动发现电脑（也可以手动输入上面显示的 IP）→ 输入电脑窗口显示的 6 位配对码 → 点「开始投屏」→ 系统弹窗里同意**屏幕录制**（Android 13+ 还要允许通知）→ 电脑窗口里就出现手机画面了。

电脑窗口里按 `q` 退出，`+` / `-` 调画质，`f` 调帧率；在电脑窗口里用鼠标点按 / 拖动，可以直接反向操作手机（需在手机 App 里开启无障碍服务）。

> **关于版本**：上面就是已打包发布的 **v1.4.0** 安装包（含音频同步、双向剪贴板、文件传输、H.264 硬编码、TLS 配对码、查看电脑画面）；旧的 v1.3.0 仍保留在 Releases 历史里。
>
> **从 v1.3.0 升级**：手机端 1.4.0 与旧版 1.3.0 包名不同（`com.example` → `com.gaoldman`），是全新应用——请**先卸载手机上的旧版 1.3.0，再安装 1.4.0**，首次打开重新授权录屏 / 无障碍服务；电脑端 1.4.0 可直接覆盖安装 1.3.0。
>
> 更详细的逐步操作与排查见 **[使用说明.md](使用说明.md)**（里面提到的 `D:\ScreenMirrorBuild`、`C:\Users\...` 等是原作者本机路径示例，普通用户按上面三步走即可）。

## 一、适用范围与前置条件

### 适用范围

| 项目 | 说明 |
|---|---|
| 手机端 | Android 8.0 (API 26) 及以上；Android 14+ 已适配前台服务新规 |
| 电脑端 | Windows / macOS / Linux（Python 3.8+） |
| 网络环境 | 手机与电脑处于**同一局域网**（同一 Wi-Fi，或电脑开热点给手机） |
| 传输方式 | 局域网 TCP 直连；帧内 JPEG 编码（清晰度可调 30~95），v1.4 起支持 H.264 硬编码（8 Mbps，电脑端缺 PyAV 时自动回退 JPEG） |
| 延迟水平 | 局域网典型端到端延迟 40~120ms（p95），随画质档位/帧率变化；优化细节见 `docs/performance.md` |

### 不适用 / 受限场景

- 不支持 iOS（iOS 屏幕采集依赖 ReplayKit，需另行实现，传输协议层可复用）；
- 跨公网投屏不在本版本范围（需自行增加打洞/中转）；
- 音频同步（AudioPlaybackCapture）需安装 v1.4.0 及以上版本（Android 10+）；旧版 v1.3.0 安装包只有视频画面。

### 前置条件

1. **电脑端**：普通用户直接装 [Releases](https://github.com/GaoOldMan/screen-mirror/releases/latest) 里的 `ScreenMirror-Setup-1.4.0.exe` 即可（已内置全部新依赖，不需要装 Python）；从源码运行需要 Python 3.8+，执行 `pip install -r pc-receiver/requirements.txt`（opencv-python、numpy；可选 zeroconf 用于自动发现；v1.4 新功能另需 av、cryptography、sounddevice、tkinterdnd2、pyautogui）。
2. **手机端**：直接装 [Releases](https://github.com/GaoOldMan/screen-mirror/releases/latest) 里的 `ScreenMirror-1.4.0.apk` 即可；需要自己改代码时，用 Android Studio 打开 `android-app/` 编译安装 APK（或自行签名打包）。
3. **权限**：
   - 手机首次投屏需在系统弹窗中**同意屏幕录制授权**（MediaProjection，每次启动投屏都要确认）；
   - Android 13+ 需允许**通知权限**（前台服务必须以通知形式常驻）；
   - 部分厂商 ROM（小米/华为等）需手动允许 App「后台弹出界面」「锁屏显示」。
4. **防火墙**：电脑端需放行 TCP 监听端口（默认 `9700`）。

## 二、整体架构

```
┌─────────────── 手机端 (Android) ───────────────┐      ┌──────────── 电脑端 (Python) ────────────┐
│                                                │      │                                         │
│  MainActivity ──授权──▶ MediaProjectionManager │      │  main.py (CLI参数/启动)                  │
│        │                │ 屏幕录制授权          │      │    └─ server.py  TCP Server (:9700)     │
│        ▼                ▼                      │      │         ├─ protocol.py 帧解析            │
│  MirrorService (前台服务, mediaProjection类型)  │ TCP  │         └─ 每连接一个线程                 │
│        ├─ VirtualDisplay + ImageReader 采集     │ ───▶ │    └─ display.py OpenCV 显示窗口         │
│        ├─ Bitmap → JPEG 编码 (质量可调)         │      │            ├─ 实时画面 + FPS/延迟 OSD     │
│        ├─ StreamClient (自动重连/心跳)          │ ◀─── │            └─ 按键: q退出 +/-画质 f帧率  │
│        └─ NsdManager 发现电脑 (NSD _smirror)    │ 控制 │  (PC 通过 zeroconf 广播自身地址, 可选)   │
└────────────────────────────────────────────────┘      └─────────────────────────────────────────┘
```

**方向**：手机为客户端主动连接电脑（电脑端无需知道手机 IP，天然适配手机换网络）；电脑为服务端被动监听。设备发现采用「电脑 zeroconf 广播 + 手机 NSD 扫描」为主、「手动输入电脑 IP」为兜底。

## 三、项目结构

```
screen-mirror/
├── README.md                  # 本文件
├── 使用说明.md                # 逐步操作手册（含排查）
├── start.bat                  # Windows 双击启动（自动装依赖）
├── start.sh                   # macOS / Linux 启动
├── docs/
│   ├── protocol.md            # 传输协议详细定义
│   └── test-plan.md           # 测试方案
├── pc-receiver/               # 电脑端（Python）
│   ├── main.py                # 入口：参数解析、启动服务与显示
│   ├── preflight.py           # 启动前环境检查（含 OpenCV 窗口能力探测）
│   ├── server.py              # TCP 服务端、连接管理、帧缓冲、统计
│   ├── protocol.py            # 协议帧封装/解析（两端共用逻辑的参考实现）
│   ├── display.py             # OpenCV 显示窗口、OSD、按键控制
│   ├── sender.py              # v1.4：电脑画面发给手机（手机端「查看电脑画面」）
│   ├── audio_player.py        # v1.4：手机音频播放（sounddevice）
│   ├── clipboard.py / filedrop.py  # v1.4：剪贴板同步 / 拖拽传文件
│   ├── h264_decoder.py        # v1.4：H.264 流式解码（PyAV，缺库时回退 JPEG）
│   ├── tls_cert.py            # v1.4：自签证书 + 6 位配对码
│   └── requirements.txt
├── android-app/               # 手机端（Android, Kotlin）
│   ├── settings.gradle
│   ├── build.gradle
│   ├── gradle.properties
│   └── app/
│       ├── build.gradle
│       └── src/main/
│           ├── AndroidManifest.xml
│           ├── java/com/gaoldman/screenmirror/
│           │   ├── MainActivity.kt      # 授权流程、UI、设备发现
│           │   ├── MirrorService.kt     # 前台服务：采集+编码+推流
│           │   ├── StreamClient.kt      # TCP 客户端：组帧、重连、心跳
│           │   ├── MirrorAccessibilityService.kt  # 反向控制（注入手势）
│           │   └── ViewActivity.kt      # v1.4：查看电脑画面
│           └── res/ (layout, values, xml)
└── tests/
    ├── run_all.py             # 一键跑全部测试
    ├── fake_sender.py         # 模拟手机端推流（无真机也能测电脑端）
    ├── test_protocol.py       # 协议单元测试
    ├── test_control.py        # 画质/帧率控制、占用拒绝
    ├── test_robustness.py     # 心跳超时、非法数据、OSD 绘制
    ├── test_discovery.py      # mDNS 设备发现
    └── check_android_static.py# Android 工程静态一致性检查
```

## 四、核心功能对照

| 需求 | 实现位置 |
|---|---|
| 设备发现与连接 | PC `server.py` + zeroconf 广播；手机 `MainActivity` NSD 扫描 + 手动 IP 兜底 |
| 画面实时同步 | 手机 ImageReader 回调 → JPEG → TCP；PC 最新帧缓冲 + OpenCV 渲染 |
| 延迟与画质控制 | 帧头带采集时间戳 + 握手时钟同步；PC 按键 `+/-` 调 JPEG 质量、`f` 调帧率，下发 T_CTRL |
| 连接状态提示 | PC 窗口 OSD（等待连接/已连接/断开）+ 控制台日志；手机 UI 状态栏 |
| 权限处理 | MediaProjection 授权弹窗、Android 13+ 通知权限、前台服务 mediaProjection 类型 |
| 断连重试 | 手机端指数退避自动重连（1s→2s→4s→…上限 10s）；PC 端连接断开自动回到等待状态 |
| 常见异常 | 半包/粘包（协议带长度）、超大帧保护、发送积压丢帧（保实时）、防火墙/端口占用提示 |
| 反向控制（鼠标操作手机） | 新增 `T_INPUT` 消息 + 手机端 `MirrorAccessibilityService`（dispatchGesture 注入）；PC `display.py` 鼠标回调（单击/拖动/右键/滚轮） |
| 双向剪贴板同步 (v1.4) | `T_CLIP` 消息；PC 监控剪贴板自动外发，Android ClipboardManager 写入（Android 10+ 后台读剪贴板受系统限制，手机→PC 方向需 App 前台） |
| 文件传输 PC→手机 (v1.4) | `T_FILE_META/DATA` 分块传输 + 拖拽悬浮窗（tkinterdnd2）；手机端存 Download/ScreenMirror（MediaStore） |
| 音频同步投屏 (v1.4) | Android 10+ `AudioPlaybackCapture` 抓 PCM 48kHz 单声道 → `T_AUDIO` → PC sounddevice 播放（150ms 缓冲上限保声画同步） |
| H.264 硬编码 (v1.4) | 握手协商 `codec`；VirtualDisplay 直渲 MediaCodec input surface（8Mbps，GPU 零拷贝）；PC PyAV 流式解码；电脑不支持时自动回退 JPEG |
| TLS 加密 + 配对码 (v1.4) | PC 自签证书 + `SSLServerSocket`；手机输入电脑显示的 6 位配对码才可连接（`--no-auth` 关闭）；防同网未授权查看/控制 |
| 查看电脑画面 (v1.4) | PC 运行 `sender.py`（屏幕 → 手机），手机 App「查看电脑画面」模式收帧显示 + 点按/滑动反向控制 PC（pyautogui） |
| 性能优化（v1.2） | 采集分辨率长边缩放、收发线程分离、`TCP_NODELAY`、整帧单次 write、帧号去重、p50/p95 统计；详见 [`docs/performance.md`](docs/performance.md) |

## 五、快速开始

> **详细的逐步操作（含手机装 App、连不上怎么排查）见 [`使用说明.md`](使用说明.md)。**

**Windows 用户最简单的方式**：
- **只想用（电脑没装 Python）**：到 [Releases · v1.4.0](https://github.com/GaoOldMan/screen-mirror/releases/tag/v1.4.0) 下载 `ScreenMirror-Setup-1.4.0.exe` 双击安装，装完点桌面的「手机投屏(接收端)」。
  安装包已内置全部依赖（含 v1.4 新增的 PyAV / cryptography / sounddevice / tkinterdnd2 / pyautogui），支持直接覆盖旧版 1.3.0，卸载走「设置 → 应用」。
  构建方法见 [`docs/packaging.md`](docs/packaging.md)。
- **从源码运行（最新开发版）/ 本机开发调试**：下载本仓库源码后，双击根目录的 `start.bat`，首次自动装依赖，随后弹窗显示画面。
  
**macOS / Linux**：`bash start.sh`

启动脚本内置三级自愈：`preflight.py` 检查（含 OpenCV 窗口能力探测）→ 发现问题自动补装依赖 / 替换 headless 版 OpenCV → 仍不行才退出手动提示。若机器上有多个 Python，脚本会打印实际使用的解释器路径，装依赖请认准它（详见 `使用说明.md` Q2-1）。

命令行方式：

```bash
# 1. 电脑端启动接收服务（首次先装依赖）
cd pc-receiver
python -m pip install -r requirements.txt
python main.py                # 默认端口 9700，弹出预览窗口

# 2. 手机端：安装 android-app 编译出的 APK，打开 App：
#    - 自动发现或手动输入电脑 IP → 点击「开始投屏」
#    - 系统弹窗同意屏幕录制 → 状态栏出现投屏通知，PC 窗口即显示手机画面
```

无 Android 真机时可用模拟发送端验证电脑端：

```bash
python tests/fake_sender.py --host 127.0.0.1 --fps 20
python tests/fake_sender.py --drop-after 40 --reconnect   # 模拟断线重连
```

一键跑全部自动化测试（约 20 秒）：

```bash
python tests/run_all.py
# 5 个套件：协议单元 / 进程内集成 / 控制面 / 健壮性 / Android 静态检查
```

## 六、适配其他手机 / 电脑系统
- **换手机品牌**：采集与推流全部走标准 Android API，无需改动；仅需在系统设置中放行后台运行与通知。若需更高帧率，可在 `MirrorService.kt` 中把 JPEG 编码替换为 `MediaCodec` H.264 硬编码（协议层 `T_FRAME` 编码字段已预留）。
- **换电脑系统**：PC 端为纯 Python + OpenCV，Windows/macOS/Linux 通用；macOS 首次运行需在系统设置中允许 Python 访问局域网。
- **换网络环境**：只要能建立 TCP 即可，协议层与平台无关；跨网段需在路由器放行端口或改用 VPN/中转。

## 七、验证状态与已知限制

### 已实际验证（电脑端，本机真实运行）

| 套件 | 内容 | 结果 |
|---|---|---|
| `tests/test_protocol.py` | 组帧/切帧、粘包、逐字节半包、非法 MAGIC、超大帧 | 9/9 通过 |
| `tests/run_integration_test.py` | 握手时钟同步、收帧、延迟、BYE、断线重连 | 通过（回环延迟 ≤1ms，20fps 稳定） |
| `tests/test_control.py` | 画质/帧率 CTRL 下发、越界参数裁剪、第二客户端拒绝、端口占用报错 | 通过 |
| `tests/test_robustness.py` | OSD 绘制、10s 心跳超时掉线、非法数据断开后自恢复 | 通过 |
| `tests/test_discovery.py` | mDNS 广播可被扫描到（手机自动发现依赖此协议） | 通过 |
| `tests/test_perf.py` | 编码/解码/切帧/回环吞吐基准 + 单帧预算推算 | 通过（727x1600 Q90：编码 1.6ms、解码 2.7ms） |
| `tests/check_android_static.py` | 清单/资源/布局 ID/权限/依赖/易错 API/性能约束 | 38 项通过 |
| `start.bat` | 真实双击路径：环境检查 → 依赖安装 → 监听 → 收流 | 通过（20fps，延迟 0~1ms）|

真实进程链路（`main.py` + `fake_sender.py --heartbeat-thread --drop-after --reconnect`）实测：20fps、延迟 0~1ms、断线后自动恢复、协议错误 0 条。

### 尚未验证（需要真实手机环境）

- **真机性能数字待复测**：v1.2 的延迟/帧率优化已在代码与电脑侧基准上验证，
  手机侧真实编码耗时（OSD 的 `enc`）需装新 APK 后按 `docs/performance.md` 第 4.3 节逐项记录。
- **GUI 高帧率渲染**：60fps 档位下的窗口刷新流畅度建议按 4.3 节主观验收。
- **不同机型**：iQOO 15（1440×3168）已验证；其他分辨率/折叠屏按 `docs/test-plan.md` 第3层清单核对。

### 已知限制

- **发布包版本**：Releases 最新为 `v1.4.0`，已包含上面「核心功能对照」里的全部 v1.4 功能（H.264 硬编码、音频同步、双向剪贴板、文件传输、TLS 配对码、查看电脑画面）；旧的 `v1.3.0` 仍保留在 Releases 历史里。手机端 1.4.0 包名为 `com.gaoldman`（1.3.0 是 `com.example`），**不能覆盖安装**，需先卸载旧版 1.3.0 再装 1.4.0；电脑端 1.4.0 可直接覆盖 1.3.0。
- 单客户端模型：同一时刻只服务一台手机，第二台连接会被 `BYE busy` 拒绝；
- 仅支持同一局域网（跨公网 / 跨网段不在当前范围）；不支持 iOS 投屏（iOS 需 ReplayKit，另行实现）；
- 手机 → 电脑方向的剪贴板读取受 Android 10+ 系统限制，需要 App 在前台；
- H.264 硬编码为 8 Mbps，长时间投屏手机发热和耗电会上升（电脑端缺 PyAV 时自动回退到 JPEG）；
- 手机端 `soTimeout` 15s + 心跳 3s：极端弱网下（丢包 >80%）可能反复重连，属预期行为。

