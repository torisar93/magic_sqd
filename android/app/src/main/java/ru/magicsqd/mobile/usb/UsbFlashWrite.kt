package ru.magicsqd.mobile.usb

import me.jahnen.libaums.core.fs.FileSystem
import me.jahnen.libaums.core.fs.UsbFile
import java.io.File
import java.io.IOException
import java.nio.ByteBuffer

// Потоково, НЕ через readBytes() целиком в память — usb_files реально
// содержат прошивки под гигабайт (см. Haval M6 "до 04.2026": firmware ISO
// ~700МБ, подтверждено на реальном синке в этой сессии), а heap приложения
// на телефоне такое не выдержит одним ByteArray.
private const val WRITE_CHUNK_SIZE = 4 * 1024 * 1024

// libaums сам ретраит SCSI-команды внутри себя и, только исчерпав СВОИ
// попытки, бросает IOException "MAX_RECOVERY_ATTEMPTS Exceeded ... please
// reattach device and try again" — реальный случай (см. install_logs на
// сервере, 2026-09): 4 таких сбоя подряд на одном большом файле
// (com.google.android.webview.apk, ~211МБ), включая один случай, где файл
// ДОПИСАЛСЯ ДО КОНЦА и всё равно сразу поймал ту же ошибку на следующей
// операции — похоже на переходный сбой шины/таймаута, а не на жёсткую
// несовместимость с конкретным файлом. Раньше при этом весь usb-этап падал
// сразу и техник должен был форматировать флешку и начинать всё заново
// (минуты на 200+МБ файл) — теперь перезаписываем файл с нуля до
// WRITE_RETRY_ATTEMPTS раз, без физического переподключения устройства
// (сама рекомендация "reattach" — это то, что ПОМОГАЕТ вручную, а не то,
// что строго обязательно: повторная попытка с нуля даёт шине шанс
// восстановиться без ручного вмешательства).
// ДОБАВЛЕНО ПОЗЖЕ: реальный случай на клиенте (install_logs, v1.0.0) —
// файл 211МБ упал с этой же ошибкой, и весь usb-этап провалился даже
// после нескольких попыток БЕЗ паузы между ними. UsbFlashFormat.kt (см.
// writeWithRetry там же) для точно такой же ошибки уже делает
// Thread.sleep(300) между попытками — "дать устройству прийти в себя" — а
// здесь этой паузы не было вовсе, упущение при переносе того же приёма в
// отдельный файл. Добавили ту же паузу и подняли число попыток — на
// большом файле шанс словить временный сбой шины выше, чем на команде
// форматирования, которая работает с одним сектором.
private const val WRITE_RETRY_ATTEMPTS = 5
private const val WRITE_RETRY_DELAY_MS = 300L

/** Файлы-триггеры магнитол — тот же список, что desktop app/usb_context.py: TRIGGER_FLAGS (там полное
 * объяснение). svengmode.flag открывает инженерное меню, svlog.flag пишет лог, пока на экране QR-код; оба на
 * одной флешке — магнитола во время записи лога возвращается на главный экран инженерного меню, QR-код
 * сбрасывается, и пароль из лога не подходит (Haval Jolion 2026, владелец, 2026-09-24). */
private val TRIGGER_FLAGS = listOf("svengmode.flag", "svlog.flag")

/** Перед записью: если среди writtenNames есть триггер — убирает из корня флешки остальные триггеры (без
 * триггера в записи ничего не трогает). Возвращает убранные имена; не удалось убрать — UsbWriteFailedException с
 * понятным текстом, запись не начинается (desktop: remove_other_trigger_flags). */
fun removeOtherTriggerFlags(fs: FileSystem, writtenNames: Collection<String>, log: (String) -> Unit): List<String> {
    val written = writtenNames.map { it.lowercase() }.toSet()
    if (TRIGGER_FLAGS.none { it in written }) return emptyList()
    val removed = mutableListOf<String>()
    for (name in TRIGGER_FLAGS) {
        if (name in written) continue
        val existing = fs.rootDirectory.child(name) ?: continue
        if (existing.isDirectory) continue
        try {
            existing.delete()
        } catch (e: IOException) {
            throw UsbWriteFailedException("Не удалось убрать с флешки $name от прошлого шага (${e.message}) — иначе магнитола " +
                "снова сработает на него. Удалите файл вручную или отформатируйте флешку.", e)
        }
        removed += name
        log("Убран с флешки $name от прошлого шага — иначе магнитола снова сработает на него.")
    }
    return removed
}

// ДОБАВЛЕНО ПОЗЖЕ (install_logs на сервере, 2026-09): реальные клиентские
// падения — "IllegalArgumentException: newLimit > capacity: (65536 >
// 32768)" и т.п. — это баг самой libaums 0.10.0, а не наш: ClusterChain.
// write() (me/jahnen/libaums/core/fs/fat32/ClusterChain.kt, метод write())
// объединяет до 4 подряд идущих кластеров в одну запись ради скорости
// (source.limit(source.position() + clusterSize * maxConsecutiveClusters)),
// но не проверяет, что переданный ему буфер реально содержит столько
// байт — если ЧУЖОЙ вызов той же ClusterChain (например, внутренняя
// запись самой директории при createFile()/delete() — см. FatDirectory,
// буфер там размером ровно в один кластер) попадает на директорию, чьи
// собственные кластеры выделились подряд (обычное дело на свежесделанной
// FAT32-флешке), — вылетает ровно это исключение. В upstream не
// исправлено (последний тег repo — 0.10.0, https://github.com/magnusja/
// libaums/blob/v0.10.0/libaums/src/main/java/me/jahnen/libaums/core/fs/
// fat32/ClusterChain.kt#L230). Патчить/форкать бинарную зависимость —
// намного больше риска, чем просто повторить попытку: на новом
// createFile()/delete() ниже директория почти наверняка переиспользует
// кластеры по-другому и обойдёт то же самое совпадение. IOException
// ловится тут же ниже отдельно — этот класс исключений НЕ является его
// подклассом, поэтому раньше падал с первой же попытки, вообще без ретрая.

// Разбор логов 2026-09-23 (#577/#578): если все попытки не помогли, техник видел
// голый английский текст libaums («newLimit > capacity: (1037 > 1024)», «MAX_
// RECOVERY_ATTEMPTS Exceeded … please reattach device») и не знал, что делать.
// Баг ClusterChain (см. выше) зависит от раскладки кластеров на конкретной
// флешке — на свежеотформатированной пустой FAT32 запись проходит.
private const val LIBAUMS_CLUSTER_BUG = "newLimit > capacity"
private const val LIBAUMS_RECOVERY_FAILED = "MAX_RECOVERY_ATTEMPTS"
private const val FORMAT_HINT = "отформатируйте флешку («Параметры флешки» → «Форматировать флешку») и запишите файлы заново"

/** Все попытки записи файла не удались — текст уже для техника (см. usbWriteFailureMessage). */
class UsbWriteFailedException(message: String, cause: Exception) : IOException(message, cause)

/** Что делать технику после WRITE_RETRY_ATTEMPTS неудачных попыток; исходная ошибка
 * libaums — в скобках, для разбора логов. errors — ошибки всех попыток по порядку. */
internal fun usbWriteFailureMessage(fileName: String, errors: List<Exception>): String {
    val messages = errors.map { it.message.orEmpty() }
    val last = messages.lastOrNull { it.isNotBlank() } ?: "неизвестная ошибка"
    return when {
        messages.any { LIBAUMS_CLUSTER_BUG in it } ->
            "Не удалось записать $fileName: сбой файловой системы флешки — $FORMAT_HINT. ($last)"
        messages.any { LIBAUMS_RECOVERY_FAILED in it } ->
            "Не удалось записать $fileName: флешка перестала отвечать. Выньте и снова вставьте флешку " +
                "(и OTG-переходник) и повторите запись; если не помогло — $FORMAT_HINT или возьмите другую флешку. ($last)"
        else -> "Не удалось записать $fileName: $last"
    }
}

/** Текст сбоя для журнала с причиной: libaums прячет ошибку связи в cause («MAX_RECOVERY_ATTEMPTS… ← libusb, запись
 * 262144 байт: LIBUSB_ERROR_TIMEOUT» или «… ← Could not read from device, result == -1 errno 12 Out of memory» у
 * прежнего способа) — по ней разбор логов видит, отчего флешка «перестала отвечать». */
/** Как UsbFile.search, но без учёта регистра. FAT регистр не различает, и libaums в createFile/createDirectory проверяет
 * имя без учёта регистра, а search() — с учётом: на флешке уже был «yn4_…apk» или папка «APK», поиск «apk/YN4_…» его не
 * находил, а создание падало «Item already exists!» на всех попытках (Tugella, №14257; №130, №355, №3554, №3697, №8907;
 * разбор 09.11.2026). */
private val MAX_RECOVERY_RE = Regex("MAX_RECOVERY", RegexOption.IGNORE_CASE)
private const val MAX_RECOVERY_ATTEMPTS = 2

internal fun UsbFile.child(name: String): UsbFile? =
    search(name) ?: listFiles().firstOrNull { it.name.equals(name, ignoreCase = true) }

internal fun describeUsbError(e: Throwable): String =
    generateSequence(e) { it.cause }.take(4)
        .map { it.message?.takeIf(String::isNotBlank) ?: it.javaClass.simpleName }
        .distinct().joinToString(" ← ")

/** Файл в очереди записи — тот же {name, path, size}, что и desktop
 * _scan_usb_items (app/web/api/usb_api.py), path — ЛОКАЛЬНЫЙ (исходный) путь,
 * не путь назначения на флешке: именно им помечены строки очереди в
 * progress08.js (LabUI.busy/LabUI.progress ищут по item.path/e.path), и им
 * же должны совпадать события onProgress ниже. */
data class UsbFileItem(val name: String, val path: String, val size: Long)

/**
 * Список файлов, которые ЦЕЛИКОМ будут записаны за один запуск "usb"-этапа —
 * та же структура и порядок обхода, что и сама запись в writeUsbStage ниже
 * (files -> общая папка _shared -> выбранные APK), но посчитанная ЗАРАНЕЕ,
 * до старта записи (аналог desktop _scan_usb_items) — нужно показать
 * технику очередь и общий счётчик файлов в кольце прогресса ДО первого
 * события (см. WebBridge.kt: usbListItems).
 */
fun scanUsbStageItems(files: List<String>, sharedFolderDir: File?, selectedApkPaths: List<String>): List<UsbFileItem> {
    val items = mutableListOf<UsbFileItem>()
    for (path in files) {
        val f = File(path)
        if (f.isFile) items.add(UsbFileItem(f.name, f.path, f.length()))
        else if (f.isDirectory) folderFiles(f).forEach { items.add(UsbFileItem(it.name, it.path, it.length())) }
    }
    if (sharedFolderDir != null && sharedFolderDir.exists()) {
        folderFiles(sharedFolderDir).forEach { f ->
            items.add(UsbFileItem(f.name, f.path, f.length()))
        }
    }
    for (path in selectedApkPaths) {
        val f = File(path)
        if (f.isFile) items.add(UsbFileItem(f.name, f.path, f.length()))
    }
    return items
}

/** Метка «папка скачана не вся» — то же имя в apk_library.py (ensure_apks_downloaded). */
private const val FOLDER_INCOMPLETE_MARK = ".msqd_incomplete"

/** Файлы папки комплекта по порядку пути — запись и список очереди (scanUsbStageItems) идут одинаково. */
private fun folderFiles(dir: File): List<File> =
    dir.walkTopDown().filter { it.isFile && it.name != FOLDER_INCOMPLETE_MARK }.sortedBy { it.relativeTo(dir).path }.toList()

/**
 * Пишет один локальный файл на смонтированную флешку по относительному
 * пути (создавая недостающие подпапки) — аналог desktop UsbContext.copy_file
 * (app/usb_context.py), но поверх штатного libaums UsbFile API (то же самое,
 * что уже использует writeAndVerifyTestFile в UsbFlashSpike.kt — ничего
 * самодельного, в отличие от форматирования).
 *
 * onProgress(path, bytesDone, bytesTotal, filesDone, filesTotal, state) —
 * тот же набор параметров, что и у desktop UsbContext._on_progress: path —
 * ЛОКАЛЬНЫЙ путь (localFile), не destRelativePath; state="running" на
 * каждый чанк текущего файла (offset уже посчитан ниже для лога), "done"
 * один раз по завершении файла целиком. filesDone/filesTotal — счётчик
 * очереди целиком, общий на весь запуск writeUsbStage (см. её докстринг),
 * поэтому передаются СНАРУЖИ, а не считаются здесь.
 */
fun writeFileToUsb(
    fs: FileSystem, localFile: File, destRelativePath: String, log: (String) -> Unit,
    filesDone: Int = 0, filesTotal: Int = 0,
    onProgress: (path: String, bytesDone: Long, bytesTotal: Long, filesDone: Int, filesTotal: Int, state: String) -> Unit =
        { _, _, _, _, _, _ -> },
) {
    val segments = destRelativePath.split("/").filter { it.isNotEmpty() }
    require(segments.isNotEmpty()) { "Пустой путь назначения" }
    val fileName = segments.last()

    val errors = mutableListOf<Exception>()
    var current = fs
    var attempt = 1
    while (attempt <= WRITE_RETRY_ATTEMPTS) {
        try {
            // Папки — тоже внутри попытки: раньше их создание стояло до повторов, и сбой флешки на нём уходил наружу
            // сырым «IOException: MAX_RECOVERY_ATTEMPTS…» без повторов и без подсказки (лог №1779, файл в magic_sqd/).
            var dir: UsbFile = current.rootDirectory
            for (i in 0 until segments.size - 1) {
                val name = segments[i]
                val found = dir.child(name)
                // Файл на месте папки комплекта (остался от прошлой записи или другой программы) — убираем, как на ПК
                // (usb_context._make_dirs; логи №5376, №5380): иначе запись в «папку»-файл падала непонятной ошибкой.
                if (found != null && !found.isDirectory) {
                    found.delete()
                    log("На флешке был файл «$name» на месте папки из комплекта — убран, на его месте папка.")
                }
                dir = if (found != null && found.isDirectory) found else dir.createDirectory(name)
            }
            // Свежий createFile на каждой попытке — предыдущая могла оставить
            // на флешке частично записанный (битый) файл того же имени.
            // РАНЬШЕ эти два вызова стояли ВНЕ try (см. ниже) — если шина ещё
            // не восстановилась после провала предыдущей попытки, delete()/
            // createFile() сами бросали то же MAX_RECOVERY_ATTEMPTS
            // Exceeded, но уже НЕ через catch блока ниже, а прямо наружу из
            // функции — весь retry молча обрывался после попытки 1, хотя лог
            // перед этим обещал "(попытка 1/5)" (реальный случай, install_logs
            // #501 — 211МБ файл, ни одной строки "попытка 2/5" не появилось).
            dir.child(fileName)?.let { it.delete() }
            val target = dir.createFile(fileName)
            val totalSize = localFile.length()
            val buffer = ByteArray(WRITE_CHUNK_SIZE)
            var offset = 0L
            var lastLoggedMb = -1
            localFile.inputStream().use { input ->
                while (true) {
                    val read = input.read(buffer)
                    if (read <= 0) break
                    target.write(offset, ByteBuffer.wrap(buffer, 0, read))
                    offset += read
                    onProgress(localFile.path, offset, totalSize, filesDone, filesTotal, "running")
                    val mb = (offset / (1024 * 1024)).toInt()
                    if (mb != lastLoggedMb && totalSize > WRITE_CHUNK_SIZE) {
                        log("...записано ${mb}MB/${totalSize / 1024 / 1024}MB ($destRelativePath)")
                        lastLoggedMb = mb
                    }
                }
            }
            target.close()
            onProgress(localFile.path, offset, totalSize, filesDone + 1, filesTotal, "done")
            log("Записано: $destRelativePath ($offset байт)")
            UsbFlashSession.noteSuccess(log)
            return
        } catch (e: Exception) {
            // Повторяем и сбои самого драйвера флешки не из IOException: libaums на испорченной записи бросал
            // NullPointerException на 5-м файле, и запись обрывалась без повторов (Tiggo 7 Pro Max, №9998).
            if (e is InterruptedException) throw e
            errors.add(e)
            // Сбой связи через libusb — флешка переподключается прежним способом, и файл пишется им заново; эта попытка
            // не в счёт (UsbFlashSession.fallBack). Следующие файлы вызывающий берёт уже из UsbFlashSession.requireFs().
            val fresh = UsbFlashSession.fallBack(e, "записи $destRelativePath", log)
            if (fresh != null) {
                current = fresh
                continue
            }
            // Флешка перестала отвечать (MAX_RECOVERY_ATTEMPTS): повторы до 5 раз по ~30 с ни разу не помогли (113
            // попыток в логах 10–12.11.2026) — техник ждал минуты и закрывал программу. После второй — итог сразу.
            if (MAX_RECOVERY_RE.containsMatchIn(describeUsbError(e)) && attempt >= MAX_RECOVERY_ATTEMPTS) break
            if (attempt < WRITE_RETRY_ATTEMPTS) {
                log("Сбой записи $destRelativePath (попытка $attempt/$WRITE_RETRY_ATTEMPTS): " +
                    "${describeUsbError(e)}. Повторяю...")
                Thread.sleep(WRITE_RETRY_DELAY_MS)
            }
            attempt++
        }
    }
    errors.forEach { UsbFlashSession.noteFailure(it.message) }  // следующая операция подключится к флешке заново
    throw UsbWriteFailedException(usbWriteFailureMessage(fileName, errors), errors.last())
}

/** Файл плана записи: что (local — путь на телефоне) и куда (dest — путь на флешке). */
data class UsbPlanFile(val local: String, val dest: String, val size: Long)

/** План записи на флешку общим кодом каталога (flash_plan.py → flash_writer.make_plan → mobile_bridge.usb_plan,
 * владелец 12.10.2026: «делай вынос») — что скачать и куда положить решает он, здесь — только простые операции:
 * убрать файлы в корне флешки (removeOnFlash), записать файл по пути (writeFileToUsb). localCleanup — папки,
 * сохранённые на телефоне файлом (до 1.1.6), их убирают до скачивания. source — "server" или "builtin". */
data class UsbPlan(
    val files: List<UsbPlanFile>,
    val localCleanup: List<String>,
    val removeOnFlash: List<String>,
    val source: String,
)

/** Убирает из корня флешки файлы плана (триггеры прошлого шага) — тексты те же, что у removeOtherTriggerFlags. */
fun removeFlashFiles(fs: FileSystem, names: List<String>, log: (String) -> Unit) {
    for (name in names) {
        val existing = fs.rootDirectory.child(name) ?: continue
        if (existing.isDirectory) continue
        try {
            existing.delete()
        } catch (e: IOException) {
            throw UsbWriteFailedException("Не удалось убрать с флешки $name от прошлого шага (${e.message}) — иначе магнитола " +
                "снова сработает на него. Удалите файл вручную или отформатируйте флешку.", e)
        }
        log("Убран с флешки $name от прошлого шага — иначе магнитола снова сработает на него.")
    }
}

/**
 * Сверка после записи: каждый ожидаемый файл реально есть на флешке (с поиском без учёта регистра, как в FAT32)
 * и совпадает по размеру в байтах. Поймает тихую потерю файла, обрыв записи без исключения или битую флешку.
 */
internal fun verifyWrittenFilesOnUsb(
    fs: FileSystem,
    expected: List<Pair<String, Long>>,
    log: (String) -> Unit,
): List<String> {
    if (expected.isEmpty()) return emptyList()
    val problems = mutableListOf<String>()
    for ((destRel, expectedSize) in expected) {
        val segments = destRel.replace('\\', '/').split("/").filter { it.isNotEmpty() }
        if (segments.isEmpty()) continue
        var cur: UsbFile? = fs.rootDirectory
        for (seg in segments) {
            cur = if (cur != null && cur.isDirectory) cur.child(seg) else null
            if (cur == null) break
        }
        if (cur == null || cur.isDirectory) {
            problems += "$destRel (отсутствует на флешке)"
            continue
        }
        val actualSize = cur.length
        if (expectedSize >= 0L && actualSize != expectedSize) {
            problems += "$destRel (размер на флешке $actualSize Б, ожидалось $expectedSize Б)"
        }
    }
    if (problems.isEmpty()) {
        log("Проверка флешки OK: все ${expected.size} файл(ов) записаны полностью и совпадают по размеру.")
    } else {
        log("Проверка флешки НЕ ПРОЙДЕНА (${problems.size} из ${expected.size}): " +
            problems.take(5).joinToString("; "))
    }
    return problems
}

/** Запись по плану (usbRunStage): каждый файл — по своему пути на флешке; чего нет на телефоне — «Файл не скачан»
 * до записи. Ошибки — как у writeUsbStage. */
fun writeUsbPlan(
    plan: UsbPlan,
    log: (String) -> Unit,
    onProgress: (path: String, bytesDone: Long, bytesTotal: Long, filesDone: Int, filesTotal: Int, state: String) -> Unit =
        { _, _, _, _, _, _ -> },
): StageRunResult {
    try {
        UsbFlashSession.requireFs()
    } catch (e: Exception) {
        return StageRunResult.Failed(e.message ?: "Флешка не подключена")
    }
    plan.files.firstOrNull { !File(it.local).isFile }?.let { return StageRunResult.Failed("Файл не скачан: ${it.local}") }
    plan.files.firstOrNull { it.size > 0L && File(it.local).length() != it.size }?.let {
        val actual = File(it.local).length()
        return StageRunResult.Failed(
            "Файл скачан не полностью: ${File(it.local).name} ($actual из ${it.size} Б). " +
                "Проверьте интернет и нажмите «Записать» ещё раз."
        )
    }
    val filesTotal = plan.files.size
    return try {
        UsbFlashSession.retryOverStandard("подготовке флешки", log) { removeFlashFiles(it, plan.removeOnFlash, log) }
        val expected = mutableListOf<Pair<String, Long>>()
        plan.files.forEachIndexed { done, file ->
            // Флешка — из сессии на каждый файл: после отката с libusb подключение уже другое.
            writeFileToUsb(UsbFlashSession.requireFs(), File(file.local), file.dest, log, done, filesTotal, onProgress)
            expected += file.dest to File(file.local).length()
        }
        val problems = UsbFlashSession.retryOverStandard("проверке записанных файлов", log) {
            verifyWrittenFilesOnUsb(it, expected, log)
        }
        if (problems.isNotEmpty()) {
            val head = problems.take(3).joinToString(", ")
            val extra = if (problems.size > 3) " и ещё ${problems.size - 3}" else ""
            return StageRunResult.Failed(
                "Запись комплекта на флешку не прошла проверку ($head$extra). " +
                    "Отформатируйте флешку или возьмите другую и повторите запись."
            )
        }
        UsbFlashSession.noteStageWritten()
        StageRunResult.Success
    } catch (e: UsbWriteFailedException) {
        StageRunResult.Failed(e.message.orEmpty())
    } catch (e: Exception) {
        UsbFlashSession.noteFailure(e.message)
        StageRunResult.Failed(if (e is IOException) usbWriteFailureMessage("файлы", listOf(e)) else "${e.javaClass.simpleName}: ${e.message}")
    }
}

/**
 * Исполняет "usb"-этап _wizard_spec.json целиком: файлы модели (usb_files —
 * копируются в КОРЕНЬ флешки, аналог desktop ctx.copy_dir(usb_dir, "") для
 * плоского набора файлов, см. app/car_generator.py:_render_install_py),
 * общий набор из cars/_shared/<usb_shared_folder>/ (со своей структурой
 * подпапок — desktop копирует его рекурсивно, мы тоже) и выбранные техником
 * необязательные APK (usb_apks_dest — подпапка на флешке).
 */
fun writeUsbStage(
    files: List<String>,
    sharedFolderDir: File?,
    selectedApkPaths: List<String>,
    apksDestSubdir: String,
    log: (String) -> Unit,
    onProgress: (path: String, bytesDone: Long, bytesTotal: Long, filesDone: Int, filesTotal: Int, state: String) -> Unit =
        { _, _, _, _, _, _ -> },
): StageRunResult {
    try {
        UsbFlashSession.requireFs()
    } catch (e: Exception) {
        return StageRunResult.Failed(e.message ?: "Флешка не подключена")
    }
    // Тот же список/порядок, что и сама запись ниже — только чтобы узнать
    // filesTotal к этому моменту (аналог desktop _worker: пересчитывает
    // _scan_usb_items ещё раз прямо перед созданием UsbContext).
    val filesTotal = scanUsbStageItems(files, sharedFolderDir, selectedApkPaths).size
    var filesDone = 0
    // Всё ли скачано — ДО записи: без интернета часть файлов не скачивается, и раньше запись шла до первого
    // недостающего — «записано 6 из 7», и только потом «Файл не скачан» (лог №1818, Coolray).
    // Папка комплекта скачана не вся — метка FOLDER_INCOMPLETE_MARK (apk_library.ensure_apks_downloaded).
    (files + selectedApkPaths).firstOrNull { !File(it).exists() || File(it, FOLDER_INCOMPLETE_MARK).exists() }
        ?.let { return StageRunResult.Failed("Файл не скачан: $it") }
    if (sharedFolderDir != null && File(sharedFolderDir, FOLDER_INCOMPLETE_MARK).exists()) {
        return StageRunResult.Failed(
            "Комплект «${sharedFolderDir.name}» скачан не полностью — запись отменена. " +
                "Проверьте интернет и нажмите «Записать» ещё раз."
        )
    }
    return try {
        // Пишем svlog.flag — со флешки уходит svengmode.flag прошлого шага (и наоборот), см. TRIGGER_FLAGS.
        UsbFlashSession.retryOverStandard("подготовке флешки", log) {
            removeOtherTriggerFlags(it, files.map { name -> File(name).name }, log)
        }
        val expected = mutableListOf<Pair<String, Long>>()
        // Флешка — из сессии на каждый файл: после отката с libusb (UsbFlashSession.fallBack) подключение уже другое.
        for (path in files) {
            val f = File(path)
            if (!f.exists()) return StageRunResult.Failed("Файл не скачан: $path")
            if (f.isDirectory) {
                // Папка комплекта (папка-триггер магнитолы, vr/, TurboDog/…) — на флешку папкой со всем содержимым,
                // как на ПК (usb_context.copy_dir). Раньше она скачивалась и писалась файлом (логи №529, №5420).
                for (inner in folderFiles(f)) {
                    val rel = inner.relativeTo(f).path.replace('\\', '/')
                    writeFileToUsb(UsbFlashSession.requireFs(), inner, "${f.name}/$rel", log, filesDone, filesTotal, onProgress)
                    expected += "${f.name}/$rel" to inner.length()
                    filesDone++
                }
                continue
            }
            writeFileToUsb(UsbFlashSession.requireFs(), f, f.name, log, filesDone, filesTotal, onProgress)
            expected += f.name to f.length()
            filesDone++
        }
        if (sharedFolderDir != null && sharedFolderDir.exists()) {
            folderFiles(sharedFolderDir).forEach { f ->
                val rel = f.relativeTo(sharedFolderDir).path.replace('\\', '/')
                writeFileToUsb(UsbFlashSession.requireFs(), f, rel, log, filesDone, filesTotal, onProgress)
                expected += rel to f.length()
                filesDone++
            }
        }
        for (path in selectedApkPaths) {
            val f = File(path)
            if (!f.exists()) return StageRunResult.Failed("Файл не скачан: $path")
            val dest = if (apksDestSubdir.isNotBlank()) "$apksDestSubdir/${f.name}" else f.name
            writeFileToUsb(UsbFlashSession.requireFs(), f, dest, log, filesDone, filesTotal, onProgress)
            expected += dest to f.length()
            filesDone++
        }
        val problems = UsbFlashSession.retryOverStandard("проверке записанных файлов", log) {
            verifyWrittenFilesOnUsb(it, expected, log)
        }
        if (problems.isNotEmpty()) {
            val head = problems.take(3).joinToString(", ")
            val extra = if (problems.size > 3) " и ещё ${problems.size - 3}" else ""
            return StageRunResult.Failed(
                "Запись комплекта на флешку не прошла проверку ($head$extra). " +
                    "Отформатируйте флешку или возьмите другую и повторите запись."
            )
        }
        UsbFlashSession.noteStageWritten()
        StageRunResult.Success
    } catch (e: UsbWriteFailedException) {
        StageRunResult.Failed(e.message.orEmpty())
    } catch (e: Exception) {
        UsbFlashSession.noteFailure(e.message)
        // Сбой флешки вне записи одного файла — тем же понятным текстом, без имени класса («IOException: …», лог №1779).
        StageRunResult.Failed(if (e is IOException) usbWriteFailureMessage("файлы", listOf(e)) else "${e.javaClass.simpleName}: ${e.message}")
    }
}
