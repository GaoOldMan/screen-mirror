package com.gaoldman.screenmirror

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Bundle
import android.util.Log
import android.view.MotionEvent
import android.widget.ImageView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.DataInputStream
import java.io.EOFException
import java.io.IOException
import java.net.InetSocketAddress
import java.net.Socket
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager
import java.security.cert.X509Certificate
import kotlin.concurrent.thread
import kotlin.math.min

/**
 * 查看电脑画面（PC 发送端模式）：
 *   - 连接 PC 端 sender.py，收 T_FRAME(JPEG) 解码显示；
 *   - 点按/滑动 -> T_INPUT 归一化坐标 -> PC 端 pyautogui 注入；
 *   - 配对码与主投屏共用同一套鉴权（电脑端显示码，此处输入）。
 */
class ViewActivity : AppCompatActivity() {

    companion object {
        const val EXTRA_HOST = "host"
        const val EXTRA_PORT = "port"
        const val EXTRA_PAIRING = "pairing_code"
        private const val TAG = "ViewActivity"
        private val MAGIC = byteArrayOf(0x53, 0x4D, 0x49, 0x52) // "SMIR"
        private const val HEADER_SIZE = 10
        private const val MAX_FRAME = 32 * 1024 * 1024
    }

    private lateinit var ivScreen: ImageView
    private lateinit var tvStatus: TextView
    private var sock: Socket? = null
    private var out: BufferedOutputStream? = null
    private val sendLock = Any()
    @Volatile private var stopped = false
    private var pairingCode: String? = null
    private var frameW = 0
    private var frameH = 0

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_view)
        ivScreen = findViewById(R.id.ivScreen)
        tvStatus = findViewById(R.id.tvViewStatus)
        val host = intent.getStringExtra(EXTRA_HOST) ?: ""
        val port = intent.getIntExtra(EXTRA_PORT, 9701)
        pairingCode = intent.getStringExtra(EXTRA_PAIRING)?.takeIf { it.isNotBlank() }
        thread(name = "sm-view") { connectLoop(host, port) }
    }

    /** 断线重连：指数退避，与投屏端策略一致（1s→2s→…→10s）。 */
    private fun connectLoop(host: String, port: Int) {
        var backoff = 1000L
        while (!stopped) {
            setStatus("连接 $host:$port ...")
            val raw: Socket = if (pairingCode != null) tlsSocket() else Socket()
            try {
                raw.tcpNoDelay = true
                raw.connect(InetSocketAddress(host, port), 6000)
                raw.soTimeout = 15_000
                val output = BufferedOutputStream(raw.getOutputStream(), 16 * 1024)
                val input = DataInputStream(BufferedInputStream(raw.getInputStream(), 16 * 1024))
                out = output
                handshake(output, input)
                setStatus("已连接，接收画面中")
                backoff = 1000L
                readFrames(input)
            } catch (e: Exception) {
                if (!stopped) setStatus("连接断开（${e.message ?: e.javaClass.simpleName}），重连中...")
                Log.w(TAG, "view connection error", e)
            } finally {
                out = null
                try { raw.close() } catch (_: IOException) {}
            }
            if (!stopped) {
                try { Thread.sleep(backoff) } catch (_: InterruptedException) { break }
                backoff = (backoff * 2).coerceAtMost(10_000L)
            }
        }
    }

    private fun tlsSocket(): Socket = try {
        val tm = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<X509Certificate>?, authType: String?) {}
            override fun checkServerTrusted(chain: Array<X509Certificate>?, authType: String?) {}
            override fun getAcceptedIssuers(): Array<X509Certificate> = arrayOf()
        }
        val ctx = SSLContext.getInstance("TLS")
        ctx.init(null, arrayOf<TrustManager>(tm), null)
        ctx.socketFactory.createSocket() as Socket
    } catch (_: Exception) {
        Socket()
    }

    private fun handshake(output: BufferedOutputStream, input: DataInputStream) {
        val hello = JSONObject().apply {
            put("device", "%s %s".format(android.os.Build.MANUFACTURER, android.os.Build.MODEL))
            put("w", 0); put("h", 0)
            put("fps", 15); put("quality", 70)
            put("ts", System.currentTimeMillis())
            put("role", "viewer")
            if (pairingCode != null) put("code", pairingCode)
        }
        synchronized(sendLock) {
            writeMessage(output, 1, hello.toString().toByteArray(Charsets.UTF_8))  // T_HELLO
            output.flush()
        }
        val (type, payload) = readMessage(input)
        if (type != 2) throw IOException("握手失败: type=$type")                       // T_WELCOME
        // 时钟同步（与投屏端同款）：PC 回显 server_time
        JSONObject(String(payload, Charsets.UTF_8))
    }

    private fun readFrames(input: DataInputStream) {
        while (!stopped) {
            val (type, payload) = readMessage(input)
            when (type) {
                4 -> {                                 // T_FRAME: ts(8B) + JPEG
                    if (payload.size > 8) {
                        val bmp = BitmapFactory.decodeByteArray(payload, 8, payload.size - 8)
                        if (bmp != null) {
                            frameW = bmp.width
                            frameH = bmp.height
                            runOnUiThread {
                                if (!stopped) {
                                    ivScreen.setImageBitmap(bmp)
                                    setStatus("已连接 ${frameW}x${frameH}，点按=鼠标点击")
                                }
                            }
                        }
                    }
                }
                6 -> throw IOException("服务端主动断开")  // T_BYE
                else -> Unit                           // 心跳/CTRL 等忽略
            }
        }
    }

    /** 触摸 -> 归一化坐标 -> T_INPUT（点击 / 滑动），发给 PC 注入。 */
    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (frameW == 0) return false
        val (nx, ny) = norm(event)
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> dragStart = Pair(nx, ny)
            MotionEvent.ACTION_UP -> {
                val s = dragStart
                dragStart = null
                val obj = if (s != null) {
                    val dist = Math.hypot((nx - s.first).toDouble(), (ny - s.second).toDouble())
                    if (dist < 0.01) {
                        JSONObject().put("a", "tap").put("x", nx).put("y", ny)
                    } else {
                        JSONObject().put("a", "swipe")
                            .put("x1", s.first).put("y1", s.second)
                            .put("x2", nx).put("y2", ny)
                            .put("d", 200)
                    }
                } else {
                    JSONObject().put("a", "tap").put("x", nx).put("y", ny)
                }
                sendInput(obj)
            }
        }
        return true
    }

    private var dragStart: Pair<Float, Float>? = null

    /** fitCenter 归一化：ImageView 显示区带黑边时，按实际画面区换算并钳制到 0~1。 */
    private fun norm(event: MotionEvent): Pair<Float, Float> {
        val vw = ivScreen.width.toFloat(); val vh = ivScreen.height.toFloat()
        if (vw <= 0 || vh <= 0 || frameW == 0) return Pair(0.5f, 0.5f)
        val scale = min(vw / frameW, vh / frameH)
        val dw = frameW * scale; val dh = frameH * scale
        val ox = (vw - dw) / 2f; val oy = (vh - dh) / 2f
        val x = ((event.x - ox) / dw).coerceIn(0f, 0.999f)
        val y = ((event.y - oy) / dh).coerceIn(0f, 0.999f)
        return Pair(x, y)
    }

    private fun sendInput(obj: JSONObject) {
        val o = out ?: return
        thread {
            try {
                synchronized(sendLock) {
                    writeMessage(o, 7, obj.toString().toByteArray(Charsets.UTF_8))  // T_INPUT
                    o.flush()
                }
            } catch (_: Exception) {}
        }
    }

    private fun setStatus(text: String) = runOnUiThread { tvStatus.text = text }

    private fun writeMessage(out: java.io.OutputStream, type: Int, payload: ByteArray) {
        val header = ByteArray(HEADER_SIZE)
        MAGIC.copyInto(header, 0)
        header[4] = 1
        header[5] = type.toByte()
        val len = payload.size
        header[6] = (len ushr 24).toByte()
        header[7] = (len ushr 16).toByte()
        header[8] = (len ushr 8).toByte()
        header[9] = len.toByte()
        out.write(header)
        out.write(payload)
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

    override fun onDestroy() {
        stopped = true
        try { sock?.close() } catch (_: Exception) {}
        super.onDestroy()
    }
}
