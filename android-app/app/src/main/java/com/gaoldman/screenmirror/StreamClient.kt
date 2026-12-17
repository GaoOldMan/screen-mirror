package com.gaoldman.screenmirror

import android.os.Build
import android.util.Log
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.DataInputStream
import java.io.EOFException
import java.io.IOException
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.Socket
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * TCP 推流客户端：负责与电脑端的全部网络交互。
 *
 * 协议与 pc-receiver/protocol.py 对应（docs/protocol.md）：
 * 帧 = MAGIC(4) "SMIR" + VER(1) + TYPE(1) + LENGTH(4,大端) + PAYLOAD
 *
 * 设计要点（v1.2 性能版）：
 *  - **收、发彻底分离**：独立接收线程阻塞读 socket。旧实现把"读控制指令"塞在发帧循环里，
 *    屏幕静止（没有新帧）时循环会等在队列条件变量上最多 1 秒，鼠标点击要等到下一帧才能
 *    被处理 —— 这是"点了半天手机才动一下"的根因。
 *  - 发送线程只做一件事：从队列取最新帧，拼成**一整块**字节后一次 write 发出
 *    （一帧一个 TCP 段，减少小包与系统调用）。
 *  - 队列容量 2，满了丢最旧帧：宁可跳帧，也不让积压变成延迟。
 *  - 每秒上报一条 STAT（编码耗时、实际帧率、丢帧数），电脑端据此显示真实链路状况。
 *  - 断线指数退避重连（1s→2s→…→10s），重连后清空陈旧积压帧。
 */
class StreamClient(
    private val host: String,
    private val port: Int,
    private val deviceName: String,
    private val screenW: Int,
    private val screenH: Int,
    private val onStatus: (String) -> Unit,
    private val onQualityChanged: (fps: Int, quality: Int) -> Unit,
    private val onClipReceived: ((String) -> Unit)? = null,   // 电脑 -> 手机 剪贴板文本
    private val onCodecNegotiated: ((String) -> Unit)? = null, // 编码协商结果（jpeg|h264）
    private val onFileEvent: ((name: String, done: Boolean, msg: String) -> Unit)? = null,
    private val appContext: android.content.Context? = null,  // 文件落盘用（MediaStore）
    private val pairingCode: String? = null,                  // 配对码（电脑端开启鉴权时必填）
) {
    companion object {
        private const val TAG = "StreamClient"
        private val MAGIC = byteArrayOf(0x53, 0x4D, 0x49, 0x52) // "SMIR"
        private const val VER = 1
        private const val T_HELLO = 1
        private const val T_WELCOME = 2
        private const val T_HEARTBEAT = 3
        private const val T_FRAME = 4
        private const val T_CTRL = 5
        private const val T_BYE = 6
        private const val T_INPUT = 7
        private const val T_STAT = 8
        private const val T_INPUT_ACK = 9
        private const val T_CLIP = 10
        private const val T_AUDIO = 11
        private const val T_FILE_META = 12
        private const val T_FILE_DATA = 13
        private const val MAX_FRAME = 32 * 1024 * 1024
        private const val HEADER_SIZE = 10
        private const val FRAME_TS_SIZE = 8
        private const val QUEUE_CAP = 2            // 只留 2 帧：再多就是白送延迟
        private const val SOCKET_BUF = 64 * 1024
        private const val MAX_BACKOFF_MS = 10_000L
        private const val READ_TIMEOUT_MS = 15_000 // 电脑端 3s 一个心跳，15s 静默即判定掉线

        /** 当前活跃连接：无障碍服务靠它把手势执行结果回传给电脑端。 */
        @Volatile private var active: StreamClient? = null

        /**
         * 无障碍服务（主线程）调用：上报一条控制指令的最终结果。
         *
         * result: ok 已执行 / cancel 被系统取消 / reject 被系统拒绝 / error:xxx 异常。
         * 没有这条回执时，电脑端只能显示"已送达"—— 也就是"指令发到手机了"，
         * 而不是"手机执行了"。微信里点不动就是靠它区分"系统拦了"还是"App 不理"。
         */
        fun reportInputResult(action: String, result: String) {
            active?.sendAck(action, result)
        }
    }

    /** 待发送的一帧视频（时间戳已换算到电脑时钟域）。 */
    class Frame(val tsMs: Long, val jpeg: ByteArray)

    private val running = AtomicBoolean(false)
    private val stopFlag = AtomicBoolean(false)

    // 帧队列：锁 + 有界数组，满时丢最旧（比 LinkedBlockingQueue 更可控）
    private val queueLock = ReentrantLock()
    private val notEmpty = queueLock.newCondition()
    private val queue = ArrayDeque<Frame>()

    private var sendThread: Thread? = null
    private var heartbeatThread: Thread? = null

    @Volatile private var sock: Socket? = null

    /** 当前连接的输出流（连接建立后赋值）：控制回执借它发出去。 */
    @Volatile private var writer: BufferedOutputStream? = null

    /**
     * 控制回执专用线程。
     *
     * 为什么不直接在无障碍服务的回调里写 socket：那条路径跑在主线程，
     * 网络拥塞时 write 可能阻塞数百毫秒甚至更久，直接把界面卡住（甚至 ANR）。
     */
    private val ackExec = java.util.concurrent.Executors.newSingleThreadExecutor { r ->
        Thread(r, "sm-ack").apply { isDaemon = true }
    }

    /** 无障碍服务缺失时只提示一次，避免每次鼠标点击都刷状态 */
    private var a11yWarned = false

    /** 写锁：心跳/统计线程与帧发送线程共用同一个 socket 输出流，必须串行写入，
     *  否则字节会交错成非法帧（电脑端表现为 "bad magic" 掉线）。 */
    private val sendLock = Any()

    /** 整帧拼装缓冲（header + timestamp + jpeg），跨帧复用，一次 write 发出。 */
    private var frameBuf = ByteArray(96 * 1024)

    /** 服务端时钟偏移（server_time - client_time），0 表示未同步。 */
    @Volatile var clockOffsetMs = 0L; private set

    /** 最新一次连接状态描述（供 UI 显示）。 */
    @Volatile var statusText = "未连接"; private set

    // ---- 统计（供每秒 STAT 上报） ----
    private val encMicros = AtomicLong(0)
    private val encCount = AtomicInteger(0)
    private val queueDrops = AtomicInteger(0)
    private val sentFrames = AtomicInteger(0)

    fun start() {
        if (!running.compareAndSet(false, true)) return
        stopFlag.set(false)
        sendThread = Thread({ sendLoop() }, "sm-send").apply { start() }
    }

    fun stop() {
        stopFlag.set(true)
        running.set(false)
        queueLock.withLock { notEmpty.signalAll() }
        try { sock?.close() } catch (_: IOException) {}   // 打断阻塞的读/写
        sendThread?.interrupt()
        ackExec.shutdownNow()
    }

    /** 采集线程调用：入队一帧。队列满时丢弃最旧帧，保证延迟最低。 */
    fun enqueue(frame: Frame) {
        if (!running.get()) return
        queueLock.withLock {
            while (queue.size >= QUEUE_CAP) {
                queue.removeFirst() // 丢最旧帧：宁可跳帧也不积压
                queueDrops.incrementAndGet()
            }
            queue.addLast(frame)
            notEmpty.signalAll()
        }
    }

    /** 采集线程调用：记录本帧编码耗时（毫秒），用于 STAT 上报与电脑端 OSD。 */
    fun noteEncode(ms: Double) {
        encMicros.addAndGet((ms * 1000).toLong())
        encCount.incrementAndGet()
    }

    // ---------------- 发送主循环（含自动重连） ----------------

    private fun sendLoop() {
        var backoff = 1000L
        while (!stopFlag.get()) {
            var raw: Socket = Socket()
            // 电脑端开启配对码 = 同时启用 TLS：手机端用「信任自签证书」的 SSLSocket 包装。
            // 证书本身不做校验（自签），真正的安全来自配对码 + 局域网信任边界。
            if (pairingCode != null) {
                try {
                    val tm = object : javax.net.ssl.X509TrustManager {
                        override fun checkClientTrusted(chain: Array<java.security.cert.X509Certificate>?, authType: String?) {}
                        override fun checkServerTrusted(chain: Array<java.security.cert.X509Certificate>?, authType: String?) {}
                        override fun getAcceptedIssuers(): Array<java.security.cert.X509Certificate> = arrayOf()
                    }
                    val ctx = javax.net.ssl.SSLContext.getInstance("TLS")
                    ctx.init(null, arrayOf<javax.net.ssl.TrustManager>(tm), null)
                    val factory = ctx.socketFactory
                    raw = factory.createSocket() as Socket
                } catch (e: Exception) {
                    Log.w(TAG, "TLS 初始化失败，退回明文: ${e.message}")
                    raw = Socket()
                }
            }
            val s = raw
            sock = s
            try {
                setStatus("连接 $host:$port ...")
                s.tcpNoDelay = true                 // 小包立即发出，不等 Nagle 攒够
                s.soTimeout = READ_TIMEOUT_MS       // 接收线程的静默判定
                s.sendBufferSize = SOCKET_BUF         // 减少大帧分片时的写阻塞
                s.connect(InetSocketAddress(host, port), 4000)
                // 16KB 缓冲：小于它的控制消息攒着一次发；整帧（远大于 16KB）直接写 socket，
                // 不再经缓冲区多一次拷贝。
                val out = BufferedOutputStream(s.getOutputStream(), 16 * 1024)
                val input = DataInputStream(BufferedInputStream(s.getInputStream(), 16 * 1024))

                handshake(out, input)   // HELLO -> WELCOME，时钟同步
                // 清掉断线期间积压的旧帧：它们的采集时间戳已过时，发出去只会让电脑端显示异常延迟
                queueLock.withLock { queue.clear() }
                writer = out            // 连接可用后，控制回执才有地方可写
                active = this
                setStatus("已连接，投屏中")
                backoff = 1000L         // 连上一次就重置退避

                startReader(s, input)   // 收：独立线程，控制指令毫秒级响应
                startTicker(s, out)     // 心跳 + 每秒统计
                pumpFrames(s, out)      // 发：只做取帧 / 写出
            } catch (e: Exception) {
                if (stopFlag.get()) break
                setStatus("连接断开（${e.message ?: e.javaClass.simpleName}），重连中...")
                Log.w(TAG, "connection error", e)
            } finally {
                heartbeatThread?.interrupt()
                writer = null
                if (active === this) active = null
                try { s.close() } catch (_: IOException) {}
            }
            // 指数退避重连：1s→2s→4s→…→10s
            if (!stopFlag.get()) {
                try { Thread.sleep(backoff) } catch (_: InterruptedException) { break }
                backoff = (backoff * 2).coerceAtMost(MAX_BACKOFF_MS)
            }
        }
        setStatus("已停止")
    }

    /** HELLO 握手 + 用 WELCOME 回显计算时钟偏移。 */
    private fun handshake(out: BufferedOutputStream, input: DataInputStream) {
        val hello = JSONObject().apply {
            put("device", deviceName)
            put("w", screenW)
            put("h", screenH)
            put("fps", 60)
            put("quality", 90)
            put("ts", System.currentTimeMillis())
            put("codec", "h264")            // 申请 H.264；电脑不支持会在 WELCOME 里回 jpeg
            if (pairingCode != null) put("code", pairingCode)
        }
        // 必须立即 flush：小缓冲下也要显式刷出，否则电脑端可能等不到 HELLO 而握手超时
        synchronized(sendLock) {
            writeMessage(out, T_HELLO, hello.toString().toByteArray(Charsets.UTF_8))
            out.flush()
        }

        val (type, payload) = readMessage(input)
        if (type != T_WELCOME) throw IOException("握手失败: type=$type")
        val welcome = JSONObject(String(payload, Charsets.UTF_8))
        clockOffsetMs = welcome.optLong("server_time", 0L) - System.currentTimeMillis()
        onQualityChanged(welcome.optInt("fps", 60), welcome.optInt("quality", 90))
        onCodecNegotiated?.invoke(welcome.optString("codec", "jpeg"))
    }

    /**
     * 接收线程：阻塞读，收到就处理。
     *
     * 不再用 DataInputStream 的 available() 轮询 —— 那样只有在"恰好要发帧"时才会读，
     * 静态画面下控制指令可能要等上百毫秒甚至 1 秒。
     */
    private fun startReader(s: Socket, input: DataInputStream) {
        Thread({
            try {
                while (!stopFlag.get()) {
                    val (t, payload) = readMessage(input)
                    when (t) {
                        T_CTRL -> {
                            val c = JSONObject(String(payload, Charsets.UTF_8))
                            onQualityChanged(c.optInt("fps", -1), c.optInt("quality", -1))
                        }
                        T_INPUT -> {
                            // 反向控制：电脑端的鼠标动作，交给无障碍服务注入
                            val a11y = MirrorAccessibilityService.instance
                            if (a11y != null) {
                                a11y.handle(JSONObject(String(payload, Charsets.UTF_8)))
                            } else if (!a11yWarned) {
                                // 只提示一次，避免每次点击都刷屏
                                a11yWarned = true
                                setStatus("收到控制指令，但无障碍服务未开启（请到系统设置开启）")
                            }
                        }
                        T_HEARTBEAT -> Unit      // 保活，无需回应
                        T_CLIP -> {
                            // 电脑剪贴板 -> 手机：交给回调（Service 里主线程写入 ClipboardManager）
                            val text = String(payload, Charsets.UTF_8)
                            onClipReceived?.invoke(text)
                        }
                        T_FILE_META -> beginFile(String(payload, Charsets.UTF_8))
                        T_FILE_DATA -> writeFileChunk(payload)
                        T_BYE -> throw IOException("服务端主动断开")
                        else -> Log.w(TAG, "未知消息类型 $t")
                    }
                }
            } catch (e: Exception) {
                if (!stopFlag.get()) {
                    Log.w(TAG, "接收线程结束: ${e.message}")
                    // 关掉 socket 让发送线程的 write 立即抛错，进入重连
                    try { s.close() } catch (_: IOException) {}
                }
            }
        }, "sm-recv").apply { isDaemon = true; start() }
    }

    /** 心跳 + 统计线程：1s 一跳，每 3 跳发一次 HEARTBEAT。 */
    private fun startTicker(s: Socket, out: BufferedOutputStream) {
        heartbeatThread = Thread({
            var tick = 0
            try {
                while (!stopFlag.get() && !s.isClosed) {
                    Thread.sleep(1000)
                    tick++
                    synchronized(sendLock) {
                        writeMessage(out, T_STAT, buildStat().toByteArray(Charsets.UTF_8))
                        if (tick % 3 == 0) {
                            writeMessage(out, T_HEARTBEAT,
                                JSONObject().put("t", System.currentTimeMillis()).toString().toByteArray(Charsets.UTF_8))
                        }
                        out.flush()
                    }
                }
            } catch (_: Exception) {
                // 断线由发送/接收线程统一处理
            }
        }, "sm-ticker").apply { isDaemon = true; start() }
    }

    /** 组装 STAT：编码耗时、实际发送帧率、队列丢帧数（读后清零，表示"这一秒"的量）。 */
    private fun buildStat(): String {
        val n = encCount.getAndSet(0)
        val us = encMicros.getAndSet(0)
        val drop = queueDrops.getAndSet(0)
        val sent = sentFrames.getAndSet(0)
        return JSONObject().apply {
            put("enc", if (n > 0) (us / 1000.0) / n else 0.0)
            put("fps", sent)
            put("drop", drop)
            put("w", screenW)
            put("h", screenH)
        }.toString()
    }

    /** 发送线程：只负责把队列里最新的帧整块写出去。 */
    private fun pumpFrames(s: Socket, out: BufferedOutputStream) {
        while (!stopFlag.get() && !s.isClosed) {
            val frame = queueLock.withLock {
                while (queue.isEmpty() && !stopFlag.get()) {
                    notEmpty.await(1, java.util.concurrent.TimeUnit.SECONDS)
                }
                queue.removeFirstOrNull()  // Kotlin ArrayDeque：无 pollFirst()
            } ?: continue
            synchronized(sendLock) {
                writeFrame(out, frame)
                out.flush()
            }
            sentFrames.incrementAndGet()
        }
    }

    /** 把一次控制指令的执行结果发给电脑端（走 sendLock，不会与帧/心跳交错）。 */
    private fun sendAck(action: String, result: String) {
        val o = writer ?: return
        try {
            ackExec.execute {
                try {
                    val payload = JSONObject().apply {
                        put("a", action)
                        put("r", result)
                    }.toString().toByteArray(Charsets.UTF_8)
                    synchronized(sendLock) {
                        writeMessage(o, T_INPUT_ACK, payload)
                        o.flush()
                    }
                } catch (_: Exception) {
                    // 回执只是诊断信息，发不出去无所谓，绝不能影响投屏
                }
            }
        } catch (_: Exception) {
            // 线程池已关闭（正在停止）：忽略
        }
    }

    /** 把手机剪贴板文本发给电脑端（走 sendLock，不会与帧/心跳交错）。失败静默。 */
    fun sendClip(text: String) {
        val o = writer ?: return
        try {
            ackExec.execute {
                try {
                    synchronized(sendLock) {
                        writeMessage(o, T_CLIP, text.toByteArray(Charsets.UTF_8))
                        o.flush()
                    }
                } catch (_: Exception) {
                    // 剪贴板同步失败不影响投屏
                }
            }
        } catch (_: Exception) {
            // 线程池已关闭（正在停止）：忽略
        }
    }

    // ---------------- 文件接收（电脑 -> 手机，跑在收流线程） ----------------

    private var fileOut: java.io.OutputStream? = null
    private var fileName: String? = null
    private var fileRemain: Long = 0L
    private var fileUri: android.net.Uri? = null   // MediaStore 条目（API 29+，失败后可删除）

    private fun beginFile(json: String) {
        val ctx = appContext
        if (ctx == null) {
            onFileEvent?.invoke("?", false, "无法保存文件")
            return
        }
        val obj = JSONObject(json)
        val name = (obj.optString("name", "file.bin"))
            .replace(Regex("[\\\\/:*?\"<>|]"), "_")      // 文件名消毒
        val size = obj.optLong("size", -1L)
        if (size <= 0) {
            onFileEvent?.invoke(name, false, "文件大小异常")
            return
        }
        try {
            if (Build.VERSION.SDK_INT >= 29) {
                val values = android.content.ContentValues().apply {
                    put(android.provider.MediaStore.MediaColumns.DISPLAY_NAME, name)
                    put(android.provider.MediaStore.MediaColumns.MIME_TYPE, guessMime(name))
                }
                val uri = ctx.contentResolver.insert(
                    android.provider.MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                if (uri == null) throw java.io.IOException("MediaStore 创建失败")
                fileUri = uri
                fileOut = ctx.contentResolver.openOutputStream(uri)
            } else {
                val dir = java.io.File(ctx.getExternalFilesDir(android.os.Environment.DIRECTORY_DOWNLOADS),
                    "ScreenMirror").apply { mkdirs() }
                fileOut = java.io.FileOutputStream(java.io.File(dir, name))
            }
            fileName = name
            fileRemain = size
            setStatus("接收文件: $name")
        } catch (e: Exception) {
            abortFile()
            onFileEvent?.invoke(name, false, "打开文件失败: ${e.message}")
        }
    }

    private fun writeFileChunk(payload: ByteArray) {
        val out = fileOut ?: return          // 没有进行中的文件：忽略孤儿数据块
        try {
            out.write(payload)
            fileRemain -= payload.size
            if (fileRemain <= 0) {
                out.close()
                fileOut = null
                val name = fileName ?: "file"
                fileName = null
                fileUri = null
                onFileEvent?.invoke(name, true, "已保存到 Download/ScreenMirror")
            }
        } catch (e: Exception) {
            abortFile()
            onFileEvent?.invoke(fileName ?: "?", false, "写入失败: ${e.message}")
        }
    }

    private fun abortFile() {
        try { fileOut?.close() } catch (_: Exception) {}
        fileOut = null
        fileUri?.let { uri ->
            try { appContext?.contentResolver?.delete(uri, null, null) } catch (_: Exception) {}
        }
        fileUri = null
        fileName = null
    }

    private fun guessMime(name: String): String {
        val ext = name.substringAfterLast('.', "").lowercase()
        return when (ext) {
            "png" -> "image/png"; "jpg", "jpeg" -> "image/jpeg"; "gif" -> "image/gif"
            "mp4" -> "video/mp4"; "mp3" -> "audio/mpeg"; "wav" -> "audio/wav"
            "pdf" -> "application/pdf"; "zip" -> "application/zip"
            "txt" -> "text/plain"; "apk" -> "application/vnd.android.package-archive"
            else -> "application/octet-stream"
        }
    }

    /**
     * 发送一帧音频 PCM（采集线程调用，走 sendLock 与帧/心跳串行）。
     *
     * 音频写入与帧写入共用 sendLock：音频 20ms 一块（~1.9KB），锁开销可忽略；
     * 发送失败静默——音频断了不该连累视频线程。
     */
    fun sendAudio(pcm: ByteArray) {
        val o = writer ?: return
        synchronized(sendLock) {
            try {
                writeMessage(o, T_AUDIO, pcm)
                o.flush()
            } catch (_: Exception) {
                // 静默：音频链路失败不影响视频
            }
        }
    }

    // ---------------- 帧收发原语 ----------------

    private fun writeMessage(out: OutputStream, type: Int, payload: ByteArray) {
        val header = ByteArray(HEADER_SIZE)
        MAGIC.copyInto(header, 0)
        header[4] = VER.toByte()
        header[5] = type.toByte()
        val len = payload.size
        header[6] = (len ushr 24).toByte()
        header[7] = (len ushr 16).toByte()
        header[8] = (len ushr 8).toByte()
        header[9] = len.toByte()
        out.write(header)
        out.write(payload)
    }

    /**
     * FRAME 专用：把 18 字节头 + JPEG 拼进同一个缓冲，**一次 write** 发出。
     *
     * 为什么不分开写两次：TCP_NODELAY 下两次写会变成两个小段（18B 头 + 数据），
     * 接收端要多做一次系统调用/解析，且极端情况下头与数据被路由到不同路径会增加抖动。
     */
    private fun writeFrame(out: OutputStream, frame: Frame) {
        val size = HEADER_SIZE + FRAME_TS_SIZE + frame.jpeg.size
        if (frameBuf.size < size) frameBuf = ByteArray(size + 16 * 1024)
        val buf = frameBuf
        MAGIC.copyInto(buf, 0)
        buf[4] = VER.toByte()
        buf[5] = T_FRAME.toByte()
        val len = FRAME_TS_SIZE + frame.jpeg.size
        buf[6] = (len ushr 24).toByte()
        buf[7] = (len ushr 16).toByte()
        buf[8] = (len ushr 8).toByte()
        buf[9] = len.toByte()
        val ts = frame.tsMs
        for (i in 0 until FRAME_TS_SIZE) buf[HEADER_SIZE + i] = (ts ushr (8 * (7 - i))).toByte()
        System.arraycopy(frame.jpeg, 0, buf, HEADER_SIZE + FRAME_TS_SIZE, frame.jpeg.size)
        out.write(buf, 0, size)
    }

    private fun readMessage(input: DataInputStream): Pair<Int, ByteArray> {
        val header = ByteArray(HEADER_SIZE)
        readFully(input, header, HEADER_SIZE)
        if (!MAGIC.contentEquals(header.copyOfRange(0, 4))) throw IOException("协议错误: bad magic")
        val type = header[5].toInt() and 0xFF
        val len = ((header[6].toInt() and 0xFF) shl 24) or ((header[7].toInt() and 0xFF) shl 16) or
                ((header[8].toInt() and 0xFF) shl 8) or (header[9].toInt() and 0xFF)
        if (len > MAX_FRAME) throw IOException("协议错误: 帧过大 $len")
        val payload = ByteArray(len)
        if (len > 0) readFully(input, payload, len)
        return type to payload
    }

    private fun readFully(input: DataInputStream, buf: ByteArray, len: Int) {
        var off = 0
        while (off < len) {
            val n = input.read(buf, off, len - off)
            if (n < 0) throw EOFException("连接被关闭")
            off += n
        }
    }

    private fun setStatus(text: String) {
        statusText = text
        onStatus(text)
    }
}
