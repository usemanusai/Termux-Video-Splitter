package dev.usemanusai.videosplitter

import java.io.File
import java.io.FileOutputStream
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

object ZipUtil {
    fun zipDirectory(source: File, target: File) {
        ZipOutputStream(FileOutputStream(target)).use { zip ->
            source.walkTopDown().filter { it.isFile }.forEach { file ->
                val entry = ZipEntry(file.relativeTo(source).invariantSeparatorsPath)
                entry.setTime(file.lastModified())
                zip.putNextEntry(entry)
                file.inputStream().use { it.copyTo(zip) }
                zip.closeEntry()
            }
        }
    }
}
