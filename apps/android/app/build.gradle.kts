import java.security.MessageDigest

plugins {
  alias(libs.plugins.android.application)
  alias(libs.plugins.kotlin.compose)
}

abstract class CopySileroModel : DefaultTask() {
  @get:InputFiles
  abstract val model: ConfigurableFileCollection

  @get:Input
  abstract val expectedSha256: Property<String>

  @get:OutputDirectory
  abstract val outputDir: DirectoryProperty

  @TaskAction
  fun copyModel() {
    val file = model.singleFile
    if (!file.isFile) {
      throw GradleException(
        "VAD 모델 파일이 없습니다: $file\napps/web에서 'npm ci'를 실행한 뒤 다시 빌드해 주세요."
      )
    }
    val actual = MessageDigest.getInstance("SHA-256")
      .digest(file.readBytes())
      .joinToString("") { "%02x".format(it) }
    if (actual != expectedSha256.get()) {
      throw GradleException(
        "VAD 모델 해시가 다릅니다.\n기대: ${expectedSha256.get()}\n실제: $actual"
      )
    }
    val out = outputDir.get().asFile
    out.mkdirs()
    file.copyTo(File(out, "silero_vad_v5.onnx"), overwrite = true)
  }
}

val copySileroModel = tasks.register<CopySileroModel>("copySileroModel") {
  model.from(rootProject.file("../web/node_modules/@ricky0123/vad-web/dist/silero_vad_v5.onnx"))
  expectedSha256.set("2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f")
  outputDir.set(layout.buildDirectory.dir("generated/sileroAssets"))
}

androidComponents {
  onVariants { variant ->
    variant.sources.assets?.addGeneratedSourceDirectory(copySileroModel, CopySileroModel::outputDir)
  }
}

android {
  namespace = "com.gta.glance"
  compileSdk {
    version = release(37)
  }

  defaultConfig {
    applicationId = "com.gta.glance"
    minSdk = 31
    targetSdk = 37
    versionCode = 1
    versionName = "1.0"

    testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
  }

  buildTypes {
    release {
      optimization {
        enable = true
        packageScope = setOf("androidx.**", "kotlin.**", "kotlinx.**")
      }
    }
  }
  compileOptions {
    sourceCompatibility = JavaVersion.VERSION_11
    targetCompatibility = JavaVersion.VERSION_11
  }
  buildFeatures {
    compose = true
  }
}

dependencies {
  implementation(platform(libs.androidx.compose.bom))
  implementation(libs.androidx.activity.compose)
  implementation(libs.androidx.compose.material3)
  implementation(libs.androidx.compose.ui)
  implementation(libs.androidx.compose.ui.graphics)
  implementation(libs.androidx.compose.ui.tooling.preview)
  implementation(libs.androidx.core.ktx)
  implementation(libs.androidx.lifecycle.runtime.ktx)

  implementation("com.squareup.okhttp3:okhttp:4.12.0")
  testImplementation("org.json:json:20240303")

  implementation("glance:audio-processing")
  implementation("com.microsoft.onnxruntime:onnxruntime-android:1.22.0")

  testImplementation(libs.junit)
  androidTestImplementation(platform(libs.androidx.compose.bom))
  androidTestImplementation(libs.androidx.compose.ui.test.junit4)
  androidTestImplementation(libs.androidx.espresso.core)
  androidTestImplementation(libs.androidx.junit)
  debugImplementation(libs.androidx.compose.ui.test.manifest)
  debugImplementation(libs.androidx.compose.ui.tooling)
}
