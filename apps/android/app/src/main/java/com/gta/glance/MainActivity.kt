package com.gta.glance

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Scaffold
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import com.gta.glance.ui.HomeScreen
import com.gta.glance.ui.PlaceholderScreen
import com.gta.glance.ui.theme.GlanceToAllTheme

enum class Screen { Home, Session, Debug }

class MainActivity : ComponentActivity() {
  override fun onCreate(savedInstanceState: Bundle?) {
    super.onCreate(savedInstanceState)
    enableEdgeToEdge()
    setContent {
      GlanceToAllTheme {
        var screen by rememberSaveable { mutableStateOf(Screen.Home) }
        Scaffold(modifier = Modifier.fillMaxSize()) { innerPadding ->
          val padding = Modifier.padding(innerPadding)
          when (screen) {
            Screen.Home -> HomeScreen(
              onOpenSession = { screen = Screen.Session },
              onOpenDebug = { screen = Screen.Debug },
              modifier = padding,
            )
            Screen.Session -> PlaceholderScreen(
              title = "전시 세션 (준비 중)",
              onBack = { screen = Screen.Home },
              modifier = padding,
            )
            Screen.Debug -> PlaceholderScreen(
              title = "디버깅 (준비 중)",
              onBack = { screen = Screen.Home },
              modifier = padding,
            )
          }
        }
      }
    }
  }
}
