package dev.usemanusai.videosplitter.net

import kotlin.test.Test
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class EndpointPolicyTest {

    @Test
    fun `https endpoints are always allowed`() {
        assertFalse(EndpointPolicy.isPlaintextRemote("https://api.openai.com/v1"))
        assertFalse(EndpointPolicy.isPlaintextRemote("https://192.168.1.20:8765"))
    }

    @Test
    fun `plain http to this machine is allowed`() {
        assertFalse(EndpointPolicy.isPlaintextRemote("http://localhost:8080/v1"))
        assertFalse(EndpointPolicy.isPlaintextRemote("http://127.0.0.1:11434/v1"))
        assertFalse(EndpointPolicy.isPlaintextRemote("http://10.0.2.2:8080/v1"))
        assertFalse(EndpointPolicy.isPlaintextRemote("http://[::1]:8080/v1"))
        assertFalse(EndpointPolicy.isPlaintextRemote("  HTTP://LOCALHOST:1234  "))
        assertFalse(EndpointPolicy.isPlaintextRemote("http:localhost:8080/v1"))
        assertFalse(EndpointPolicy.isPlaintextRemote("http:/localhost:8080/v1"))
    }

    @Test
    fun `plain http to another host is refused`() {
        assertTrue(EndpointPolicy.isPlaintextRemote("http://api.example.com/v1"))
        assertTrue(EndpointPolicy.isPlaintextRemote("http://192.168.1.20:8765"))
        assertTrue(EndpointPolicy.isPlaintextRemote("http://localhost.evil.example/v1"))
    }

    @Test
    fun `a missing or single slash still counts as the same scheme`() {
        assertTrue(EndpointPolicy.isPlaintextRemote("http:api.example.com/v1"))
        assertTrue(EndpointPolicy.isPlaintextRemote("http:/api.example.com/v1"))
    }

    @Test
    fun `userinfo cannot name a local host while pointing elsewhere`() {
        assertTrue(EndpointPolicy.isPlaintextRemote("http://localhost:x@evil.example/v1"))
        assertTrue(EndpointPolicy.isPlaintextRemote("http://localhost@evil.example:80/v1"))
        assertTrue(EndpointPolicy.isPlaintextRemote("http://evil.example?@localhost/v1"))
        assertTrue(EndpointPolicy.isPlaintextRemote("http://evil.example#@localhost/v1"))
        assertTrue(EndpointPolicy.isPlaintextRemote("http://evil.example\\@localhost/v1"))
    }

    @Test
    fun `userinfo on a local host stays local`() {
        assertFalse(EndpointPolicy.isPlaintextRemote("http://user:pass@localhost:8080/v1"))
    }
}
