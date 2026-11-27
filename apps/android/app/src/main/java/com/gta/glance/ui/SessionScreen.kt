package com.gta.glance.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Surface
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.sp
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.size
import android.Manifest
import android.content.pm.PackageManager
import android.util.Log
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.DisposableEffect
import androidx.compose.ui.platform.LocalContext
import androidx.core.content.ContextCompat
import com.gta.glance.device.SmartphoneAdapter
import com.gta.glance.device.DeviceListener
import com.gta.glance.device.PcmFormat
import java.util.concurrent.atomic.AtomicLong
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner


data class ChatMessage(val fromUser: Boolean, val text: String, val time: String)

private enum class MicState { IDLE, PERMISSION, STARTING, RUNNING, STOPPING, BLOCKED }

@Composable
fun SessionScreen(onBack: () -> Unit, modifier: Modifier = Modifier) {
  var micState by remember { mutableStateOf(MicState.IDLE) }
  var micMessage by remember { mutableStateOf<String?>(null) }
  var deviceMessage by remember { mutableStateOf<String?>(null) }
  var currentAttempt by remember { mutableStateOf<Long?>(null) }
  val nextAttempt = remember { AtomicLong() }
  val context = LocalContext.current
  val adapter = remember { SmartphoneAdapter() }

  // 임시 확인용: 프레임이 들어오는지 1초에 한 번 로그로 확인
  val startMicWithLog = {
    val id = nextAttempt.incrementAndGet()
    currentAttempt = id
    micState = MicState.STARTING
    micMessage = null
    deviceMessage = null
    var bytes = 0L
    var nextLog = 32000L
    val accepted = adapter.startMic(id) { frame ->
      bytes += frame.size
      if (bytes >= nextLog) {
        Log.d("MicTest", "attempt=$id, bytes=$bytes, lastBytes=${frame.size}")
        nextLog = bytes + 32000
      }
    }
    if (accepted) {
      adapter.playAudio(testTone(), 24000)
    } else {
      currentAttempt = null
      micState = MicState.BLOCKED
      micMessage = "마이크를 시작할 수 없습니다. 이전 입력의 정리 상태를 확인해 주세요."
    }
  }

  val permissionLauncher = rememberLauncherForActivityResult(
    ActivityResultContracts.RequestPermission()
  ) { granted ->
    if (granted) {
      startMicWithLog()
    } else {
      micState = MicState.IDLE
      micMessage = "음성 질문을 위해 마이크 권한이 필요합니다. 다시 시작하거나 앱 설정에서 권한을 허용해 주세요."
      Log.w("MicTest", "마이크 권한 거부됨")
    }
  }

  DisposableEffect(adapter) {
    var attached = true
    adapter.listener = object : DeviceListener {
      override fun onError(message: String) {
        context.mainExecutor.execute {
          if (attached) deviceMessage = message
        }
      }
      override fun onMicStarted(attemptId: Long, format: PcmFormat) {
        context.mainExecutor.execute {
          if (attached && currentAttempt == attemptId && micState == MicState.STARTING) {
            micState = MicState.RUNNING
          }
        }
      }
      override fun onMicError(attemptId: Long, error: Exception) {
        context.mainExecutor.execute {
          if (attached && currentAttempt == attemptId) {
            micState = MicState.STOPPING
            micMessage = "마이크 오류: ${error.message ?: error.javaClass.simpleName}"
          }
        }
      }
      override fun onMicStopped(attemptId: Long, cleanupError: Exception?) {
        context.mainExecutor.execute {
          if (attached && currentAttempt == attemptId) {
            currentAttempt = null
            micState = if (cleanupError == null) MicState.IDLE else MicState.BLOCKED
            if (cleanupError != null) micMessage = "마이크 정리에 실패해 재시작을 중단했습니다."
          }
        }
      }
    }
    onDispose {
      attached = false
      adapter.listener = null
      adapter.release()
    }
  }
  // 앱이 백그라운드로 가면 마이크와 재생 정리
  val lifecycleOwner = LocalLifecycleOwner.current
  DisposableEffect(lifecycleOwner, adapter) {
    val observer = LifecycleEventObserver { _, event ->
      if (event == Lifecycle.Event.ON_STOP) {
        currentAttempt?.let { id ->
          micState = MicState.STOPPING
          adapter.stopMic(id)
        }
        adapter.stopPlayback()
      }
    }
    lifecycleOwner.lifecycle.addObserver(observer)
    onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
  }

  val messages = remember {
    listOf(
      ChatMessage(false, "이 작품은 ...의 대표작입니다. 먼저 전체 구도를 보시면 좋아요.", "오후 11:29"),
      ChatMessage(true, "이 작품은 누가 그렸어요?", "오후 11:35"),
      ChatMessage(false, "(답변 예시) 이 작품은 ...이 그린 작품입니다.", "오후 11:35"),
      ChatMessage(true, "언제 그려졌나요?", "오후 11:36"),
    )
  }

  Column(
    modifier = modifier
      .fillMaxSize()
      .padding(16.dp),
    verticalArrangement = Arrangement.spacedBy(12.dp),
  ) {
    // 위쪽: 작품 요약
    Card(
      modifier = Modifier.fillMaxWidth(),
      colors = CardDefaults.cardColors(
        containerColor = Color(0xFFF5F5F5),
        contentColor = Color.Black
      )
    ) {
      Column(
        modifier = Modifier.padding(20.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp)
      ) {
        Row(
          horizontalArrangement = Arrangement.spacedBy(16.dp),
          verticalAlignment = Alignment.CenterVertically
        ) {
          Surface(
            modifier = Modifier.size(96.dp),
            shape = RoundedCornerShape(16.dp),
            color = Color(0xFFE0E0E0)
          ) {
            Box(contentAlignment = Alignment.Center) {
              Text("사진", color = Color(0xFF757575), fontSize = 12.sp)
            }
          }
          Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text("작품명: (인식 전)", style = MaterialTheme.typography.titleMedium)
            Text("작가: -", color = Color(0xFF616161))
          }
        }
        Text(
          "(요약 예시) 작품에 대한 간략한 설명이 여기에 들어갑니다. 시대 배경과 특징을 두세 줄로 보여 줍니다.",
          style = MaterialTheme.typography.bodyMedium
        )
      }
    }
    // 가운데: 대화 기록
    Text("대화 기록", style = MaterialTheme.typography.titleSmall)
    LazyColumn(
      modifier = Modifier
        .fillMaxWidth()
        .weight(1f),
      verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
      items(messages) { msg -> MessageBubble(msg) }
    }

    // 아래쪽: 시작/종료, 뒤로
    deviceMessage?.let { Text(it, color = MaterialTheme.colorScheme.error) }
    micMessage?.let { message ->
      Text(
        message,
        color = MaterialTheme.colorScheme.error,
      )
    }
    Row(
      modifier = Modifier.fillMaxWidth(),
      horizontalArrangement = Arrangement.spacedBy(8.dp),
      verticalAlignment = Alignment.CenterVertically,
    ) {
      Button(
        onClick = {
          val id = currentAttempt
          if (id != null) {
            micState = MicState.STOPPING
            adapter.stopMic(id)
            adapter.stopPlayback()
          } else if (
            ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
          ) {
            startMicWithLog()
          } else {
            micState = MicState.PERMISSION
            permissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
          }
        },
        modifier = Modifier.weight(1f),
        enabled = micState in listOf(MicState.IDLE, MicState.STARTING, MicState.RUNNING),
      ) {
        Text(when (micState) {
          MicState.IDLE -> "세션 시작"
          MicState.PERMISSION -> "권한 확인 중"
          MicState.STARTING -> "시작 취소"
          MicState.RUNNING -> "세션 종료"
          MicState.STOPPING -> "종료 중"
          MicState.BLOCKED -> "마이크 사용 불가"
        })
      }
      OutlinedButton(onClick = onBack) { Text("뒤로") }
    }
  }
}

@Composable
private fun MessageBubble(msg: ChatMessage) {
  Row(
    modifier = Modifier.fillMaxWidth(),
    horizontalArrangement = if (msg.fromUser) Arrangement.End else Arrangement.Start,
    verticalAlignment = Alignment.Bottom,
  ) {
    if (msg.fromUser) {
      Text(msg.time, color = Color(0xFF9E9E9E), fontSize = 12.sp)
      Spacer(Modifier.width(6.dp))
    }
    Surface(
      shape = RoundedCornerShape(24.dp),
      color = if (msg.fromUser) Color(0xFFEAEAEA) else Color.White,
      border = if (msg.fromUser) null else BorderStroke(1.dp, Color(0xFFE0E0E0)),
      modifier = Modifier.widthIn(max = 260.dp),
    ) {
      Text(
        msg.text,
        color = Color.Black,
        fontSize = 16.sp,
        modifier = Modifier.padding(horizontal = 18.dp, vertical = 14.dp),
      )
    }
    if (!msg.fromUser) {
      Spacer(Modifier.width(6.dp))
      Text(msg.time, color = Color(0xFF9E9E9E), fontSize = 12.sp)
    }
  }
}

/** 임시 확인용: 440Hz 신호음 PCM16 */
private fun testTone(rate: Int = 24000, seconds: Double = 1.0): ByteArray {
  val n = (rate * seconds).toInt()
  val out = ByteArray(n * 2)
  for (i in 0 until n) {
    val s = (Math.sin(2 * Math.PI * 440.0 * i / rate) * 0.3 * Short.MAX_VALUE).toInt()
    out[2 * i] = (s and 0xFF).toByte()
    out[2 * i + 1] = ((s shr 8) and 0xFF).toByte()
  }
  return out
}
