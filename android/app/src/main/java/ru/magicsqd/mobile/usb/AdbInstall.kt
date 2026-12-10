package ru.magicsqd.mobile.usb

import java.io.ByteArrayOutputStream
import java.io.File
import java.io.InputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder

// НАЙДЕНО ДИАГНОСТИКОЙ: WRTE больше нашего же заявленного в CNXN maxdata=4096
// (см. performCnxnHandshake — arg1=0x1000) виснет без ответа (проверено: 77 байт
// и 3000 байт проходят мгновенно, 10000 и 16384+ виснут на таймауте). Похоже,
// adbd на этом устройстве трактует наш заявленный maxdata буквально и не читает
// больше, чем мы сами объявили способны принять. 3500 — с запасом под 4096 с
// учётом оверхеда заголовков SEND/DATA/DONE, которые могут попасть в один WRTE.
private const val MAX_CHUNK = 3500

// POSIX-кавычки для пути внутри shell-строки, отправляемой на устройство
// (см. installApkViaDexShell) — без них APK с пробелом в имени (реальный
// случай на Geely N161/OneOS: "Back Button - Anywhere_2.0.7_APKPure.apk")
// ломает вызов app_process: shell устройства режет строку по пробелам ДО
// того, как MonjiShellInstaller успевает увидеть путь целиком
// (java.lang.IllegalArgumentException: APK not found: /data/local/tmp/Back).
// Аналог Python shlex.quote() — тот же класс бага и то же исправление в
// desktop-версии, см. app/install_context.py.
private fun posixShellQuote(value: String): String =
    "'" + value.replace("'", "'\\''") + "'"

sealed class AdbInstallResult {
    data class Success(val pmOutput: String) : AdbInstallResult()
    data class Failed(val reason: String) : AdbInstallResult()
}

/** Вывод установщика содержит «Success» отдельной строкой (а не «Failure ... Success»). */
internal fun helperReportedSuccess(text: String): Boolean =
    text.lineSequence().any { it.trim() == "Success" }

/** Geely DS11-S1 / pikes_p177 (№17928, 24.11.2026): прошивка отклоняет pm install без флага --user
 *  («java.lang.IllegalArgumentException: geely install must have --user, for example ... --user current»). */
internal fun needsUserFlag(text: String): Boolean =
    "must have --user" in text.lowercase()

sealed class AdbPushResult {
    object Success : AdbPushResult()
    data class Failed(val reason: String) : AdbPushResult()
}

/**
 * sync-pull (RECV) файла с устройства в dest — обратное syncPush, тот же под-протокол SYNC поверх потока "sync:"
 * (RECV + len32(path) + path, затем DATA/len/данные несколько раз, DONE в конце или FAIL с сообщением; формат из
 * system/core/adb/SYNC.TXT). Данные пишутся в файл кусками по мере прихода — в памяти одновременно не больше одного
 * WRTE (APK бывают по сотне мегабайт). Нужно кнопке «работа в движении»: снять установленный APK, пометить и
 * поставить заново (см. MotionOptimize.kt). На Android до этого pull не было — только push.
 *
 * Ход — строкой на каждый мегабайт, как у push (expectedSize — размер с магнитолы, если известен), и остановка
 * кнопкой: лог №8317 — Spotify снимался по Wi-Fi 4 минуты молча, техник решил, что программа зависла.
 */
fun syncPull(
    transport: AdbTransport,
    remotePath: String,
    dest: File,
    log: (String) -> Unit,
    expectedSize: Long = -1,
    cancelled: () -> Boolean = { false },
): AdbPullResult {
    val syncService = "sync:".toByteArray(Charsets.UTF_8) + byteArrayOf(0)
    val localId = newLocalStreamId()
    if (!sendMessage(transport, AdbProtocol.A_OPEN, localId, 0, syncService)) {
        return AdbPullResult.Failed("Не удалось отправить OPEN для sync:")
    }
    val (openResp, _) = readMessageForStream(transport, localId, log)
    if (openResp.command != AdbProtocol.A_OKAY) {
        return AdbPullResult.Failed("sync: не открылся (0x${openResp.command.toUInt().toString(16)})")
    }
    val remoteId = openResp.arg0
    var streamClosed = false
    log("sync-поток открыт (remoteId=$remoteId), снимаю $remotePath" + (if (expectedSize > 0) " ($expectedSize байт)" else "") + "...")
    return try {
        val pathBytes = remotePath.toByteArray(Charsets.UTF_8)
        val recv = ByteBuffer.allocate(8 + pathBytes.size).order(ByteOrder.LITTLE_ENDIAN)
        recv.put("RECV".toByteArray(Charsets.US_ASCII)).putInt(pathBytes.size).put(pathBytes)
        if (!sendMessage(transport, AdbProtocol.A_WRTE, localId, remoteId, recv.array(), 20000)) {
            return AdbPullResult.Failed("Не удалось отправить RECV")
        }
        val (recvAck, _) = readMessageForStream(transport, localId, log)
        if (recvAck.command != AdbProtocol.A_OKAY) return AdbPullResult.Failed("RECV не подтверждён")
        dest.parentFile?.mkdirs()
        dest.outputStream().buffered(1 shl 16).use out@{ out ->
            val parser = SyncRecvParser(out)
            val totalMb = if (expectedSize > 0) expectedSize / (1024 * 1024) else -1L
            var lastLoggedMb = -1L
            while (true) {
                val (msg, payload) = readMessageForStream(transport, localId, log, 20000)
                if (msg.command == AdbProtocol.A_CLSE) { streamClosed = true; return@out AdbPullResult.Failed("Устройство закрыло поток раньше конца файла") }
                if (msg.command != AdbProtocol.A_WRTE) return@out AdbPullResult.Failed("Неожиданный ответ sync (0x${msg.command.toUInt().toString(16)})")
                // Остановка — до OKAY: следующий кусок устройство шлёт только после него, в пути ничего не остаётся.
                if (cancelled()) return@out AdbPullResult.Failed(PULL_CANCELLED)
                sendMessage(transport, AdbProtocol.A_OKAY, localId, remoteId, ByteArray(0))
                when (val status = parser.feed(payload)) {
                    is SyncRecvParser.Status.More -> {}
                    is SyncRecvParser.Status.Done -> return@out AdbPullResult.Success(status.bytes)
                    is SyncRecvParser.Status.Fail -> return@out AdbPullResult.Failed(status.reason)
                }
                val mb = parser.total / (1024 * 1024)
                if (mb != lastLoggedMb) {
                    log(if (totalMb >= 0) "...снято ${mb}MB/${totalMb}MB" else "...снято ${mb}MB")
                    lastLoggedMb = mb
                }
            }
            @Suppress("UNREACHABLE_CODE")
            AdbPullResult.Failed("поток кончился без DONE")
        }
    } finally {
        if (!streamClosed) {
            try { sendMessage(transport, AdbProtocol.A_CLSE, localId, remoteId, ByteArray(0)) }
            catch (_: Exception) { /* сохраняем исходную ошибку */ }
        }
    }
}

/**
 * Что заливать на устройство. Файл с диска читается кусками прямо во время передачи — в памяти
 * одновременно не больше одного DATA-пакета, и размер файла роли не играет (APK бывают по 500 МБ
 * и больше). Раньше APK читался в память целиком (readBytes) — и на 166-мегабайтном MonjaroMOD
 * программа падала с OutOfMemoryError при лимите памяти приложения 256 МБ (логи #449, #660).
 * Массив — для небольших вещей (хелперы установки).
 */
class PushSource private constructor(val size: Long, private val opener: () -> InputStream) {
    fun open(): InputStream = opener()

    companion object {
        fun of(file: File): PushSource = PushSource(file.length()) { file.inputStream().buffered(1 shl 16) }
        fun of(bytes: ByteArray): PushSource = PushSource(bytes.size.toLong()) { bytes.inputStream() }
    }
}

/** Читает до buffer.size байт — меньше только в конце данных: DATA-пакеты того же размера, что и раньше. */
private fun readChunk(input: InputStream, buffer: ByteArray): Int {
    var filled = 0
    while (filled < buffer.size) {
        val n = input.read(buffer, filled, buffer.size - filled)
        if (n < 0) break
        filled += n
    }
    return filled
}

/**
 * sync-push произвольных байт в remotePath (протокол SYNC: SEND, затем DATA
 * несколько раз, DONE, OKAY-или-FAIL — отдельный под-протокол поверх уже
 * открытого ADB-потока "sync:", НЕ то же самое, что shell). Общая часть
 * installApkOverAdb (там же за ней ещё и `pm install`) и голого #push —
 * вынесена отдельно, т.к. оба нужны интерпретатору _wizard_spec.json
 * (см. InstallEngine.kt). Формат SYNC взят из публичной спецификации AOSP
 * (system/core/adb/SYNC.TXT).
 */
fun syncPushBytes(
    transport: AdbTransport,
    bytes: ByteArray,
    remotePath: String,
    log: (String) -> Unit,
): AdbPushResult = syncPush(transport, PushSource.of(bytes), remotePath, log)

fun syncPush(
    transport: AdbTransport,
    source: PushSource,
    remotePath: String,
    log: (String) -> Unit,
): AdbPushResult {
    // Null-терминатор ОБЯЗАТЕЛЕН (в отличие от shell:, где мы обходились без него) —
    // "sync:" без \0 у некоторых adbd теряет последний байт при разборе как C-строки
    // и перестаёт совпадать с "sync:", falling through в отказ (см. эталонную
    // реализацию adb_shell._open: destination + b'\0').
    val syncService = "sync:".toByteArray(Charsets.UTF_8) + byteArrayOf(0)
    val localId = newLocalStreamId()
    if (!sendMessage(transport, AdbProtocol.A_OPEN, localId, 0, syncService)) {
        return AdbPushResult.Failed("Не удалось отправить OPEN для sync:")
    }
    val (openResp, _) = readMessageForStream(transport, localId, log)
    if (openResp.command != AdbProtocol.A_OKAY) {
        return AdbPushResult.Failed("sync: не открылся (0x${openResp.command.toUInt().toString(16)})")
    }
    val remoteId = openResp.arg0
    var streamClosed = false
    try {
    log("sync-поток открыт (remoteId=$remoteId), пушу $remotePath (${source.size} байт)...")

    val SYNC_WRITE_TIMEOUT_MS = 20000

    fun syncWrite(chunkBytes: ByteArray): Boolean {
        AdbInstallProgress.checkCancelled()
        if (!sendMessage(transport, AdbProtocol.A_WRTE, localId, remoteId, chunkBytes, SYNC_WRITE_TIMEOUT_MS)) return false
        val (ack, _) = readMessageForStream(transport, localId, log, SYNC_WRITE_TIMEOUT_MS)
        return ack.command == AdbProtocol.A_OKAY
    }

    // КЛЮЧЕВОЙ ФИКС: диагностика показала, что виснет именно голый SEND,
    // отправленный ОДИН, в ожидании ack, ПЕРЕД первым DATA. Эталонная реализация
    // (adb_shell._filesync_send) так не делает — она БУФЕРИЗУЕТ SEND-заголовок и
    // последующие DATA-чанки ВМЕСТЕ и шлёт одним WRTE, флашя только когда буфер
    // заполнится. Похоже, редко используемый classic-путь на этом adbd не готов
    // к тому, что SEND придёт "голым", без сразу следующих за ним данных.
    val pending = ByteArrayOutputStream()
    var pendingPayloadBytes = 0
    fun flushPending(): Boolean {
        if (pending.size() == 0) return true
        val ok = syncWrite(pending.toByteArray())
        if (ok) AdbInstallProgress.acknowledge(pendingPayloadBytes)
        pending.reset()
        pendingPayloadBytes = 0
        return ok
    }
    fun appendSyncPacket(chunkBytes: ByteArray): Boolean {
        pending.write(chunkBytes)
        if (pending.size() >= MAX_CHUNK) return flushPending()
        return true
    }

    // --- "SEND" + len32(path,mode) + "path,mode" (mode=33204=0100644, обычный файл rw-r--r--) ---
    val header = "$remotePath,33204"
    val sendReq = ByteBuffer.allocate(8 + header.length).order(ByteOrder.LITTLE_ENDIAN)
    sendReq.put("SEND".toByteArray(Charsets.US_ASCII)).putInt(header.length).put(header.toByteArray(Charsets.US_ASCII))
    if (!appendSyncPacket(sendReq.array())) return AdbPushResult.Failed("Не подтверждён SEND-заголовок")

    var offset = 0L
    var lastLoggedMb = -1L
    val totalMb = source.size / (1024 * 1024)
    val buffer = ByteArray(MAX_CHUNK)
    source.open().use { input ->
        while (true) {
            AdbInstallProgress.checkCancelled()
            val chunkLen = readChunk(input, buffer)
            if (chunkLen <= 0) break
            val chunk = ByteBuffer.allocate(8 + chunkLen).order(ByteOrder.LITTLE_ENDIAN)
            chunk.put("DATA".toByteArray(Charsets.US_ASCII)).putInt(chunkLen).put(buffer, 0, chunkLen)
            pendingPayloadBytes += chunkLen
            if (!appendSyncPacket(chunk.array())) return AdbPushResult.Failed("Обрыв передачи данных на offset=$offset/${source.size}")
            offset += chunkLen
            val mb = offset / (1024 * 1024)
            if (mb != lastLoggedMb) { // логируем прогресс раз в мегабайт — с 16КБ-чанками их сотни
                log("...передано ${mb}MB/${totalMb}MB")
                lastLoggedMb = mb
            }
        }
    }
    if (offset != source.size) {
        return AdbPushResult.Failed("Прочитано $offset из ${source.size} байт — файл изменился или повреждён во время передачи")
    }
    log("Данные переданы (${source.size} байт), финализирую (DONE) — ЕЩЁ НЕ КОНЕЦ, не отключай провод...")

    val mtime = (System.currentTimeMillis() / 1000).toInt()
    val doneReq = ByteBuffer.allocate(8).order(ByteOrder.LITTLE_ENDIAN)
    doneReq.put("DONE".toByteArray(Charsets.US_ASCII)).putInt(mtime)
    pending.write(doneReq.array())
    if (!flushPending()) return AdbPushResult.Failed("Не подтверждён DONE")
    log("DONE подтверждён устройством.")

    val (statusMsg, statusPayload) = readMessageForStream(transport, localId, log)
    if (statusMsg.command != AdbProtocol.A_WRTE || statusPayload.size < 4) {
        return AdbPushResult.Failed("Не пришёл статус SYNC после DONE (0x${statusMsg.command.toUInt().toString(16)})")
    }
    sendMessage(transport, AdbProtocol.A_OKAY, localId, remoteId, ByteArray(0))
    val statusCode = String(statusPayload, 0, 4, Charsets.US_ASCII)
    sendMessage(transport, AdbProtocol.A_CLSE, localId, remoteId, ByteArray(0))
    streamClosed = true
    return if (statusCode == "OKAY") {
        AdbPushResult.Success
    } else {
        val errMsg = if (statusPayload.size > 8) String(statusPayload, 8, statusPayload.size - 8, Charsets.US_ASCII) else statusCode
        AdbPushResult.Failed("Устройство отклонило push: $errMsg")
    }
    } finally {
        if (!streamClosed) {
            try { sendMessage(transport, AdbProtocol.A_CLSE, localId, remoteId, ByteArray(0)) }
            catch (_: Exception) { /* Preserve the transfer/cancellation error. */ }
        }
    }
}

/**
 * Классический `adb install`: syncPushBytes во временный путь на устройстве,
 * затем `pm install -r <path>` через уже проверенный shell-транспорт, и
 * подчистка временного файла.
 */
/**
 * prePushed=true — APK уже лежит на устройстве по remotePath: InstallEngine заливает файл ОДИН раз перед
 * перебором способов (раньше каждый способ заливал его заново — Monjaro SE, лог #360: 5 заливок по 246 МБ),
 * способ его не заливает и не удаляет после себя (удаляет движок, когда закончит с этим APK).
 * Возвращает Failed, если заливать надо было и не вышло.
 */
private fun stageApkIfNeeded(
    transport: AdbTransport, apk: PushSource, remotePath: String, prePushed: Boolean, log: (String) -> Unit,
): AdbInstallResult.Failed? {
    if (prePushed) return null
    AdbInstallProgress.beginTransfer(apk.size)
    return when (val pushResult = syncPush(transport, apk, remotePath, log)) {
        is AdbPushResult.Failed -> AdbInstallResult.Failed(pushResult.reason)
        AdbPushResult.Success -> null
    }
}

fun installApkOverAdb(
    transport: AdbTransport,
    apk: PushSource,
    remotePath: String = "/data/local/tmp/magicsqd_push_${System.currentTimeMillis()}.apk",
    log: (String) -> Unit,
    prePushed: Boolean = false,
): AdbInstallResult {
    stageApkIfNeeded(transport, apk, remotePath, prePushed, log)?.let { return it }
    log("Файл записан на устройство. Запускаю pm install -r $remotePath ...")
    AdbInstallProgress.installing()

    try {
        // pm install для крупного APK (dexopt/верификация) может занимать заметно
        // больше 5с по умолчанию — на Redmi Note 7 не уложился, вис ровно на ~5с.
        var installResult = runAdbShellCommand(
            transport, "pm install -r $remotePath", log, timeoutMs = 120000
        )
        var pmOutput = when (installResult) {
            is AdbShellResult.Output -> installResult.text
            is AdbShellResult.Rejected -> return AdbInstallResult.Failed("pm install отклонён: ${installResult.reason}")
            is AdbShellResult.Failed -> return AdbInstallResult.Failed("pm install ошибка: ${installResult.reason}")
        }
        if (needsUserFlag(pmOutput)) {
            log("Прошивка требует флаг --user — повторяю pm install с --user current...")
            installResult = runAdbShellCommand(
                transport, "pm install --user current -r $remotePath", log, timeoutMs = 120000
            )
            pmOutput = when (installResult) {
                is AdbShellResult.Output -> installResult.text
                is AdbShellResult.Rejected -> return AdbInstallResult.Failed("pm install отклонён: ${installResult.reason}")
                is AdbShellResult.Failed -> return AdbInstallResult.Failed("pm install ошибка: ${installResult.reason}")
            }
        }

        return if (pmOutput.contains("Success", ignoreCase = true)) {
            AdbInstallResult.Success(pmOutput.trim())
        } else {
            AdbInstallResult.Failed("pm install не вернул Success: ${pmOutput.trim()}")
        }
    } finally {
        if (!prePushed) runAdbShellCommand(transport, "rm -f $remotePath", log) // best effort, на результат не влияет
    }
}

/**
 * Тот же push, что и installApkOverAdb, но `pm install -i
 * com.android.packageinstaller -t -g -r <path>` — подмена "личности"
 * установщика под системный Package Installer, портировано 1:1 из
 * собственного deploy-скрипта MonGuard для платформы Geely OneOS/NewEra
 * (desktop-версия: app/install_context.py: install_apk_pm_spoofed). Часть
 * сборок на этой платформе иначе не ставит APK тихо через голый adb —
 * либо блокирует, либо всплывает системный диалог подтверждения на самой
 * магнитоле. Если флаг -i отклонён (Unknown option/INVALID_INSTALLER —
 * старые сборки pm его не знают), откатывается на обычный
 * "pm install -t -g -r" без подмены.
 */
fun installApkSpoofedOverAdb(
    transport: AdbTransport,
    apk: PushSource,
    remotePath: String = "/data/local/tmp/magicsqd_push_${System.currentTimeMillis()}.apk",
    log: (String) -> Unit,
    prePushed: Boolean = false,
): AdbInstallResult {
    stageApkIfNeeded(transport, apk, remotePath, prePushed, log)?.let { return it }
    log("Файл записан на устройство. Запускаю pm install -i (подмена установщика) $remotePath ...")
    AdbInstallProgress.installing()

    try {
        var installResult = runAdbShellCommand(
            transport, "pm install -i com.android.packageinstaller -t -g -r $remotePath", log, timeoutMs = 120000
        )
        var pmOutput = when (installResult) {
            is AdbShellResult.Output -> installResult.text
            is AdbShellResult.Rejected -> return AdbInstallResult.Failed("pm install отклонён: ${installResult.reason}")
            is AdbShellResult.Failed -> return AdbInstallResult.Failed("pm install ошибка: ${installResult.reason}")
        }
        val lower = pmOutput.lowercase()
        if ("unknown option" in lower || "invalid_installer" in lower || "invalid installer" in lower) {
            log("Флаг -i отклонён этой прошивкой — пробую pm install без подмены установщика")
            installResult = runAdbShellCommand(transport, "pm install -t -g -r $remotePath", log, timeoutMs = 120000)
            pmOutput = when (installResult) {
                is AdbShellResult.Output -> installResult.text
                is AdbShellResult.Rejected -> return AdbInstallResult.Failed("pm install отклонён: ${installResult.reason}")
                is AdbShellResult.Failed -> return AdbInstallResult.Failed("pm install ошибка: ${installResult.reason}")
            }
        } else if (needsUserFlag(pmOutput)) {
            log("Прошивка требует флаг --user — повторяю pm install -i с --user current...")
            installResult = runAdbShellCommand(
                transport, "pm install --user current -i com.android.packageinstaller -t -g -r $remotePath", log, timeoutMs = 120000
            )
            pmOutput = when (installResult) {
                is AdbShellResult.Output -> installResult.text
                is AdbShellResult.Rejected -> return AdbInstallResult.Failed("pm install отклонён: ${installResult.reason}")
                is AdbShellResult.Failed -> return AdbInstallResult.Failed("pm install ошибка: ${installResult.reason}")
            }
        }

        return if (pmOutput.contains("Success", ignoreCase = true)) {
            AdbInstallResult.Success(pmOutput.trim())
        } else {
            AdbInstallResult.Failed("pm install не вернул Success: ${pmOutput.trim()}")
        }
    } finally {
        if (!prePushed) runAdbShellCommand(transport, "rm -f $remotePath", log) // best effort, на результат не влияет
    }
}

/**
 * Тот же push, что и installApkOverAdb, но установка через
 * "cat <файл> | pm install -S <размер>" вместо обычного "pm install -r
 * <файл>" — на части adbd/pm обычный путь не срабатывает, а потоковый
 * работает (порт desktop app/install_context.py: install_apk_stream).
 */
fun installApkStreamOverAdb(
    transport: AdbTransport,
    apk: PushSource,
    remotePath: String = "/data/local/tmp/magicsqd_push_${System.currentTimeMillis()}.apk",
    log: (String) -> Unit,
    prePushed: Boolean = false,
): AdbInstallResult {
    stageApkIfNeeded(transport, apk, remotePath, prePushed, log)?.let { return it }
    log("Файл записан на устройство. Запускаю pm install -S ${apk.size} (поток) ...")
    AdbInstallProgress.installing()

    try {
        var installResult = runAdbShellCommand(
            transport, "cat $remotePath | pm install -S ${apk.size}", log, timeoutMs = 120000
        )
        var pmOutput = when (installResult) {
            is AdbShellResult.Output -> installResult.text
            is AdbShellResult.Rejected -> return AdbInstallResult.Failed("pm install -S отклонён: ${installResult.reason}")
            is AdbShellResult.Failed -> return AdbInstallResult.Failed("pm install -S ошибка: ${installResult.reason}")
        }
        if (needsUserFlag(pmOutput)) {
            log("Прошивка требует флаг --user — повторяю pm install -S с --user current...")
            installResult = runAdbShellCommand(
                transport, "cat $remotePath | pm install --user current -S ${apk.size}", log, timeoutMs = 120000
            )
            pmOutput = when (installResult) {
                is AdbShellResult.Output -> installResult.text
                is AdbShellResult.Rejected -> return AdbInstallResult.Failed("pm install -S отклонён: ${installResult.reason}")
                is AdbShellResult.Failed -> return AdbInstallResult.Failed("pm install -S ошибка: ${installResult.reason}")
            }
        }

        return if (pmOutput.contains("Success", ignoreCase = true)) {
            AdbInstallResult.Success(pmOutput.trim())
        } else {
            AdbInstallResult.Failed("pm install -S не вернул Success: ${pmOutput.trim()}")
        }
    } finally {
        if (!prePushed) runAdbShellCommand(transport, "rm -f $remotePath", log)
    }
}

private fun installedPackages(transport: AdbTransport, log: (String) -> Unit): Set<String> {
    val output = when (val r = runAdbShellCommand(transport, "pm list packages", log)) {
        is AdbShellResult.Output -> r.text
        else -> ""
    }
    return output.lineSequence()
        .map { it.trim() }
        .filter { it.startsWith("package:") }
        .map { it.removePrefix("package:").trim() }
        .toSet()
}

internal val PACKAGE_NAME_RE = Regex("^[A-Za-z0-9_]+(?:\\.[A-Za-z0-9_]+)+$")

/** Сколько ждать, пока магнитола допишет пакет после localinstall: 15 с + 1 с на каждые 3 МБ, не больше 2 мин
 *  (FreeZona 20 МБ — 21 с, VK Видео 167 МБ — 68 с). Копия ПК: install_context.localinstall_wait_seconds. */
internal fun localinstallWaitSeconds(apkSize: Long): Int = (15 + apkSize / (3L * 1024 * 1024)).coerceIn(15L, 120L).toInt()

/** Одна команда на магнитолу: раз в 2 с проверяет «pm path», пока пакет не встанет или не выйдет время. */
internal fun waitForPackageCommand(pkg: String, seconds: Int): String {
    val tries = (seconds + 1) / 2
    return "i=0; while [ \$i -lt $tries ]; do pm path $pkg 2>/dev/null | grep -q '^package:' && break; " +
        "sleep 2; i=\$((i+1)); done"
}

/** Хелпер localinstall убит системой («Killed» в ответе app_process) — установка не дошла до конца, повтор обычно
 *  проходит (лог №16621). Копия ПК: install_context.localinstall_killed. */
internal fun localinstallKilled(output: String): Boolean = Regex("\\bKilled\\b").containsMatchIn(output)

private fun shellText(result: AdbShellResult): String = when (result) {
    is AdbShellResult.Output -> result.text
    is AdbShellResult.Rejected -> result.reason
    is AdbShellResult.Failed -> result.reason
}

/** Итог установки из logcat Chery-хелпера (тег LocalInstall): «install status=…» после последней «created session».
 *  В выводе самой команды хелпер ничего не пишет — причина отказа была пустой. Копия ПК: localinstall_status. */
internal fun localinstallStatus(logcat: String): String {
    val lines = logcat.lines()
    val start = lines.indexOfLast { "created session" in it }
    if (start < 0) return ""  // своей сессии хелпер не записал — чужой старый итог не подставляем
    val line = lines.drop(start + 1).lastOrNull { "install status=" in it } ?: return ""
    return "install status=" + line.substringAfter("install status=").trim()
}

/**
 * Установка через helper-APK cars/_shared/chery_localinstall.apk — на
 * платформе Chery DesaySV (Jaecoo/Exeed/Chery/Tenet — общий поставщик ГУ)
 * прошивка блокирует обычный "pm install", единственный рабочий способ —
 * запустить helper через app_process от имени shell: он ставит целевой
 * APK через Android API PackageInstaller.Session (см.
 * https://github.com/EvilBorsch/chery-adb-app-install/blob/main/instuction.md,
 * а также desktop-порт: app/install_context.py:install_apk_localinstall).
 * helperBytes — содержимое cars/_shared/chery_localinstall.apk, уже
 * скачанного обычной синхронизацией (см. InstallEngine.kt).
 *
 * APK заранее не подписан известным именем пакета, поэтому оно
 * определяется сравнением списка установленных пакетов до/после — тот же
 * запасной способ, что и на desktop.
 */
fun installApkViaLocalinstall(
    transport: AdbTransport,
    apk: PushSource,
    helperBytes: ByteArray,
    log: (String) -> Unit,
    remoteApk: String = "/data/local/tmp/desaysv-install-target.apk",
    prePushed: Boolean = false,
    expectedPackage: String = "",
): AdbInstallResult {
    AdbInstallProgress.beginTransfer((if (prePushed) 0L else apk.size) + helperBytes.size)
    val remoteHelper = "/data/local/tmp/desaysv-localinstall.apk"

    val before = installedPackages(transport, log)

    if (!prePushed) {
        when (val r = syncPush(transport, apk, remoteApk, log)) {
            is AdbPushResult.Failed -> return AdbInstallResult.Failed(r.reason)
            AdbPushResult.Success -> {}
        }
    }
    runAdbShellCommand(transport, "chmod 644 $remoteApk", log)
    when (val r = syncPushBytes(transport, helperBytes, remoteHelper, log)) {
        is AdbPushResult.Failed -> return AdbInstallResult.Failed(r.reason)
        AdbPushResult.Success -> {}
    }
    runAdbShellCommand(transport, "chmod 644 $remoteHelper", log)

    log("Устанавливаю через localinstall.apk (app_process, Chery DesaySV)...")
    AdbInstallProgress.installing()
    val waitFor = expectedPackage.takeIf { it.isNotEmpty() && it !in before && PACKAGE_NAME_RE.matches(it) }
    var installResult: AdbShellResult
    var after: Set<String>
    var attempt = 0
    while (true) {
        installResult = runAdbShellCommand(
            transport,
            "CLASSPATH=$remoteHelper app_process /system/bin LocalInstall $remoteApk",
            log,
            timeoutMs = 120000,
        )
        Thread.sleep(2000) // helper коммитит сессию установки асинхронно — даём системе время дописать пакет

        after = installedPackages(transport, log)
        if (waitFor != null && waitFor !in after) {
            // Пакет система дописывает сама уже после выхода хелпера: крупное приложение на Haval sa8155 встаёт ~10 с
            // (лог №2042, FreeZona 20 МБ). Раньше через 2 с его считали «не вставшим», а позднее появление
            // засчитывалось следующему приложению (разрешения и запуск free.zona под видом Rutube). Ждём именно его —
            // на самой магнитоле, одной командой. Как ПК: install_context.install_apk_localinstall.
            val waitSec = localinstallWaitSeconds(apk.size)
            log("Магнитола ещё дописывает $waitFor — жду до $waitSec с...")
            runAdbShellCommand(transport, waitForPackageCommand(waitFor, waitSec), log, timeoutMs = (waitSec + 30) * 1000)
            after = installedPackages(transport, log)
        }
        val installed = if (waitFor != null) waitFor in after else (after - before).size == 1
        if (installed || attempt > 0 || !localinstallKilled(shellText(installResult))) break
        // Система убила сам хелпер («Killed») — пакет не встал, а другие способы на Chery DesaySV закрыты
        // («Restriction prevents installing»). Техник нажимал ещё раз — вставало (Jaecoo J7, №16621). Как ПК.
        attempt++
        log("Магнитола остановила установщик (Killed) — пробую ещё раз...")
    }
    runAdbShellCommand(transport, if (prePushed) "rm -f $remoteHelper" else "rm -f $remoteApk $remoteHelper", log)

    val newPackages = after - before
    val pkg = when {
        waitFor != null && waitFor in after -> waitFor  // встал именно он; чужое позднее появление не засчитываем
        waitFor == null && newPackages.size == 1 -> newPackages.first()
        else -> {
            val text = shellText(installResult)
            val logcat = runAdbShellCommand(transport, "logcat -d -s LocalInstall", log)
            val status = localinstallStatus((logcat as? AdbShellResult.Output)?.text ?: "")
            val candidates = if (newPackages.isEmpty()) "нет" else newPackages.joinToString(", ")
            // Хелпер молчит и в logcat итога нет — без пустого «: » в конце (№17634: «…новых пакетов: нет): »).
            val detail = listOf(text.trim(), status).filter { it.isNotEmpty() }.joinToString(" ")
            return AdbInstallResult.Failed(
                "localinstall не подтвердил успех (новых пакетов: $candidates)" +
                    (if (detail.isEmpty()) " — магнитола не приняла файл и ничего не ответила" else ": $detail")
            )
        }
    }
    AdbPermissions.grantAllPermissions(pkg, log)
    runAdbShellCommand(transport, "am force-stop $pkg", log)
    runAdbShellCommand(transport, "monkey -p $pkg -c android.intent.category.LAUNCHER 1", log)
    return AdbInstallResult.Success("localinstall: $pkg")
}

/**
 * Тот же приём (app_process + helper через PackageInstaller.Session), что и
 * installApkViaLocalinstall выше, но для платформы Geely OneOS (Atlas/
 * CityRay/Preface) — helper взят буквально из стороннего бесплатного
 * установщика (пользователь подтвердил, что использовать его можно), не
 * переписан с нуля: захвачен и разобран через devtools/fake_adb_device.py
 * (перехвачена точная команда запуска на трёх разных моделях — один и тот
 * же .dex, один и тот же набор флагов), десктоп-версия: app/
 * install_context.py: install_apk_dex_shell. helperBytes — содержимое
 * cars/_shared/dex_shell_helper.dex. ENTRY_CLASS ниже — это РЕАЛЬНОЕ имя
 * входной точки, скомпилированное внутри самого .dex (как есть, не наше) —
 * без него app_process не найдёт нужный класс. --flags 0x116 — это ровно
 * INSTALL_REPLACE_EXISTING(0x2) | INSTALL_ALLOW_TEST(0x4) |
 * INSTALL_INTERNAL(0x10) | INSTALL_GRANT_RUNTIME_PERMISSIONS(0x100), как и
 * в оригинале.
 */
private const val DEX_SHELL_ENTRY_CLASS = "MonjiShellInstaller"
private const val DEX_SHELL_INSTALL_FLAGS = 0x116
// Часть прошивок не даёт shell флаг INSTALL_GRANT_RUNTIME_PERMISSIONS (Changan CS75 Plus, лог #1689: сессия не
// создаётся) — тогда второй запуск без него (0x16); разрешения программа и так выдаёт сама после установки.
private const val INSTALL_GRANT_RUNTIME_PERMISSIONS = 0x100
private const val GRANT_FLAG_DENIED = "INSTALL_GRANT_RUNTIME_PERMISSIONS permission to use"

fun installApkViaDexShell(
    transport: AdbTransport,
    apk: PushSource,
    apkName: String,
    helperBytes: ByteArray,
    log: (String) -> Unit,
    prePushed: Boolean = false,
): AdbInstallResult {
    AdbInstallProgress.beginTransfer((if (prePushed) 0L else apk.size) + helperBytes.size)
    val remoteApk = "/data/local/tmp/$apkName"
    val quotedRemoteApk = posixShellQuote(remoteApk)
    val remoteHelper = "/data/local/tmp/dex_shell_helper.dex"

    val before = installedPackages(transport, log)

    if (!prePushed) {
        when (val r = syncPush(transport, apk, remoteApk, log)) {
            is AdbPushResult.Failed -> return AdbInstallResult.Failed(r.reason)
            AdbPushResult.Success -> {}
        }
    }
    runAdbShellCommand(transport, "chmod 644 $quotedRemoteApk", log)
    when (val r = syncPushBytes(transport, helperBytes, remoteHelper, log)) {
        is AdbPushResult.Failed -> return AdbInstallResult.Failed(r.reason)
        AdbPushResult.Success -> {}
    }
    runAdbShellCommand(transport, "chmod 644 $remoteHelper", log)

    log("Устанавливаю через dex-хелпер (app_process, Geely OneOS)...")
    AdbInstallProgress.installing()
    fun runHelper(flags: Int) = runAdbShellCommand(
        transport,
        "CLASSPATH=$remoteHelper app_process /data/local/tmp $DEX_SHELL_ENTRY_CLASS $quotedRemoteApk " +
            "--flags 0x${flags.toString(16)}",
        log,
        timeoutMs = 120000,
    )
    var installResult = runHelper(DEX_SHELL_INSTALL_FLAGS)
    if ((installResult as? AdbShellResult.Output)?.text?.contains(GRANT_FLAG_DENIED) == true) {
        log("Прошивка не даёт хелперу выдавать разрешения при установке — повторяю без этого (разрешения выдам после установки).")
        installResult = runHelper(DEX_SHELL_INSTALL_FLAGS and INSTALL_GRANT_RUNTIME_PERMISSIONS.inv())
    }
    Thread.sleep(2000) // helper коммитит сессию установки асинхронно — даём системе время дописать пакет

    val after = installedPackages(transport, log)
    runAdbShellCommand(transport, if (prePushed) "rm -f $remoteHelper" else "rm -f $quotedRemoteApk $remoteHelper", log)

    val newPackages = after - before
    if (newPackages.size != 1) {
        val text = when (installResult) {
            is AdbShellResult.Output -> installResult.text
            is AdbShellResult.Rejected -> installResult.reason
            is AdbShellResult.Failed -> installResult.reason
        }
        // Приложение уже стояло до этой попытки (повторный запуск этапа после сбоя на
        // другом приложении) — список пакетов не меняется, хотя monji сам подтвердил
        // успех строкой «Success» (стандартный итог PackageInstaller-сессии). Раньше
        // это считалось отказом: перебирались ВСЕ способы, на Monji/Geely OneOS они
        // сразу закрываются, и этап падал на каждом уже установленном приложении
        // (реальные логи #299/#300/#309). Десктоп это уже учитывает — см.
        // app/install_context.py:install_apk_dex_shell. Разрешения выдаст вызывающий
        // код (InstallEngine.afterInstall) — имя пакета берётся из самого APK.
        if (newPackages.isEmpty() && helperReportedSuccess(text)) {
            log("$apkName уже был установлен, monji подтвердил успех повторной установки.")
            return AdbInstallResult.Success("dex_shell_install: повторная установка")
        }
        // Одновременно с нашим APK в фоне доустановился второй пакет (например из GStore: ru.fmplay + free.zona,
        // лог №23488) — monji явно подтвердил успех строкой «Success», значит наш пакет встал; разрешения выдаст
        // вызывающий код (InstallEngine.afterInstall) по имени пакета из самого APK.
        if (newPackages.size > 1 && helperReportedSuccess(text)) {
            val joined = newPackages.sorted().joinToString(", ")
            log("$apkName установлен (monji подтвердил успех; параллельно появились пакеты: $joined).")
            return AdbInstallResult.Success("dex_shell_install: $joined")
        }
        val candidates = if (newPackages.isEmpty()) "нет" else newPackages.joinToString(", ")
        return AdbInstallResult.Failed(
            "dex-хелпер не подтвердил успех (новых пакетов: $candidates): ${text.trim()}"
        )
    }
    val pkg = newPackages.first()
    AdbPermissions.grantAllPermissions(pkg, log)
    runAdbShellCommand(transport, "am force-stop $pkg", log)
    runAdbShellCommand(transport, "monkey -p $pkg -c android.intent.category.LAUNCHER 1", log)
    return AdbInstallResult.Success("dex_shell_install: $pkg")
}
