package dev.usemanusai.videosplitter.figma

/**
 * A small, tolerant JSON reader.
 *
 * The app only ever reads two things: the video-to-figma backend's replies and
 * its own `manifest.json` files. Both are small, so a full parser dependency
 * would be weight without value — but the reader still has to survive a
 * backend that grows fields we do not know about, which is why it returns
 * plain maps and lists instead of a fixed schema.
 */
object MiniJson {

    /** Parses [text]; returns null when the text is not valid JSON. */
    fun parse(text: String): Any? = try {
        Reader(text).run {
            value().also { expectEnd() }
        }
    } catch (_: Throwable) {
        null
    }

    private class Reader(private val text: String) {
        private var at = 0

        fun value(): Any? {
            skipWhitespace()
            if (at >= text.length) throw IllegalStateException("unexpected end of JSON")
            return when (text[at]) {
                '{' -> obj()
                '[' -> array()
                '"' -> str()
                't' -> literal("true", true)
                'f' -> literal("false", false)
                'n' -> literal("null", null)
                else -> number()
            }
        }

        fun expectEnd() {
            skipWhitespace()
            if (at != text.length) throw IllegalStateException("trailing content")
        }

        private fun obj(): Map<String, Any?> {
            at++ // {
            val out = LinkedHashMap<String, Any?>()
            skipWhitespace()
            if (peek() == '}') {
                at++
                return out
            }
            while (true) {
                skipWhitespace()
                val key = str()
                skipWhitespace()
                if (peek() != ':') throw IllegalStateException("expected ':'")
                at++
                out[key] = value()
                skipWhitespace()
                when (peek()) {
                    ',' -> at++
                    '}' -> {
                        at++
                        return out
                    }
                    else -> throw IllegalStateException("expected ',' or '}'")
                }
            }
        }

        private fun array(): List<Any?> {
            at++ // [
            val out = ArrayList<Any?>()
            skipWhitespace()
            if (peek() == ']') {
                at++
                return out
            }
            while (true) {
                out += value()
                skipWhitespace()
                when (peek()) {
                    ',' -> at++
                    ']' -> {
                        at++
                        return out
                    }
                    else -> throw IllegalStateException("expected ',' or ']'")
                }
            }
        }

        private fun str(): String {
            if (peek() != '"') throw IllegalStateException("expected a string")
            at++
            val out = StringBuilder()
            while (true) {
                val c = text[at++]
                when (c) {
                    '"' -> return out.toString()
                    '\\' -> {
                        val esc = text[at++]
                        when (esc) {
                            '"', '\\', '/' -> out.append(esc)
                            'b' -> out.append('\b')
                            'f' -> out.append('\u000C')
                            'n' -> out.append('\n')
                            'r' -> out.append('\r')
                            't' -> out.append('\t')
                            'u' -> {
                                val code = text.substring(at, at + 4).toInt(16)
                                at += 4
                                out.append(code.toChar())
                            }
                            else -> throw IllegalStateException("bad escape")
                        }
                    }
                    else -> out.append(c)
                }
            }
        }

        private fun number(): Double {
            val start = at
            if (peek() == '-' || peek() == '+') at++
            while (at < text.length && text[at].let { it.isDigit() || it == '.' || it == 'e' || it == 'E' || it == '+' || it == '-' }) at++
            if (start == at) throw IllegalStateException("expected a number")
            return text.substring(start, at).toDouble()
        }

        private fun literal(word: String, result: Any?): Any? {
            if (!text.startsWith(word, at)) throw IllegalStateException("expected $word")
            at += word.length
            return result
        }

        private fun peek(): Char {
            if (at >= text.length) throw IllegalStateException("unexpected end of JSON")
            return text[at]
        }

        private fun skipWhitespace() {
            while (at < text.length && text[at].let { it == ' ' || it == '\t' || it == '\n' || it == '\r' }) at++
        }
    }
}

@Suppress("UNCHECKED_CAST")
fun Any?.asJsonMap(): Map<String, Any?>? = this as? Map<String, Any?>

fun Any?.asJsonList(): List<Any?>? = this as? List<Any?>

fun Any?.asJsonString(): String? = when (this) {
    is String -> this
    else -> null
}

fun Any?.asJsonLong(): Long? = when (this) {
    is Double -> if (isFinite()) toLong() else null
    is Int -> toLong()
    is Long -> this
    is String -> toDoubleOrNull()?.toLong()
    else -> null
}

fun Any?.asJsonInt(): Int? = asJsonLong()?.takeIf { it in Int.MIN_VALUE.toLong()..Int.MAX_VALUE.toLong() }?.toInt()

fun Any?.asJsonDouble(): Double? = when (this) {
    is Double -> if (isFinite()) this else null
    is Int -> toDouble()
    is Long -> toDouble()
    is String -> toDoubleOrNull()
    else -> null
}
