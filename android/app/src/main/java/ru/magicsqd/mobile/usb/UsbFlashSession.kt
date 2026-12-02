package ru.magicsqd.mobile.usb

import android.content.Context
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbManager
import me.jahnen.libaums.core.UsbMassStorageDevice
import me.jahnen.libaums.core.fs.FileSystem
import me.jahnen.libaums.core.usb.UsbCommunication
import ru.magicsqd.mobile.usb.libusb.LibusbException
import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * Результат подключения флешки:
 *  - [Mounted] — найден и смонтирован рабочий раздел FAT32;
 *  - [NeedsFormat] — накопитель отвечает по USB и известен его объём, но рабочего FAT32 на нём нет
 *    (exFAT, NTFS, APFS, GPT с одним лишь скрытым EFI 200 МБ, повреждённая FAT) — можно сразу
 *    нажать «Форматировать флешку» и переразметить весь накопитель в MBR + FAT32;
 *  - [Failed] — флешка не найдена, нет разрешения или сбой связи по USB.
 */
sealed class UsbConnectOutcome {
    data class Mounted(val fs: FileSystem, val diskBytes: Long) : UsbConnectOutcome()
    data class NeedsFormat(val diskBytes: Long, val reason: String) : UsbConnectOutcome()
    data class Failed(val reason: String) : UsbConnectOutcome()
}

/**
 * Держит ОДНУ подключённую флешку живой между шагами "usb"-этапа мастера
 * установки — тот же принцип, что и AdbSession для ADB-соединения. НЕ
 * форматирует флешку сама по себе при подключении (см. connectDetailed) —
 * desktop-версия тоже не форматирует автоматически на каждом "usb"-этапе;
 * явное форматирование — отдельное действие (см. formatDisk), технику решать самому.
 *
 * Способ связи с флешкой — libusb или прежний (UsbFlashTransport.kt); сбой через libusb посреди работы —
 * переподключение прежним способом и повтор (fallBack).
 */
object UsbFlashSession {
    @Volatile private var device: RawUsbDisk? = null
    @Volatile private var fs: FileSystem? = null
    @Volatile private var appContext: Context? = null

    /** Способ связи текущего подключения; null — флешка не подключена. */
    @Volatile var transport: FlashTransport? = null
        private set

    /** Флешка подключена по USB, но требует форматирования в MBR + FAT32 (exFAT/NTFS/GPT+EFI/битый FAT). */
    @Volatile var needsFormat: Boolean = false
        private set

    /** Полный объём подключённого накопителя в байтах (доступен и при needsFormat). */
    @Volatile var diskBytes: Long = 0L
        private set

    /** Пояснение, почему флешка требует форматирования. */
    @Volatile var needsFormatReason: String? = null
        private set

    /** Был откат с libusb, а удачной операции после него ещё не было (noteSuccess). */
    @Volatile private var fallbackVerdictPending = false

    val isMounted: Boolean get() = fs != null

    /** Флешка открыта (либо смонтирована, либо ждёт форматирования). */
    val isAttached: Boolean get() = device != null

    /** Флешка перестала отвечать посреди операции (libaums: MAX_RECOVERY_ATTEMPTS) — это подключение дальше падает
     * сразу, даже если флешку не трогали: «записано 0 из 25 файлов за 0 с» трижды подряд (Belgee X70, лог №1779,
     * 29.09). Следующая операция сначала подключается к флешке заново (WebBridge.remountIfReplugged). */
    @Volatile var broken = false
        private set

    internal fun activeCommunication(): UsbCommunication? = device?.usbCommunication

    fun noteFailure(message: String?) {
        if (device != null && message?.contains("MAX_RECOVERY_ATTEMPTS") == true) broken = true
    }

    /** Подключённая флешка всё ещё вставлена в телефон. Флешку для QR ADB и флагов Jolion носят в магнитолу
     * и обратно; заново вставленная — уже другое USB-устройство (новое имя /dev/bus/usb/…), а старое
     * подключение libaums на ней падает MAX_RECOVERY_ATTEMPTS. */
    fun isStillAttached(context: Context): Boolean {
        val mounted = device ?: return false
        val manager = context.getSystemService(Context.USB_SERVICE) as? UsbManager ?: return true
        return manager.deviceList.values.any { it.deviceName == mounted.usbDevice.deviceName }
    }

    fun disconnect() {
        // Старое подключение закрываем: к той же флешке (её не вынимали) libaums иначе не подключится заново —
        // интерфейс остаётся занят прежним соединением. Вынутую — закрыть не выйдет, это не страшно.
        try { device?.close() } catch (_: Exception) { }
        if (transport == FlashTransport.LIBUSB) appContext?.let { FlashTransports.markClosed(it) }
        device = null
        fs = null
        needsFormat = false
        needsFormatReason = null
        diskBytes = 0L
        transport = null
        broken = false
    }

    private val connectLock = Any()
    @Volatile private var connectGeneration = 0

    fun connectBlocking(context: Context, log: (String) -> Unit): Result<FileSystem> =
        when (val outcome = connectDetailed(context, log)) {
            is UsbConnectOutcome.Mounted -> Result.success(outcome.fs)
            is UsbConnectOutcome.NeedsFormat -> Result.failure(IllegalStateException(outcome.reason))
            is UsbConnectOutcome.Failed -> Result.failure(IllegalStateException(outcome.reason))
        }

    fun connectDetailed(context: Context, log: (String) -> Unit): UsbConnectOutcome {
        // По очереди (как AdbSession.connectBlocking): два одновременных подключения к одной флешке
        // начинали с disconnect() и просили разрешение разом — Android отвечал отказом первому, а второе
        // тут же монтировало флешку (1.1.26 Xiaomi Android 16: №18168, №18961).
        val generation = connectGeneration
        synchronized(connectLock) {
            if (connectGeneration != generation && isMounted && isStillAttached(context)) {
                fs?.let {
                    log("Флешка уже смонтирована.")
                    return UsbConnectOutcome.Mounted(it, diskBytes)
                }
            }
            disconnect()
            appContext = context.applicationContext
            val usbManager = context.getSystemService(Context.USB_SERVICE) as? UsbManager
            var target = listMassStorageDevices(context).firstOrNull()
                ?: return UsbConnectOutcome.Failed(
                    "Флешка не найдена (нет USB mass storage устройств) — проверь OTG-подключение."
                )
            if (!requestUsbPermissionBlocking(context, target.usbDevice) && usbManager?.hasPermission(target.usbDevice) != true) {
                // «Отказ», а техник ничего не нажимал: флешка переподключилась, пока шёл запрос («разделы ещё не
                // определились»), и у её нового экземпляра разрешение уже есть — окно «Нет разрешения на USB», а следом
                // «Флешка смонтирована» (1.1.25: №16696, №17210, №17560). Как ADB: AdbSession.permissionArrived.
                target = permittedFlashWithin(context, 3000)
                    ?: return UsbConnectOutcome.Failed("Пользователь отклонил разрешение на доступ к флешке")
            }
            if (FlashTransports.choose(context, log) == FlashTransport.ANDROID) {
                return mount(target, FlashTransport.ANDROID, log).also {
                    if (it is UsbConnectOutcome.Mounted || it is UsbConnectOutcome.NeedsFormat) connectGeneration++
                }
            }
            val viaLibusb = mount(target, FlashTransport.LIBUSB, log)
            if (viaLibusb is UsbConnectOutcome.Mounted || viaLibusb is UsbConnectOutcome.NeedsFormat) {
                connectGeneration++
                return viaLibusb
            }
            val failed = viaLibusb as UsbConnectOutcome.Failed
            // Не подключилась через libusb — сразу прежним способом; до перезапуска программы только им.
            FlashTransports.noteFallback()
            log("libusb: флешка не подключилась (${failed.reason}) — подключаюсь стандартным способом.")
            val again = listMassStorageDevices(context).firstOrNull() ?: return viaLibusb
            val viaAndroid = mount(again, FlashTransport.ANDROID, log)
            if (viaAndroid is UsbConnectOutcome.Mounted || viaAndroid is UsbConnectOutcome.NeedsFormat) {
                connectGeneration++
                // «Разделы ещё не определились» — флешка не успела, а не libusb: не в счёт откатов подряд.
                if (failed.reason != PARTITIONS_PENDING) FlashTransports.noteStandardHelped(context, log)
            }
            return viaAndroid
        }
    }

    private fun mount(
        target: UsbMassStorageDevice,
        via: FlashTransport,
        log: (String) -> Unit,
    ): UsbConnectOutcome {
        val usbManager = appContext?.getSystemService(Context.USB_SERVICE) as? UsbManager
            ?: return UsbConnectOutcome.Failed("USB-служба Android недоступна.")
        var opened: RawUsbDisk? = null
        return try {
            opened = openRawUsbDisk(usbManager, target.usbDevice, via)
            when (val inspection = inspectDisk(opened.blockDevice, log)) {
                is DiskInspection.Mounted -> {
                    device = opened
                    fs = inspection.fs
                    needsFormat = false
                    needsFormatReason = null
                    diskBytes = inspection.diskBytes
                    transport = via
                    if (via == FlashTransport.LIBUSB) appContext?.let { FlashTransports.markOpen(it) }
                    val extra = inspection.note?.let { " [$it]" } ?: ""
                    log(
                        "Флешка смонтирована: ${inspection.fs.volumeLabel ?: "(без метки)"}, " +
                            "${inspection.fs.type} (${formatBytesRu(inspection.fs.capacity)})$extra — " +
                            FlashTransports.title(via)
                    )
                    UsbConnectOutcome.Mounted(inspection.fs, inspection.diskBytes)
                }
                is DiskInspection.NeedsFormat -> {
                    device = opened
                    fs = null
                    needsFormat = true
                    needsFormatReason = inspection.reason
                    diskBytes = inspection.diskBytes
                    transport = via
                    if (via == FlashTransport.LIBUSB) appContext?.let { FlashTransports.markOpen(it) }
                    log(
                        "Флешка подключена (${formatBytesRu(inspection.diskBytes)}, ${inspection.scheme.title}" +
                            (inspection.detectedFs?.let { ", $it" } ?: "") +
                            "), но требуется форматирование в FAT32 — ${FlashTransports.title(via)}"
                    )
                    UsbConnectOutcome.NeedsFormat(inspection.diskBytes, inspection.reason)
                }
            }
        } catch (e: Exception) {
            opened?.close()
            val msg = if (e.message == PARTITIONS_PENDING) PARTITIONS_PENDING else connectFailure(e)
            UsbConnectOutcome.Failed(msg)
        } catch (e: LinkageError) {
            opened?.close()
            UsbConnectOutcome.Failed("libusb не загрузилась (${e.javaClass.simpleName}: ${e.message})")
        }
    }

    /** Сбой связи с флешкой через libusb посреди операции — переподключиться к ней прежним способом и дать операции
     * повторить: и повтор, и вся дальнейшая работа до перезапуска программы — им. Возвращает новую файловую систему;
     * null — подключение и так прежнее, сбой не связи (ошибка FAT libaums «newLimit > capacity» от способа связи не
     * зависит) или флешка не подключилась и прежним способом — тогда как раньше после «перестала отвечать»: операция
     * падает, следующая подключится к флешке заново (broken). */
    fun fallBack(error: Throwable, what: String, log: (String) -> Unit): FileSystem? {
        if (transport != FlashTransport.LIBUSB || !isLinkFailure(error)) return null
        val context = appContext ?: return null
        FlashTransports.noteFallback()
        log("libusb: сбой при $what (${describeUsbError(error)}) — переподключаю флешку стандартным способом.")
        val staleDisk = device
        val staleFs = fs
        val staleNeedsFormat = needsFormat
        val staleReason = needsFormatReason
        val staleBytes = diskBytes
        val result = connectBlocking(context, log)
        result.getOrNull()?.let {
            fallbackVerdictPending = true
            return it
        }
        log("Флешка не подключилась и стандартным способом: ${result.exceptionOrNull()?.message}")
        device = staleDisk
        fs = staleFs
        needsFormat = staleNeedsFormat
        needsFormatReason = staleReason
        diskBytes = staleBytes
        transport = FlashTransport.ANDROID
        broken = true
        return null
    }

    /** То же, что fallBack, но для форматирования: после переподключения подходит и NeedsFormat (диск без FAT32). */
    private fun fallBackForFormat(error: Throwable, log: (String) -> Unit): Boolean {
        if (transport != FlashTransport.LIBUSB || !isLinkFailure(error)) return false
        val context = appContext ?: return false
        FlashTransports.noteFallback()
        log("libusb: сбой при форматировании (${describeUsbError(error)}) — переподключаю флешку стандартным способом.")
        val outcome = connectDetailed(context, log)
        if (outcome is UsbConnectOutcome.Mounted || outcome is UsbConnectOutcome.NeedsFormat) {
            fallbackVerdictPending = true
            return true
        }
        log("Флешка не подключилась для форматирования и стандартным способом: ${(outcome as UsbConnectOutcome.Failed).reason}")
        broken = true
        return false
    }

    /** Операция с флешкой удалась: если перед ней был откат с libusb — прежний способ справился (FlashTransports
     * считает откаты подряд). */
    fun noteSuccess(log: (String) -> Unit) {
        if (!fallbackVerdictPending) return
        fallbackVerdictPending = false
        appContext?.let { FlashTransports.noteStandardHelped(it, log) }
    }

    /** Этап записи на флешку закончен без ошибок: через libusb — счёт откатов подряд заново. */
    fun noteStageWritten() {
        if (transport == FlashTransport.LIBUSB) appContext?.let { FlashTransports.noteLibusbWorked(it) }
    }

    /** Короткая операция с флешкой (убрать файлы-триггеры, прочитать отчёт магнитолы): сбой связи через libusb —
     * переподключиться прежним способом и повторить её один раз. */
    fun <T> retryOverStandard(what: String, log: (String) -> Unit, operation: (FileSystem) -> T): T {
        val result = try {
            operation(requireFs())
        } catch (e: Exception) {
            operation(fallBack(e, what, log) ?: throw e)
        }
        noteSuccess(log)
        return result
    }

    /** Способ связи текущего подключения — для итога записи в журнале. */
    fun transportTitle(): String = transport?.let { FlashTransports.title(it) } ?: "флешка не подключена"

    /** Сбой связи с флешкой, а не файловой системы: исключение libusb или исчерпанные повторы libaums. */
    private fun isLinkFailure(error: Throwable): Boolean = generateSequence(error) { it.cause }.take(8).any {
        it is LibusbException || it.message?.contains("MAX_RECOVERY_ATTEMPTS") == true
    }

    /** Подпись «Флешка подключена, но разделы ещё не определились» — JS-сторона повторяет подключение. */
    const val PARTITIONS_PENDING = "Флешка подключена, но разделы ещё не определились — пробую снова..."

    /** Текст для испорченной файловой системы (сохранена константа для обратной совместимости). */
    const val FLASH_CORRUPTED = "Флешка повреждена: её файловая система испорчена (таблица FAT), программа не может ни " +
        "прочитать её, ни отформатировать. Отформатируйте флешку на компьютере в FAT32 или возьмите другую."

    /** Сырое исключение libaums при подключении — понятной фразой: по ней окно «что сделать» (user_errors.js)
     * отличает «флешка перестала отвечать» (переходник, контакт) от «не удалось прочитать» (не FAT32, повреждена).
     * Раньше техник видел голое «Index 8 out of bounds for length 8», «newLimit > capacity» или «?». */
    private fun connectFailure(e: Exception): String {
        val raw = e.message?.takeIf { it.isNotBlank() } ?: e.javaClass.simpleName
        return if (raw.contains("MAX_RECOVERY_ATTEMPTS") || raw.contains("claim interface", ignoreCase = true)) {
            "Флешка перестала отвечать при подключении ($raw)"
        } else {
            "Не удалось прочитать флешку ($raw)"
        }
    }

    /**
     * Полное переразбиение и форматирование ВСЕГО накопителя в MBR + один раздел FAT32 (см. formatDiskMbrFat32).
     * Работает и для уже смонтированной флешки, и для флешки в состоянии [needsFormat] (exFAT/NTFS/GPT+EFI/битый FAT).
     */
    fun format(@Suppress("UNUSED_PARAMETER") capacityBytes: Long, volumeLabel: String, log: (String) -> Unit): Result<FileSystem> {
        val disk = device ?: return Result.failure(IllegalStateException("Флешка не подключена"))
        return when (val result = formatDiskMbrFat32(disk.blockDevice, volumeLabel, log)) {
            is FormatResult.Success -> {
                fs = result.fs
                needsFormat = false
                needsFormatReason = null
                diskBytes = diskCapacityBytes(disk.blockDevice)
                noteSuccess(log)
                Result.success(result.fs)
            }
            is FormatResult.Failed -> {
                if (fallBackForFormat(IOException(result.reason), log)) {
                    format(0L, volumeLabel, log)
                } else {
                    noteFailure(result.reason)
                    Result.failure(IllegalStateException(result.reason))
                }
            }
        }
    }

    fun formatDisk(volumeLabel: String, log: (String) -> Unit): Result<FileSystem> =
        format(0L, volumeLabel, log)

    fun requireFs(): FileSystem = fs ?: error(
        if (needsFormat) "Флешка подключена, но не отформатирована в FAT32 — сначала нажмите «Форматировать флешку»"
        else "Флешка не подключена — сначала нужно её смонтировать"
    )

    fun capacityBytes(): Long = fs?.capacity ?: diskBytes

    /** Вставленная флешка, на которую разрешение появилось в течение [timeoutMs] после «отказа», или null. */
    private fun permittedFlashWithin(context: Context, timeoutMs: Long): UsbMassStorageDevice? {
        val usbManager = context.getSystemService(Context.USB_SERVICE) as? UsbManager ?: return null
        val deadline = System.currentTimeMillis() + timeoutMs
        while (true) {
            listMassStorageDevices(context).firstOrNull { usbManager.hasPermission(it.usbDevice) }?.let { return it }
            if (System.currentTimeMillis() >= deadline) return null
            Thread.sleep(300)
        }
    }

    private fun requestUsbPermissionBlocking(context: Context, device: UsbDevice): Boolean {
        val latch = CountDownLatch(1)
        var granted = false
        requestUsbPermission(context, device) { result ->
            granted = result
            latch.countDown()
        }
        latch.await(60, TimeUnit.SECONDS)
        return granted
    }
}
