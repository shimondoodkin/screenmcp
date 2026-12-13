package com.doodkin.screenmcp

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.app.KeyguardManager
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.graphics.Bitmap
import android.graphics.ImageFormat
import android.graphics.Path
import android.graphics.Rect
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.hardware.camera2.params.OutputConfiguration
import android.hardware.camera2.params.SessionConfiguration
import android.media.ImageReader
import android.media.MediaPlayer
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.util.Log
import android.view.View
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream

class ScreenMcpService : AccessibilityService() {

    companion object {
        private const val TAG = "ScreenMcpService"

        var instance: ScreenMcpService? = null
            private set

        val isConnected: Boolean
            get() = instance != null
    }

    private var wsClient: WebSocketClient? = null
    private var connectionStatus = "Disconnected"

    /** Listeners for status changes (ConnectionService registers here for notifications) */
    var onConnectionStatusChange: ((String) -> Unit)? = null
    /** Log callback for timing/debug messages */
    var onLog: ((String) -> Unit)? = null

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
        Log.i(TAG, "Accessibility service connected")
        AppLog.add("Svc", "AccessibilityService onServiceConnected")
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // Minimal handling
    }

    override fun onInterrupt() {}

    override fun onDestroy() {
        AppLog.add("Svc", "AccessibilityService onDestroy")
        super.onDestroy()
        disconnectWorker()
        instance = null
        Log.i(TAG, "Accessibility service destroyed")
    }

    // --- WebSocket Connection Management ---

    fun getConnectionStatus(): String = connectionStatus

    fun isWorkerConnected(): Boolean = wsClient?.isConnected() == true

    fun isWorkerConnectedTo(url: String): Boolean = wsClient?.isConnectedTo(url) == true

    fun connectViaApi(apiUrl: String, token: String, deviceId: String? = null) {
        ensureClient()
        wsClient?.connectViaApi(apiUrl, token, deviceId)
    }

    fun connectDirect(workerUrl: String, token: String, fallbackApiUrl: String? = null, deviceId: String? = null) {
        ensureClient()
        wsClient?.connectDirect(workerUrl, token, fallbackApiUrl, deviceId)
    }

    fun disconnectWorker() {
        wsClient?.disconnect()
    }

    private fun ensureClient() {
        if (wsClient == null) {
            wsClient = WebSocketClient(
                onStatusChange = { status ->
                    connectionStatus = status
                    Log.i(TAG, "Worker status: $status")
                    onConnectionStatusChange?.invoke(status)
                },
                onLog = { msg -> onLog?.invoke(msg) }
            )
        }
    }

    // --- Gesture Actions ---

    fun click(x: Float, y: Float, durationMs: Long = 100, callback: GestureResultCallback? = null) {
        val path = Path().apply { moveTo(x, y) }
        val stroke = GestureDescription.StrokeDescription(path, 0, durationMs)
        val gesture = GestureDescription.Builder().addStroke(stroke).build()
        dispatchGesture(gesture, callback, null)
    }

    fun longClick(x: Float, y: Float, callback: GestureResultCallback? = null) {
        val path = Path().apply { moveTo(x, y) }
        val stroke = GestureDescription.StrokeDescription(path, 0, 1000)
        val gesture = GestureDescription.Builder().addStroke(stroke).build()
        dispatchGesture(gesture, callback, null)
    }

    fun drag(
        startX: Float, startY: Float,
        endX: Float, endY: Float,
        durationMs: Long = 300,
        callback: GestureResultCallback? = null
    ) {
        val path = Path().apply {
            moveTo(startX, startY)
            lineTo(endX, endY)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, durationMs)
        val gesture = GestureDescription.Builder().addStroke(stroke).build()
        dispatchGesture(gesture, callback, null)
    }

    // --- Text Actions ---

    fun getTextFromFocused(): String? {
        val rootNode = rootInActiveWindow ?: return null
        val target = rootNode.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
            ?: rootNode.findFocus(AccessibilityNodeInfo.FOCUS_ACCESSIBILITY)
            ?: findEditableNode(rootNode)
            ?: return null
        return target.text?.toString()
    }

    fun typeText(text: String): Boolean {
        val rootNode = rootInActiveWindow ?: return false
        val target = rootNode.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
            ?: rootNode.findFocus(AccessibilityNodeInfo.FOCUS_ACCESSIBILITY)
            ?: findEditableNode(rootNode)
            ?: return false
        val existing = target.text?.toString() ?: ""
        val args = Bundle().apply {
            putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, existing + text)
        }
        return target.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)
    }

    private fun findEditableNode(node: AccessibilityNodeInfo): AccessibilityNodeInfo? {
        if (node.isFocused && node.isEditable) return node
        for (i in 0 until node.childCount) {
            val child = node.getChild(i) ?: continue
            val result = findEditableNode(child)
            if (result != null) return result
        }
        return null
    }

    fun selectAll(): Boolean {
        val rootNode = rootInActiveWindow ?: return false
        val focusedNode = rootNode.findFocus(AccessibilityNodeInfo.FOCUS_INPUT) ?: return false
        val text = focusedNode.text ?: return false
        val args = Bundle().apply {
            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, 0)
            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, text.length)
        }
        return focusedNode.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, args)
    }

    fun copy(): Boolean {
        val rootNode = rootInActiveWindow ?: return false
        val focusedNode = rootNode.findFocus(AccessibilityNodeInfo.FOCUS_INPUT) ?: return false
        return focusedNode.performAction(AccessibilityNodeInfo.ACTION_COPY)
    }

    fun paste(): Boolean {
        val rootNode = rootInActiveWindow ?: return false
        val focusedNode = rootNode.findFocus(AccessibilityNodeInfo.FOCUS_INPUT) ?: return false
        return focusedNode.performAction(AccessibilityNodeInfo.ACTION_PASTE)
    }

    // --- Clipboard ---

    fun getClipboard(): String? {
        val clipboardManager = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        if (!clipboardManager.hasPrimaryClip()) return null
        val item = clipboardManager.primaryClip?.getItemAt(0) ?: return null
        return item.text?.toString()
    }

    fun setClipboard(text: String) {
        val clipboardManager = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        val clipData = ClipData.newPlainText("text", text)
        clipboardManager.setPrimaryClip(clipData)
    }

    // --- UI Tree ---

    fun getUiTree(): String {
        val rootNode = rootInActiveWindow ?: return "(no active window)"
        val sb = StringBuilder()
        dumpNode(rootNode, sb, 0)
        return sb.toString()
    }

    private fun dumpNode(node: AccessibilityNodeInfo, sb: StringBuilder, depth: Int) {
        val indent = "  ".repeat(depth)
        val cls = node.className?.toString()?.substringAfterLast('.') ?: "?"
        val text = node.text?.toString()?.take(50) ?: ""
        val desc = node.contentDescription?.toString()?.take(50) ?: ""
        val id = node.viewIdResourceName ?: ""
        val flags = buildList {
            if (node.isClickable) add("click")
            if (node.isEditable) add("edit")
            if (node.isFocused) add("focused")
            if (node.isScrollable) add("scroll")
            if (node.isCheckable) add("check")
            if (node.isChecked) add("checked")
        }.joinToString(",")

        sb.append(indent).append(cls)
        if (id.isNotEmpty()) sb.append(" id=").append(id.substringAfterLast('/'))
        if (text.isNotEmpty()) sb.append(" text=\"").append(text).append("\"")
        if (desc.isNotEmpty()) sb.append(" desc=\"").append(desc).append("\"")
        if (flags.isNotEmpty()) sb.append(" [").append(flags).append("]")
        val bounds = android.graphics.Rect()
        node.getBoundsInScreen(bounds)
        sb.append(" (").append(bounds.toShortString()).append(")")
        sb.append("\n")

        for (i in 0 until node.childCount) {
            val child = node.getChild(i) ?: continue
            dumpNode(child, sb, depth + 1)
        }
    }

    // --- Structured UI Tree (JSON) ---

    fun getUiTreeJson(): JSONArray {
        val rootNode = rootInActiveWindow ?: return JSONArray()
        val result = JSONArray()
        dumpNodeJson(rootNode, result)
        return result
    }

    private fun dumpNodeJson(node: AccessibilityNodeInfo, arr: JSONArray) {
        val obj = JSONObject()

        val className = node.className?.toString()?.substringAfterLast('.') ?: ""
        if (className.isNotEmpty()) obj.put("className", className)

        val text = node.text?.toString() ?: ""
        if (text.isNotEmpty()) obj.put("text", text)

        val contentDescription = node.contentDescription?.toString() ?: ""
        if (contentDescription.isNotEmpty()) obj.put("contentDescription", contentDescription)

        val resourceId = node.viewIdResourceName ?: ""
        if (resourceId.isNotEmpty()) obj.put("resourceId", resourceId)

        if (node.isClickable) obj.put("clickable", true)
        if (node.isEditable) obj.put("editable", true)
        if (node.isFocused) obj.put("focused", true)
        if (node.isScrollable) obj.put("scrollable", true)
        if (node.isCheckable) {
            obj.put("checkable", true)
            obj.put("checked", node.isChecked)
        }

        val bounds = Rect()
        node.getBoundsInScreen(bounds)
        obj.put("bounds", JSONObject().apply {
            put("left", bounds.left)
            put("top", bounds.top)
            put("right", bounds.right)
            put("bottom", bounds.bottom)
            put("width", bounds.width())
            put("height", bounds.height())
        })

        if (node.childCount > 0) {
            val children = JSONArray()
            for (i in 0 until node.childCount) {
                val child = node.getChild(i) ?: continue
                dumpNodeJson(child, children)
            }
            if (children.length() > 0) obj.put("children", children)
        }

        arr.put(obj)
    }

    /** List visible windows (apps) using AccessibilityService.getWindows(). */
    fun getWindowList(): JSONArray {
        val result = JSONArray()
        try {
            val windowList = windows ?: return result
            for ((index, window) in windowList.withIndex()) {
                val obj = JSONObject()
                obj.put("index", index)
                obj.put("title", window.title?.toString() ?: "")
                obj.put("type", when (window.type) {
                    android.view.accessibility.AccessibilityWindowInfo.TYPE_APPLICATION -> "application"
                    android.view.accessibility.AccessibilityWindowInfo.TYPE_INPUT_METHOD -> "input_method"
                    android.view.accessibility.AccessibilityWindowInfo.TYPE_SYSTEM -> "system"
                    android.view.accessibility.AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY -> "overlay"
                    else -> "unknown"
                })
                obj.put("active", window.isActive)
                obj.put("focused", window.isFocused)
                val bounds = Rect()
                window.getBoundsInScreen(bounds)
                obj.put("x", bounds.left)
                obj.put("y", bounds.top)
                obj.put("width", bounds.width())
                obj.put("height", bounds.height())
                result.put(obj)
            }
        } catch (e: Exception) {
            // windows property may throw on some devices
        }
        return result
    }

    /** Get the currently focused/active window info. */
    fun getActiveWindow(): JSONObject {
        val result = JSONObject()
        try {
            val windowList = windows ?: return result.put("active", false)
            val active = windowList.find { it.isActive || it.isFocused }
            if (active != null) {
                result.put("title", active.title?.toString() ?: "")
                result.put("active", true)
                val bounds = Rect()
                active.getBoundsInScreen(bounds)
                result.put("x", bounds.left)
                result.put("y", bounds.top)
                result.put("width", bounds.width())
                result.put("height", bounds.height())
            } else {
                result.put("active", false)
            }
        } catch (e: Exception) {
            result.put("active", false)
        }
        return result
    }

    // --- Global Actions ---

    fun pressBack(): Boolean = performGlobalAction(GLOBAL_ACTION_BACK)
    fun pressHome(): Boolean = performGlobalAction(GLOBAL_ACTION_HOME)
    fun pressRecents(): Boolean = performGlobalAction(GLOBAL_ACTION_RECENTS)

    // --- Phone Lock Detection ---

    fun isPhoneLocked(): Boolean {
        val km = getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager
        return km.isKeyguardLocked
    }

    // --- Screenshot ---

    /**
     * Capture the screen as a software ARGB_8888 bitmap (caller recycles it).
     * Android 11+: AccessibilityService.takeScreenshot. Android 7–10:
     * MediaProjection via [ScreenCapture] (user must allow it in the app).
     * The callback runs on the main thread.
     */
    fun captureScreen(callback: (Bitmap?, String?) -> Unit) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) {
            ScreenCapture.capture(callback)
            return
        }
        takeScreenshot(
            android.view.Display.DEFAULT_DISPLAY,
            mainExecutor,
            object : TakeScreenshotCallback {
                override fun onSuccess(result: ScreenshotResult) {
                    try {
                        val hwBuffer = result.hardwareBuffer
                        val bitmap = Bitmap.wrapHardwareBuffer(hwBuffer, result.colorSpace)
                        if (bitmap == null) {
                            hwBuffer.close()
                            callback(null, "failed to create bitmap")
                            return
                        }
                        val soft = bitmap.copy(Bitmap.Config.ARGB_8888, false)
                        bitmap.recycle()
                        hwBuffer.close()
                        callback(soft, null)
                    } catch (e: Exception) {
                        callback(null, e.message ?: "screenshot failed")
                    }
                }

                override fun onFailure(errorCode: Int) {
                    callback(null, "screenshot failed: $errorCode")
                }
            }
        )
    }

    // --- D-pad / key presses (Android TV remotes) ---

    /**
     * Press a key by name. Supports D-pad keys (up/down/left/right),
     * center/enter/ok/select, back, home, recents/menu, notifications.
     * Android 13+ uses the GLOBAL_ACTION_DPAD_* actions (real D-pad events).
     * Older versions emulate them with accessibility focus navigation and
     * ACTION_CLICK on the focused node. Returns null on success or an error.
     */
    fun pressKey(key: String): String? {
        val k = key.trim().lowercase().removePrefix("dpad_").removePrefix("keycode_dpad_")
        when (k) {
            "back", "escape", "esc" -> return if (pressBack()) null else "back failed"
            "home" -> return if (pressHome()) null else "home failed"
            "recents", "menu", "app_switch" -> return if (pressRecents()) null else "recents failed"
            "notifications" -> return if (performGlobalAction(GLOBAL_ACTION_NOTIFICATIONS)) null else "notifications failed"
        }
        val isCenter = k in setOf("center", "enter", "ok", "select", "return")
        val direction = when (k) {
            "up" -> View.FOCUS_UP
            "down" -> View.FOCUS_DOWN
            "left" -> View.FOCUS_LEFT
            "right" -> View.FOCUS_RIGHT
            else -> null
        }
        if (!isCenter && direction == null) return "unsupported key on android: $key"

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val action = when (direction) {
                View.FOCUS_UP -> GLOBAL_ACTION_DPAD_UP
                View.FOCUS_DOWN -> GLOBAL_ACTION_DPAD_DOWN
                View.FOCUS_LEFT -> GLOBAL_ACTION_DPAD_LEFT
                View.FOCUS_RIGHT -> GLOBAL_ACTION_DPAD_RIGHT
                else -> GLOBAL_ACTION_DPAD_CENTER
            }
            if (performGlobalAction(action)) return null
        }
        return if (isCenter) focusClick() else focusMove(direction!!)
    }

    private fun currentFocus(root: AccessibilityNodeInfo): AccessibilityNodeInfo? =
        root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
            ?: root.findFocus(AccessibilityNodeInfo.FOCUS_ACCESSIBILITY)

    private fun focusMove(direction: Int): String? {
        val root = rootInActiveWindow ?: return "no active window"
        val focused = currentFocus(root)
        if (focused == null) {
            val first = findFirstFocusable(root) ?: return "nothing focusable on screen"
            return if (first.performAction(AccessibilityNodeInfo.ACTION_FOCUS)) null else "focus failed"
        }
        val next = focused.focusSearch(direction) ?: return "no focusable element in that direction"
        return if (next.performAction(AccessibilityNodeInfo.ACTION_FOCUS)) null else "focus failed"
    }

    private fun focusClick(): String? {
        val root = rootInActiveWindow ?: return "no active window"
        var node: AccessibilityNodeInfo? = currentFocus(root) ?: return "nothing focused"
        // Click the nearest clickable ancestor (focus often lands on a child view).
        while (node != null && !node.isClickable) node = node.parent
        val target = node ?: currentFocus(root)!!
        return if (target.performAction(AccessibilityNodeInfo.ACTION_CLICK)) null else "click failed"
    }

    private fun findFirstFocusable(node: AccessibilityNodeInfo): AccessibilityNodeInfo? {
        if (node.isFocusable && node.isVisibleToUser) return node
        for (i in 0 until node.childCount) {
            val child = node.getChild(i) ?: continue
            findFirstFocusable(child)?.let { return it }
        }
        return null
    }

    // --- Scroll (finger drag gesture) ---

    fun scroll(
        x: Float, y: Float, dx: Float, dy: Float,
        durationMs: Long = 300,
        callback: GestureResultCallback? = null
    ) {
        val path = Path().apply {
            moveTo(x, y)
            lineTo(x + dx, y + dy)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, durationMs)
        val gesture = GestureDescription.Builder().addStroke(stroke).build()
        dispatchGesture(gesture, callback, null)
    }

    // --- Camera Capture ---

    fun captureCamera(cameraId: String, callback: (Bitmap?) -> Unit) {
        val cameraManager = getSystemService(Context.CAMERA_SERVICE) as CameraManager
        val cameraIds = cameraManager.cameraIdList
        if (!cameraIds.contains(cameraId)) {
            callback(null)
            return
        }

        val handlerThread = HandlerThread("CameraCapture").apply { start() }
        val cameraHandler = Handler(handlerThread.looper)

        val imageReader = ImageReader.newInstance(1920, 1080, ImageFormat.JPEG, 1)

        try {
            cameraManager.openCamera(cameraId, object : CameraDevice.StateCallback() {
                override fun onOpened(camera: CameraDevice) {
                    try {
                        val captureBuilder = camera.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE)
                        captureBuilder.addTarget(imageReader.surface)
                        captureBuilder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_AUTO)
                        captureBuilder.set(CaptureRequest.JPEG_ORIENTATION, 0)

                        val sessionCallback = object : CameraCaptureSession.StateCallback() {
                                override fun onConfigured(session: CameraCaptureSession) {
                                    imageReader.setOnImageAvailableListener({ reader ->
                                        val image = reader.acquireLatestImage()
                                        if (image != null) {
                                            val buffer = image.planes[0].buffer
                                            val bytes = ByteArray(buffer.remaining())
                                            buffer.get(bytes)
                                            image.close()
                                            val bitmap = android.graphics.BitmapFactory.decodeByteArray(bytes, 0, bytes.size)
                                            session.close()
                                            camera.close()
                                            handlerThread.quitSafely()
                                            callback(bitmap)
                                        } else {
                                            session.close()
                                            camera.close()
                                            handlerThread.quitSafely()
                                            callback(null)
                                        }
                                    }, cameraHandler)

                                    session.capture(captureBuilder.build(), null, cameraHandler)
                                }

                                override fun onConfigureFailed(session: CameraCaptureSession) {
                                    camera.close()
                                    handlerThread.quitSafely()
                                    callback(null)
                                }
                            }
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                            camera.createCaptureSession(SessionConfiguration(
                                SessionConfiguration.SESSION_REGULAR,
                                listOf(OutputConfiguration(imageReader.surface)),
                                cameraHandler::post,
                                sessionCallback
                            ))
                        } else {
                            @Suppress("DEPRECATION")
                            camera.createCaptureSession(listOf(imageReader.surface), sessionCallback, cameraHandler)
                        }
                    } catch (e: Exception) {
                        Log.e(TAG, "Camera capture error: ${e.message}")
                        camera.close()
                        handlerThread.quitSafely()
                        callback(null)
                    }
                }

                override fun onDisconnected(camera: CameraDevice) {
                    camera.close()
                    handlerThread.quitSafely()
                    callback(null)
                }

                override fun onError(camera: CameraDevice, error: Int) {
                    Log.e(TAG, "Camera open error: $error")
                    camera.close()
                    handlerThread.quitSafely()
                    callback(null)
                }
            }, cameraHandler)
        } catch (e: SecurityException) {
            Log.e(TAG, "Camera permission denied: ${e.message}")
            handlerThread.quitSafely()
            callback(null)
        } catch (e: Exception) {
            Log.e(TAG, "Camera error: ${e.message}")
            handlerThread.quitSafely()
            callback(null)
        }
    }

    // --- Image Helpers ---

    fun scaleBitmap(bitmap: Bitmap, maxWidth: Int?, maxHeight: Int?): Bitmap {
        if (maxWidth == null && maxHeight == null) return bitmap
        val origW = bitmap.width
        val origH = bitmap.height
        var scale = 1.0f
        if (maxWidth != null && origW > maxWidth) {
            scale = minOf(scale, maxWidth.toFloat() / origW)
        }
        if (maxHeight != null && origH > maxHeight) {
            scale = minOf(scale, maxHeight.toFloat() / origH)
        }
        if (scale >= 1.0f) return bitmap
        val newW = (origW * scale).toInt()
        val newH = (origH * scale).toInt()
        val scaled = Bitmap.createScaledBitmap(bitmap, newW, newH, true)
        if (scaled !== bitmap) bitmap.recycle()
        return scaled
    }

    fun compressToWebP(bitmap: Bitmap, quality: Int): ByteArray {
        val baos = ByteArrayOutputStream()
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) {
            // Pre-Android 11: legacy WEBP (quality 100 = lossless).
            @Suppress("DEPRECATION")
            bitmap.compress(Bitmap.CompressFormat.WEBP, quality.coerceIn(0, 100), baos)
        } else if (quality >= 100) {
            bitmap.compress(Bitmap.CompressFormat.WEBP_LOSSLESS, 100, baos)
        } else {
            bitmap.compress(Bitmap.CompressFormat.WEBP_LOSSY, quality, baos)
        }
        return baos.toByteArray()
    }

    // --- Overlay: estimated-click dots ---

    private fun parseColor(s: String?): Int {
        if (s.isNullOrEmpty()) return android.graphics.Color.RED
        if (s.startsWith("#") && s.length == 7) {
            return try { android.graphics.Color.parseColor(s) } catch (e: Exception) { android.graphics.Color.RED }
        }
        return when (s.lowercase()) {
            "red" -> android.graphics.Color.RED
            "lime", "green" -> android.graphics.Color.GREEN
            "blue" -> android.graphics.Color.BLUE
            "cyan" -> android.graphics.Color.CYAN
            "yellow" -> android.graphics.Color.YELLOW
            "magenta" -> android.graphics.Color.MAGENTA
            "orange" -> android.graphics.Color.parseColor("#FF8800")
            "white" -> android.graphics.Color.WHITE
            "black" -> android.graphics.Color.BLACK
            else -> android.graphics.Color.RED
        }
    }

    /**
     * Paint estimated-click dots onto a copy of [src] and recycle [src].
     * Dot coords are in screenshot space; [offX]/[offY] and [scaleX]/[scaleY] map
     * them into output-bitmap pixels (identity for full screenshots; region origin +
     * output scale for screenshot_region). Returns [src] unchanged if no dots.
     */
    fun paintDots(
        src: Bitmap,
        dots: org.json.JSONArray?,
        radius: Int,
        offX: Double,
        offY: Double,
        scaleX: Double,
        scaleY: Double,
    ): Bitmap {
        if (dots == null || dots.length() == 0) return src
        val out = src.copy(Bitmap.Config.ARGB_8888, true)
        src.recycle()
        val canvas = android.graphics.Canvas(out)
        val r = radius.coerceIn(1, 100).toFloat()
        for (i in 0 until dots.length()) {
            val d = dots.optJSONObject(i) ?: continue
            val px = ((d.optDouble("x", 0.0) - offX) * scaleX).toFloat()
            val py = ((d.optDouble("y", 0.0) - offY) * scaleY).toFloat()
            if (px < 0f || py < 0f || px >= out.width || py >= out.height) continue
            val fill = android.graphics.Paint().apply { isAntiAlias = true; color = parseColor(if (d.isNull("color")) null else d.optString("color", null)) }
            val ringW = android.graphics.Paint().apply { isAntiAlias = true; style = android.graphics.Paint.Style.STROKE; strokeWidth = 1f; color = android.graphics.Color.WHITE }
            val ringB = android.graphics.Paint().apply { isAntiAlias = true; style = android.graphics.Paint.Style.STROKE; strokeWidth = 1f; color = android.graphics.Color.BLACK }
            canvas.drawCircle(px, py, r, fill)
            canvas.drawCircle(px, py, r + 1f, ringW)
            canvas.drawCircle(px, py, r + 2f, ringB)
        }
        return out
    }

    // --- Audio Playback ---

    fun playAudio(audioDataBase64: String, volume: Float, callback: (Boolean, String?) -> Unit) {
        var tempFile: java.io.File? = null
        try {
            val audioBytes = android.util.Base64.decode(audioDataBase64, android.util.Base64.DEFAULT)
            if (audioBytes.isEmpty()) {
                callback(false, "empty audio data")
                return
            }

            // Detect format from header bytes — only accept WAV and MP3
            val extension = when {
                audioBytes.size >= 4 && audioBytes[0] == 'R'.code.toByte() &&
                    audioBytes[1] == 'I'.code.toByte() && audioBytes[2] == 'F'.code.toByte() &&
                    audioBytes[3] == 'F'.code.toByte() -> ".wav"
                audioBytes.size >= 3 && audioBytes[0] == 'I'.code.toByte() &&
                    audioBytes[1] == 'D'.code.toByte() && audioBytes[2] == '3'.code.toByte() -> ".mp3"
                audioBytes.size >= 2 && (audioBytes[0].toInt() and 0xFF) == 0xFF &&
                    (audioBytes[1].toInt() and 0xE0) == 0xE0 -> ".mp3"
                else -> {
                    callback(false, "unsupported audio format (only WAV and MP3 accepted)")
                    return
                }
            }

            tempFile = java.io.File(cacheDir, "play_audio_${System.currentTimeMillis()}$extension")
            tempFile.writeBytes(audioBytes)

            val mediaPlayer = MediaPlayer()
            val file = tempFile  // capture for cleanup in listeners
            mediaPlayer.setDataSource(tempFile.absolutePath)
            mediaPlayer.setVolume(volume, volume)

            mediaPlayer.setOnPreparedListener { mp ->
                mp.start()
            }

            mediaPlayer.setOnCompletionListener { mp ->
                mp.release()
                file.delete()
                callback(true, null)
            }

            mediaPlayer.setOnErrorListener { mp, what, extra ->
                Log.e(TAG, "MediaPlayer error: what=$what extra=$extra")
                mp.release()
                file.delete()
                callback(false, "playback error: what=$what extra=$extra")
                true
            }

            mediaPlayer.prepareAsync()
        } catch (e: Exception) {
            Log.e(TAG, "playAudio error: ${e.message}")
            tempFile?.delete()
            callback(false, e.message ?: "unknown error")
        }
    }
}
