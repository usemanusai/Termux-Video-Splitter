package dev.usemanusai.videosplitter.figma

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import kotlin.test.assertTrue

class MiniJsonTest {

    @Test
    fun `reads nested objects, arrays and scalars`() {
        val parsed = MiniJson.parse(
            """{"a": 1, "b": [true, false, null], "c": {"d": "e\u00e9"}, "f": -2.5, "g": "x\"y"}""",
        ).asJsonMap()
        requireNotNull(parsed)
        assertEquals(1, parsed["a"].asJsonInt())
        assertEquals(listOf(true, false, null), parsed["b"].asJsonList())
        assertEquals("eé", (parsed["c"].asJsonMap())?.get("d").asJsonString())
        assertEquals(-2.5, parsed["f"].asJsonDouble())
        assertEquals("x\"y", parsed["g"].asJsonString())
    }

    @Test
    fun `empty containers parse`() {
        assertEquals(emptyMap<String, Any?>(), MiniJson.parse("{}").asJsonMap())
        assertEquals(emptyList<Any?>(), MiniJson.parse("[]").asJsonList())
    }

    @Test
    fun `malformed json parses to null instead of throwing`() {
        assertNull(MiniJson.parse("{not json"))
        assertNull(MiniJson.parse(""))
        assertNull(MiniJson.parse("{\"a\": 1} trailing"))
    }

    @Test
    fun `numeric strings are accepted where a number is expected`() {
        val parsed = MiniJson.parse("""{"duration": "12.5"}""").asJsonMap()
        assertEquals(12_500L, (parsed?.get("duration").asJsonDouble()?.times(1000))?.toLong())
        assertEquals(12L, parsed?.get("duration").asJsonLong())
    }

    @Test
    fun `lists survive an unknown field type`() {
        val parsed = MiniJson.parse("""{"files": [{"u": "http://a/1.jpg"}, "http://a/2.jpg"]}""").asJsonMap()
        assertEquals(2, parsed?.get("files").asJsonList()?.size)
        assertTrue(MiniJson.parse("""{"x": 1}""").asJsonMap()?.get("missing") == null)
    }
}
