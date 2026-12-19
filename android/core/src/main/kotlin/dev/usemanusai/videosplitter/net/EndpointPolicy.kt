package dev.usemanusai.videosplitter.net

/**
 * Where this app refuses to send a credential.
 *
 * The app permits cleartext traffic because the user configures every
 * destination itself: the video-to-figma backend and direct media links speak
 * plain HTTP. Anything carrying an API key is different, so a plaintext
 * endpoint is only accepted when it stays on the machine.
 */
object EndpointPolicy {

    /** Hosts that mean "this machine", including the Android emulator's alias. */
    private val LOCAL_HOSTS = setOf("localhost", "127.0.0.1", "::1", "10.0.2.2")

    /** Where an authority can end, per the URL grammar OkHttp implements. */
    private val AUTHORITY_END = charArrayOf('/', '\\', '?', '#')

    /**
     * True when [baseUrl] is plain HTTP to somewhere other than this machine.
     *
     * Android's `HttpURLConnection` is OkHttp underneath, and OkHttp accepts any
     * `http:` prefix — `http:host`, `http:/host` and `http://host` all connect —
     * so the scheme test covers all three, leading slashes and backslashes are
     * stripped, and the authority ends at the first `/`, `\`, `?` or `#` before
     * userinfo is dropped up to the last `@`. A crafted
     * `http://evil.example\@localhost` must not read as localhost.
     */
    fun isPlaintextRemote(baseUrl: String): Boolean {
        val url = baseUrl.trim().lowercase()
        if (!url.startsWith("http:")) return false
        val rest = url.removePrefix("http:").trimStart('/', '\\')
        val end = rest.indexOfFirst { it in AUTHORITY_END }
        val authority = (if (end < 0) rest else rest.substring(0, end)).substringAfterLast('@')
        val host = if (authority.startsWith("[")) {
            authority.substringAfter('[').substringBefore(']')
        } else {
            authority.substringBefore(':')
        }
        return host !in LOCAL_HOSTS
    }
}
