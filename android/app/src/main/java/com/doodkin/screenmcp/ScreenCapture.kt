package com.doodkin.screenmcp

import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Bitmap
import android.graphics.PixelFormat
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.ImageReader
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.Looper
import android.util.DisplayMetrics
import android.util.Log
import android.view.WindowManager
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat

/**
 * Screen capture fallback for Android 7–10 (API 24–29), where
 * AccessibilityService.takeScreenshot (API 30) does not exist.
 *
 * Uses MediaProjection: the user grants it once per app process from
 * MainActivity ("Allow Screen Capture"), then frames are read on demand from
 * an ImageReader attached to a VirtualDisplay mirroring the screen.
 * Android 10 requires a foreground service of type mediaProjection to be
 * running while the projection is active, so the projection lives in
 * [ScreenCaptureService].
 */
object ScreenCapture {
    private const val TAG = "ScreenCapture"

    /** True when this device needs MediaProjection instead of the accessibility screenshot API. */
    val isNeeded: Boolean get() = Build.VERSION.SDK_INT < Build.VERSION_CODES.R

    @Volatile private var projection: MediaProjection? = null
    private var virtualDisplay: VirtualDisplay? = null
    private var imageReader: ImageReader? = null
    private var width = 0
    private var height = 0
    private var thread: HandlerThread? = null
    private var handler: Handler? = null

    val isActive: Boolean get() = projection != null && imageReader != null

    fun createPermissionIntent(context: Context): Intent {
        val mpm = context.getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        return mpm.createScreenCaptureIntent()
    }

    /** Called from [ScreenCaptureService] once it is in the foreground. */
    @Synchronized
    internal fun start(context: Context, resultCode: Int, data: Intent): Boolean {
        stop()
        val mpm = context.getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        val mp = try {
            mpm.getMediaProjection(resultCode, data)
        } catch (e: Exception) {
            Log.e(TAG, "getMediaProjection failed: ${e.message}")
            null
        } ?: return false

        val t = HandlerThread("ScreenCapture").apply { start() }
        val h = Handler(t.looper)
        thread = t
        handler = h

        mp.registerCallback(object : MediaProjection.Callback() {
            override fun onStop() {
                AppLog.add("Capture", "MediaProjection stopped")
                synchronized(this@ScreenCapture) { releaseDisplay(); projection = null }
            }
        }, h)

        val metrics = realMetrics(context)
        width = metrics.widthPixels
        height = metrics.heightPixels
        val reader = ImageReader.newInstance(width, height, PixelFormat.RGBA_8888, 2)
        imageReader = reader
        virtualDisplay = mp.createVirtualDisplay(
            "screenmcp-capture", width, height, metrics.densityDpi,
            DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
            reader.surface, null, h
        )
        projection = mp
        AppLog.add("Capture", "MediaProjection active (${width}x$height)")
        return true
    }

    @Synchronized
    fun stop() {
        releaseDisplay()
        try { projection?.stop() } catch (_: Exception) {}
        projection = null
        thread?.quitSafely()
        thread = null
        handler = null
    }

    private fun releaseDisplay() {
        try { virtualDisplay?.release() } catch (_: Exception) {}
        virtualDisplay = null
        try { imageReader?.close() } catch (_: Exception) {}
        imageReader = null
    }

    /**
     * Grab the latest frame as a software ARGB_8888 bitmap. The callback runs
     * on the main thread. Retries for up to ~1s if no frame has arrived yet
     * (a static screen produces a frame only once after the display starts).
     */
    fun capture(callback: (Bitmap?, String?) -> Unit) {
        val main = Handler(Looper.getMainLooper())
        if (!isActive) {
            main.post { callback(null, "screen capture not allowed: open the ScreenMCP app and tap \"Allow Screen Capture\" (needed on Android 10 and older)") }
            return
        }
        val h = handler ?: run { main.post { callback(null, "screen capture not running") }; return }
        var attempts = 0
        val task = object : Runnable {
            override fun run() {
                val bmp = try { grab() } catch (e: Exception) {
                    main.post { callback(null, "capture failed: ${e.message}") }
                    return
                }
                if (bmp != null) {
                    main.post { callback(bmp, null) }
                } else if (++attempts < 20) {
                    h.postDelayed(this, 50)
                } else {
                    main.post { callback(null, "no frame available") }
                }
            }
        }
        h.post(task)
    }

    @Synchronized
    private fun grab(): Bitmap? {
        val reader = imageReader ?: return null
        val image = reader.acquireLatestImage() ?: return lastFrame?.let { it.copy(it.config ?: Bitmap.Config.ARGB_8888, false) }
        try {
            val plane = image.planes[0]
            val pixelStride = plane.pixelStride
            val rowStride = plane.rowStride
            val paddedWidth = rowStride / pixelStride
            val padded = Bitmap.createBitmap(paddedWidth, image.height, Bitmap.Config.ARGB_8888)
            padded.copyPixelsFromBuffer(plane.buffer)
            val bmp = if (paddedWidth != image.width) {
                Bitmap.createBitmap(padded, 0, 0, image.width, image.height).also { padded.recycle() }
            } else padded
            // Keep a copy: acquireLatestImage returns null until the screen changes.
            lastFrame?.recycle()
            lastFrame = bmp.copy(Bitmap.Config.ARGB_8888, false)
            return bmp
        } finally {
            image.close()
        }
    }

    private var lastFrame: Bitmap? = null

    @Suppress("DEPRECATION")
    private fun realMetrics(context: Context): DisplayMetrics {
        val wm = context.getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val dm = DisplayMetrics()
        wm.defaultDisplay.getRealMetrics(dm)
        return dm
    }
}

/** Foreground service that owns the MediaProjection on Android 7–10. */
class ScreenCaptureService : Service() {

    companion object {
        private const val CHANNEL_ID = "screenmcp_capture"
        private const val NOTIFICATION_ID = 3
        private const val EXTRA_RESULT_CODE = "result_code"
        private const val EXTRA_DATA = "data"

        fun start(context: Context, resultCode: Int, data: Intent) {
            val intent = Intent(context, ScreenCaptureService::class.java)
                .putExtra(EXTRA_RESULT_CODE, resultCode)
                .putExtra(EXTRA_DATA, data)
            ContextCompat.startForegroundService(context, intent)
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(CHANNEL_ID, "Screen capture", NotificationManager.IMPORTANCE_LOW)
            getSystemService(NotificationManager::class.java).createNotificationChannel(ch)
        }
        val notification: Notification = NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("ScreenMCP")
            .setContentText("Screen capture active")
            .setSmallIcon(android.R.drawable.ic_menu_camera)
            .setOngoing(true)
            .build()
        ServiceCompat.startForeground(
            this, NOTIFICATION_ID, notification,
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION else 0
        )

        val resultCode = intent?.getIntExtra(EXTRA_RESULT_CODE, Activity.RESULT_CANCELED) ?: Activity.RESULT_CANCELED
        @Suppress("DEPRECATION")
        val data: Intent? = intent?.getParcelableExtra(EXTRA_DATA)
        if (resultCode != Activity.RESULT_OK || data == null || !ScreenCapture.start(this, resultCode, data)) {
            stopSelf()
            return START_NOT_STICKY
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        ScreenCapture.stop()
        super.onDestroy()
    }
}
