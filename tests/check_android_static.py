# -*- coding: utf-8 -*-
"""Android 工程静态一致性检查（无 SDK 环境下的替代验证）。

检查项：
  1. Manifest 中声明的 Activity/Service 类文件是否存在
  2. Manifest 引用的主题 / 图标 / 字符串资源是否存在
  3. 布局中定义的 id 是否覆盖 MainActivity 的 findViewById
  4. 代码用到的危险权限是否都在 Manifest 声明
  5. 代码用到的 androidx 依赖是否在 build.gradle 中
  6. 已知易错 API（Kotlin ArrayDeque 的 Java 方法等）是否误用

运行: python check_android_static.py
"""
import os
import re
import sys
import xml.etree.ElementTree as ET

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "android-app")
SRC = os.path.join(ROOT, "app", "src", "main")
PKG = "com.gaoldman.screenmirror"
NS = "{http://schemas.android.com/apk/res/android}"

failures = []
checks = 0


def check(cond, label, detail=""):
    global checks
    checks += 1
    if cond:
        print("[PASS] %s" % label)
    else:
        print("[FAIL] %s %s" % (label, detail))
        failures.append(label)


def main():
    manifest_path = os.path.join(SRC, "AndroidManifest.xml")
    manifest = ET.parse(manifest_path).getroot()
    manifest_text = open(manifest_path, encoding="utf-8").read()

    # ---------- 1. 组件类文件 ----------
    kt_dir = os.path.join(SRC, "java", *PKG.split("."))
    kt_files = {f[:-3] for f in os.listdir(kt_dir) if f.endswith(".kt")}
    components = []
    for tag in ("activity", "service"):
        for el in manifest.iter(tag):
            name = el.get(NS + "name", "")
            components.append(name)
    for comp in components:
        simple = comp.split(".")[-1]
        check(simple in kt_files, "Manifest 组件 %s 对应 .kt 文件存在" % simple,
              "已找到: %s" % ", ".join(sorted(kt_files)))

    # Service 的 foregroundServiceType 必须为 mediaProjection（Android 14 要求）
    svc = next(manifest.iter("service"))
    check(svc.get(NS + "foregroundServiceType") == "mediaProjection",
          "Service 声明了 foregroundServiceType=mediaProjection")

    # ---------- 2. 资源引用 ----------
    res = os.path.join(SRC, "res")
    theme_matches = []
    for f in os.listdir(os.path.join(res, "values")):
        theme_matches += re.findall(r'<style name="([^"]+)"', open(os.path.join(res, "values", f), encoding="utf-8").read())
    app_tag = manifest.find("application")
    theme_ref = app_tag.get(NS + "theme", "").split("/")[-1]
    check(theme_ref in theme_matches, "主题 @style/%s 已定义" % theme_ref, "已定义: %s" % theme_matches)
    label_ref = app_tag.get(NS + "label", "").split("/")[-1]
    strings = open(os.path.join(res, "values", "strings.xml"), encoding="utf-8").read()
    check(label_ref in strings, "字符串 @string/%s 已定义" % label_ref)
    icon_ref = app_tag.get(NS + "icon", "").split("/")[-1]
    icon_path = os.path.join(res, "drawable", icon_ref + ".xml")
    check(os.path.exists(icon_path), "图标 @drawable/%s 存在" % icon_ref, icon_path)

    # ---------- 3. 布局 id 覆盖 findViewById ----------
    layout = open(os.path.join(res, "layout", "activity_main.xml"), encoding="utf-8").read()
    layout_ids = set(re.findall(r'@\+id/(\w+)', layout))
    activity_src = open(os.path.join(kt_dir, "MainActivity.kt"), encoding="utf-8").read()
    used_ids = set(re.findall(r'findViewById\(R\.id\.(\w+)\)', activity_src)) | \
               set(re.findall(r'R\.id\.(\w+)', activity_src))
    missing = used_ids - layout_ids
    check(not missing, "布局定义覆盖全部 findViewById（%d 个）" % len(used_ids),
          "缺失: %s" % missing)

    # ---------- 4. 权限声明 ----------
    needed = ["INTERNET", "FOREGROUND_SERVICE", "FOREGROUND_SERVICE_MEDIA_PROJECTION",
              "POST_NOTIFICATIONS", "ACCESS_NETWORK_STATE"]
    for perm in needed:
        declared = ("android.permission." + perm) in manifest_text
        used = perm.split("_")[0].lower() in activity_src.lower() or perm in ("INTERNET", "ACCESS_NETWORK_STATE", "FOREGROUND_SERVICE", "FOREGROUND_SERVICE_MEDIA_PROJECTION")
        if used:
            check(declared, "权限 %s 已声明" % perm)

    # ---------- 5. androidx 依赖 ----------
    gradle = open(os.path.join(ROOT, "app", "build.gradle"), encoding="utf-8").read()
    deps = {"appcompat": "androidx.appcompat", "core-ktx": "androidx.core:core-ktx",
            "material": "com.google.android.material"}
    all_kt = "\n".join(open(os.path.join(kt_dir, f), encoding="utf-8").read() for f in os.listdir(kt_dir))
    for key, coord in deps.items():
        if coord in all_kt:
            check(key in gradle, "依赖 %s 已配置（代码有引用）" % coord)

    sdk = re.search(r"minSdk\s+(\d+)", gradle)
    target = re.search(r"targetSdk\s+(\d+)", gradle)
    check(sdk and int(sdk.group(1)) >= 26, "minSdk >= 26（MediaProjection 稳定可用）",
          sdk.group(0) if sdk else "缺失")
    check(target and int(target.group(1)) >= 33, "targetSdk >= 33（覆盖通知权限新规）",
          target.group(0) if target else "缺失")

    # ---------- 6. 已知易错 API ----------
    stream_src = open(os.path.join(kt_dir, "StreamClient.kt"), encoding="utf-8").read()
    check(".pollFirst(" not in stream_src,
          "未误用 Java ArrayDeque 的 pollFirst（Kotlin ArrayDeque 无此方法）")
    check("synchronized(sendLock)" in stream_src,
          "手机端写 socket 已加锁（心跳/帧双线程）")
    # 精确取 handshake 函数体（到下一个成员函数声明为止）。
    # 用正则定位函数边界，而不是硬编码"下一个函数叫什么"——
    # 后者在函数重命名/调序后会退化成"取到文件末尾"，检查就悄悄失效了。
    hs_body = re.split(r"\n\s+(?:private|public|internal|protected)\s+fun\s+",
                       stream_src.split("private fun handshake", 1)[1], 1)[0]
    check("out.flush()" in hs_body,
          "握手 HELLO 后立即 flush（否则电脑端收不到）")

    # ---- v1.2 性能约束：这些改动一旦回退，延迟会立刻打回原形 ----
    check("startReader" in stream_src and "sm-recv" in stream_src,
          "收包走独立线程（控制指令不被发帧循环阻塞）")
    check("input.available()" not in stream_src,
          "未回退成 available() 轮询收包（静态画面时控制会延迟上百毫秒）")
    check(stream_src.index("out.write(buf, 0, size)") > 0,
          "整帧（头+JPEG）一次 write 发出，减少小包与系统调用")
    check("QUEUE_CAP = 2" in stream_src,
          "发送队列容量为 2（积压超过 2 帧就是纯延迟）")

    service_src = open(os.path.join(kt_dir, "MirrorService.kt"), encoding="utf-8").read()
    check("captureHandler = Handler(captureThread.looper)" in service_src,
          "采集 Handler 已初始化到独立线程")
    check(service_src.index("acquireLatestImage") < service_src.index("minFrameIntervalNanos)"),
          "先取图再节流（避免 ImageReader 缓冲耗尽）")
    check("startForeground(NOTIFY_ID, notify, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)" in service_src,
          "Android 14+ 前台服务类型已声明")
    # Android 14+ 必须在 createVirtualDisplay 之前注册 MediaProjection.Callback
    # 只匹配真实调用（带点号和括号），避免命中注释里的同名字样
    check(service_src.index(".registerCallback(") < service_src.index(".createVirtualDisplay("),
          "先注册 MediaProjection.Callback 再建虚拟屏（Android 14+ 否则抛异常）")
    # ImageReader 给 RGBA 字节，ARGB_8888 的 Bitmap 在内存里同样是 R,G,B,A，
    # 因此可以整块 memcpy；若有人改回 setPixels(IntArray) 就必须同时补上 R/B 交换。
    check("copyPixelsFromBuffer" in service_src,
          "像素走整块拷贝（copyPixelsFromBuffer），不再逐像素处理")
    check("setPixels" not in service_src or "0xFF00FF00" in service_src,
          "若使用 setPixels 则必须交换 R/B 通道（否则紫色变粉红）")
    check("setPixels(px, 0, w, 0, 0, w, copied)" in service_src,
          "降级路径必须整幅一次 setPixels（逐行调用 1600 次 JNI，实测 20ms/帧）")
    check("computeCaptureSize" in service_src and "EXTRA_LONG_SIDE" in service_src,
          "采集分辨率按长边缩放（编码量随像素数下降，是延迟最大的一笔优化）")
    check("image.timestamp" in service_src,
          "帧时间戳取硬件采集时刻（延迟统计包含编码耗时，不做假账）")

    # ---- 反向控制（无障碍服务）----
    a11y_cfg = os.path.join(SRC, "res", "xml", "accessibility_service_config.xml")
    check(os.path.exists(a11y_cfg), "无障碍服务配置文件存在")
    if os.path.exists(a11y_cfg):
        cfg = open(a11y_cfg, encoding="utf-8").read()
        check('android:canPerformGestures="true"' in cfg,
              "已声明 canPerformGestures（否则 dispatchGesture 被系统拒绝）")

    a11y_kt = os.path.join(kt_dir, "MirrorAccessibilityService.kt")
    check(os.path.exists(a11y_kt), "无障碍服务实现文件存在")
    if os.path.exists(a11y_kt):
        a11y_src = open(a11y_kt, encoding="utf-8").read()
        check("dispatchGesture" in a11y_src, "用 dispatchGesture 注入手势")
        check(a11y_src.count("companion object") == 1,
              "Kotlin 类只能有一个 companion object（多个会编译失败）")

    check("MirrorAccessibilityService" in manifest_text
          and "BIND_ACCESSIBILITY_SERVICE" in manifest_text,
          "清单已注册无障碍服务并声明绑定权限")
    check("T_INPUT" in stream_src, "推流客户端已处理 T_INPUT 控制消息")

    # ---- 控制回执（诊断"点了没反应"到底卡在哪一环）----
    if os.path.exists(a11y_kt):
        check("GestureResultCallback" in a11y_src,
              "手势注入带结果回调（否则分不清'送达'和'被系统取消'）")
        check("onCancelled" in a11y_src,
              "处理 onCancelled（窗口被遮挡/安全页面的典型表现）")
        check("stateListener" in a11y_src,
              "无障碍服务状态变化要通知 UI（否则按钮文案会停在旧状态）")
    check("T_INPUT_ACK = 9" in stream_src and "fun reportInputResult" in stream_src,
          "推流客户端支持回传手势执行结果（T_INPUT_ACK）")
    if os.path.exists(a11y_kt):
        check("getRealMetrics" in a11y_src,
              "注入坐标必须用 getRealMetrics（与 MirrorService 采集同源，"
              "改用 maximumWindowMetrics 会整屏按比例偏移）")
    ack_body = stream_src.split("private fun sendAck")[1].split("// ---------------- 帧收发原语")[0]
    check("synchronized(sendLock)" in ack_body,
          "回执写 socket 必须与帧/心跳共用 sendLock（否则字节交错成非法帧）")
    check("ackExec.execute" in ack_body,
          "回执在独立线程发送（主线程写阻塞会卡界面甚至 ANR）")

    print("\n共 %d 项检查，失败 %d 项" % (checks, len(failures)))
    if failures:
        print("失败项:", failures)
        sys.exit(1)
    print("Android 静态检查全部通过 ✓")


if __name__ == "__main__":
    main()
