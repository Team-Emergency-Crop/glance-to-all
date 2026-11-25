import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    kotlin("jvm") version "2.1.21"
}

repositories { mavenCentral() }

kotlin { compilerOptions { jvmTarget.set(JvmTarget.JVM_1_8) } }
java {
    sourceCompatibility = JavaVersion.VERSION_1_8
    targetCompatibility = JavaVersion.VERSION_1_8
}

dependencies {
    // Desktop natives must not reach an Android app; the app adds onnxruntime-android of the same version.
    compileOnly("com.microsoft.onnxruntime:onnxruntime:1.22.0")
    testImplementation("com.microsoft.onnxruntime:onnxruntime:1.22.0")
    testImplementation(kotlin("test-junit"))
}

dependencyLocking { lockAllConfigurations() }

tasks.test { exclude("**/SileroIntegrationTest.class") }

tasks.register<Test>("sileroTest") {
    description = "Compare native Silero V5 inference with an exported Web reference."
    testClassesDirs = sourceSets.test.get().output.classesDirs
    classpath = sourceSets.test.get().runtimeClasspath
    include("**/SileroIntegrationTest.class")
    val model = providers.gradleProperty("sileroModel")
    val reference = providers.gradleProperty("vadReference")
    inputs.files(model, reference).optional()
    doFirst {
        require(model.isPresent && reference.isPresent) { "Supply -PsileroModel=<onnx> -PvadReference=<reference directory>" }
        systemProperty("sileroModel", model.get())
        systemProperty("vadReference", reference.get())
    }
}
