package dev.usemanusai.videosplitter

import android.content.Context
import android.graphics.Bitmap
import android.util.Base64
import dev.usemanusai.videosplitter.recon.Json
import dev.usemanusai.videosplitter.net.EndpointPolicy
import dev.usemanusai.videosplitter.recon.VisionAnalysis
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.nio.charset.StandardCharsets

/**
 * Calls an OpenAI-compatible vision endpoint (OpenAI, OpenRouter, a local
 * server — anything speaking the chat-completions schema) to translate one
 * frame beyond what on-device OCR can read. The API key never leaves this
 * class except inside the Authorization header, and is never logged or
 * written into a bundle.
 */
class OpenAiVisionClient(
    private val baseUrl: String,
    private val apiKey: String,
    private val model: String,
) {
    /** One blocking call; run on a background executor. */
    fun analyze(bitmap: Bitmap): VisionAnalysis {
        if (EndpointPolicy.isPlaintextRemote(baseUrl)) {
            return VisionAnalysis(error = PLAINTEXT_ERROR)
        }
        return try {
            val body = JSONObject().apply {
                put("model", model)
                put("max_tokens", 900)
                put(
                    "messages",
                    JSONArray().put(
                        JSONObject().apply {
                            put("role", "user")
                            put(
                                "content",
                                JSONArray()
                                    .put(JSONObject().put("type", "text").put("text", PROMPT))
                                    .put(
                                        JSONObject()
                                            .put("type", "image_url")
                                            .put(
                                                "image_url",
                                                JSONObject().put("url", imageDataUrl(bitmap)),
                                            ),
                                    ),
                            )
                        },
                    ),
                )
            }
            val connection = URL(baseUrl.trimEnd('/') + "/chat/completions").openConnection() as HttpURLConnection
            connection.requestMethod = "POST"
            connection.connectTimeout = 15_000
            connection.readTimeout = 60_000
            connection.setRequestProperty("Authorization", "Bearer $apiKey")
            connection.setRequestProperty("Content-Type", "application/json")
            connection.doOutput = true
            connection.outputStream.use { it.write(body.toString().toByteArray(StandardCharsets.UTF_8)) }
            val code = connection.responseCode
            val responseText = if (code in 200..299) {
                connection.inputStream.readBytes().toString(StandardCharsets.UTF_8)
            } else {
                val error = connection.errorStream?.readBytes()?.toString(StandardCharsets.UTF_8)?.take(300)
                return VisionAnalysis(error = "vision endpoint returned HTTP $code: $error")
            }
            parse(responseText)
        } catch (t: Throwable) {
            VisionAnalysis(error = "vision request failed: ${t.message}")
        }
    }

    /** One blocking text completion on the configured endpoint (no image). */
    fun complete(prompt: String): String {
        check(!EndpointPolicy.isPlaintextRemote(baseUrl)) { PLAINTEXT_ERROR }
        val body = JSONObject().apply {
            put("model", model)
            put("max_tokens", 4000)
            put(
                "messages",
                JSONArray().put(JSONObject().put("role", "user").put("content", prompt)),
            )
        }
        val connection = URL(baseUrl.trimEnd('/') + "/chat/completions").openConnection() as HttpURLConnection
        connection.requestMethod = "POST"
        connection.connectTimeout = 15_000
        connection.readTimeout = 120_000
        connection.setRequestProperty("Authorization", "Bearer $apiKey")
        connection.setRequestProperty("Content-Type", "application/json")
        connection.doOutput = true
        connection.outputStream.use { it.write(body.toString().toByteArray(StandardCharsets.UTF_8)) }
        val code = connection.responseCode
        if (code !in 200..299) {
            val error = connection.errorStream?.readBytes()?.toString(StandardCharsets.UTF_8)?.take(300)
            connection.disconnect()
            throw IllegalStateException("endpoint returned HTTP $code: $error")
        }
        val text = connection.inputStream.readBytes().toString(StandardCharsets.UTF_8)
        connection.disconnect()
        val choice = JSONObject(text).getJSONArray("choices").getJSONObject(0)
        val content = choice.getJSONObject("message").getString("content")
        // Never pass truncation off silently: mark it in the output itself.
        return if (choice.optString("finish_reason") == "length") {
            "$content\n\n--- TRUNCATED: the model hit the output token limit; regenerate with a higher limit. ---\n"
        } else {
            content
        }
    }

    private fun imageDataUrl(bitmap: Bitmap): String {
        val scaled = if (bitmap.width > MAX_WIDTH) {
            Bitmap.createScaledBitmap(bitmap, MAX_WIDTH, bitmap.height * MAX_WIDTH / bitmap.width, true)
        } else {
            bitmap
        }
        val bytes = ByteArrayOutputStream().also { scaled.compress(Bitmap.CompressFormat.JPEG, 70, it) }.toByteArray()
        if (scaled !== bitmap) scaled.recycle()
        return "data:image/jpeg;base64," + Base64.encodeToString(bytes, Base64.NO_WRAP)
    }

    private fun parse(responseText: String): VisionAnalysis {
        val content = JSONObject(responseText)
            .getJSONArray("choices").getJSONObject(0)
            .getJSONObject("message").getString("content")
        // The model is asked for JSON; tolerate prose around it.
        val start = content.indexOf('{')
        val end = content.lastIndexOf('}')
        if (start < 0 || end <= start) {
            return VisionAnalysis(model = model, visibleText = content.trim())
        }
        val parsed = JSONObject(content.substring(start, end + 1))
        return VisionAnalysis(
            harness = parsed.optString("harness").takeIf { it.isNotBlank() },
            harnessName = parsed.optString("harness_name").takeIf { it.isNotBlank() },
            summary = parsed.optString("summary").takeIf { it.isNotBlank() },
            visibleText = parsed.optString("visible_text").takeIf { it.isNotBlank() },
            elements = parsed.optJSONArray("elements")?.toStringList().orEmpty(),
            actions = parsed.optJSONArray("actions")?.toStringList().orEmpty(),
            thoughts = parsed.optString("thoughts").takeIf { it.isNotBlank() },
            model = model,
        )
    }

    private fun JSONArray.toStringList(): List<String> =
        (0 until length()).mapNotNull { i ->
            optString(i).takeIf { it.isNotBlank() }
        }

    companion object {
        private const val MAX_WIDTH = 1024

        private const val PLAINTEXT_ERROR =
            "The vision base URL must use https:// — a plaintext URL would send the API key in the clear"

        private const val PROMPT = """You are translating one screenshot from a screen recording of an AI coding/agent harness (an app or a website) into structured data, for later reconstruction of the agent session. Read the pixels fully. Answer with ONLY a JSON object, no prose, using these fields:
- "harness": the agentic AI product shown, as a lowercase id from this list if it matches: capy, claude-code, claude-web, cursor, copilot, chatgpt, gemini, manus, devin, windsurf, aider, codex, zed, jetbrains, vscode, termux. Otherwise null.
- "harness_name": the product's display name as shown, or null.
- "summary": one sentence on what this screen shows in the agent session.
- "visible_text": the complete text content visible on the screen, transcribed fully (chat text, code, commands, diffs, thinking/reasoning panels that are expanded). Keep code and commands verbatim. Use \n for line breaks.
- "elements": notable UI elements visible (buttons, tabs, panels, statuses), short strings.
- "actions": actions visibly taken or offered on this screen (e.g. "file edited", "run tests", "send message"), short strings.
- "thoughts": if an AI thinking/reasoning panel is expanded and readable, transcribe its content; otherwise null.
Transcribe only what is actually visible. If something is collapsed or cut off, leave it out."""
    }
}

/**
 * Reads and stores the vision settings in a file inside the app's private
 * storage. A file is used rather than SharedPreferences because the import
 * worker runs in its own process, where prefs are cached per process and
 * would otherwise be stale. The key is never logged or written to a bundle.
 */
data class VisionPrefs(
    val enabled: Boolean,
    val baseUrl: String,
    val model: String,
    val apiKey: String,
) {
    companion object {
        private const val FILE = "vision-settings.json"

        fun load(context: Context): VisionPrefs {
            val file = context.filesDir.resolve(FILE)
            if (!file.exists()) {
                // Migrate settings saved by the previous SharedPreferences
                // build so an upgrade never silently drops an API key.
                val legacy = context.getSharedPreferences("vision_settings", Context.MODE_PRIVATE)
                val migrated = VisionPrefs(
                    enabled = legacy.getBoolean("enabled", false),
                    baseUrl = legacy.getString("base_url", "").orEmpty().ifBlank { "https://api.openai.com/v1" },
                    model = legacy.getString("model", "").orEmpty().ifBlank { "gpt-4o-mini" },
                    apiKey = legacy.getString("api_key", "").orEmpty(),
                )
                if (migrated.apiKey.isNotBlank() || migrated.enabled) {
                    save(context, migrated)
                    legacy.edit().clear().apply()
                    return migrated
                }
                return defaults()
            }
            return try {
                val parsed = org.json.JSONObject(file.readText())
                VisionPrefs(
                    enabled = parsed.optBoolean("enabled", false),
                    baseUrl = parsed.optString("base_url", "https://api.openai.com/v1")
                        .ifBlank { "https://api.openai.com/v1" },
                    model = parsed.optString("model", "gpt-4o-mini").ifBlank { "gpt-4o-mini" },
                    apiKey = parsed.optString("api_key", ""),
                )
            } catch (_: Throwable) {
                defaults()
            }
        }

        fun save(context: Context, prefs: VisionPrefs) {
            val json = org.json.JSONObject()
                .put("enabled", prefs.enabled)
                .put("base_url", prefs.baseUrl)
                .put("model", prefs.model)
                .put("api_key", prefs.apiKey)
            context.filesDir.resolve(FILE).writeText(json.toString())
        }

        private fun defaults() = VisionPrefs(
            enabled = false,
            baseUrl = "https://api.openai.com/v1",
            model = "gpt-4o-mini",
            apiKey = "",
        )
    }
}

/** The last status line, shared between the UI and the import worker process. */
object StatusStore {
    private const val FILE = "last-status.txt"

    fun write(context: Context, text: String) {
        try {
            context.filesDir.resolve(FILE).writeText(text)
        } catch (_: Throwable) {
        }
    }

    fun read(context: Context): String? =
        try {
            context.filesDir.resolve(FILE).takeIf { it.exists() }?.readText()?.takeIf { it.isNotBlank() }
        } catch (_: Throwable) {
            null
        }
}

/** Serializes a vision analysis into the bundle's vision/ folder. */
object VisionCodec {
    fun toJson(analysis: VisionAnalysis): String = Json.encode(
        linkedMapOf(
            "harness" to analysis.harness,
            "harness_name" to analysis.harnessName,
            "summary" to analysis.summary,
            "visible_text" to analysis.visibleText,
            "elements" to analysis.elements,
            "actions" to analysis.actions,
            "thoughts" to analysis.thoughts,
            "model" to analysis.model,
            "error" to analysis.error,
        ),
    ) + "\n"

    fun fromJson(text: String): VisionAnalysis? = try {
        val parsed = JSONObject(text.trim())
        fun array(name: String): List<String> {
            val array = parsed.optJSONArray(name) ?: return emptyList()
            return (0 until array.length()).mapNotNull { array.optString(it).takeIf { v -> v.isNotBlank() } }
        }
        VisionAnalysis(
            harness = parsed.optString("harness").takeIf { it.isNotBlank() && it != "null" },
            harnessName = parsed.optString("harness_name").takeIf { it.isNotBlank() && it != "null" },
            summary = parsed.optString("summary").takeIf { it.isNotBlank() && it != "null" },
            visibleText = parsed.optString("visible_text").takeIf { it.isNotBlank() && it != "null" },
            elements = array("elements"),
            actions = array("actions"),
            thoughts = parsed.optString("thoughts").takeIf { it.isNotBlank() && it != "null" },
            model = parsed.optString("model").takeIf { it.isNotBlank() && it != "null" },
            error = parsed.optString("error").takeIf { it.isNotBlank() && it != "null" },
        )
    } catch (_: Throwable) {
        null
    }
}

/** Cross-process flag: is an import worker running right now? */
object ImportTracker {
    private const val FILE = "import-running.txt"

    fun setRunning(context: android.content.Context, running: Boolean) {
        try {
            context.filesDir.resolve(FILE).writeText(if (running) "1" else "0")
        } catch (_: Throwable) {
        }
    }

    fun isRunning(context: android.content.Context): Boolean =
        try {
            context.filesDir.resolve(FILE).takeIf { it.exists() }?.readText()?.trim() == "1"
        } catch (_: Throwable) {
            false
        }
}
