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

    /**
     * True when [baseUrl] is plain HTTP to somewhere other than this machine.
     *
     * The authority is read the way a URL parser reads it: cut at the first
     * `/`, `?` or `#`, drop userinfo up to the last `@` (a crafted
     * `http://localhost:x@evil.example` must not pass as localhost), then take
     * the port or the bracketed IPv6 host off the end.
     */
    fun isPlaintextRemote(baseUrl: String): Boolean {
        val url = baseUrl.trim().lowercase()
        if (!url.startsWith("http://")) return false
        val authority = url.removePrefix("http://")
            .substringBefore('/')
            .substringBefore('?')
            .substringBefore('#')
            .substringAfterLast('@')
        val host = if (authority.startsWith("[")) {
            authority.substringAfter('[').substringBefore(']')
        } else {
            authority.substringBefore(':')
        }
        return host !in LOCAL_HOSTS
    }
}
