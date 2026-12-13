package com.doodkin.screenmcp

import android.graphics.Bitmap
import java.io.File
import java.io.FileOutputStream

class ScreenshotManager(private val cacheDir: File) {

    fun takeScreenshot(
        service: ScreenMcpService,
        onResult: (Result<File>) -> Unit
    ) {
        service.captureScreen { bitmap, err ->
            if (bitmap == null) {
                onResult(Result.failure(RuntimeException(err ?: "screenshot failed")))
                return@captureScreen
            }
            try {
                val file = File(cacheDir, "screenshot_${System.currentTimeMillis()}.png")
                FileOutputStream(file).use { out ->
                    bitmap.compress(Bitmap.CompressFormat.PNG, 90, out)
                }
                bitmap.recycle()
                onResult(Result.success(file))
            } catch (e: Exception) {
                onResult(Result.failure(e))
            }
        }
    }
}
