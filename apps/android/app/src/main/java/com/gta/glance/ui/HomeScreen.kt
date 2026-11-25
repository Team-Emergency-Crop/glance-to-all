package com.gta.glance.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp

@Composable
fun HomeScreen(
  onOpenSession: () -> Unit,
  onOpenDebug: () -> Unit,
  modifier: Modifier = Modifier,
) {
  Column(
    modifier = modifier.fillMaxSize().padding(24.dp),
    verticalArrangement = Arrangement.Center,
    horizontalAlignment = Alignment.CenterHorizontally,
  ) {
    Text("Glance To All", style = MaterialTheme.typography.headlineMedium)
    Text(
      "AI 도슨트",
      style = MaterialTheme.typography.bodyMedium,
      modifier = Modifier.padding(top = 4.dp, bottom = 32.dp),
    )
    Button(onClick = onOpenSession, modifier = Modifier.fillMaxWidth()) {
      Text("전시 세션")
    }
    OutlinedButton(
      onClick = onOpenDebug,
      modifier = Modifier.fillMaxWidth().padding(top = 12.dp),
    ) {
      Text("디버깅")
    }
  }
}

@Composable
fun PlaceholderScreen(
  title: String,
  onBack: () -> Unit,
  modifier: Modifier = Modifier,
) {
  Column(
    modifier = modifier.fillMaxSize().padding(24.dp),
    verticalArrangement = Arrangement.Center,
    horizontalAlignment = Alignment.CenterHorizontally,
  ) {
    Text(title, style = MaterialTheme.typography.headlineSmall)
    OutlinedButton(onClick = onBack, modifier = Modifier.padding(top = 24.dp)) {
      Text("뒤로")
    }
  }
}
