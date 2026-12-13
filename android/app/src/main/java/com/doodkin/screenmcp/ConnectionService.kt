package com.doodkin.screenmcp

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat

/**
 * Thin foreground service for the persistent notification.
 * The actual WebSocket connection lives in ScreenMcpService (AccessibilityService).
 */
class ConnectionService : Service() {

    companion object {
        private const val TAG = "ConnectionService"
        private const val CHANNEL_ID = "screenmcp_connection"
        private const val NOTIFICATION_ID = 1
        const val EXTRA_WS_URL = "ws_url"
        const val EXTRA_API_URL = "api_url"
        const val EXTRA_TOKEN = "token"
        const val EXTRA_DEVICE_ID = "device_id"

        var instance: ConnectionService? = null
            private set
    }

    private var currentStatus = "Disconnected"
    private var skipCount = 0

    /** Log buffer for timing/debug messages from WebSocketClient */
    private val _logEntries = mutableListOf<String>()
    @Volatile var logVersion = 0L
        private set

    fun getLogEntries(): List<String> = synchronized(_logEntries) { _logEntries.toList() }

    override fun onCreate() {
        super.onCreate()
        instance = this
        createNotificationChannel()
        AppLog.add("Conn", "ConnectionService onCreate")
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val token = intent?.getStringExtra(EXTRA_TOKEN)
        val wsUrl = intent?.getStringExtra(EXTRA_WS_URL)
        val apiUrl = intent?.getStringExtra(EXTRA_API_URL)
        val deviceId = intent?.getStringExtra(EXTRA_DEVICE_ID)

        startForeground(NOTIFICATION_ID, buildNotification("Connecting..."))

        val service = ScreenMcpService.instance
        if (service == null) {
            Log.w(TAG, "ScreenMcpService not available, accessibility not enabled?")
            AppLog.add("Conn", "AccessibilityService not available!")
            updateNotification("Waiting for accessibility service...")
            return START_STICKY
        }

        // Register for status updates from ScreenMcpService
        service.onConnectionStatusChange = { status ->
            currentStatus = status
            Log.i(TAG, "Status: $status")
            AppLog.add("WS", status)
            updateNotification(status)
        }

        // Register for timing/debug log messages
        service.onLog = { msg ->
            AppLog.add("WS", msg)
            synchronized(_logEntries) {
                _logEntries.add(msg)
                if (_logEntries.size > 100) _logEntries.removeAt(0)
                logVersion++
            }
        }

        if (token != null) {
            // Skip if already connected to the same worker
            if (wsUrl != null && service.isWorkerConnectedTo(wsUrl)) {
                skipCount++
                Log.i(TAG, "Already connected to $wsUrl, skipping (skip #$skipCount since last connect)")
                AppLog.add("Conn", "Already connected to $wsUrl, skipping (skip #$skipCount since last connect)")
                return START_STICKY
            }

            skipCount = 0
            service.disconnectWorker()

            if (wsUrl != null) {
                Log.i(TAG, "Direct connect to $wsUrl (fallback API: $apiUrl)")
                AppLog.add("Conn", "Connecting → $wsUrl")
                service.connectDirect(wsUrl, token, fallbackApiUrl = apiUrl, deviceId = deviceId)
            } else if (apiUrl != null) {
                Log.i(TAG, "Discover via $apiUrl")
                AppLog.add("Conn", "Discovering via $apiUrl")
                service.connectViaApi(apiUrl, token, deviceId = deviceId)
            }
        }

        return START_STICKY
    }

    override fun onDestroy() {
        AppLog.add("Conn", "ConnectionService onDestroy")
        ScreenMcpService.instance?.onConnectionStatusChange = null
        ScreenMcpService.instance?.onLog = null
        instance = null
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    fun disconnect() {
        ScreenMcpService.instance?.disconnectWorker()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    fun isConnected(): Boolean = ScreenMcpService.instance?.isWorkerConnected() == true
    fun getStatus(): String = currentStatus

    private fun createNotificationChannel() {
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.O) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            "ScreenMCP Connection",
            NotificationManager.IMPORTANCE_LOW
        ).apply {
            description = "Shows ScreenMCP connection status"
        }
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(channel)
    }

    private fun buildNotification(status: String): Notification {
        val pendingIntent = PendingIntent.getActivity(
            this, 0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("ScreenMCP")
            .setContentText(status)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentIntent(pendingIntent)
            .setOngoing(true)
            .build()
    }

    private fun updateNotification(status: String) {
        val manager = getSystemService(NotificationManager::class.java)
        manager.notify(NOTIFICATION_ID, buildNotification(status))
    }
}
