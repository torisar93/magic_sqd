package ru.magicsqd.mobile.usb

import android.hardware.usb.UsbConstants
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbEndpoint
import android.hardware.usb.UsbInterface
import android.hardware.usb.UsbManager
import me.jahnen.libaums.core.driver.BlockDeviceDriver
import me.jahnen.libaums.core.driver.BlockDeviceDriverFactory
import me.jahnen.libaums.core.fs.FileSystem
import me.jahnen.libaums.core.fs.fat32.Fat32FileSystem
import me.jahnen.libaums.core.partition.Partition
import me.jahnen.libaums.core.partition.PartitionTableEntry
import me.jahnen.libaums.core.usb.UsbCommunication
import java.io.Closeable
import java.io.IOException
import java.nio.ByteBuffer
import java.nio.ByteOrder

private const val USB_SUBCLASS_SCSI = 6
private const val USB_PROTOCOL_BULK_ONLY = 80
private const val MBR_TYPE_PROTECTIVE_GPT = 0xEE
private const val MBR_TYPE_EFI_SYSTEM = 0xEF
private const val MBR_TYPE_EXTENDED_CHS = 0x05
private const val MBR_TYPE_EXTENDED_LBA = 0x0F

// Раздел <= 300 МБ на диске >= 1 ГБ (в 4+ раза меньше всего диска) считаем служебным (EFI/boot),
// а не рабочим томом флешки — иначе приложение монтировало бы скрытый 200 МБ EFI-раздел.
private const val SERVICE_PARTITION_MAX_BYTES = 300L * 1024L * 1024L
private const val SERVICE_PARTITION_MIN_DISK_BYTES = 1024L * 1024L * 1024L

// EFI System Partition GUID: C12A7328-F81F-11D2-BA4B-00A0C93EC93B (little-endian mixed format).
private val GPT_GUID_EFI_SYSTEM = byteArrayOf(
    0x28, 0x73, 0x2A, 0xC1.toByte(),
    0x1F, 0xF8.toByte(),
    0xD2.toByte(), 0x11,
    0xBA.toByte(), 0x4B,
    0x00, 0xA0.toByte(), 0xC9.toByte(), 0x3E, 0xC9.toByte(), 0x3B,
)

// Microsoft Reserved Partition GUID: E3C9E316-0B5C-4DB8-817D-F92DF00215AE.
private val GPT_GUID_MS_RESERVED = byteArrayOf(
    0x16, 0xE3.toByte(), 0xC9.toByte(), 0xE3.toByte(),
    0x5C, 0x0B,
    0xB8.toByte(), 0x4D,
    0x81.toByte(), 0x7D,
    0xF9.toByte(), 0x2D, 0xF0.toByte(), 0x02, 0x15, 0xAE.toByte(),
)

/**
 * В libaums ScsiBlockDevice.blocks возвращает lastBlockAddress (LBA последнего сектора, без +1, и знаковым Int→Long).
 * Берём младшие 32 бита как беззнаковый lastLba — безопасно для флешек до 2 ТБ.
 */
internal fun diskLastLba(blockDevice: BlockDeviceDriver): Long = blockDevice.blocks and 0xFFFFFFFFL

internal fun diskTotalSectors(blockDevice: BlockDeviceDriver): Long {
    val last = diskLastLba(blockDevice)
    return if (last == 0L) 0L else last + 1L
}

internal fun diskCapacityBytes(blockDevice: BlockDeviceDriver): Long =
    diskTotalSectors(blockDevice) * blockDevice.blockSize.toLong()

internal enum class PartitionScheme(val title: String) {
    MBR("MBR"),
    GPT("GPT"),
    SUPERFLOPPY("без таблицы разделов"),
    NONE("не размечена"),
}

internal sealed class DiskInspection {
    data class Mounted(
        val partition: Partition,
        val fs: FileSystem,
        val diskBytes: Long,
        val scheme: PartitionScheme,
        val note: String? = null,
    ) : DiskInspection()

    data class NeedsFormat(
        val diskBytes: Long,
        val scheme: PartitionScheme,
        val detectedFs: String?,
        val reason: String,
    ) : DiskInspection()
}

private data class DiskCandidate(
    val startLba: Long,
    val sectorCount: Long,
    val partitionType: Int,
    val isService: Boolean,
)

internal class RawUsbDisk(
    val usbDevice: UsbDevice,
    val usbCommunication: UsbCommunication,
    val blockDevice: BlockDeviceDriver,
) : Closeable {
    override fun close() {
        try { usbCommunication.close() } catch (_: Throwable) { }
    }
}

private data class MassStorageEndpoints(
    val usbInterface: UsbInterface,
    val inEndpoint: UsbEndpoint,
    val outEndpoint: UsbEndpoint,
)

private fun findMassStorageEndpoints(device: UsbDevice): MassStorageEndpoints? {
    for (i in 0 until device.interfaceCount) {
        val iface = device.getInterface(i)
        if (iface.interfaceClass != UsbConstants.USB_CLASS_MASS_STORAGE ||
            iface.interfaceSubclass != USB_SUBCLASS_SCSI ||
            iface.interfaceProtocol != USB_PROTOCOL_BULK_ONLY
        ) continue
        var inEp: UsbEndpoint? = null
        var outEp: UsbEndpoint? = null
        for (e in 0 until iface.endpointCount) {
            val ep = iface.getEndpoint(e)
            if (ep.type != UsbConstants.USB_ENDPOINT_XFER_BULK) continue
            if (ep.direction == UsbConstants.USB_DIR_IN) inEp = ep else outEp = ep
        }
        if (inEp != null && outEp != null) return MassStorageEndpoints(iface, inEp, outEp)
    }
    return null
}

/**
 * Открывает сырой блочный доступ к USB-накопителю тем же транспортом (libusb или стандартный Android),
 * что и UsbMassStorageDevice, но БЕЗ привязки к бажному libaums GPT-парсеру и без отказа на exFAT/NTFS/GPT.
 */
internal fun openRawUsbDisk(
    usbManager: UsbManager,
    usbDevice: UsbDevice,
    transport: FlashTransport,
): RawUsbDisk {
    val endpoints = findMassStorageEndpoints(usbDevice)
        ?: throw IOException("У USB-устройства нет интерфейса накопителя (Mass Storage BOT)")
    val comm = FlashTransports.createCommunication(
        usbManager, usbDevice, endpoints.usbInterface, endpoints.outEndpoint, endpoints.inEndpoint, transport,
    )
    try {
        val maxLunBuf = ByteArray(1)
        val transferred = comm.controlTransfer(161, 254, 0, endpoints.usbInterface.id, maxLunBuf, 1)
        val maxLun = if (transferred >= 1) (maxLunBuf[0].toInt() and 0xFF).coerceAtMost(15) else 0

        var lastError: Exception? = null
        for (lun in 0..maxLun) {
            val blockDevice = BlockDeviceDriverFactory.createBlockDevice(comm, lun.toByte())
            try {
                blockDevice.init()
                if (blockDevice.blockSize > 0 && diskTotalSectors(blockDevice) > 0L) {
                    return RawUsbDisk(usbDevice, comm, blockDevice)
                }
            } catch (e: Exception) {
                lastError = e
            }
        }
        throw lastError ?: IOException(UsbFlashSession.PARTITIONS_PENDING)
    } catch (e: Throwable) {
        try { comm.close() } catch (_: Throwable) { }
        throw e
    }
}

/**
 * Читает таблицу разделов напрямую с сырого [BlockDeviceDriver], обходя 3 проблемы libaums 0.10.0:
 *  1) libaums проверяет GPT раньше MBR и без проверки protective MBR (0xEE) — из-за этого старый
 *     хвост "EFI PART" в LBA 1 перекрывал нормальный MBR и показывал несуществующий EFI 200 МБ;
 *  2) libaums GPT.read() обрывал цикл на первом нулевом байте 16-байтного Type GUID;
 *  3) на exFAT/NTFS/APFS/GPT-без-FAT32 libaums возвращал пустой список разделов и не давал отформатировать.
 */
internal fun inspectDisk(
    rawBlockDevice: BlockDeviceDriver,
    log: (String) -> Unit,
): DiskInspection {
    val blockSize = rawBlockDevice.blockSize
    val totalSectors = diskTotalSectors(rawBlockDevice)
    val diskBytes = totalSectors * blockSize.toLong()
    if (blockSize != BYTES_PER_SECTOR || totalSectors == 0L) {
        return DiskInspection.NeedsFormat(
            diskBytes = diskBytes,
            scheme = PartitionScheme.NONE,
            detectedFs = null,
            reason = "Флешка подключена, но не удалось определить её размер или размер сектора ($blockSize Б).",
        )
    }

    val sector0 = readSectors(rawBlockDevice, 0L, 1)
    val parsed = parsePartitionTable(rawBlockDevice, sector0, totalSectors, log)

    // Если в LBA 0 есть валидный MBR, а в LBA 1 завалялась старая сигнатура "EFI PART" (без protective 0xEE) —
    // фиксируем это в лог: именно такой диск раньше монтировался в libaums как «EFI 200 МБ».
    val ghostGpt = parsed.scheme == PartitionScheme.MBR && hasGptSignature(rawBlockDevice)

    // Сначала пробуем все НЕ-служебные разделы, начиная с самого большого.
    val dataCandidates = parsed.candidates.filter { !it.isService }.sortedByDescending { it.sectorCount }
    var skippedEfi = parsed.candidates.any { it.isService }
    var corruptedFat = false
    var detectedNonFat: String? = null

    for (cand in dataCandidates) {
        val entry = PartitionTableEntry(cand.partitionType, cand.startLba, cand.sectorCount)
        val partition = Partition(rawBlockDevice, entry)
        try {
            val fs = Fat32FileSystem.read(partition)
            if (fs != null) {
                if (isServiceFatPartition(fs, diskBytes)) {
                    skippedEfi = true
                    log(
                        "Пропущен служебный раздел '${fs.volumeLabel ?: ""}' " +
                            "(${formatBytesRu(fs.capacity)} при объёме накопителя ${formatBytesRu(diskBytes)})."
                    )
                    continue
                }
                val note = when {
                    ghostGpt -> "найден и проигнорирован остаток старой GPT в LBA 1"
                    parsed.scheme == PartitionScheme.GPT && skippedEfi -> "GPT, пропущен скрытый раздел EFI"
                    parsed.scheme == PartitionScheme.GPT -> "GPT"
                    parsed.scheme == PartitionScheme.SUPERFLOPPY -> "без таблицы разделов"
                    else -> null
                }
                return DiskInspection.Mounted(partition, fs, diskBytes, parsed.scheme, note)
            }
        } catch (_: OutOfMemoryError) {
            corruptedFat = true
            log("Повреждённая таблица FAT на разделе LBA=${cand.startLba} (OutOfMemoryError) — требуется форматирование.")
        } catch (e: Exception) {
            if (detectedNonFat == null) {
                detectedNonFat = sniffFilesystemName(rawBlockDevice, cand.startLba)
            }
            if (detectedNonFat == null && isFatBootSector(rawBlockDevice, cand.startLba)) {
                corruptedFat = true
                log("Повреждённый FAT32 на разделе LBA=${cand.startLba}: ${e.message}")
            }
        }
        if (detectedNonFat == null) {
            detectedNonFat = sniffFilesystemName(rawBlockDevice, cand.startLba)
        }
    }

    // Если кандидатов не нашлось, проверим сам LBA 0 на exFAT/NTFS (superfloppy exFAT/NTFS).
    if (detectedNonFat == null) {
        detectedNonFat = sniffFilesystemFromSector(sector0)
    }

    val sizeStr = formatBytesRu(diskBytes)
    val reason = when {
        corruptedFat ->
            "Флешка ($sizeStr) подключена, но её файловая система FAT32 повреждена. Нажмите «Форматировать флешку»."
        skippedEfi && detectedNonFat != null ->
            "Флешка ($sizeStr) в разметке GPT с разделом $detectedNonFat (и скрытым EFI 200 МБ). Нажмите «Форматировать флешку» для создания FAT32."
        skippedEfi ->
            "Флешка ($sizeStr) в разметке GPT (виден только скрытый раздел EFI 200 МБ, основной раздел не в FAT32). Нажмите «Форматировать флешку»."
        detectedNonFat != null ->
            "Флешка ($sizeStr) отформатирована в $detectedNonFat, а нужен FAT32. Нажмите «Форматировать флешку»."
        else ->
            "Флешка ($sizeStr) подключена, но на ней нет раздела FAT32 (${parsed.scheme.title}). Нажмите «Форматировать флешку»."
    }
    return DiskInspection.NeedsFormat(diskBytes, parsed.scheme, detectedNonFat, reason)
}

private data class ParsedTable(
    val scheme: PartitionScheme,
    val candidates: List<DiskCandidate>,
)

private fun parsePartitionTable(
    rawBlockDevice: BlockDeviceDriver,
    sector0: ByteArray,
    totalSectors: Long,
    log: (String) -> Unit,
): ParsedTable {
    val hasBootSig = sector0[510] == 0x55.toByte() && sector0[511] == 0xAA.toByte()
    val superfloppyFat = hasBootSig && isFat32BootSectorBytes(sector0)
    if (superfloppyFat) {
        return ParsedTable(
            scheme = PartitionScheme.SUPERFLOPPY,
            candidates = listOf(DiskCandidate(0L, totalSectors, -1, isService = false)),
        )
    }

    if (hasBootSig) {
        val mbrEntries = readMbrEntries(sector0, totalSectors)
        val hasProtectiveGpt = mbrEntries.any { it.partitionType == MBR_TYPE_PROTECTIVE_GPT }
        if (hasProtectiveGpt) {
            val gptEntries = readGptEntries(rawBlockDevice, totalSectors, log)
            if (gptEntries != null) {
                return ParsedTable(PartitionScheme.GPT, gptEntries)
            }
        }
        val normalMbr = mbrEntries.filter {
            it.partitionType != MBR_TYPE_PROTECTIVE_GPT &&
                it.partitionType != MBR_TYPE_EXTENDED_CHS &&
                it.partitionType != MBR_TYPE_EXTENDED_LBA
        }
        if (normalMbr.isNotEmpty()) {
            return ParsedTable(PartitionScheme.MBR, normalMbr)
        }
    }

    // Редкий случай: GPT без protective MBR (или нетипичный сектор 0, но валидный GPT в LBA 1).
    val fallbackGpt = readGptEntries(rawBlockDevice, totalSectors, log)
    if (fallbackGpt != null) {
        return ParsedTable(PartitionScheme.GPT, fallbackGpt)
    }

    return ParsedTable(PartitionScheme.NONE, emptyList())
}

private fun readMbrEntries(sector0: ByteArray, totalSectors: Long): List<DiskCandidate> {
    val buf = ByteBuffer.wrap(sector0).order(ByteOrder.LITTLE_ENDIAN)
    val result = mutableListOf<DiskCandidate>()
    for (i in 0 until 4) {
        val offset = 446 + i * 16
        val bootFlag = buf.get(offset).toInt() and 0xFF
        val type = buf.get(offset + 4).toInt() and 0xFF
        if (type == 0) continue
        // В валидной записи MBR bootFlag бывает только 0x00 или 0x80 — защищаемся от мусора/boot-кода.
        if (bootFlag != 0x00 && bootFlag != 0x80) return emptyList()
        val startLba = buf.getInt(offset + 8).toLong() and 0xFFFFFFFFL
        val sectorCount = buf.getInt(offset + 12).toLong() and 0xFFFFFFFFL
        if (startLba == 0L || sectorCount == 0L) continue
        if (type != MBR_TYPE_PROTECTIVE_GPT && startLba >= totalSectors) continue
        val clampedCount = minOf(sectorCount, (totalSectors - startLba).coerceAtLeast(1L))
        result += DiskCandidate(
            startLba = startLba,
            sectorCount = clampedCount,
            partitionType = type,
            isService = (type == MBR_TYPE_EFI_SYSTEM),
        )
    }
    return result
}

private fun hasGptSignature(rawBlockDevice: BlockDeviceDriver): Boolean = try {
    val sector1 = readSectors(rawBlockDevice, 1L, 1)
    String(sector1, 0, 8, Charsets.US_ASCII) == "EFI PART"
} catch (_: Exception) {
    false
}

private fun readGptEntries(
    rawBlockDevice: BlockDeviceDriver,
    totalSectors: Long,
    log: (String) -> Unit,
): List<DiskCandidate>? {
    val header = try { readSectors(rawBlockDevice, 1L, 1) } catch (_: Exception) { return null }
    if (String(header, 0, 8, Charsets.US_ASCII) != "EFI PART") return null

    val hBuf = ByteBuffer.wrap(header).order(ByteOrder.LITTLE_ENDIAN)
    val entriesLba = hBuf.getLong(72)
    val numEntries = (hBuf.getInt(80).toLong() and 0xFFFFFFFFL).coerceIn(0L, 128L).toInt()
    val entrySize = (hBuf.getInt(84).toLong() and 0xFFFFFFFFL).toInt()
    if (entriesLba <= 0L || entriesLba >= totalSectors || numEntries == 0 || entrySize < 128 || entrySize > 512) {
        return null
    }

    val totalBytes = numEntries * entrySize
    val sectorsToRead = (totalBytes + BYTES_PER_SECTOR - 1) / BYTES_PER_SECTOR
    val tableBytes = try {
        readSectors(rawBlockDevice, entriesLba, sectorsToRead)
    } catch (e: Exception) {
        log("Не удалось прочитать таблицу GPT (LBA=$entriesLba): ${e.message}")
        return null
    }
    val tBuf = ByteBuffer.wrap(tableBytes).order(ByteOrder.LITTLE_ENDIAN)
    val result = mutableListOf<DiskCandidate>()

    for (i in 0 until numEntries) {
        val off = i * entrySize
        // Проверяем ВСЕ 16 байт Type GUID (в отличие от libaums, который проверял только байт 0).
        var allZero = true
        for (b in 0 until 16) {
            if (tableBytes[off + b] != 0.toByte()) {
                allZero = false
                break
            }
        }
        if (allZero) continue

        val firstLba = tBuf.getLong(off + 32)
        val lastLba = tBuf.getLong(off + 40)
        if (firstLba <= 0L || lastLba < firstLba || firstLba >= totalSectors) continue

        val typeGuid = tableBytes.copyOfRange(off, off + 16)
        val isService = typeGuid.contentEquals(GPT_GUID_EFI_SYSTEM) || typeGuid.contentEquals(GPT_GUID_MS_RESERVED)
        val count = minOf(lastLba - firstLba + 1L, totalSectors - firstLba)
        result += DiskCandidate(
            startLba = firstLba,
            sectorCount = count,
            partitionType = -1,
            isService = isService,
        )
    }
    return result
}

private fun isServiceFatPartition(fs: FileSystem, diskBytes: Long): Boolean {
    val label = fs.volumeLabel?.trim().orEmpty()
    if (label.equals("EFI", ignoreCase = true) || label.equals("ESP", ignoreCase = true)) {
        if (diskBytes >= SERVICE_PARTITION_MIN_DISK_BYTES && fs.capacity <= SERVICE_PARTITION_MAX_BYTES) {
            return true
        }
    }
    return diskBytes >= SERVICE_PARTITION_MIN_DISK_BYTES &&
        fs.capacity <= SERVICE_PARTITION_MAX_BYTES &&
        fs.capacity * 4L < diskBytes
}

private fun readSectors(blockDevice: BlockDeviceDriver, lba: Long, count: Int): ByteArray {
    val buf = ByteBuffer.allocate(count * BYTES_PER_SECTOR)
    blockDevice.read(lba, buf)
    return buf.array()
}

private fun isFat32BootSectorBytes(sec: ByteArray): Boolean {
    if (sec.size < BYTES_PER_SECTOR) return false
    val buf = ByteBuffer.wrap(sec).order(ByteOrder.LITTLE_ENDIAN)
    val bytesPerSec = buf.getShort(11).toInt() and 0xFFFF
    val rootEntCnt = buf.getShort(17).toInt() and 0xFFFF
    val fatSz16 = buf.getShort(22).toInt() and 0xFFFF
    val fatSz32 = buf.getInt(36).toLong() and 0xFFFFFFFFL
    val fsType = String(sec, 82, 5, Charsets.US_ASCII)
    return bytesPerSec == BYTES_PER_SECTOR && rootEntCnt == 0 && fatSz16 == 0 && fatSz32 > 0L && fsType == "FAT32"
}

private fun isFatBootSector(blockDevice: BlockDeviceDriver, startLba: Long): Boolean = try {
    isFat32BootSectorBytes(readSectors(blockDevice, startLba, 1))
} catch (_: Exception) {
    false
}

private fun sniffFilesystemName(blockDevice: BlockDeviceDriver, startLba: Long): String? = try {
    sniffFilesystemFromSector(readSectors(blockDevice, startLba, 1))
} catch (_: Exception) {
    null
}

private fun sniffFilesystemFromSector(sec: ByteArray): String? {
    if (sec.size < 90) return null
    val oem = String(sec, 3, 8, Charsets.US_ASCII)
    return when {
        oem == "EXFAT   " -> "exFAT"
        oem == "NTFS    " -> "NTFS"
        String(sec, 54, 5, Charsets.US_ASCII) == "FAT16" -> "FAT16"
        String(sec, 54, 5, Charsets.US_ASCII) == "FAT12" -> "FAT12"
        else -> null
    }
}

internal fun formatBytesRu(bytes: Long): String = when {
    bytes >= 1024L * 1024L * 1024L -> "%.1f ГБ".format(bytes / (1024.0 * 1024.0 * 1024.0)).replace('.', ',')
    bytes >= 1024L * 1024L -> "${bytes / (1024L * 1024L)} МБ"
    else -> "$bytes Б"
}
