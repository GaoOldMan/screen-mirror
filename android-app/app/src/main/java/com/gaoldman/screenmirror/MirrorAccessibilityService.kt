package com.gaoldman.screenmirror

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Context
import android.graphics.Path
import android.graphics.Point
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.DisplayMetrics
import android.util.Log
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import org.json.JSONObject

/**
 * 反向控制的核心：无障碍服务。
 *
 * 为什么需要它：
 *   安卓不允许普通 App 模拟点击（否则任何应用都能偷偷替你操作银行客户端）。
 *   系统把"注入触摸手势"这一个能力单独划给了无障碍服务，必须由用户在
 *   「设置 → 无障碍」里手动开启一次，App 才拿到 license。
 *
 * 工作方式：
 *   电脑端把鼠标动作编码成 T_INPUT 消息 → StreamClient 收到 → 调用本服务的 handle()
 *   → dispatchGesture() 让系统认为是真手指在点。
 *
 * 坐标约定：走归一化坐标（0.0~1.0），乘上真实屏幕像素后再注入。
 *   这样电脑窗口缩放、手机分辨率变化都不需要改协议。
 */
class MirrorAccessibilityService : AccessibilityService() {

    companion object {
        private const val TAG = "MirrorA11y"

        /** 点击手势的按压时长（毫秒）。太短系统会忽略，60ms 是各家 ROM 都认的安全值。
         *  注意它影响的是"手指抬起"的时刻，不影响按钮高亮的时刻 ——
         *  注入在 t=0 就产生了 ACTION_DOWN，界面是立刻响应的。 */
        private const val TAP_MS = 60L

        /** 两次手势之间留的最小空隙（毫秒）：系统在同一时刻只执行一段注入手势，
         *  首尾相接会被拒绝，留一点余量保证下一段能被接收。 */
        private const val GAP_MS = 15L

        /** 允许的最大排队时长（毫秒）。超过说明用户在疯狂连点，
         *  再排队下去只会"越点越迟"，此时丢弃比延迟更符合直觉。 */
        private const val MAX_LAG_MS = 350L

        /** 服务未开启时为 null —— 调用方用它判断"控制功能是否可用"。 */
        @Volatile
        var instance: MirrorAccessibilityService? = null
            private set

        /** UI 观察者：服务连上/销毁时通知界面刷新状态（否则按钮文案会一直是旧的）。 */
        @Volatile
        var stateListener: (() -> Unit)? = null

        fun isReady(): Boolean = instance != null
    }

    /**
     * 手势串行化器。
     *
     * 为什么必须排队而不是直接发：
     *   `dispatchGesture()` 在系统里同一时刻只允许一段手势执行，第二段在前一段
     *   结束前调用会被**直接丢弃**（返回 false）。旧实现没有处理这一点，
     *   表现为"快速点两下只生效一下""连点没反应"。
     *   现在改为算出"最早可执行时刻"，把手势延后 dispatch，连点不丢。
     *
     * 为什么用主线程 Handler：
     *   控制指令来自网络线程（sm-recv），跨线程直接调 dispatchGesture 会走 Binder，
     *   网络线程被拖慢；统一 post 到主线程后天然串行，也不需要额外加锁。
     */
    private val gestureHandler = Handler(Looper.getMainLooper())

    /** 下一段手势最早可以开始的时刻（uptimeMillis）。只在主线程读写，无并发。 */
    private var nextFreeAt = 0L

    /** 首次点击的坐标换算只打一次日志，避免每次点击刷屏。 */
    private var geoLogged = false

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
        Log.i(TAG, "无障碍服务已连接，可以接收控制指令")
        stateListener?.invoke()
    }

    override fun onDestroy() {
        // 取消排队中的手势：Handler 里的 Runnable 持有本服务的引用，
        // 服务销毁后若仍被执行，会对着已失效的实例调 dispatchGesture（抛异常 + 泄漏）。
        gestureHandler.removeCallbacksAndMessages(null)
        nextFreeAt = 0L
        instance = null
        stateListener?.invoke()
        super.onDestroy()
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // 不需要监听界面事件，画面走 MediaProjection
    }

    override fun onInterrupt() {
        // 无中断处理需求
    }

    /** 处理一条控制指令。字段与电脑端 protocol 中的 T_INPUT 保持一致。 */
    fun handle(json: JSONObject) {
        when (json.optString("a")) {
            "tap" -> tap(
                json.optDouble("x", 0.5).toFloat(),
                json.optDouble("y", 0.5).toFloat()
            )
            "swipe" -> swipe(
                json.optDouble("x1", 0.5).toFloat(),
                json.optDouble("y1", 0.5).toFloat(),
                json.optDouble("x2", 0.5).toFloat(),
                json.optDouble("y2", 0.5).toFloat(),
                json.optLong("d", 240)
            )
            "key" -> key(json.optString("k"))
            else -> Log.w(TAG, "未知控制动作: " + json.optString("a"))
        }
    }

    // ---------------- 具体动作 ----------------

    fun tap(nx: Float, ny: Float) {
        // 坐标换算要查 WindowManager（Binder 调用），统一放到主线程做，
        // 网络线程只管把事件抛过来，不被拖慢。
        gestureHandler.post {
            val (x, y) = toPixels(nx, ny)
            logInjectOnce(x, y)
            // 单点不成路径，用 moveTo + 短时长构成一次"按下-抬起"
            val path = Path().apply { moveTo(x, y) }
            schedule(
                GestureDescription.Builder()
                    .addStroke(GestureDescription.StrokeDescription(path, 0, TAP_MS))
                    .build(),
                TAP_MS,
                "tap"
            )
        }
    }

    fun swipe(nx1: Float, ny1: Float, nx2: Float, ny2: Float, durationMs: Long) {
        val dur = durationMs.coerceIn(60, 2000)   // 太短系统忽略，太长像卡死
        gestureHandler.post {
            val (x1, y1) = toPixels(nx1, ny1)
            val (x2, y2) = toPixels(nx2, ny2)
            val path = Path().apply {
                moveTo(x1, y1)
                lineTo(x2, y2)
            }
            schedule(
                GestureDescription.Builder()
                    .addStroke(GestureDescription.StrokeDescription(path, 0, dur))
                    .build(),
                dur,
                "swipe"
            )
        }
    }

    fun key(name: String) {
        when (name) {
            "back" -> performGlobalAction(GLOBAL_ACTION_BACK)
            "home" -> performGlobalAction(GLOBAL_ACTION_HOME)
            "recents" -> performGlobalAction(GLOBAL_ACTION_RECENTS)
            else -> Log.w(TAG, "未知按键: $name")
        }
    }

    // ---------------- 手势调度 ----------------

    /**
     * 把一段手势排进"最早可执行时刻"。主线程调用。
     *
     * 不排队直接发 → 连点丢事件；无限排队 → 越点越迟、手感失控。
     * 折中：允许最多积压 [MAX_LAG_MS]，超出则丢弃这一次（并记日志）。
     *
     * action 只用于回执文案（tap / swipe），不参与调度。
     */
    private fun schedule(gesture: GestureDescription, strokeMs: Long, action: String) {
        val now = SystemClock.uptimeMillis()
        val wait = (nextFreeAt - now).coerceAtLeast(0L)
        if (wait > MAX_LAG_MS) {
            Log.w(TAG, "手势积压 ${wait}ms，丢弃本次（避免越点越迟）")
            report(action, "drop")
            return
        }
        nextFreeAt = now + wait + strokeMs + GAP_MS
        if (wait <= 0L) {
            fire(gesture, action)
        } else {
            gestureHandler.postDelayed({ fire(gesture, action) }, wait)
        }
    }

    /**
     * 真正注入手势，并把结果回传给电脑端。
     *
     * 为什么要回调：`dispatchGesture` 返回 true 只代表"系统收下了这段手势"，
     * 手势可能在执行途中被系统取消（窗口被悬浮窗遮挡、另一个手势正在执行、
     * 安全页面禁止注入）。没有回调时，电脑端只能显示"已送达"，
     * 用户看到的是"点了没反应"而无法判断卡在哪一环。
     */
    private fun fire(gesture: GestureDescription, action: String) {
        try {
            val accepted = dispatchGesture(gesture, object : AccessibilityService.GestureResultCallback() {
                override fun onCompleted(g: GestureDescription?) {
                    report(action, "ok")
                }

                override fun onCancelled(g: GestureDescription?) {
                    Log.w(TAG, "手势被系统取消（$action）")
                    report(action, "cancel")
                }
            }, null)
            if (!accepted) {
                // 上一段还没收尾时整段会被拒绝，不重试：重试只会放大排队
                Log.w(TAG, "手势被系统拒绝（上一段未结束）")
                report(action, "reject")
            }
        } catch (e: Exception) {
            // 系统在锁屏、权限被回收时会拒绝注入
            Log.w(TAG, "手势注入失败: " + e.message)
            report(action, "error:" + e.javaClass.simpleName)
        }
    }

    /** 回传结果：先写 logcat，再（若已连接）发给电脑端。 */
    private fun report(action: String, result: String) {
        StreamClient.reportInputResult(action, result)
    }

    // ---------------- 内部工具 ----------------

    /** 归一化坐标 → 真实屏幕像素。 */
    private fun toPixels(nx: Float, ny: Float): Pair<Float, Float> {
        val (w, h) = realScreenSize()
        return (nx.coerceIn(0f, 1f) * w) to (ny.coerceIn(0f, 1f) * h)
    }

    /**
     * 取"真实"屏幕尺寸（含状态栏与导航栏区域）。
     *
     * **必须与 MirrorService 采集用的来源一致**：那边用
     * `defaultDisplay.getRealMetrics()` 决定画面尺寸，这边若改用
     * `maximumWindowMetrics`（会把导航栏/状态栏刨掉），两边基准不一样，
     * 归一化坐标乘出来的像素就会**按比例偏移** —— 表现为"图标能点、小按钮点不到"，
     * 越靠屏幕下方偏得越多。这类偏移很难靠肉眼发现，只能靠统一来源避免。
     */
    private fun realScreenSize(): Pair<Int, Int> {
        val wm = getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val m = DisplayMetrics()
        try {
            @Suppress("DEPRECATION")
            wm.defaultDisplay.getRealMetrics(m)
            if (m.widthPixels > 0 && m.heightPixels > 0) {
                return m.widthPixels to m.heightPixels
            }
        } catch (_: Exception) {
            // 极少数 ROM 上 defaultDisplay 不可用，走下面的兜底
        }
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val b = wm.maximumWindowMetrics.bounds
            b.width() to b.height()
        } else {
            val p = Point()
            @Suppress("DEPRECATION")
            wm.defaultDisplay.getRealSize(p)
            p.x to p.y
        }
    }

    /** 首次点击时把换算结果打到 App 日志区，便于核对"注入点到底在哪"。 */
    private fun logInjectOnce(x: Float, y: Float) {
        if (geoLogged) return
        geoLogged = true
        val (w, h) = realScreenSize()
        MirrorService.statsListener?.invoke(
            "点击注入 %.0f,%.0f / 屏幕 %dx%d".format(x, y, w, h))
    }
}
