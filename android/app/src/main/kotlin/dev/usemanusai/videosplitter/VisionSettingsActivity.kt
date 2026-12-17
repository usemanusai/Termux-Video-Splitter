package dev.usemanusai.videosplitter

import android.os.Bundle
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity

class VisionSettingsActivity : AppCompatActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_vision_settings)
        val enabled = findViewById<CheckBox>(R.id.enabled)
        val baseUrl = findViewById<EditText>(R.id.base_url)
        val model = findViewById<EditText>(R.id.model)
        val apiKey = findViewById<EditText>(R.id.api_key)

        val loaded = VisionPrefs.load(this)
        enabled.isChecked = loaded.enabled
        baseUrl.setText(loaded.baseUrl)
        model.setText(loaded.model)
        apiKey.setText(loaded.apiKey)

        findViewById<Button>(R.id.save).setOnClickListener {
            VisionPrefs.save(
                this,
                VisionPrefs(
                    enabled = enabled.isChecked,
                    baseUrl = baseUrl.text.toString().trim().ifBlank { "https://api.openai.com/v1" },
                    model = model.text.toString().trim().ifBlank { "gpt-4o-mini" },
                    apiKey = apiKey.text.toString().trim(),
                ),
            )
            Toast.makeText(this, "Vision settings saved", Toast.LENGTH_SHORT).show()
            finish()
        }
    }
}
