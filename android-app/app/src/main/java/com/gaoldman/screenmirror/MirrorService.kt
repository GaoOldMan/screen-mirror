package com.gaoldman.screenmirror

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Bitmap
import android.graphics.PixelFormat
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.Image
import android.media.ImageReader
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.SystemClock
import android.util.DisplayMetrics
import android.util.Log
import android.view.WindowManager
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.max
import kotlin.math.roundToInt

/**
 * 投屏前台服务：MediaProjection 采集屏幕 → JPEG 编码 → StreamClient 推流。
 *
 * 生命周期：
 *  startService(intent) 必须携带 resultCode + data（屏幕录制授权结果）以及 host/port；
 *  stopService / stopSelf 结束并释放全部资源。
 *
 * 性能设计（v1.2）：
 *  1. 采集分辨率按"长边上限"缩放（虚拟屏直接以目标尺寸创建）。JPEG 编码量与像素数成正比，
 *     长边从 3168 降到 1600 后像素数只剩约 1/4，编码耗时和带宽同步降到 1/4 —— 这是端到端
 *     延迟最大的一笔优化，且因为电脑窗口只显示几百像素宽，肉眼几乎不损失清晰度。
 *  2. Bitmap / 直连 ByteBuffer / ByteArrayOutputStream 全部跨帧复用，杜绝每帧 MB 级垃圾。
 *  3. 像素搬运走整块 memcpy（copyPixelsFromBuffer），不再逐像素做 R/B 交换。
 *  4. 帧时间戳取 Image.getTimestamp()（硬件采集时刻），使电脑端显示的延迟包含编码耗时，
 *     不再"看起来只有 5ms"。
 *  5. UI 日志限频到 1 次/秒（原来每帧一次，60fps 会把 TextView 撑爆）。
 */
class MirrorService : Service() {

    companion object {
        private const val TAG = "MirrorService"
        private const val CHANNEL_ID = "mirror_channel"
        private const val NOTIFY_ID = 1
        const val EXTRA_RESULT_CODE = "resultCode"
        const val EXTRA_DATA = "data"          // Intent(grant result)
        const val EXTRA_HOST = "host"
        const val EXTRA_PORT = "port"
        const val EXTRA_PAIRING = "pairing_code"
        const val EXTRA_LONG_SIDE = "longSide" // 采集长边像素上限，0 = 原始分辨率
        const val ACTION_STOP = "com.gaoldman.screenmirror.STOP"

        /** 默认采集长边。1600 ≈ 727x1600（1440x3168 的机器），编码量约为原分辨率 1/4。 */
        const val DEFAULT_LONG_SIDE = 1600

        /** 供 UI 监听的状态回调（单实例服务，静态引用足够）。 */
        @Volatile var statusListener: ((String) -> Unit)? = null
        /** 供 UI 监听的统计回调（已限频到 1 次/秒）。 */
        @Volatile var statsListener: ((String) -> Unit)? = null
    }

    private var projection: MediaProjection? = null
    private var virtualDisplay: VirtualDisplay? = null
    private var imageReader: ImageReader? = null
    private var streamClient: StreamClient? = null
    private val captureThread = HandlerThread("sm-capture").also { it.start() }
    private var captureHandler: Handler? = null

    // 画质参数（可被电脑端 CTRL 调整）
    @Volatile private var jpegQuality = 90
    @Volatile private var targetFps = 60
    @Volatile private var minFrameIntervalNanos = 1000L * 1000L / 60
    private var lastCaptureNanos = 0L
    private var geometryLogged = false   // 图像排布信息只打印一次

    // 采集尺寸（虚拟屏尺寸，可能小于真实屏幕）
    private var captureW = 0
    private var captureH = 0

    // 跨帧复用的缓冲：Bitmap + 行对齐中转 + 逐行像素数组 + JPEG 输出流
    private var frameBitmap: Bitmap? = null
    private var rowScratch: ByteBuffer? = null
    private var rowPixels: IntArray? = null
    private val jpegOut = ByteArrayOutputStream(192 * 1024)

    /**
     * 整块 memcpy 是否可用。
     *
     * `Bitmap.copyPixelsFromBuffer` 依赖 native 实现，个别 ROM 对 direct Buffer
     * 支持不佳（会抛 IllegalArgumentException/RuntimeException）。失败一次就永久
     * 降级到 setPixels 路径，避免每帧都试一遍再抛异常。
     */
    @Volatile private var fastCopyOk = true

    /** 采集异常已提示次数：打到 UI 上，否则"投屏中但白屏"完全无从排查。 */
    private var captureErrorShown = 0

    // 统计（1 秒汇总一次，避免每帧刷 UI）
    private var statFrames = 0
    private var statDropped = 0
    private var statEncodeNanos = 0L
    private var statLastAt = 0L

    // ---------- 双向剪贴板同步 ----------
    // Android 10+ 限制：后台 App 不能读剪贴板（需输入法/焦点窗口）。
    // 因此「手机 -> 电脑」方向只在 App 处于前台时生效；「电脑 -> 手机」始终可用。
    private var clipLastFromPc: String? = null   // 刚从电脑收到并写入手机的文本（防回环）
    private var clipListenerRegistered = false

    /** 本轮投屏使用的配对码；非空 = 电脑端 TLS + 鉴权。 */
    @Volatile private var pendingPairingCode: String? = null

    private val clipListener = ClipboardManager.OnPrimaryClipChangedListener {
        sendClipboardToPc()
    }

    /** 本机剪贴板变化 -> 发给电脑。App 无焦点时系统根本不会回调，天然安全。 */
    private fun sendClipboardToPc() {
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return
        val clip = cm.primaryClip ?: return
        val text = clip.getItemAt(0).coerceToText(this)?.toString() ?: return
        if (text.isEmpty() || text.length > 1_000_000) return
        if (text == clipLastFromPc) return        // 自己刚写进去的，别再发回去
        streamClient?.sendClip(text)
    }

    /** 电脑 -> 手机：主线程写入剪贴板。 */
    private fun applyClipFromPc(text: String) {
        runOnUiThreadCompat {
            clipLastFromPc = text
            val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return@runOnUiThreadCompat
            cm.setPrimaryClip(ClipData.newPlainText("screen-mirror", text))
        }
    }

    private inline fun runOnUiThreadCompat(crossinline block: () -> Unit) {
        mainHandler.post { block() }
    }

    private val mainHandler = Handler(android.os.Looper.getMainLooper())

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        // 采集回调必须跑在独立线程：放在主线程会阻塞 UI 且拖慢编码
        captureHandler = Handler(captureThread.looper)
        statLastAt = SystemClock.elapsedRealtime()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopSelf()
            return START_NOT_STICKY
        }
        val resultCode = intent?.getIntExtra(EXTRA_RESULT_CODE, Int.MIN_VALUE) ?: Int.MIN_VALUE
        val data = intent?.getParcelableExtra<Intent>(EXTRA_DATA)
        val host = intent?.getStringExtra(EXTRA_HOST)
        val port = intent?.getIntExtra(EXTRA_PORT, 9700) ?: 9700
        val longSide = intent?.getIntExtra(EXTRA_LONG_SIDE, DEFAULT_LONG_SIDE) ?: DEFAULT_LONG_SIDE
        val pairingCode = intent?.getStringExtra(EXTRA_PAIRING)?.takeIf { it.isNotBlank() }
        if (data == null || resultCode == Int.MIN_VALUE || host.isNullOrBlank()) {
            Log.e(TAG, "缺少授权结果或目标地址，服务退出")
            stopSelf()
            return START_NOT_STICKY
        }

        pendingPairingCode = pairingCode
        try {
            startForegroundWithNotification()
            startProjection(resultCode, data, longSide)
            startStreaming(host, port)
            startAudioCapture()
        } catch (e: Exception) {
            // 任何一步失败都写进 UI 日志，避免"点了没反应"这种无声失败
            Log.e(TAG, "启动投屏失败", e)
            statsListener?.invoke("启动失败: ${e.javaClass.simpleName}: ${e.message}")
            stopSelf()
        }
        return START_NOT_STICKY
    }

    // ---------- 前台通知（Android 13+ 必须有通知才能跑前台服务） ----------

    private fun startForegroundWithNotification() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "屏幕投屏", NotificationManager.IMPORTANCE_LOW)
                    .apply { description = "正在将屏幕投屏到电脑" }
            )
        }
        val notify = Notification.Builder(this, CHANNEL_ID)
            .setContentTitle("屏幕投屏运行中")
            .setContentText("正在向电脑传输屏幕画面")
            .setSmallIcon(android.R.drawable.ic_menu_share)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            // Android 14+：必须在启动时声明 mediaProjection 类型
            startForeground(NOTIFY_ID, notify, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
        } else {
            startForeground(NOTIFY_ID, notify)
        }
    }

    // ---------- 屏幕采集 ----------

    /** 长边上限 → 实际采集尺寸（只缩小不放大，宽高对齐到偶数，编码器友好）。 */
    private fun computeCaptureSize(srcW: Int, srcH: Int, longSide: Int): Pair<Int, Int> {
        val longEdge = max(srcW, srcH)
        if (longSide <= 0 || longEdge <= longSide) return even(srcW) to even(srcH)
        val s = longSide.toDouble() / longEdge
        return even((srcW * s).roundToInt()) to even((srcH * s).roundToInt())
    }

    private fun even(v: Int): Int = (if (v % 2 == 0) v else v - 1).coerceAtLeast(2)

    private fun startProjection(resultCode: Int, data: Intent, longSide: Int) {
        val wm = getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val metrics = DisplayMetrics()
        @Suppress("DEPRECATION")
        wm.defaultDisplay.getRealMetrics(metrics)
        val srcW = metrics.widthPixels
        val srcH = metrics.heightPixels
        val srcDpi = metrics.densityDpi

        val (w, h) = computeCaptureSize(srcW, srcH, longSide)
        val dpi = if (srcW == w) srcDpi else (srcDpi.toDouble() * w / srcW).roundToInt().coerceAtLeast(72)
        captureW = w
        captureH = h
        prepareBuffers(w, h)

        val mpm = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        val proj = mpm.getMediaProjection(resultCode, data)
        projection = proj

        // Android 14+ 硬性要求：必须在 createVirtualDisplay 之前注册回调，
        // 否则抛 SecurityException（服务启动即崩，手机电脑都毫无反应）。
        proj?.registerCallback(object : MediaProjection.Callback() {
            override fun onStop() {
                // 用户在系统通知里手动停止投屏
                Log.i(TAG, "MediaProjection stopped by user")
                stopSelf()
            }
        }, captureHandler)

        // maxImages=3：编码期间生产者还有缓冲可用，避免虚拟屏在采集线程上阻塞等待；
        // 积压由 acquireLatestImage() 兜底（永远只取最新，旧的自动丢弃）。
        val reader = ImageReader.newInstance(w, h, PixelFormat.RGBA_8888, 3)
        imageReader = reader

        virtualDisplay = proj?.createVirtualDisplay(
            "ScreenMirror", w, h, dpi,
            DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
            reader.surface, null, captureHandler
        )

        updateFrameInterval(targetFps)
        reader.setOnImageAvailableListener({ readerOrNull ->
            var image: Image? = null
            try {
                // 必须先取出图像再判断节流：跳过时不取图会让 ImageReader 缓冲耗尽，画面卡住
                image = readerOrNull.acquireLatestImage() ?: return@setOnImageAvailableListener
                val now = SystemClock.elapsedRealtimeNanos()
                if (now - lastCaptureNanos < minFrameIntervalNanos) {
                    image.close()                       // 本帧丢弃，释放缓冲
                    image = null
                    statDropped++                       // 帧率节流主动丢帧（不是网络拥塞）
                    return@setOnImageAvailableListener
                }
                lastCaptureNanos = now
                val captureTsMs = captureWallClockMs(image)   // 采集时刻（含编码前的排队时间）
                val t0 = SystemClock.elapsedRealtimeNanos()
                val jpeg = encodeJpeg(image, w, h)
                val encNanos = SystemClock.elapsedRealtimeNanos() - t0
                image.close(); image = null

                // 时间戳换算到电脑时钟域（握手同步的偏移）
                streamClient?.enqueue(
                    StreamClient.Frame(captureTsMs + (streamClient?.clockOffsetMs ?: 0), jpeg)
                )
                streamClient?.noteEncode(encNanos / 1_000_000.0)
                reportStats(encNanos, jpeg.size)
            } catch (e: Exception) {
                Log.w(TAG, "capture frame failed", e)
                // 采集异常原本只写 logcat，用户完全看不到，表现就是"投屏中但永远白屏"。
                // 前 3 次打到 App 日志区（限次，避免每秒刷屏），让问题可见。
                if (captureErrorShown < 3) {
                    captureErrorShown++
                    statsListener?.invoke(
                        "采集失败: ${e.javaClass.simpleName}: ${e.message}（第 ${captureErrorShown} 次）")
                }
                try { image?.close() } catch (_: Exception) {}
            }
        }, captureHandler)
    }

    /**
     * 图像硬件时间戳 → 手机本地墙钟毫秒（与 System.currentTimeMillis 同域）。
     *
     * Image.getTimestamp() 是 CLOCK_MONOTONIC（elapsedRealtimeNanos）域内的采集时刻，
     * 用它算出的延迟包含"采集→编码→传输"，比在编码完成后才取时间戳诚实得多。
     * 个别设备/ROM 返回 0，退化为当前时间。
     */
    private fun captureWallClockMs(image: Image): Long {
        val nowWall = System.currentTimeMillis()
        val tsNs = try { image.timestamp } catch (_: Throwable) { 0L }
        if (tsNs <= 0L) return nowWall
        val nowNs = SystemClock.elapsedRealtimeNanos()
        val ageMs = (nowNs - tsNs) / 1_000_000L
        // 时钟异常（负数或离谱的大值）时不信硬件时间戳
        if (ageMs < 0 || ageMs > 5_000) return nowWall
        return nowWall - ageMs
    }

    /** 预分配 Bitmap / 行拷贝中转缓冲。只在尺寸变化时重建。 */
    private fun prepareBuffers(w: Int, h: Int) {
        val cur = frameBitmap
        if (cur == null || cur.width != w || cur.height != h || cur.isRecycled) {
            try { cur?.recycle() } catch (_: Exception) {}
            frameBitmap = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888)
            rowScratch = ByteBuffer.allocateDirect(w * h * 4).order(ByteOrder.LITTLE_ENDIAN)
        }
    }

    /**
     * RGBA_8888 Image → JPEG 字节。
     *
     * 两条拷贝路径，**自动降级**：
     *   快速路径：按行 memcpy 到紧凑缓冲，再 copyPixelsFromBuffer 整块拷进 Bitmap。
     *   兼容路径：逐行读成 IntArray、交换 R/B、setPixels —— 慢一些，但在各家 ROM 上都验证过。
     *
     * 为什么必须留兼容路径：copyPixelsFromBuffer 走的是 native 实现，个别机型/ROM
     * 对 direct Buffer 支持不佳会直接抛异常。一旦抛了就整条采集线程报废，
     * 表现是"手机显示已连接、电脑永远白屏"，且日志只有一行 geometry，极难排查。
     */
    private fun encodeJpeg(image: Image, screenW: Int, screenH: Int): ByteArray {
        val plane = image.planes[0]
        val rowStride = plane.rowStride
        val pixelStride = plane.pixelStride
        val buffer = plane.buffer
        val bitmap = frameBitmap ?: Bitmap.createBitmap(screenW, screenH, Bitmap.Config.ARGB_8888)
                .also { frameBitmap = it }

        // 首帧打印一次像素排布信息，便于确认走的是哪条分支（排障用，不刷屏）
        if (!geometryLogged) {
            geometryLogged = true
            val branch = when {
                pixelStride != 4 -> "逐行 setPixels"
                rowStride == screenW * 4 -> "整块拷贝"
                fastCopyOk -> "逐行拼接后整块拷贝（失败会自动降级）"
                else -> "逐行 setPixels（已降级）"
            }
            statsListener?.invoke("图像 ${screenW}x$screenH 采集 ${captureW}x$captureH " +
                    "rowStride=$rowStride 期望=${screenW * pixelStride}（$branch）")
        }

        if (pixelStride != 4) {
            // 理论上 RGBA_8888 不会走到这里；保守退化
            copyRowsRgb(buffer, rowStride, screenW, screenH, bitmap)
        } else if (rowStride == screenW * 4) {
            // 无行对齐：整块 memcpy。plane buffer 的 limit 未必等于整幅大小，先校验。
            buffer.position(0)
            val need = screenW * screenH * 4
            val ok = try {
                if (buffer.remaining() >= need) {
                    bitmap.copyPixelsFromBuffer(buffer); true
                } else false
            } catch (e: Exception) {
                Log.w(TAG, "整块拷贝失败: ${e.javaClass.simpleName}: ${e.message}")
                false
            }
            if (!ok) copyRowsRgb(buffer, rowStride, screenW, screenH, bitmap)
        } else if (fastCopyOk && copyRowsFast(buffer, rowStride, screenW, screenH, bitmap)) {
            // 快速路径成功，什么都不用做
        } else {
            // 快速路径不可用（或本次失败）：永久降级，后续帧直接走兼容路径
            fastCopyOk = false
            copyRowsRgb(buffer, rowStride, screenW, screenH, bitmap)
        }

        // 复用同一个 BAOS：容量涨到最大值后不再分配，避免每帧几十 KB 的垃圾
        jpegOut.reset()
        bitmap.compress(Bitmap.CompressFormat.JPEG, jpegQuality, jpegOut)
        return jpegOut.toByteArray()
    }

    /**
     * 快速路径：逐行 memcpy 到紧凑 RGBA 缓冲，再整块拷进 Bitmap。失败返回 false。
     *
     * 越界不再"静默 break"——静默会产出半幅画面且看不出原因；
     * 抛出来让上层降级到 setPixels，至少能出画面。
     */
    private fun copyRowsFast(src: ByteBuffer, rowStride: Int, w: Int, h: Int, dst: Bitmap): Boolean {
        return try {
            val scratch = rowScratch ?: ByteBuffer.allocateDirect(w * h * 4)
                    .order(ByteOrder.LITTLE_ENDIAN).also { rowScratch = it }
            val rowLen = w * 4
            val capacity = src.capacity()
            // 用 duplicate() 改 position/limit，原 buffer 一个字节都不动
            val row = src.duplicate()
            scratch.clear()
            for (y in 0 until h) {
                val start = y * rowStride
                if (start + rowLen > capacity) {
                    throw IllegalStateException("行越界 y=$y start=$start 容量=$capacity")
                }
                row.position(start)
                row.limit(start + rowLen)
                scratch.position(y * rowLen)
                scratch.put(row)
            }
            scratch.position(0)
            scratch.limit(w * h * 4)
            dst.copyPixelsFromBuffer(scratch)
            true
        } catch (e: Exception) {
            Log.w(TAG, "快速拷贝失败，降级为逐行 setPixels: ${e.javaClass.simpleName}: ${e.message}")
            false
        }
    }

    /**
     * 兼容路径：逐行读成 int，交换 R/B 后 setPixels。
     *
     * ImageReader 给的是 R,G,B,A 字节，按小端读成 int 就是 A|B|G|R，
     * 而 setPixels 要 A|R|G|B —— 必须交换，否则紫色变粉红。
     * 这条路径在 1.1.0 上已真机验证过，作为最后的兜底。
     *
     * 性能：早期版本每行调一次 setPixels，1600 行就是 1600 次 JNI 调用 +
     * 1600 次 slice() 分配，实测约 20ms/帧（帧率只有 11）。改成
     * 「整幅读进一个 IntArray → 遍历一遍换通道 → 一次 setPixels」，
     * 只剩 1 次 JNI 和 1 次 4.6MB memcpy，实测降到 6~8ms。
     */
    private fun copyRowsRgb(src: ByteBuffer, rowStride: Int, w: Int, h: Int, dst: Bitmap) {
        val need = w * h
        var px = rowPixels
        if (px == null || px.size != need) {
            px = IntArray(need)
            rowPixels = px
        }
        val capacity = src.capacity()
        val rowLen = w * 4
        // duplicate() 只改视图的 position/limit，原 buffer 不动（动了会抛异常打死采集线程）
        val view = src.duplicate().order(ByteOrder.LITTLE_ENDIAN)
        var copied = 0
        for (y in 0 until h) {
            val start = y * rowStride
            if (start + rowLen > capacity) break
            view.limit(start + rowLen)
            view.position(start)
            view.asIntBuffer().get(px, y * w, w)
            copied++
        }
        val n = copied * w
        for (i in 0 until n) {
            val p = px[i]
            px[i] = (p and 0xFF00FF00.toInt()) or
                    ((p and 0x000000FF) shl 16) or
                    ((p ushr 16) and 0xFF)
        }
        if (copied > 0) dst.setPixels(px, 0, w, 0, 0, w, copied)
        if (copied < h) Log.w(TAG, "降级路径只拷到 $copied/$h 行（rowStride=$rowStride 容量=$capacity）")
    }

    /** 每帧小统计 + 1 秒一次的 UI 汇报（60fps 下每帧刷 UI 会把界面拖死）。 */
    private fun reportStats(encNanos: Long, jpegBytes: Int) {
        statFrames++
        statEncodeNanos += encNanos
        val now = SystemClock.elapsedRealtime()
        val elapsed = now - statLastAt
        if (elapsed < 1000) return
        val fps = statFrames * 1000f / elapsed
        val avgEnc = if (statFrames > 0) statEncodeNanos / 1_000_000.0 / statFrames else 0.0
        statsListener?.invoke(
            "%.0f fps | %dx%d | 编码%.1fms | %.0fKB/帧 | Q%d | 节流丢帧%d"
                .format(fps, captureW, captureH, avgEnc, jpegBytes / 1024f, jpegQuality, statDropped)
        )
        statFrames = 0
        statDropped = 0
        statEncodeNanos = 0
        statLastAt = now
    }

    // ---------- 推流 ----------

    private fun startStreaming(host: String, port: Int) {
        val client = StreamClient(
            host = host,
            port = port,
            deviceName = "%s %s".format(Build.MANUFACTURER, Build.MODEL),
            screenW = captureW,
            screenH = captureH,
            onStatus = { text -> statusListener?.invoke(text) },
            onQualityChanged = { fps, quality ->
                if (fps > 0) updateFrameInterval(fps)
                if (quality > 0) jpegQuality = quality
            },
            onClipReceived = { text -> applyClipFromPc(text) },
            onCodecNegotiated = { codec -> switchCodec(codec) },
            onFileEvent = { name, done, msg ->
                runOnUiThreadCompat { statusListener?.invoke("$name: $msg") }
            },
            appContext = applicationContext,
            pairingCode = pendingPairingCode,
        )
        streamClient = client
        registerClipListener()
        client.start()
    }

    /** 注册系统剪贴板监听（只注册一次；手机->电脑方向依赖前台焦点）。 */
    private fun registerClipListener() {
        if (clipListenerRegistered) return
        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return
        try {
            cm.addPrimaryClipChangedListener(clipListener)
            clipListenerRegistered = true
        } catch (_: Exception) {
        }
    }

    // ---------- H.264 硬编码（协商成功后从 JPEG 路径切换） ----------

    private var encoder: android.media.MediaCodec? = null
    private var encoderThread: Thread? = null
    private var encoderConfig: ByteArray? = null   // SPS/PPS：每个关键帧前都要带上

    /**
     * 编码协商回调（StreamClient 握手线程）：
     *   "h264" = 电脑端 PyAV 可用 -> 切硬件编码（8Mbps，延迟/带宽/画质全面优于 JPEG）；
     *   "jpeg" = 电脑不支持 -> 保持现有 JPEG 路径不动。
     * 切换必须落在采集线程上（VirtualDisplay.setSurface 非线程安全）。
     */
    private fun switchCodec(codec: String) {
        if (codec == "h264") {
            captureHandler?.post { enableH264() }
        }
    }

    private fun enableH264() {
        if (encoder != null || virtualDisplay == null) return
        try {
            val format = android.media.MediaFormat.createVideoFormat("video/avc", captureW, captureH).apply {
                setInteger(android.media.MediaFormat.KEY_BIT_RATE, 8_000_000)
                setInteger(android.media.MediaFormat.KEY_FRAME_RATE, 30)
                setInteger(android.media.MediaFormat.KEY_I_FRAME_INTERVAL, 2)
                setInteger(android.media.MediaFormat.KEY_COLOR_FORMAT,
                    android.media.MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            }
            val enc = android.media.MediaCodec.createEncoderByType("video/avc")
            enc.configure(format, null, null, android.media.MediaCodec.CONFIGURE_FLAG_ENCODE)
            val inputSurface = enc.createInputSurface()
            enc.start()
            encoder = enc
            // 屏幕画面直接渲染进编码器输入 Surface：GPU 零拷贝，不再走 Bitmap/JPEG
            virtualDisplay?.surface = inputSurface
            imageReader?.close()
            imageReader = null
            encoderThread = Thread({ encoderLoop(enc) }, "sm-h264enc").apply {
                isDaemon = true; start()
            }
            Log.i(TAG, "H.264 硬编码已启用 (%dx%d @8Mbps)", captureW, captureH)
            statsListener?.invoke("已切换 H.264 硬编码 (8Mbps)")
        } catch (e: Exception) {
            // 编码器创建失败：保持 JPEG 路径（ImageReader 还活着，采集继续）
            Log.w(TAG, "H.264 启用失败，回退 JPEG: ${e.message}")
            try { encoder?.stop() } catch (_: Exception) {}
            encoder = null
            statsListener?.invoke("H.264 不可用，保持 JPEG 模式")
        }
    }

    /** 编码器输出泵：NALU -> 帧队列（复用 Frame/队列/节流/重连机制）。 */
    private fun encoderLoop(enc: android.media.MediaCodec) {
        val info = android.media.MediaCodec.BufferInfo()
        val offset = streamClient?.clockOffsetMs ?: 0L
        while (!Thread.currentThread().isInterrupted) {
            try {
                val idx = enc.dequeueOutputBuffer(info, 10_000)
                when {
                    idx == android.media.MediaCodec.INFO_TRY_AGAIN_LATER -> Unit
                    idx == android.media.MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> Unit
                    idx >= 0 -> {
                        val buf = enc.getOutputBuffer(idx) ?: continue
                        val data = ByteArray(info.size)
                        buf.position(info.offset)
                        buf.get(data)
                        enc.releaseOutputBuffer(idx, false)
                        if (info.flags and android.media.MediaCodec.BUFFER_FLAG_CODEC_CONFIG != 0L) {
                            // SPS/PPS：缓存起来，每个关键帧前都带（丢包后画面才能自愈）
                            encoderConfig = data
                            streamClient?.enqueue(StreamClient.Frame(
                                System.currentTimeMillis() + offset, data))
                            continue
                        }
                        if (info.size <= 0) continue
                        val payload: ByteArray =
                            if (info.flags and android.media.MediaCodec.BUFFER_FLAG_KEY_FRAME != 0L && encoderConfig != null)
                                encoderConfig!! + data       // 关键帧前置 SPS/PPS
                            else data
                        streamClient?.enqueue(StreamClient.Frame(
                            System.currentTimeMillis() + offset, payload))
                        statFrames++
                    }
                }
            } catch (_: InterruptedException) {
                break
            } catch (e: Exception) {
                Log.w(TAG, "encoder loop error: ${e.message}")
                break
            }
        }
    }

    private fun stopH264() {
        try { encoderThread?.interrupt() } catch (_: Exception) {}
        encoderThread = null
        try { encoder?.stop() } catch (_: Exception) {}
        try { encoder?.release() } catch (_: Exception) {}
        encoder = null
    }

    // ---------- 音频采集（API 29+，随 MediaProjection 授权附带） ----------    private var audioRecord: android.media.AudioRecord? = null
    private var audioThread: Thread? = null

    /**
     * 采集系统音频（媒体播放声）并推给电脑端。
     *
     *  - AudioPlaybackCaptureConfiguration 绑定本次 MediaProjection 授权，
     *    只捕 USAGE_MEDIA（视频/游戏/音乐），不会把通话、提示音传过去；
     *  - 48kHz 单声道 16bit：说话人/视频语音足够，带宽只有 ~96KB/s；
     *  - 静默失败：音频只是增强体验，任何异常都不应中断视频投屏。
     */
    private fun startAudioCapture() {
        if (Build.VERSION.SDK_INT < 29) {
            Log.i(TAG, "音频采集需要 Android 10+，跳过")
            return
        }
        try {
            val projection = projection ?: return
            val captureCfg = android.media.projection.AudioPlaybackCaptureConfiguration.Builder(projection)
                .addMatchingUsage(android.media.AudioAttributes.USAGE_MEDIA)
                .addMatchingUsage(android.media.AudioAttributes.USAGE_GAME)
                .addMatchingUsage(android.media.AudioAttributes.USAGE_UNKNOWN)
                .build()
            val format = android.media.AudioFormat.Builder()
                .setEncoding(android.media.AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(48000)
                .setChannelMask(android.media.AudioFormat.CHANNEL_IN_MONO)
                .build()
            val minBuf = android.media.AudioRecord.getMinBufferSize(
                48000, android.media.AudioFormat.CHANNEL_IN_MONO,
                android.media.AudioFormat.ENCODING_PCM_16BIT)
            val record = android.media.AudioRecord.Builder()
                .setAudioFormat(format)
                .setBufferSizeInBytes((minBuf * 4).coerceAtLeast(8192))
                .setAudioPlaybackCaptureConfig(captureCfg)
                .build()
            audioRecord = record
            audioThread = Thread({
                val buf = ByteArray(4800)   // 50ms @ 48k/16bit/mono
                record.startRecording()
                while (!Thread.currentThread().isInterrupted) {
                    val n = record.read(buf, 0, buf.size)
                    if (n > 0) streamClient?.sendAudio(buf.copyOf(n))
                }
            }, "sm-audio").apply { isDaemon = true; start() }
            Log.i(TAG, "音频采集已启动 (48kHz mono 16bit)")
        } catch (e: Exception) {
            Log.w(TAG, "音频采集启动失败（不影响视频）: ${e.message}")
            audioRecord = null
        }
    }

    private fun stopAudioCapture() {
        try { audioThread?.interrupt() } catch (_: Exception) {}
        audioThread = null
        try { audioRecord?.stop() } catch (_: Exception) {}
        try { audioRecord?.release() } catch (_: Exception) {}
        audioRecord = null
    }

    private fun updateFrameInterval(fps: Int) {
        targetFps = fps.coerceIn(1, 120)
        minFrameIntervalNanos = 1_000_000_000L / targetFps
    }

    override fun onDestroy() {
        stopH264()
        stopAudioCapture()
        try { streamClient?.stop() } catch (_: Exception) {}
        if (clipListenerRegistered) {
            try {
                val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
                cm?.removePrimaryClipChangedListener(clipListener)
            } catch (_: Exception) {}
            clipListenerRegistered = false
        }
        try { virtualDisplay?.release() } catch (_: Exception) {}
        try { imageReader?.close() } catch (_: Exception) {}
        try { projection?.stop() } catch (_: Exception) {}
        try { frameBitmap?.recycle() } catch (_: Exception) {}
        frameBitmap = null
        rowScratch = null
        captureThread.quitSafely()
        statusListener?.invoke("投屏已停止")
        Log.i(TAG, "service destroyed, resources released")
        super.onDestroy()
    }
}
