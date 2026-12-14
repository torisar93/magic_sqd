package ru.magicsqd.mobile.usb

import me.jahnen.libaums.core.driver.BlockDeviceDriver
import me.jahnen.libaums.core.partition.Partition
import me.jahnen.libaums.core.partition.PartitionTableEntry
import me.jahnen.libaums.core.partition.PartitionTableFactory
import ru.magicsqd.mobile.usb.libusb.LibusbException
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * Форматирование флешки в FAT32 "с нуля" — libaums (см. UsbFlashSpike.kt) умеет
 * только ЧИТАТЬ/писать файлы на уже существующей FAT32-файловой системе,
 * форматирования в библиотеке нет (`Fat32FileSystemCreator`/`Fat32BootSector`
 * внутри libaums имеют только `read()`, не `create`/`format`, и вдобавок
 * помечены `internal` — недоступны отсюда). Пишем свой минимальный FAT32-writer
 * поверх сырого `BlockDeviceDriver` (тут — `Partition`, который сам транслирует
 * offset'ы относительно начала раздела, так что таблицу разделов/MBR трогать
 * не нужно — только содержимое ВНУТРИ существующего раздела).
 *
 * Раскладка полей — по официальной спецификации Microsoft (fatgen103), СВЕРЕНА
 * (2026-08-21) byte-in-byte с hex-дампом boot sector'а/FSInfo реальной флешки
 * (~29.6GB), отформатированной проверенным сторонним Android-приложением —
 * см. dumpRawSectors(). Совпало почти всё (сигнатуры, RootClus, NumFATs,
 * RsvdSecCnt, Nxt_Free=3 — всё идентично); единственное расхождение —
 * BPB_HiddSec: реальный форматтер пишет 2048 (1MiB-выравнивание раздела),
 * мы пишем 0. Оставили 0 сознательно: узнать РЕАЛЬНОЕ смещение раздела на
 * диске из публичного API libaums нельзя (PartitionTableEntry — internal),
 * а хардкодить 2048 рискованно для флешек с другим выравниванием (в т.ч.
 * superfloppy без MBR, где HiddSec действительно должен быть 0). Поле
 * используется только для legacy BIOS/CHS-трансляции, современные ридеры
 * (включая embedded Linux в магнитолах) его не валидируют.
 *
 * В отличие от ADB здесь цена ошибки выше (испорченная файловая система может
 * потребовать ремонта через ПК), поэтому сразу после записи делаем
 * самопроверку — читаем результат обратно через ТОТ ЖЕ Fat32FileSystem.read(),
 * которым читает вся остальная часть приложения, и только это признаём
 * успехом.
 */

internal const val BYTES_PER_SECTOR = 512
internal const val RESERVED_SECTORS = 32
internal const val NUM_FATS = 2
internal const val MBR_PARTITION_START_LBA = 2048L
private const val MBR_TYPE_FAT32_LBA = 0x0C
private const val FAT32_MIN_CLUSTERS = 65525L
private const val FAT32_MAX_CLUSTERS = 268_435_445L
private const val GPT_CLEAR_SECTORS = 33
// 16 КБ за один SCSI WRITE(10): на стандартном Android USB-стеке (DEVICE_CONNECTION_SYNC) чанк 64 КБ
// вызывал IllegalArgumentException: newLimit > capacity: (131072 > 65536) внутри ScsiBlockDevice (логи v1.1.29).
private const val FAT_ZERO_CHUNK_SECTORS = 32

data class Fat32Layout(
    val totalSectors: Long,
    val sectorsPerCluster: Int,
    val fatSizeSectors: Long,
    val rootCluster: Int = 2,
) {
    val firstFatSector: Long get() = RESERVED_SECTORS.toLong()
    val firstDataSector: Long get() = RESERVED_SECTORS + NUM_FATS.toLong() * fatSizeSectors
    val dataSectors: Long get() = totalSectors - firstDataSector
    val totalDataClusters: Long get() = dataSectors / sectorsPerCluster
}

/**
 * Пороги сверены с byte-in-byte дампом boot sector'а реальной флешки (~29.6GB),
 * отформатированной проверенным сторонним Android-приложением: оно выбрало
 * 64 сектора/кластер (32KB), а не 32 (16KB), как в классической таблице
 * Microsoft для диапазона 16-32GB. Судя по всему у реальных мобильных
 * форматтеров порог проще: >16GB сразу 32KB, без промежуточной ступени.
 */
private fun pickSectorsPerCluster(totalBytes: Long): Int {
    val gb = 1024L * 1024 * 1024
    return when {
        totalBytes < 8L * gb -> 8   // 4KB
        totalBytes < 16L * gb -> 16 // 8KB
        else -> 64                  // 32KB (подтверждено эмпирически на >16GB)
    }
}

/** FATSz32 по формуле из fatgen103.doc (RootDirSectors всегда 0 для FAT32). */
private fun computeFatSize(totalSectors: Long, sectorsPerCluster: Int): Long {
    val tmpVal1 = totalSectors - RESERVED_SECTORS
    val tmpVal2 = (256L * sectorsPerCluster + NUM_FATS) / 2
    return (tmpVal1 + tmpVal2 - 1) / tmpVal2
}

fun computeFat32Layout(totalCapacityBytes: Long): Fat32Layout {
    val totalSectors = totalCapacityBytes / BYTES_PER_SECTOR
    var sectorsPerCluster = pickSectorsPerCluster(totalCapacityBytes)
    var fatSize = computeFatSize(totalSectors, sectorsPerCluster)
    var layout = Fat32Layout(totalSectors, sectorsPerCluster, fatSize)
    // Для небольших флешек (<512 МБ) при 4 КБ кластере может не хватить до минимума 65525 кластеров FAT32:
    // плавно уменьшаем размер кластера (2 КБ → 1 КБ → 512 Б), не затрагивая стандартные флешки >= 512 МБ.
    while (layout.totalDataClusters < FAT32_MIN_CLUSTERS && sectorsPerCluster > 1) {
        sectorsPerCluster /= 2
        fatSize = computeFatSize(totalSectors, sectorsPerCluster)
        layout = Fat32Layout(totalSectors, sectorsPerCluster, fatSize)
    }
    return layout
}

private fun sector(n: Int): ByteBuffer = ByteBuffer.allocate(n * BYTES_PER_SECTOR).order(ByteOrder.LITTLE_ENDIAN)

internal fun buildBootSector(
    layout: Fat32Layout,
    volumeSerial: Int,
    volumeLabel: String,
    hiddenSectors: Int = 0,
): ByteArray {
    val buf = sector(1)
    buf.put(byteArrayOf(0xEB.toByte(), 0x58, 0x90.toByte()))  // BS_jmpBoot
    buf.put("MSWIN4.1".toByteArray(Charsets.US_ASCII))    // BS_OEMName (8)
    buf.putShort(BYTES_PER_SECTOR.toShort())               // BPB_BytsPerSec
    buf.put(layout.sectorsPerCluster.toByte())             // BPB_SecPerClus
    buf.putShort(RESERVED_SECTORS.toShort())               // BPB_RsvdSecCnt
    buf.put(NUM_FATS.toByte())                             // BPB_NumFATs
    buf.putShort(0)                                        // BPB_RootEntCnt (0 для FAT32)
    buf.putShort(0)                                        // BPB_TotSec16 (0, см. TotSec32)
    buf.put(0xF8.toByte())                                 // BPB_Media
    buf.putShort(0)                                        // BPB_FATSz16 (0, см. FATSz32)
    buf.putShort(63)                                       // BPB_SecPerTrk (63 — сверено с реальным дампом)
    buf.putShort(255)                                      // BPB_NumHeads (255 — сверено с реальным дампом)
    buf.putInt(hiddenSectors)                              // BPB_HiddSec
    buf.putInt(layout.totalSectors.toInt())                // BPB_TotSec32
    buf.putInt(layout.fatSizeSectors.toInt())              // BPB_FATSz32
    buf.putShort(0)                                        // BPB_ExtFlags
    buf.putShort(0)                                        // BPB_FSVer
    buf.putInt(layout.rootCluster)                         // BPB_RootClus
    buf.putShort(1)                                        // BPB_FSInfo (сектор 1)
    buf.putShort(6)                                        // BPB_BkBootSec (сектор 6)
    buf.put(ByteArray(12))                                 // BPB_Reserved
    buf.put(0x80.toByte())                                 // BS_DrvNum
    buf.put(0)                                             // BS_Reserved1
    buf.put(0x29)                                          // BS_BootSig
    buf.putInt(volumeSerial)                               // BS_VolID
    val labelPadded = volumeLabel.uppercase().take(11).padEnd(11, ' ')
    buf.put(labelPadded.toByteArray(Charsets.US_ASCII))    // BS_VolLab (11)
    buf.put("FAT32   ".toByteArray(Charsets.US_ASCII))     // BS_FilSysType (8)
    buf.put(ByteArray(420))                                // boot code — не загрузочный том
    buf.put(0x55)
    buf.put(0xAA.toByte())                                 // сигнатура сектора
    return buf.array()
}

/**
 * Эталонный 512-байтный MBR (LBA 0) с единственным основным разделом FAT32 LBA (0x0C).
 * Совместим с автомагнитолами (Linux/QNX/Android), Windows, macOS и libaums.
 */
internal fun buildMbrSector(startLba: Long, sectorCount: Long): ByteArray {
    require(startLba in 1L..0xFFFFFFFFL) { "Invalid MBR startLba: $startLba" }
    require(sectorCount in 1L..0xFFFFFFFFL) { "Invalid MBR sectorCount: $sectorCount" }
    val buf = sector(1)
    // Запись раздела #0 начинается со смещения 446 (0x1BE).
    buf.position(446)
    buf.put(0x00)                                           // boot indicator (не загрузочный)
    buf.put(byteArrayOf(0xFE.toByte(), 0xFF.toByte(), 0xFF.toByte())) // start CHS (LBA)
    buf.put(MBR_TYPE_FAT32_LBA.toByte())                    // partition type 0x0C (FAT32 LBA)
    buf.put(byteArrayOf(0xFE.toByte(), 0xFF.toByte(), 0xFF.toByte())) // end CHS (LBA)
    buf.putInt(startLba.toInt())                            // relative start LBA
    buf.putInt(sectorCount.toInt())                         // total sectors in partition
    // Записи #1..#3 уже нулевые; сигнатура MBR 0x55AA в байтах 510..511.
    buf.position(510)
    buf.put(0x55)
    buf.put(0xAA.toByte())
    return buf.array()
}

internal fun buildFsInfoSector(freeClusterCount: Long, nextFreeCluster: Int): ByteArray {
    val buf = sector(1)
    buf.putInt(0x41615252)                  // LeadSig
    buf.put(ByteArray(480))                 // Reserved1
    buf.putInt(0x61417272)                  // StrucSig
    buf.putInt(freeClusterCount.toInt())    // Free_Count
    buf.putInt(nextFreeCluster)             // Nxt_Free
    buf.put(ByteArray(12))                  // Reserved2
    buf.putInt(-0x55AB0000)                 // TrailSig 0xAA550000 как знаковый Int
    return buf.array()
}

/** Первый сектор FAT: три служебных записи (0,1 — media/EOC, 2 — корневой каталог), остальное — нули (свободно). */
internal fun buildFatFirstSector(): ByteArray {
    val buf = sector(1)
    // ИСПРАВЛЕНО: изначально тут стояло -0x1/-0x7L.toInt(), что даёт 0xFFFFFFFF/0xFFFFFFF9 —
    // неверно. 0x0FFFFFF8 и 0x0FFFFFFF умещаются как ПОЛОЖИТЕЛЬНЫЕ Int (старший бит=0),
    // никакого трюка с отрицательными литералами тут не нужно.
    buf.putInt(0x0FFFFFF8)           // FAT[0] = media descriptor + все 1 (кроме служебных бит)
    buf.putInt(0x0FFFFFFF)           // FAT[1] = "чистое" размонтирование
    buf.putInt(0x0FFFFFFF)           // FAT[2] = корневой каталог — один кластер, EOC
    // остаток сектора уже нулевой (ByteBuffer.allocate заполняет нулями)
    return buf.array()
}

/**
 * Ретрай на случай, если MAX_RECOVERY_ATTEMPTS/транспортный сбой — временная
 * помеха (шумный OTG-переходник, флешка "задумалась"), а не системная
 * проблема. Небольшая пауза перед повтором — дать устройству прийти в себя.
 */
private fun writeWithRetry(partition: Partition, offset: Long, buffer: ByteBuffer, log: (String) -> Unit, attempts: Int = 3) {
    var lastError: Exception? = null
    repeat(attempts) { attempt ->
        try {
            buffer.rewind()
            partition.write(offset, buffer)
            return
        } catch (e: Exception) {
            lastError = e
            log("  (запись на offset=$offset упала, попытка ${attempt + 1}/$attempts: ${e.message})")
            Thread.sleep(300)
        }
    }
    throw lastError!!
}

sealed class FormatResult {
    // fs — та же файловая система, которую только что создали и проверили
    // чтением, чтобы вызывающий код мог сразу попробовать что-то на неё
    // записать В ТОЙ ЖЕ сессии, без переоткрытия устройства.
    data class Success(
        val layout: Fat32Layout,
        val fs: me.jahnen.libaums.core.fs.FileSystem,
        val partition: Partition? = null,
    ) : FormatResult()
    data class Failed(val reason: String) : FormatResult()
}

/**
 * Форматирует раздел в FAT32. РАЗРУШИТЕЛЬНАЯ операция — стирает все данные.
 * capacityBytes нужно взять ДО форматирования (например, из старого
 * FileSystem.capacity — см. readFlashInfo), т.к. Partition.blocks в libaums
 * возвращает размер ВСЕГО устройства, а не раздела (см. ByteBlockDevice —
 * blocks не корректируется на partition offset, это единственный надёжный
 * источник размера именно раздела, который доступен отсюда).
 */
fun formatFat32(
    partition: Partition,
    capacityBytes: Long,
    volumeLabel: String,
    log: (String) -> Unit,
): FormatResult {
    val layout = computeFat32Layout(capacityBytes)
    log("Layout: totalSectors=${layout.totalSectors} secPerClus=${layout.sectorsPerCluster} " +
        "fatSize=${layout.fatSizeSectors} firstDataSector=${layout.firstDataSector} " +
        "dataClusters=${layout.totalDataClusters}")

    if (layout.totalDataClusters < 65525) {
        return FormatResult.Failed(
            "Слишком мало кластеров для FAT32 (${layout.totalDataClusters}, нужно >=65525) — " +
                "либо неверно посчитан capacityBytes, либо флешка слишком маленькая."
        )
    }

    val volumeSerial = System.currentTimeMillis().toInt()

    try {
        val bootSector = buildBootSector(layout, volumeSerial, volumeLabel)
        val freeClusters = layout.totalDataClusters - 1 // минус корневой каталог
        val fsInfo = buildFsInfoSector(freeClusters, nextFreeCluster = 3)
        val fatFirstSector = buildFatFirstSector()
        val emptyRootDirCluster = ByteArray(layout.sectorsPerCluster * BYTES_PER_SECTOR)

        log("Пишу boot sector (0) и его копию (6)...")
        writeWithRetry(partition, 0L, ByteBuffer.wrap(bootSector), log)
        writeWithRetry(partition, 6L * BYTES_PER_SECTOR, ByteBuffer.wrap(bootSector), log)

        log("Пишу FSInfo (1) и его копию (7)...")
        writeWithRetry(partition, 1L * BYTES_PER_SECTOR, ByteBuffer.wrap(fsInfo), log)
        writeWithRetry(partition, 7L * BYTES_PER_SECTOR, ByteBuffer.wrap(fsInfo), log)

        // QUICK FORMAT — как и делают реальные приложения (реальный форматтер
        // отработал за ~1 секунду, что возможно ТОЛЬКО если он не зануляет
        // всю FAT-таблицу). Пишем только первый сектор каждой FAT-копии со
        // служебными записями (0,1 — media/EOC, 2 — корневой каталог);
        // остальные тысячи секторов НЕ трогаем — на них ничего не ссылается
        // из (пустого) корневого каталога, так что мусор от предыдущей
        // файловой системы там не мешает. Именно попытка явно занулить всю
        // таблицу (тысячи SCSI-записей подряд) раньше и подвешивала запись.
        log("Пишу первый сектор ${NUM_FATS} копий FAT (quick format, без зануления всей таблицы)...")
        for (fatCopy in 0 until NUM_FATS) {
            val fatStart = (layout.firstFatSector + fatCopy * layout.fatSizeSectors) * BYTES_PER_SECTOR
            writeWithRetry(partition, fatStart, ByteBuffer.wrap(fatFirstSector), log)
        }

        log("Пишу пустой корневой каталог...")
        val rootDirStart = layout.firstDataSector * BYTES_PER_SECTOR
        writeWithRetry(partition, rootDirStart, ByteBuffer.wrap(emptyRootDirCluster), log)

        log("Запись завершена, проверяю результат чтением через Fat32FileSystem...")
    } catch (e: Exception) {
        return FormatResult.Failed("Ошибка записи: ${e.javaClass.simpleName}: ${e.message}")
    }

    return try {
        val fs = me.jahnen.libaums.core.fs.fat32.Fat32FileSystem.read(partition)
        if (fs == null) {
            FormatResult.Failed("Отформатировано, но Fat32FileSystem.read() вернул null — результат нечитаем")
        } else {
            log("Самопроверка OK: volumeLabel='${fs.volumeLabel}' capacity=${fs.capacity} type=${fs.type}")
            FormatResult.Success(layout, fs)
        }
    } catch (e: Exception) {
        FormatResult.Failed("Отформатировано, но самопроверка чтением упала: ${e.javaClass.simpleName}: ${e.message}")
    }
}

/**
 * Диагностика: сырой hex-дамп boot sector'а (0) и FSInfo (1) флешки — ДО
 * попытки собственной записи. Даёт возможность отформатировать флешку
 * проверенным сторонним приложением и свериться байт-в-байт с тем, что
 * реально пишет рабочая реализация, прежде чем доверять своей.
 */
fun dumpRawSectors(partition: Partition, log: (String) -> Unit) {
    for (sectorNum in listOf(0, 1)) {
        val buf = ByteBuffer.allocate(BYTES_PER_SECTOR)
        partition.read(sectorNum.toLong() * BYTES_PER_SECTOR, buf)
        val bytes = buf.array()
        log("Сектор $sectorNum:")
        // по 16 байт на строку (обычный hexdump-формат) — иначе одна гигантская
        // строка обрежется в logcat/UI.
        bytes.toList().chunked(16).forEachIndexed { i, row ->
            val hex = row.joinToString(" ") { "%02X".format(it) }
            log("  +${(i * 16).toString().padStart(3)}: $hex")
        }
    }
}

/** Сбой самой USB-шины (libusb/SCSI уже исчерпал внутренние повторы): дробить чанк 16КБ→512Б (18 таймаутов,
 * логи #24309/#24465/#24520/#24726/#24917) бессмысленно — сразу отдаём ошибку наверх для отката на стандартный USB. */
private fun isTransportDeadError(e: Throwable): Boolean =
    generateSequence(e) { it.cause }.take(8).any {
        it is LibusbException || it.message?.contains("MAX_RECOVERY_ATTEMPTS") == true
    }

private fun writeBlocksWithRetry(
    blockDevice: BlockDeviceDriver,
    lba: Long,
    data: ByteArray,
    log: (String) -> Unit,
    attempts: Int = 3,
) {
    var lastError: Exception? = null
    repeat(attempts) { attempt ->
        try {
            // Свежий ByteBuffer на каждую попытку: libaums может изменить limit/position при сбое.
            blockDevice.write(lba, ByteBuffer.wrap(data))
            return
        } catch (e: Exception) {
            lastError = e
            log("  (запись LBA=$lba (${data.size} Б) упала, попытка ${attempt + 1}/$attempts: ${e.message})")
            if (isTransportDeadError(e)) throw e
            Thread.sleep(300)
        }
    }
    throw lastError!!
}

/**
 * Зануляет [sectorCount] секторов начиная с [startLba] безопасными чанками (до 16 КБ за один SCSI WRITE).
 * Если контроллер флешки не принимает даже 16 КБ, плавно уменьшает чанк вплоть до 1 сектора (512 Б).
 */
private fun zeroBlocksChunked(
    blockDevice: BlockDeviceDriver,
    startLba: Long,
    sectorCount: Long,
    log: (String) -> Unit,
) {
    var chunkSectors = FAT_ZERO_CHUNK_SECTORS
    var zeros = ByteArray(chunkSectors * BYTES_PER_SECTOR)
    var written = 0L
    while (written < sectorCount) {
        val count = minOf(chunkSectors.toLong(), sectorCount - written).toInt()
        val payload = if (count == chunkSectors) zeros else ByteArray(count * BYTES_PER_SECTOR)
        val lba = startLba + written
        try {
            writeBlocksWithRetry(blockDevice, lba, payload, log, attempts = 3)
            written += count
        } catch (e: Exception) {
            if (isTransportDeadError(e) || chunkSectors <= 1) throw e
            chunkSectors = (chunkSectors / 2).coerceAtLeast(1)
            zeros = ByteArray(chunkSectors * BYTES_PER_SECTOR)
            log("  (уменьшаю блок очистки до ${chunkSectors * BYTES_PER_SECTOR} Б)")
        }
    }
}

/**
 * Полное переразбиение и форматирование ВСЕГО USB-накопителя в чистую MBR + один раздел FAT32 (0x0C).
 *
 * Работает напрямую поверх сырого [BlockDeviceDriver] — НЕ требует, чтобы на флешке уже была FAT32:
 * одинаково пережёвывает exFAT, NTFS, APFS, GPT с 200 МБ EFI-разделом, MBR с «призрачным» заголовком
 * GPT в LBA 1, неразмеченные флешки и флешки с повреждённой таблицей FAT.
 *
 * Очищает primary GPT (LBA 1..33) и backup GPT в хвосте диска, чтобы ни libaums, ни macOS/Windows,
 * ни автомагнитола больше не видели старую разметку GPT; затем очищает обе таблицы FAT большими
 * чанками по 64 КБ (без мусора от прошлой exFAT/NTFS) и проверяет результат чтением через libaums.
 */
fun formatDiskMbrFat32(
    rawBlockDevice: BlockDeviceDriver,
    volumeLabel: String,
    log: (String) -> Unit,
): FormatResult {
    val blockSize = rawBlockDevice.blockSize
    if (blockSize != BYTES_PER_SECTOR) {
        return FormatResult.Failed("Неподдерживаемый размер сектора накопителя: $blockSize байт (ожидается 512).")
    }
    val lastLba = diskLastLba(rawBlockDevice)
    val totalDiskSectors = lastLba + 1L
    if (totalDiskSectors <= MBR_PARTITION_START_LBA + 66_000L) {
        return FormatResult.Failed(
            "Слишком маленький накопитель (${totalDiskSectors * BYTES_PER_SECTOR / (1024 * 1024)} МБ) для FAT32."
        )
    }

    // Ограничиваем раздел 2^31-1 секторами (~1 ТБ): libaums MasterBootRecord.read() читает sectorCount
    // знаковым getInt().toLong(). Для всех флешек 1–512 ГБ это 100% полного объёма накопителя.
    val partitionSectors = minOf(totalDiskSectors - MBR_PARTITION_START_LBA, Int.MAX_VALUE.toLong())
    val partitionBytes = partitionSectors * BYTES_PER_SECTOR
    val layout = computeFat32Layout(partitionBytes)
    val diskGb = (totalDiskSectors * BYTES_PER_SECTOR) / (1024.0 * 1024.0 * 1024.0)
    log(
        "Форматирование всего накопителя в MBR + FAT32 (%.1f ГБ): ".format(diskGb) +
            "startLba=$MBR_PARTITION_START_LBA totalSectors=${layout.totalSectors} " +
            "secPerClus=${layout.sectorsPerCluster} fatSize=${layout.fatSizeSectors} " +
            "dataClusters=${layout.totalDataClusters}"
    )

    if (layout.totalDataClusters !in FAT32_MIN_CLUSTERS..FAT32_MAX_CLUSTERS) {
        return FormatResult.Failed(
            "Некорректное число кластеров FAT32 (${layout.totalDataClusters}, допустимо $FAT32_MIN_CLUSTERS..$FAT32_MAX_CLUSTERS)."
        )
    }

    val volumeSerial = System.currentTimeMillis().toInt()
    val partitionEntry = PartitionTableEntry(MBR_TYPE_FAT32_LBA, MBR_PARTITION_START_LBA, partitionSectors)

    try {
        // 1. Затираем возможный primary GPT (LBA 1..33) и backup GPT в конце диска чанками <= 16 КБ.
        log("Очищаю старую разметку (GPT/MBR)...")
        zeroBlocksChunked(rawBlockDevice, 1L, GPT_CLEAR_SECTORS.toLong(), log)
        if (lastLba > MBR_PARTITION_START_LBA + GPT_CLEAR_SECTORS + 64L) {
            try {
                val backupStart = lastLba - (GPT_CLEAR_SECTORS - 1)
                zeroBlocksChunked(rawBlockDevice, backupStart, GPT_CLEAR_SECTORS.toLong(), log)
            } catch (e: Exception) {
                log("  (резервная копия GPT в конце диска не затёрлась: ${e.message} — продолжаю)")
            }
        }

        // 2. Пишем чистую таблицу MBR в LBA 0 с единственным разделом FAT32 LBA (0x0C).
        log("Пишу новую таблицу разделов MBR (1 раздел FAT32)...")
        val mbr = buildMbrSector(MBR_PARTITION_START_LBA, partitionSectors)
        writeBlocksWithRetry(rawBlockDevice, 0L, mbr, log)

        // 3. Пишем загрузочный сектор FAT32, FSInfo и их резервные копии.
        val bootSector = buildBootSector(layout, volumeSerial, volumeLabel, hiddenSectors = MBR_PARTITION_START_LBA.toInt())
        val fsInfo = buildFsInfoSector(layout.totalDataClusters - 1, nextFreeCluster = 3)
        val fatFirstSector = buildFatFirstSector()

        log("Пишу загрузочный сектор FAT32 и FSInfo...")
        writeBlocksWithRetry(rawBlockDevice, MBR_PARTITION_START_LBA + 0L, bootSector, log)
        writeBlocksWithRetry(rawBlockDevice, MBR_PARTITION_START_LBA + 6L, bootSector, log)
        writeBlocksWithRetry(rawBlockDevice, MBR_PARTITION_START_LBA + 1L, fsInfo, log)
        writeBlocksWithRetry(rawBlockDevice, MBR_PARTITION_START_LBA + 7L, fsInfo, log)

        // 4. Записываем и очищаем обе копии таблицы FAT большими чанками — иначе мусор от
        // старой exFAT/NTFS/APFS воспринимался бы как занятые кластеры.
        val fatMb = (NUM_FATS * layout.fatSizeSectors * BYTES_PER_SECTOR) / (1024.0 * 1024.0)
        log("Очищаю таблицы FAT (%.1f МБ)...".format(fatMb))
        for (fatCopy in 0 until NUM_FATS) {
            val fatStartLba = MBR_PARTITION_START_LBA + layout.firstFatSector + fatCopy * layout.fatSizeSectors
            writeBlocksWithRetry(rawBlockDevice, fatStartLba, fatFirstSector, log)
            if (layout.fatSizeSectors > 1L) {
                zeroBlocksChunked(rawBlockDevice, fatStartLba + 1L, layout.fatSizeSectors - 1L, log)
            }
        }

        // 5. Пишем пустой корневой каталог (кластер 2) чанками <= 16 КБ (для >16 ГБ кластер = 32 КБ).
        log("Пишу пустой корневой каталог...")
        zeroBlocksChunked(rawBlockDevice, MBR_PARTITION_START_LBA + layout.firstDataSector, layout.sectorsPerCluster.toLong(), log)

        log("Запись завершена, проверяю разметку и файловую систему...")
    } catch (e: Exception) {
        return FormatResult.Failed("Ошибка записи при форматировании: ${e.javaClass.simpleName}: ${e.message}")
    }

    return try {
        val table = PartitionTableFactory.createPartitionTable(rawBlockDevice)
        val firstEntry = table.partitionTableEntries.firstOrNull()
            ?: return FormatResult.Failed("Отформатировано, но таблица разделов MBR не прочиталась обратно.")
        if (firstEntry.logicalBlockAddress != MBR_PARTITION_START_LBA) {
            return FormatResult.Failed(
                "Отформатировано, но прочитался неожиданный раздел (LBA=${firstEntry.logicalBlockAddress}, ожидалось $MBR_PARTITION_START_LBA)."
            )
        }
        val partition = Partition(rawBlockDevice, partitionEntry)
        val fs = me.jahnen.libaums.core.fs.fat32.Fat32FileSystem.read(partition)
            ?: return FormatResult.Failed("Отформатировано, но Fat32FileSystem.read() вернул null — результат нечитаем.")
        log("Самопроверка OK: MBR+FAT32, volumeLabel='${fs.volumeLabel}' capacity=${fs.capacity}")
        FormatResult.Success(layout, fs, partition)
    } catch (e: Exception) {
        FormatResult.Failed("Отформатировано, но самопроверка чтением упала: ${e.javaClass.simpleName}: ${e.message}")
    }
}
