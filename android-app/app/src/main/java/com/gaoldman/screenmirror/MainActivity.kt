package com.gaoldman.screenmirror

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.media.projection.MediaProjectionManager
import android.net.Uri
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.text.method.ScrollingMovementMethod
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat

/**
 * 主界面：设备发现（NSD 扫描 + 手动 IP）→ 屏幕录制授权 → 启动前台服务。
 *
 * 权限处理：
 *  - POST_NOTIFICATIONS（Android 13+）：投屏前请求，拒绝不阻塞投屏仅提示；
 *  - MediaProjection 授权：每次点「开始投屏」都弹系统授权框，拒绝则不启动服务。
 */
class MainActivity : AppCompatActivity() {

    companion object {
        private const val REQ_NOTIFICATION = 100
        private const val REQ_PROJECTION = 101
        private const val NSD_SERVICE_TYPE = "_smirror._tcp."   // 电脑端 zeroconf 广播的类型
        private const val LOG_MAX_CHARS = 12000    // 日志框上限，超出裁到
        private const val LOG_TRIM_CHARS = 8000
    }

    private lateinit var etHost: EditText
    private lateinit var etPort: EditText
    private lateinit var etPairing: EditText
    private lateinit var btnStart: Button
    private lateinit var btnStop: Button
    private lateinit var tvStatus: TextView
    private lateinit var tvLog: TextView
    private lateinit var tvDiscovered: LinearLayout
    private lateinit var btnA11y: Button
    private lateinit var tvA11y: TextView
    private lateinit var spPreset: Spinner

    /** 画质档位：显示文本 → 采集长边像素（0 表示不缩放，用原始分辨率）。 */
    private val presets = listOf(
        "流畅 720P（延迟最低）" to 720,
        "均衡 1080P（推荐）" to 1600,
        "高清 2K（约 1920）" to 1920,
        "原画（不缩放，最吃带宽）" to 0,
    )
    private var presetIndex = 1   // 默认「均衡」：编码量约为原画 1/4，肉眼几乎无损

    private var nsdManager: NsdManager? = null
    private var nsdListener: MyDiscoveryListener? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        etHost = findViewById(R.id.etHost)
        etPort = findViewById(R.id.etPort)
        etPairing = findViewById(R.id.etPairing)
        btnStart = findViewById(R.id.btnStart)
        btnStop = findViewById(R.id.btnStop)
        tvStatus = findViewById(R.id.tvStatus)
        tvLog = findViewById(R.id.tvLog)
        tvDiscovered = findViewById(R.id.tvDiscovered)
        btnA11y = findViewById(R.id.btnA11y)
        tvA11y = findViewById(R.id.tvA11y)
        spPreset = findViewById(R.id.spPreset)
        tvLog.movementMethod = ScrollingMovementMethod()

        // 查看电脑画面：直接用上方填的 IP（端口固定 9701）与配对码
        findViewById<android.widget.Button>(R.id.btnViewPc).setOnClickListener {
            val host = etHost.text.toString().trim()
            if (host.isEmpty()) {
                appendLog("请先填写电脑 IP 再查看电脑画面")
                return@setOnClickListener
            }
            val intent = android.content.Intent(this, ViewActivity::class.java)
                .putExtra(ViewActivity.EXTRA_HOST, host)
                .putExtra(ViewActivity.EXTRA_PORT, 9701)
                .putExtra(ViewActivity.EXTRA_PAIRING, etPairing.text.toString().trim())
            startActivity(intent)
        }

        // 画质档位下拉框：选项在代码里构造，避免额外维护一份 string-array 资源
        spPreset.adapter = ArrayAdapter(
            this, android.R.layout.simple_spinner_dropdown_item,
            presets.map { it.first }
        )
        spPreset.setSelection(presetIndex)
        spPreset.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: View?, position: Int, id: Long) {
                presetIndex = position
            }
            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }

        btnStart.setOnClickListener { onStartClicked() }
        btnStop.setOnClickListener { stopMirror() }
        // 无障碍开关只能由用户手动打开，App 无权自行开启
        btnA11y.setOnClickListener {
            // 系统记录里"已开启"但服务没连上 → 十有八九是 Android 13+ 对侧载应用的
            // 「受限制的设置」把它拦住了。这个开关藏在「应用信息」右上角的 ⋮ 里，
            // 无障碍页面里没有入口，所以这里直接把人送到应用信息页。
            val blocked = isA11yDeclared() && !MirrorAccessibilityService.isReady()
            val intent = if (blocked) {
                Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                       Uri.parse("package:$packageName"))
            } else {
                Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
            }
            try {
                startActivity(intent)
            } catch (e: Exception) {
                Toast.makeText(this, "打不开系统设置：${e.message}", Toast.LENGTH_LONG).show()
            }
        }
        startNsdDiscovery()
    }

    override fun onResume() {
        super.onResume()
        MirrorService.statusListener = { text -> runOnUiThread { tvStatus.text = text } }
        MirrorService.statsListener = { text -> runOnUiThread { appendLog(text) } }
        // 服务连上/被系统停掉时也要刷新，否则界面文案会停在旧状态
        MirrorAccessibilityService.stateListener = { runOnUiThread { refreshA11yState() } }
        refreshA11yState()   // 用户可能刚从系统设置里回来
    }

    /** 系统设置里是否记录为「已启用」。注意：这只代表开关被拨过，不代表服务真的跑起来了。 */
    private fun isA11yDeclared(): Boolean {
        val flat = Settings.Secure.getString(
            contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES
        ) ?: return false
        // 系统里存的可能是完整类名，也可能是 ".类名" 的缩写形式，
        // 严格比较完整类名会在部分 ROM 上漏判（明明开了却显示未开启）。
        val simple = MirrorAccessibilityService::class.java.simpleName
        return flat.split(':').any { it.contains(packageName) && it.contains(simple) }
    }

    /**
     * 无障碍状态分三种，不能只查开关记录：
     *  已连接           服务真的跑着（instance 非空），控制可用
     *  已启用但未运行   系统记录里开着，服务却没连上 —— 被系统拦下（侧载限制/被清理），
     *                   这时如果显示"已开启"，用户会以为能用，实际点了没反应
     *  未开启           用户没开过
     */
    private fun refreshA11yState() {
        val connected = MirrorAccessibilityService.isReady()
        val declared = isA11yDeclared()
        when {
            connected -> {
                tvA11y.text = "已连接：电脑可用鼠标点击 / 拖动滑动；右键=返回，滚轮=滚动"
                tvA11y.setTextColor(Color.parseColor("#2E7D32"))
                btnA11y.text = "电脑控制已开启（点此管理）"
            }
            declared -> {
                tvA11y.text = "系统记录为已开启，但服务没有运行（被系统拦下，多见于侧载安装）。\n" +
                        "点上面按钮 → 应用信息右上角「⋮」→ 允许受限制的设置；" +
                        "再回无障碍页面把开关关一次、开一次。"
                tvA11y.setTextColor(Color.parseColor("#C62828"))
                btnA11y.text = "服务未运行 · 点此去放行"
            }
            else -> {
                tvA11y.text = "待授权：点上面的按钮，在系统设置里打开「ScreenMirror 电脑控制」"
                tvA11y.setTextColor(Color.parseColor("#888888"))
                btnA11y.text = "开启电脑控制（无障碍）"
            }
        }
    }

    override fun onDestroy() {
        stopNsdDiscovery()
        MirrorService.statusListener = null
        MirrorService.statsListener = null
        MirrorAccessibilityService.stateListener = null
        super.onDestroy()
    }

    // ---------------- 设备发现（NSD 扫描电脑端广播） ----------------

    private fun startNsdDiscovery() {
        nsdManager = getSystemService(Context.NSD_SERVICE) as? NsdManager ?: return
        val listener = MyDiscoveryListener()
        nsdListener = listener
        try {
            nsdManager?.discoverServices(NSD_SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, listener)
        } catch (e: Exception) {
            appendLog("设备发现不可用: ${e.message}（可手动输入 IP）")
        }
    }

    private fun stopNsdDiscovery() {
        nsdListener?.let { try { nsdManager?.stopServiceDiscovery(it) } catch (_: Exception) {} }
        nsdListener = null
    }

    private inner class MyDiscoveryListener : NsdManager.DiscoveryListener {
        override fun onDiscoveryStarted(regType: String) { appendLog("正在扫描局域网内的电脑...") }
        override fun onDiscoveryStopped(serviceType: String) {}
        override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) { appendLog("扫描失败($errorCode)，请手动输入 IP") }
        override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
        override fun onServiceFound(serviceInfo: NsdServiceInfo) {
            nsdManager?.resolveService(serviceInfo, object : NsdManager.ResolveListener {
                override fun onResolveFailed(info: NsdServiceInfo?, errorCode: Int) {}
                override fun onServiceResolved(info: NsdServiceInfo?) {
                    val host = info?.host?.hostAddress ?: return
                    val port = info.port
                    runOnUiThread { addDiscoveredHost("$host:$port") }
                }
            })
        }
        override fun onServiceLost(serviceInfo: NsdServiceInfo) {}
    }

    /** 把发现的电脑显示为可点按的条目。 */
    private fun addDiscoveredHost(hostPort: String) {
        if (tvDiscovered.findViewWithTag<TextView>(hostPort) != null) return
        appendLog("发现电脑: $hostPort")
        val item = TextView(this).apply {
            tag = hostPort
            text = "🖥 $hostPort（点击使用）"
            setPadding(16, 24, 16, 24)
            setOnClickListener {
                val parts = hostPort.split(":")
                etHost.setText(parts.getOrNull(0) ?: "")
                etPort.setText(parts.getOrNull(1) ?: "9700")
            }
        }
        tvDiscovered.addView(item)
    }

    // ---------------- 启动 / 停止投屏 ----------------

    private fun onStartClicked() {
        val host = etHost.text.toString().trim()
        val port = etPort.text.toString().toIntOrNull() ?: 9700
        appendLog("① 收到点击: IP='$host' 端口=$port 系统=${Build.VERSION.SDK_INT}")
        if (host.isEmpty()) {
            appendLog("✗ 中止: IP 为空")
            Toast.makeText(this, "请输入电脑 IP（或点击扫描到的设备）", Toast.LENGTH_SHORT).show()
            return
        }
        // 1) Android 13+ 通知权限（前台服务必需；拒绝仅提示不阻塞，且只申请一次）
        if (Build.VERSION.SDK_INT >= 33 && !notificationAsked &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED
        ) {
            notificationAsked = true
            appendLog("② 申请通知权限...")
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQ_NOTIFICATION)
            return  // 授权回调里继续
        }
        appendLog("② 通知权限无需申请或已处理")
        requestProjection(host, port)
    }

    private fun requestProjection(host: String, port: Int) {
        // 先记录目标地址，再拉授权页（避免回调早于赋值）
        pendingHost = host; pendingPort = port
        pendingPairing = etPairing.text.toString().trim().takeIf { it.isNotEmpty() }
        try {
            val mpm = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
            appendLog("③ 拉起屏幕录制授权界面...")
            startActivityForResult(mpm.createScreenCaptureIntent(), REQ_PROJECTION)
            appendLog("④ 授权界面已请求（若无弹窗，请检查系统是否限制了屏幕录制权限）")
        } catch (e: Exception) {
            appendLog("✗ 拉起授权失败: ${e.javaClass.simpleName}: ${e.message}")
            Toast.makeText(this, "无法打开授权界面: ${e.message}", Toast.LENGTH_LONG).show()
        }
    }

    private var pendingHost: String = ""
    private var pendingPort: Int = 9700
    private var pendingPairing: String? = null

    /** 通知权限只弹一次；用户拒绝后不再循环申请，直接继续投屏流程。 */
    private var notificationAsked = false

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == REQ_PROJECTION) {
            if (resultCode == RESULT_OK && data != null) {
                // Android 14+：必须在授权「有效期内」立即启动 mediaProjection 类型前台服务
                val longSide = presets[presetIndex].second
                val svc = Intent(this, MirrorService::class.java)
                    .putExtra(MirrorService.EXTRA_RESULT_CODE, resultCode)
                    .putExtra(MirrorService.EXTRA_DATA, data)
                    .putExtra(MirrorService.EXTRA_HOST, pendingHost)
                    .putExtra(MirrorService.EXTRA_PORT, pendingPort)
                    .putExtra(MirrorService.EXTRA_LONG_SIDE, longSide)
                    .putExtra(MirrorService.EXTRA_PAIRING, pendingPairing)
                ContextCompat.startForegroundService(this, svc)
                tvStatus.text = "连接中..."
                appendLog("已获屏幕授权，开始投屏到 $pendingHost:$pendingPort（长边 ${if (longSide > 0) longSide else "原始"}）")
            } else {
                appendLog("屏幕录制授权被拒绝，无法投屏")
                Toast.makeText(this, "未获得屏幕录制授权", Toast.LENGTH_SHORT).show()
            }
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_NOTIFICATION) {
            if (grantResults.firstOrNull() != PackageManager.PERMISSION_GRANTED) {
                appendLog("未授予通知权限：投屏仍可运行，但状态栏不会显示投屏通知（部分系统可能限制后台）")
            } else {
                appendLog("通知权限已授予")
            }
            // 无论是否授予都继续；notificationAsked 已置位，不会再次弹窗
            onStartClicked()
        }
    }

    private fun stopMirror() {
        stopService(Intent(this, MirrorService::class.java))
        tvStatus.text = "未连接"
        appendLog("已手动停止投屏")
    }

    private fun appendLog(text: String) {
        val ts = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US).format(java.util.Date())
        tvLog.append("[$ts] $text\n")
        // 日志框无限增长会拖慢 UI（每秒一条统计，跑一小时就是几千行），超过阈值裁掉最早的
        val s = tvLog.text
        if (s.length > LOG_MAX_CHARS) tvLog.text = s.subSequence(s.length - LOG_TRIM_CHARS, s.length)
    }
}
