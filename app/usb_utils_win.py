"""Windows-реализация usb_utils — список дисков и безопасное форматирование
через WinAPI/PowerShell. См. usb_utils.py (диспетчер по sys.platform) и
usb_utils_mac.py (реализация через diskutil)."""
from __future__ import annotations
import ctypes
import json
import os
import re
import shutil
import string
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .adb_utils import find_powershell_path

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3

from .console_text import decode_console  # noqa: E402 — вывод format.com: OEM и ANSI вперемешку

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.GetLogicalDrives.argtypes = []
_kernel32.GetLogicalDrives.restype = ctypes.c_uint32

_kernel32.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
_kernel32.GetDriveTypeW.restype = ctypes.c_uint

_kernel32.GetVolumeInformationW.argtypes = [
    ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
    ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32),
    ctypes.POINTER(ctypes.c_uint32), ctypes.c_wchar_p, ctypes.c_uint32,
]
_kernel32.GetVolumeInformationW.restype = ctypes.c_bool

_kernel32.GetDiskFreeSpaceExW.argtypes = [
    ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulonglong),
    ctypes.POINTER(ctypes.c_ulonglong), ctypes.POINTER(ctypes.c_ulonglong),
]
_kernel32.GetDiskFreeSpaceExW.restype = ctypes.c_bool

_kernel32.GetOEMCP.argtypes = []
_kernel32.GetOEMCP.restype = ctypes.c_uint


@dataclass
class DriveInfo:
    letter: str  # например "E:"
    label: str
    total_bytes: int
    free_bytes: int

    @property
    def display(self):
        size_gb = self.total_bytes / (1024 ** 3)
        label = self.label or "без метки"
        return f"{self.letter}\\   [{label}]   {size_gb:.1f} ГБ"


def _drive_type(root: str) -> int:
    return _kernel32.GetDriveTypeW(root)


_DRIVE_TYPE_NAMES = {
    0: "UNKNOWN", 1: "NO_ROOT_DIR", 2: "REMOVABLE",
    3: "FIXED", 4: "REMOTE", 5: "CDROM", 6: "RAMDISK",
}


def list_drives(include_all: bool = False, base_dir: Path | None = None) -> list[DriveInfo]:
    """По умолчанию — только съёмные USB-флешки (DRIVE_REMOVABLE), как и
    раньше. include_all=True — галочка "Показать все диски" в диалоге:
    часть USB-флешек (особенно большого объёма) Windows определяет как
    DRIVE_FIXED, а не DRIVE_REMOVABLE (бит "removable media" не выставлен
    производителем в дескрипторе устройства) — тогда съёмная флешка вообще
    не появляется в обычном списке. Автоматически отличить такую флешку от
    настоящего внутреннего диска не всегда надёжно возможно, поэтому вместо
    попытки угадать — просто даём технику самому увидеть все локальные
    диски и выбрать нужный (как в аналогичных программах, например Rufus).
    Системный диск и диск, на котором лежит сама программа, не показываем
    в любом режиме — их форматирование в принципе невозможно (см.
    assert_safe_to_format), нет смысла даже предлагать выбрать."""
    system_drive = os.environ.get("SystemDrive", "C:").upper()
    app_drive = ""
    if base_dir is not None:
        try:
            app_drive = Path(base_dir).resolve().drive.upper()
        except OSError:
            pass

    drives = []
    bitmask = _kernel32.GetLogicalDrives()
    for i, letter in enumerate(string.ascii_uppercase):
        if not (bitmask >> i) & 1:
            continue
        root = f"{letter}:\\"
        drive_type = _drive_type(root)
        # Печатаем ДЛЯ ЛЮБОГО диска, не только съёмного — попадает в общий
        # "log everything" (см. main_web.py:_enable_debug_log_all,
        # перехватывает весь stdout) без отдельного флага debug_mode здесь:
        # sys.stdout у собранного exe всегда настоящий поток, даже без
        # консоли (проверено), print() безопасен в любой сборке.
        print(f"[usb_utils] {root} type={drive_type} ({_DRIVE_TYPE_NAMES.get(drive_type, 'UNKNOWN')})")

        wanted_types = (DRIVE_REMOVABLE, DRIVE_FIXED) if include_all else (DRIVE_REMOVABLE,)
        if drive_type not in wanted_types:
            continue
        letter_upper = f"{letter}:".upper()
        if letter_upper == system_drive or letter_upper == app_drive:
            continue

        volume_name_buf = ctypes.create_unicode_buffer(261)
        fs_name_buf = ctypes.create_unicode_buffer(261)
        ok = _kernel32.GetVolumeInformationW(
            root, volume_name_buf, len(volume_name_buf),
            None, None, None, fs_name_buf, len(fs_name_buf),
        )
        if not ok:
            print(f"[usb_utils] {root} GetVolumeInformationW failed (носитель не готов/не вставлен)")
            continue  # диск определён, но носитель не готов/не вставлен

        total_bytes = ctypes.c_ulonglong(0)
        free_bytes = ctypes.c_ulonglong(0)
        _kernel32.GetDiskFreeSpaceExW(root, ctypes.byref(free_bytes), ctypes.byref(total_bytes), None)

        drives.append(DriveInfo(
            letter=f"{letter}:",
            label=volume_name_buf.value,
            total_bytes=total_bytes.value,
            free_bytes=free_bytes.value,
        ))
    return drives


# Стандартное форматирование Windows не создаёт FAT32 на томе больше 32 ГБ.
_FAT32_FORMAT_LIMIT = 32 * 1024 ** 3


class UsbSafetyError(RuntimeError):
    pass


def assert_safe_to_format(letter: str, base_dir: Path):
    """letter вида 'E:'. Дополнительная проверка прямо перед форматированием.
    DRIVE_FIXED разрешён наравне с DRIVE_REMOVABLE — см. list_drives():
    диск с этим типом мог попасть в диалог только через явную галочку
    "Показать все диски", так что подставить сюда что-то не из списка
    (например, из консоли) всё равно нельзя — выбор всегда идёт через UI."""
    root = f"{letter}\\"
    if _drive_type(root) not in (DRIVE_REMOVABLE, DRIVE_FIXED):
        raise UsbSafetyError(
            f"Диск {letter} не определяется как локальный/съёмный диск. Форматирование отменено."
        )

    system_drive = os.environ.get("SystemDrive", "C:").upper()
    if letter.upper() == system_drive:
        raise UsbSafetyError("Нельзя форматировать системный диск.")

    try:
        app_drive = Path(base_dir).resolve().drive.upper()
    except OSError:
        app_drive = ""
    if app_drive and letter.upper() == app_drive:
        raise UsbSafetyError("Нельзя форматировать диск, на котором запущена сама программа.")


def format_drive(letter: str, filesystem: str, label: str, base_dir: Path, log=lambda m: None):
    """letter вида 'E:'. filesystem: 'FAT32', 'exFAT' или 'NTFS'.
    NTFS нужна некоторым магнитолам (метод TurboDog на Chery/Tenet); Windows
    (Format-Volume) умеет все три, ограничение «только до 32 ГБ» касается
    ТОЛЬКО FAT32 (проверка ниже), у exFAT/NTFS его нет."""
    if filesystem.upper() not in ("FAT32", "EXFAT", "NTFS"):
        raise RuntimeError(f"Неизвестная файловая система: {filesystem!r} (ожидалось FAT32, exFAT или NTFS).")
    assert_safe_to_format(letter, base_dir)
    drive_letter = letter.rstrip(":")
    safe_label = "".join(ch for ch in (label or "CARINSTALL") if ch.isalnum())[:11] or "CARINSTALL"

    if filesystem.upper() == "FAT32":
        total = ctypes.c_ulonglong(0)
        _kernel32.GetDiskFreeSpaceExW(f"{letter}\\", None, ctypes.byref(total), None)
        if total.value > _FAT32_FORMAT_LIMIT:
            # Format-Volume так и ответит «Size Not Supported» (логи №2943, №3000, №3012) — говорим сразу и понятно.
            raise RuntimeError(f"Windows форматирует в FAT32 только флешки до 32 ГБ, а {letter} — "
                               f"{total.value / 1024 ** 3:.1f} ГБ. Возьмите флешку до 32 ГБ или отформатируйте эту "
                               "в FAT32 сторонней программой (например, Rufus) и запишите без форматирования.")

    # GPT-флешку сначала переразмечаем в MBR — и там же форматируем (см. ensure_mbr).
    if ensure_mbr(drive_letter, filesystem, safe_label, log):
        log("Форматирование завершено.")
        return

    log(f"Форматирование {letter}\\ в {filesystem}...")
    # Вывод PowerShell — в UTF-8: иначе русская ошибка приходила кракозябрами (логи №3755, №7806).
    ps_command = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        f"Format-Volume -DriveLetter {drive_letter} -FileSystem {filesystem} "
        f"-NewFileSystemLabel '{safe_label}' -Confirm:$false -Force | Out-Null"
    )
    result = subprocess.run(
        [find_powershell_path(), "-NoProfile", "-NonInteractive", "-Command", ps_command],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=600, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        detail = _first_error_line(result.stderr or result.stdout)
        # Запасной способ — format.com (тот же FormatEx, что у «Форматировать…» в Проводнике): Format-Volume отвечает
        # «Invalid Parameter» на части флешек (логи №3915, №5100, №8339 — 29–58 ГБ, после магнитолы, все три ФС) и не
        # видит тома у части картридеров («нет объекта MSFT_Volume», №3755, №7806).
        log(f"Format-Volume не справился ({detail}) — форматирую командой format...")
        fallback = _format_com(drive_letter, filesystem, safe_label)
        if fallback.returncode != 0:
            raise RuntimeError(f"Не удалось отформатировать {letter}\\: {detail}; format: "
                               f"{_first_error_line(fallback.stdout + fallback.stderr) or f'код {fallback.returncode}'}")
    log("Форматирование завершено.")


# Хвост ошибки PowerShell после самого сообщения: место в команде, идентификаторы.
_PS_ERROR_TAIL = ("At line", "строка:", "+ ", "Activity ID", "Идентификатор действия")
# «Format-Volume : …», «Get-Partition : …» — ошибка командлета PowerShell (а не вывод format.com).
_PS_CMDLET_ERROR = re.compile(r"^[A-Za-z]+-[A-Za-z]+ : ")


def _first_error_line(text: str) -> str:
    """Суть ошибки одной строкой. PowerShell: сообщение до места в команде («At line»/«строка:») — длинное он
    переносит по ширине консоли посреди слова, поэтому куски склеиваются без пробела. format.com — последняя строка."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""
    if not _PS_CMDLET_ERROR.match(lines[0]):
        return lines[-1]
    head = [lines[0]]
    for line in lines[1:]:
        if line.startswith(_PS_ERROR_TAIL):
            break
        head.append(line)
    return "".join(head)


def _codepage(getter: str, default: str) -> str:
    try:
        encoding = f"cp{getattr(_kernel32, getter)()}"
        "".encode(encoding)
        return encoding
    except (AttributeError, LookupError, OSError, NameError):
        return default


def _format_com(drive_letter: str, filesystem: str, safe_label: str) -> subprocess.CompletedProcess:
    """format X: /FS: /Q /V: /X /Y — без вопросов (/Y — «продолжить форматирование?», /X — отключить том, если открыт;
    «вставьте диск и нажмите ВВОД» у съёмных — пустыми строками во вводе). Вывод — OEM и ANSI вперемешку (decode_console)."""
    fs = {"FAT32": "FAT32", "EXFAT": "exFAT", "NTFS": "NTFS"}[filesystem.upper()]
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "format.com"
    oem, ansi = _codepage("GetOEMCP", "cp866"), _codepage("GetACP", "cp1251")
    result = subprocess.run(
        [str(exe), f"{drive_letter}:", f"/FS:{fs}", "/Q", f"/V:{safe_label}", "/X", "/Y"],
        input=b"\r\n" * 3, capture_output=True, timeout=600, creationflags=CREATE_NO_WINDOW,
    )
    result.stdout = decode_console(result.stdout or b"", oem, ansi)
    result.stderr = decode_console(result.stderr or b"", oem, ansi)
    return result


# --- Разметка MBR -------------------------------------------------------------------------------------------------
# Магнитолы (Geely Coolray H30 и др.) читают только флешки с разметкой MBR, а большинство новых флешек — в GPT.
# Format-Volume и format.com меняют только файловую систему тома, разметку оставляют как была. Поэтому GPT-флешку
# переразмечаем целиком: MBR и один раздел на весь объём (так же делают Android — UsbFlashFormat.kt — и macOS —
# usb_utils_mac.format_drive).
_MBR_BUSES = {"USB", "SD", "MMC"}           # только съёмные носители: внешний USB-диск с GPT тоже USB, но см. ниже
_MBR_MAX_DISK = 2 * 1024 ** 4               # MBR не адресует больше 2 ТБ
_MBR_MAX_OTHER_PARTITIONS = 1024 ** 3       # служебные разделы GPT (MSR, EFI) — сотни МБ; больше — чьи-то данные
_MBR_FS = {"FAT32": "FAT32", "EXFAT": "exFAT", "NTFS": "NTFS"}
_MBR_DISK_CHANGED = "DISK_CHANGED"

_DISK_INFO_PS = (
    "[Console]::OutputEncoding = [Text.Encoding]::UTF8; $ErrorActionPreference = 'Stop'; "
    "$p = Get-Partition -DriveLetter __LETTER__; $d = $p | Get-Disk; "
    "$others = @(Get-Partition -DiskNumber $d.Number | Where-Object { $_.PartitionNumber -ne $p.PartitionNumber }); "
    "[pscustomobject]@{ Number = [int]$d.Number; Style = [string]$d.PartitionStyle; Bus = [string]$d.BusType; "
    "Size = [int64]$d.Size; IsSystem = [bool]$d.IsSystem; IsBoot = [bool]$d.IsBoot; "
    "OthersWithLetter = @($others | Where-Object { [int]$_.DriveLetter -ne 0 }).Count; "
    "OthersSize = [int64](($others | Measure-Object Size -Sum).Sum) } | ConvertTo-Json -Compress"
)

# Отдельным файлом, а не -Command: тот же скрипт при нехватке прав запускается повторно с повышением (UAC), а
# Start-Process -Verb RunAs не отдаёт вывод — результат пишется в файл. stage — докуда дошли: после «cleared» старой
# разметки уже нет, и откатываться на обычное форматирование нечем.
_REPARTITION_PS = r"""param([string]$ResultPath)
$ErrorActionPreference = 'Stop'
$stage = 'check'
function Save-Result($ok, $err) {
    [pscustomobject]@{ ok = $ok; stage = $stage; error = $err } | ConvertTo-Json -Compress |
        Set-Content -LiteralPath $ResultPath -Encoding UTF8
}
try {
    $d = Get-Partition -DriveLetter __LETTER__ | Get-Disk
    if ($d.Number -ne __NUMBER__ -or $d.IsSystem -or $d.IsBoot) { throw '__CHANGED__' }
    Clear-Disk -Number $d.Number -RemoveData -RemoveOEM -Confirm:$false
    $stage = 'cleared'
    $style = [string](Get-Disk -Number $d.Number).PartitionStyle
    if ($style -eq 'RAW') { Initialize-Disk -Number $d.Number -PartitionStyle MBR }
    elseif ($style -ne 'MBR') { Set-Disk -Number $d.Number -PartitionStyle MBR }
    $part = New-Partition -DiskNumber $d.Number -UseMaximumSize -MbrType __MBRTYPE__
    $stage = 'partitioned'
    $part | Format-Volume -FileSystem __FS__ -NewFileSystemLabel '__LABEL__' -Confirm:$false -Force | Out-Null
    $stage = 'formatted'
    $part = Get-Partition -DiskNumber $d.Number -PartitionNumber $part.PartitionNumber
    if ([string]$part.DriveLetter -ne '__LETTER__') { $part | Set-Partition -NewDriveLetter __LETTER__ }
    $stage = 'done'
    Save-Result $true ''
} catch {
    $cmd = if ($_.InvocationInfo -and $_.InvocationInfo.MyCommand) { $_.InvocationInfo.MyCommand.Name + ' : ' } else { '' }
    Save-Result $false ($cmd + $_.Exception.Message)
    exit 1
}
"""


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _disk_info(drive_letter: str) -> tuple[dict | None, str]:
    """Диск, на котором лежит том drive_letter: разметка, шина, размер, другие разделы. (None, ошибка) — если
    узнать не удалось: тогда разметку не трогаем."""
    try:
        result = subprocess.run(
            [find_powershell_path(), "-NoProfile", "-NonInteractive", "-Command",
             _DISK_INFO_PS.replace("__LETTER__", drive_letter)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if result.returncode != 0:
        return None, _first_error_line(result.stderr or result.stdout) or f"код {result.returncode}"
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    try:
        info = json.loads(lines[-1])
    except (IndexError, ValueError):
        return None, f"непонятный ответ: {(result.stdout or '').strip()[:200]}"
    return (info, "") if isinstance(info, dict) else (None, "непонятный ответ")


def _mbr_skip_reason(info: dict, filesystem: str) -> str | None:
    """Почему эту GPT-флешку переразмечать нельзя (None — можно). Стирается ВЕСЬ диск, а не только выбранный том —
    поэтому только съёмный носитель, на котором кроме этого тома нет ничего, кроме служебных разделов."""
    if info.get("IsSystem") or info.get("IsBoot"):
        return "это системный диск"
    bus = str(info.get("Bus") or "")
    if bus.upper() not in _MBR_BUSES:
        return f"это не флешка (шина {bus or 'неизвестна'})"
    size = int(info.get("Size") or 0)
    if size >= _MBR_MAX_DISK:
        return "объём больше 2 ТБ"
    if int(info.get("OthersWithLetter") or 0) > 0:
        return "на ней есть другие разделы с буквой диска"
    if int(info.get("OthersSize") or 0) > _MBR_MAX_OTHER_PARTITIONS:
        return "на ней есть другие разделы с данными"
    if filesystem.upper() == "FAT32" and size > _FAT32_FORMAT_LIMIT:
        return f"весь накопитель — {size / 1024 ** 3:.1f} ГБ, а Windows форматирует в FAT32 только до 32 ГБ"
    return None


def _run_repartition(script: Path, result_path: Path, elevated: bool) -> dict:
    """Запускает скрипт переразметки (с повышением прав — через UAC) и читает его результат."""
    result_path.unlink(missing_ok=True)
    powershell = find_powershell_path()
    if elevated:
        args = f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{script}" "{result_path}"'
        command = [powershell, "-NoProfile", "-NonInteractive", "-Command",
                   "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                   f"$p = Start-Process -FilePath {_ps_quote(powershell)} -ArgumentList {_ps_quote(args)} "
                   "-Verb RunAs -WindowStyle Hidden -Wait -PassThru; exit $p.ExitCode"]
    else:
        command = [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(script), str(result_path)]
    try:
        run = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=900, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
        run_error = _first_error_line(run.stderr or run.stdout) or f"код {run.returncode}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        run_error = str(exc)
    try:
        outcome = json.loads(result_path.read_text(encoding="utf-8-sig"))
        if isinstance(outcome, dict):
            return outcome
    except (OSError, ValueError):
        pass
    # Результата нет — скрипт не запустился (отказ в UAC, политика): диск не тронут.
    return {"ok": False, "stage": "check", "error": run_error}


def ensure_mbr(drive_letter: str, filesystem: str, safe_label: str, log=lambda m: None) -> bool:
    """drive_letter — без двоеточия. True — флешка переразмечена в MBR И отформатирована (форматировать ещё раз не
    нужно, буква та же). False — разметка уже MBR, переразмечать нельзя или не удалось, не тронув диск: вызывающий
    форматирует как обычно. RuntimeError — старая разметка стёрта, а новую довести до конца не удалось."""
    info, error = _disk_info(drive_letter)
    if info is None:
        log(f"Не удалось узнать разметку флешки ({error}) — форматирую без её проверки.")
        return False
    style = str(info.get("Style") or "").upper()
    if style == "MBR":
        return False
    reason = _mbr_skip_reason(info, filesystem)
    if reason:
        log(f"Флешка размечена в {style or '?'}, но {reason} — разметку не трогаю, только форматирую.")
        return False

    log(f"Флешка размечена в {style} — многие магнитолы читают только MBR. Переразмечаю флешку в MBR и форматирую в {filesystem}...")
    work_dir = Path(tempfile.mkdtemp(prefix="magicsqd_mbr_"))
    try:
        script = work_dir / "repartition.ps1"
        result_path = work_dir / "result.json"
        fs = _MBR_FS[filesystem.upper()]
        script.write_text(
            _REPARTITION_PS.replace("__LETTER__", drive_letter).replace("__NUMBER__", str(int(info["Number"])))
            .replace("__MBRTYPE__", "FAT32" if fs == "FAT32" else "IFS").replace("__FS__", fs)
            .replace("__CHANGED__", _MBR_DISK_CHANGED).replace("__LABEL__", safe_label.replace("'", "")),
            encoding="utf-8-sig")  # с BOM: без него Windows PowerShell 5.1 читает .ps1 в ANSI-кодировке
        outcome = _run_repartition(script, result_path, elevated=False)
        if not outcome.get("ok") and outcome.get("stage") == "check" \
                and _MBR_DISK_CHANGED not in str(outcome.get("error")):
            log(f"Без прав администратора не вышло ({_first_error_line(str(outcome.get('error')))}) — "
                "подтвердите запрос Windows на изменение флешки.")
            outcome = _run_repartition(script, result_path, elevated=True)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    if outcome.get("ok"):
        log("Флешка переразмечена в MBR.")
        return True
    error = _first_error_line(str(outcome.get("error") or "")) or "неизвестная ошибка"
    if outcome.get("stage") == "check":
        log(f"Сменить разметку на MBR не удалось ({error}) — форматирую без смены разметки.")
        return False
    if outcome.get("stage") == "formatted":
        raise RuntimeError(f"Флешка переразмечена в MBR и отформатирована, но не получила букву {drive_letter} "
                           f"({error}). Выньте флешку, вставьте снова, выберите её в списке и запишите без "
                           "форматирования.")
    raise RuntimeError(f"Старая разметка флешки стёрта, а новую создать не удалось ({error}). Выньте флешку и "
                       "вставьте снова; если она не появится в списке, отформатируйте её в Rufus (схема MBR) и "
                       "запишите без форматирования.")
