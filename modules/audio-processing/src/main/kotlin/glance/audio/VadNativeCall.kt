package glance.audio

/** Keep native loading/ABI failures on the adapter's existing Exception cleanup path. */
internal inline fun <T> vadNativeCall(operation: () -> T): T = try {
    operation()
} catch (error: LinkageError) {
    throw IllegalStateException("VAD native runtime is unavailable or incompatible", error)
}

internal fun closeVadResources(vararg resources: AutoCloseable): Exception? {
    var failure: Exception? = null
    for (resource in resources) {
        try { vadNativeCall { resource.close() } }
        catch (error: Exception) {
            if (failure == null) failure = error else failure.addSuppressed(error)
        }
    }
    return failure
}
