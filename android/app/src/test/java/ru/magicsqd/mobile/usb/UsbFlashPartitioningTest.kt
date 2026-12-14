package ru.magicsqd.mobile.usb

import me.jahnen.libaums.core.driver.BlockDeviceDriver
import me.jahnen.libaums.core.partition.Partition
import me.jahnen.libaums.core.partition.PartitionTableEntry
import me.jahnen.libaums.core.partition.PartitionTableFactory
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * JVM-тесты разбора таблиц разделов (MBR / GPT / EFI / exFAT / NTFS / superfloppy / «призрачный GPT»)
 * и полного переразбиения диска в MBR + FAT32 поверх реального libaums (Fat32FileSystem + PartitionTableFactory).
 */
class UsbFlashPartitioningTest {

    /** Разреженный in-memory BlockDeviceDriver (512 Б/сектор): эмулирует 32–64 ГБ флешку в нескольких МБ RAM. */
    private class SparseBlockDevice(private val totalSectors: Long) : BlockDeviceDriver {
        private val sectors = HashMap<Long, ByteArray>()
        override val blockSize: Int = 512

        // Как в ScsiBlockDevice: blocks возвращает lastBlockAddress (totalSectors - 1).
        override val blocks: Long = totalSectors - 1L

        override fun init() {}

        override fun read(deviceOffset: Long, buffer: ByteBuffer) {
            require(buffer.remaining() % blockSize == 0) { "Unaligned read: ${buffer.remaining()}" }
            val count = buffer.remaining() / blockSize
            for (i in 0 until count) {
                val lba = deviceOffset + i
                require(lba in 0 until totalSectors) { "Read out of range: lba=$lba total=$totalSectors" }
                val data = sectors[lba] ?: ZERO_SECTOR
                buffer.put(data, 0, blockSize)
            }
        }

        override fun write(deviceOffset: Long, buffer: ByteBuffer) {
            require(buffer.remaining() % blockSize == 0) { "Unaligned write: ${buffer.remaining()}" }
            val count = buffer.remaining() / blockSize
            for (i in 0 until count) {
                val lba = deviceOffset + i
                require(lba in 0 until totalSectors) { "Write out of range: lba=$lba total=$totalSectors" }
                val data = ByteArray(blockSize)
                buffer.get(data, 0, blockSize)
                if (data.all { it == 0.toByte() }) sectors.remove(lba) else sectors[lba] = data
            }
        }

        fun writeSector(lba: Long, bytes: ByteArray) {
            require(bytes.size % blockSize == 0)
            write(lba, ByteBuffer.wrap(bytes.copyOf()))
        }

        fun readSector(lba: Long): ByteArray {
            val buf = ByteBuffer.allocate(blockSize)
            read(lba, buf)
            return buf.array()
        }

        companion object {
            private val ZERO_SECTOR = ByteArray(512)
        }
    }

    private val efiSystemGuid = byteArrayOf(
        0x28, 0x73, 0x2A, 0xC1.toByte(),
        0x1F, 0xF8.toByte(),
        0xD2.toByte(), 0x11,
        0xBA.toByte(), 0x4B,
        0x00, 0xA0.toByte(), 0xC9.toByte(), 0x3E, 0xC9.toByte(), 0x3B,
    )

    // Basic Data Partition GUID (Windows/macOS): EBD0A0A2-B9E5-4433-87C0-68B6B72699C7.
    private val basicDataGuid = byteArrayOf(
        0xA2.toByte(), 0xA0.toByte(), 0xD0.toByte(), 0xEB.toByte(),
        0xE5.toByte(), 0xB9.toByte(),
        0x33, 0x44,
        0x87.toByte(), 0xC0.toByte(),
        0x68, 0xB6.toByte(), 0xB7.toByte(), 0x26, 0x99.toByte(), 0xC7.toByte(),
    )

    // GUID с нулевым первым байтом (как HFS+ 48465300-... в little-endian — ломал GPT.kt в libaums!).
    private val zeroFirstByteGuid = byteArrayOf(
        0x00, 0x53, 0x46, 0x48,
        0x00, 0x00, 0x11, 0xAA.toByte(),
        0xAA.toByte(), 0x11, 0x00, 0x30, 0x65, 0x43, 0xEC.toByte(), 0xAC.toByte(),
    )

    private fun writeProtectiveMbr(disk: SparseBlockDevice, totalSectors: Long) {
        val mbr = ByteBuffer.allocate(512).order(ByteOrder.LITTLE_ENDIAN)
        mbr.position(446)
        mbr.put(0x00)
        mbr.put(byteArrayOf(0x00, 0x02, 0x00))
        mbr.put(0xEE.toByte())
        mbr.put(byteArrayOf(0xFF.toByte(), 0xFF.toByte(), 0xFF.toByte()))
        mbr.putInt(1)
        mbr.putInt(minOf(totalSectors - 1L, 0xFFFFFFFFL).toInt())
        mbr.position(510)
        mbr.put(0x55)
        mbr.put(0xAA.toByte())
        disk.writeSector(0L, mbr.array())
    }

    private fun writeGpt(
        disk: SparseBlockDevice,
        totalSectors: Long,
        entries: List<Triple<ByteArray, Long, Long>>, // (typeGuid, firstLba, lastLba)
    ) {
        val header = ByteBuffer.allocate(512).order(ByteOrder.LITTLE_ENDIAN)
        header.put("EFI PART".toByteArray(Charsets.US_ASCII))
        header.putInt(0x00010000) // revision
        header.putInt(92) // header size
        header.position(24)
        header.putLong(1L) // current LBA
        header.putLong(totalSectors - 1L) // backup LBA
        header.putLong(34L) // first usable
        header.putLong(totalSectors - 34L) // last usable
        header.position(72)
        header.putLong(2L) // partition entries start LBA
        header.putInt(128) // num entries
        header.putInt(128) // entry size
        disk.writeSector(1L, header.array())
        // Backup GPT header в последнем секторе.
        disk.writeSector(totalSectors - 1L, header.array())

        val table = ByteBuffer.allocate(32 * 512).order(ByteOrder.LITTLE_ENDIAN)
        entries.forEachIndexed { idx, (guid, firstLba, lastLba) ->
            val off = idx * 128
            table.position(off)
            table.put(guid)
            table.position(off + 32)
            table.putLong(firstLba)
            table.putLong(lastLba)
        }
        disk.writeSector(2L, table.array())
    }

    private fun writeValidFat32Partition(
        disk: SparseBlockDevice,
        startLba: Long,
        sectorCount: Long,
        label: String,
    ) {
        val layout = computeFat32Layout(sectorCount * 512L)
        val boot = buildBootSector(layout, 0x12345678, label, hiddenSectors = startLba.toInt())
        val fsInfo = buildFsInfoSector(layout.totalDataClusters - 1, nextFreeCluster = 3)
        val fat0 = buildFatFirstSector()
        disk.writeSector(startLba + 0L, boot)
        disk.writeSector(startLba + 6L, boot)
        disk.writeSector(startLba + 1L, fsInfo)
        disk.writeSector(startLba + 7L, fsInfo)
        for (copy in 0 until NUM_FATS) {
            disk.writeSector(startLba + layout.firstFatSector + copy * layout.fatSizeSectors, fat0)
        }
    }

    private fun writeOemBootSector(disk: SparseBlockDevice, startLba: Long, oem: String) {
        val sec = ByteArray(512)
        System.arraycopy(oem.toByteArray(Charsets.US_ASCII), 0, sec, 3, 8)
        sec[510] = 0x55
        sec[511] = 0xAA.toByte()
        disk.writeSector(startLba, sec)
    }

    @Test
    fun gptWithEfi200MbAndExfat_needsFormat_thenFormatsCleanlyToMbrFat32() {
        val totalSectors = 32L * 1024 * 1024 * 2 // 32 ГБ (67 108 864 секторов)
        val disk = SparseBlockDevice(totalSectors)
        val efiStart = 40L
        val efiSectors = 409_600L // 200 МБ — ровно как создаёт macOS Disk Utility!
        val dataStart = 411_648L
        val dataLast = totalSectors - 40L

        writeProtectiveMbr(disk, totalSectors)
        writeGpt(
            disk,
            totalSectors,
            listOf(
                Triple(efiSystemGuid, efiStart, efiStart + efiSectors - 1L),
                Triple(basicDataGuid, dataStart, dataLast),
            ),
        )
        writeValidFat32Partition(disk, efiStart, efiSectors, "EFI")
        writeOemBootSector(disk, dataStart, "EXFAT   ")
        // Кладём ненулевой мусор туда, где окажется 2-й сектор новой таблицы FAT — проверим, что форматтер его сотрёт!
        disk.writeSector(MBR_PARTITION_START_LBA + RESERVED_SECTORS + 5L, ByteArray(512) { 0xFF.toByte() })

        val logs = mutableListOf<String>()
        val before = inspectDisk(disk) { logs += it }
        assertTrue("Expected NeedsFormat, got $before", before is DiskInspection.NeedsFormat)
        before as DiskInspection.NeedsFormat
        assertEquals(PartitionScheme.GPT, before.scheme)
        assertEquals("exFAT", before.detectedFs)
        assertTrue("Reason should mention GPT/EFI: ${before.reason}", before.reason.contains("GPT") && before.reason.contains("EFI"))

        // Теперь форматируем весь диск в MBR + FAT32.
        val formatted = formatDiskMbrFat32(disk, "MAGICSQD") { logs += it }
        assertTrue("Format failed: $formatted", formatted is FormatResult.Success)
        formatted as FormatResult.Success

        // Primary GPT (LBA 1) и backup GPT (last LBA) должны быть полностью затёрты!
        assertFalse(String(disk.readSector(1L), 0, 8, Charsets.US_ASCII) == "EFI PART")
        assertFalse(String(disk.readSector(totalSectors - 1L), 0, 8, Charsets.US_ASCII) == "EFI PART")

        // Мусор в FAT-таблице (сектор +5) должен быть занулён!
        assertTrue(disk.readSector(MBR_PARTITION_START_LBA + RESERVED_SECTORS + 5L).all { it == 0.toByte() })

        // Штатный libaums PartitionTableFactory тоже видит ровно 1 MBR-раздел на LBA 2048.
        val libaumsTable = PartitionTableFactory.createPartitionTable(disk)
        assertEquals(1, libaumsTable.partitionTableEntries.size)
        assertEquals(MBR_PARTITION_START_LBA, libaumsTable.partitionTableEntries[0].logicalBlockAddress)

        // inspectDisk теперь сразу монтирует полные ~32 ГБ!
        val after = inspectDisk(disk) { logs += it }
        assertTrue("Expected Mounted after format, got $after", after is DiskInspection.Mounted)
        after as DiskInspection.Mounted
        assertEquals(PartitionScheme.MBR, after.scheme)
        assertTrue("Capacity must be >30 GB, got ${after.fs.capacity}", after.fs.capacity > 30L * 1024 * 1024 * 1024)

        // Запись и обратное чтение файла (6 МБ — выходит за пределы 1-го сектора FAT!) работают байт-в-байт.
        val payload = ByteArray(6 * 1024 * 1024) { (it * 31 + 7).toByte() }
        val file = after.fs.rootDirectory.createFile("test_stage.bin")
        file.write(0L, ByteBuffer.wrap(payload))
        file.close()
        val readBack = after.fs.rootDirectory.search("test_stage.bin")!!
        val readBuf = ByteBuffer.allocate(payload.size)
        readBack.read(0L, readBuf)
        assertArrayEquals(payload, readBuf.array())
    }

    @Test
    fun gptWithEfi200MbAndFat32Data_mountsMainDataPartitionNotEfi() {
        val totalSectors = 16L * 1024 * 1024 * 2 // 16 ГБ
        val disk = SparseBlockDevice(totalSectors)
        val efiStart = 40L
        val efiSectors = 409_600L // 200 МБ
        val dataStart = 411_648L
        val dataSectors = totalSectors - dataStart - 40L

        writeProtectiveMbr(disk, totalSectors)
        writeGpt(
            disk,
            totalSectors,
            listOf(
                Triple(efiSystemGuid, efiStart, efiStart + efiSectors - 1L),
                Triple(zeroFirstByteGuid, efiStart + efiSectors, dataStart - 1L), // ломал старый libaums GPT.kt!
                Triple(basicDataGuid, dataStart, dataStart + dataSectors - 1L),
            ),
        )
        writeValidFat32Partition(disk, efiStart, efiSectors, "EFI")
        writeValidFat32Partition(disk, dataStart, dataSectors, "FLASH16")

        val inspection = inspectDisk(disk) {}
        assertTrue("Expected Mounted, got $inspection", inspection is DiskInspection.Mounted)
        inspection as DiskInspection.Mounted
        assertEquals(PartitionScheme.GPT, inspection.scheme)
        assertTrue("Must mount 15+ GB data partition, not 200 MB EFI: ${inspection.fs.capacity}",
            inspection.fs.capacity > 14L * 1024 * 1024 * 1024)
    }

    @Test
    fun mbrFat32WithGhostGptSignatureInLba1_ignoresGhostGptAndMountsMbr() {
        val totalSectors = 16L * 1024 * 1024 * 2 // 16 ГБ
        val disk = SparseBlockDevice(totalSectors)
        val efiStart = 40L
        val efiSectors = 409_600L
        val mbrStart = 2048L
        val mbrSectors = totalSectors - mbrStart

        // Сначала на диске был GPT с 200 МБ EFI (остался мусор в LBA 1..33)...
        writeGpt(disk, totalSectors, listOf(Triple(efiSystemGuid, efiStart, efiStart + efiSectors - 1L)))
        writeValidFat32Partition(disk, efiStart, efiSectors, "EFI")
        // ...а потом утилита переписала LBA 0 на обычный MBR + FAT32 (не затерев LBA 1!).
        disk.writeSector(0L, buildMbrSector(mbrStart, mbrSectors))
        writeValidFat32Partition(disk, mbrStart, mbrSectors, "REALUSB")

        // В libaums PartitionTableFactory в этом месте ошибочно видел GPT (EFI 200 МБ), а наш inspectDisk берёт реальный MBR!
        val inspection = inspectDisk(disk) {}
        assertTrue("Expected Mounted via MBR, got $inspection", inspection is DiskInspection.Mounted)
        inspection as DiskInspection.Mounted
        assertEquals(PartitionScheme.MBR, inspection.scheme)
        assertTrue(inspection.note.orEmpty().contains("GPT"))
        assertTrue("Must mount full 16 GB MBR partition, got ${inspection.fs.capacity}",
            inspection.fs.capacity > 15L * 1024 * 1024 * 1024)
    }

    @Test
    fun mbrNtfs64Gb_detectsNtfsAndFormatsFull64GbToFat32() {
        val totalSectors = 64L * 1024 * 1024 * 2 // 64 ГБ
        val disk = SparseBlockDevice(totalSectors)
        disk.writeSector(0L, buildMbrSector(2048L, totalSectors - 2048L))
        writeOemBootSector(disk, 2048L, "NTFS    ")

        val before = inspectDisk(disk) {}
        assertTrue(before is DiskInspection.NeedsFormat)
        before as DiskInspection.NeedsFormat
        assertEquals("NTFS", before.detectedFs)

        val formatted = formatDiskMbrFat32(disk, "MAGICSQD") {}
        assertTrue("64 GB format failed: $formatted", formatted is FormatResult.Success)
        formatted as FormatResult.Success
        assertTrue("Capacity must be >60 GB, got ${formatted.fs.capacity}",
            formatted.fs.capacity > 60L * 1024 * 1024 * 1024)
    }

    @Test
    fun superfloppyFat32WithoutMbr_mountsDirectly() {
        val totalSectors = 8L * 1024 * 1024 * 2 // 8 ГБ
        val disk = SparseBlockDevice(totalSectors)
        writeValidFat32Partition(disk, 0L, totalSectors, "FLOPPY8")

        val inspection = inspectDisk(disk) {}
        assertTrue("Expected Mounted superfloppy, got $inspection", inspection is DiskInspection.Mounted)
        inspection as DiskInspection.Mounted
        assertEquals(PartitionScheme.SUPERFLOPPY, inspection.scheme)
        assertTrue(inspection.fs.capacity > 7L * 1024 * 1024 * 1024)
    }

    @Test
    fun unpartitionedZeroDisk_needsFormatAndFormatsCleanly() {
        val totalSectors = 4L * 1024 * 1024 * 2 // 4 ГБ
        val disk = SparseBlockDevice(totalSectors)

        val before = inspectDisk(disk) {}
        assertTrue(before is DiskInspection.NeedsFormat)
        before as DiskInspection.NeedsFormat
        assertEquals(PartitionScheme.NONE, before.scheme)

        val formatted = formatDiskMbrFat32(disk, "MAGICSQD") {}
        assertTrue("Zero disk format failed: $formatted", formatted is FormatResult.Success)
        val after = inspectDisk(disk) {}
        assertTrue(after is DiskInspection.Mounted)
    }

    @Test
    fun verifyWrittenFilesOnUsb_detectsMissingWrongSizeAndPassesWhenComplete() {
        val totalSectors = 8L * 1024 * 1024 * 2 // 8 ГБ
        val disk = SparseBlockDevice(totalSectors)
        val formatted = formatDiskMbrFat32(disk, "MAGICSQD") {}
        assertTrue("Format failed: $formatted", formatted is FormatResult.Success)
        val fs = (formatted as FormatResult.Success).fs

        // Имитируем структуру CarKit с вложенными папками: carkit.sh + carkit/for_install/carkit.apk + plugin/carkit_bridge.apk
        val shFile = fs.rootDirectory.createFile("carkit.sh")
        shFile.write(0L, ByteBuffer.wrap(ByteArray(128) { 0x41 }))
        shFile.close()

        val carkitDir = fs.rootDirectory.createDirectory("carkit")
        val forInstallDir = carkitDir.createDirectory("for_install")
        val apkFile = forInstallDir.createFile("carkit.apk")
        apkFile.write(0L, ByteBuffer.wrap(ByteArray(4096) { 0x5A }))
        apkFile.close()

        val pluginDir = fs.rootDirectory.createDirectory("plugin")
        val bridgeFile = pluginDir.createFile("carkit_bridge.apk")
        bridgeFile.write(0L, ByteBuffer.wrap(ByteArray(2048) { 0x33 }))
        bridgeFile.close()

        val logs = mutableListOf<String>()
        // 1. Все файлы на месте и размеры совпадают (проверяем также регистронезависимость FAT32).
        val ok = verifyWrittenFilesOnUsb(
            fs,
            listOf(
                "carkit.sh" to 128L,
                "CARKIT/FOR_INSTALL/CARKIT.APK" to 4096L,
                "plugin/carkit_bridge.apk" to 2048L,
            ),
            logs::add,
        )
        assertTrue("Expected no problems, got: $ok", ok.isEmpty())

        // 2. Один файл отсутствует, у другого не совпадает размер — оба обязаны пойматься!
        val problems = verifyWrittenFilesOnUsb(
            fs,
            listOf(
                "carkit.sh" to 128L,
                "carkit/for_install/carkit.apk" to 8192L, // реальный размер 4096
                "task_02_repair.sh" to 512L,             // файла нет на флешке
            ),
            logs::add,
        )
        assertEquals(2, problems.size)
        assertTrue(problems.any { "carkit/for_install/carkit.apk" in it && "4096" in it && "8192" in it })
        assertTrue(problems.any { "task_02_repair.sh" in it && "отсутствует" in it })
    }

    @Test
    fun formatDiskMbrFat32_neverExceeds16KbPerWrite() {
        val totalSectors = 32L * 1024 * 1024 * 2 // 32 ГБ (кластеры по 32 КБ, GPT 33 сектора)
        val inner = SparseBlockDevice(totalSectors)
        var maxWriteBytes = 0
        val checkedDisk = object : BlockDeviceDriver by inner {
            override fun write(deviceOffset: Long, buffer: ByteBuffer) {
                val n = buffer.remaining()
                if (n > maxWriteBytes) maxWriteBytes = n
                assertTrue("SCSI write exceeded 16 KB ($n bytes) at LBA=$deviceOffset", n <= 16 * 1024)
                inner.write(deviceOffset, buffer)
            }
        }
        val res = formatDiskMbrFat32(checkedDisk, "MAGICSQD") {}
        assertTrue("Format failed: $res", res is FormatResult.Success)
        assertTrue("Expected writes up to 16 KB, got max=$maxWriteBytes", maxWriteBytes in 512..(16 * 1024))
    }

    @Test
    fun formatDiskMbrFat32_failsFastOnMaxRecoveryAttemptsWithout18Retries() {
        val totalSectors = 32L * 1024 * 1024 * 2 // 32 ГБ
        val inner = SparseBlockDevice(totalSectors)
        var writeAttempts = 0
        val deadDisk = object : BlockDeviceDriver by inner {
            override fun write(deviceOffset: Long, buffer: ByteBuffer) {
                writeAttempts++
                throw java.io.IOException("MAX_RECOVERY_ATTEMPTS Exceeded while trying to transfer command to device")
            }
        }
        val logs = mutableListOf<String>()
        val res = formatDiskMbrFat32(deadDisk, "MAGICSQD") { logs += it }
        assertTrue("Expected Failed on dead transport, got $res", res is FormatResult.Failed)
        // Раньше цикл делал 18 попыток (16К→8К→4К→2К→1К→512Б × 3) до отката на стандартный USB (логи #24309/#24520/#24917).
        assertEquals("Should abort after 1 attempt on MAX_RECOVERY_ATTEMPTS", 1, writeAttempts)
        assertFalse("Should not shrink chunk size on MAX_RECOVERY_ATTEMPTS", logs.any { "уменьшаю блок" in it })
    }
}
