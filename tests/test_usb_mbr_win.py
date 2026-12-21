"""Флешка в GPT: многие магнитолы (Geely Coolray H30 и др.) читают только MBR, а Format-Volume/format.com разметку не
меняют — перед форматированием ПК переразмечает GPT-флешку целиком в MBR (usb_utils_win.ensure_mbr), без прав
администратора не вышло — через запрос UAC, отказали — форматирует как раньше. Модуль Windows-only: ctypes.WinDLL
подменяется."""
from __future__ import annotations
import ctypes
import importlib
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

GPT_FLASH = {"Number": 3, "Style": "GPT", "Bus": "USB", "Size": 16 * 1024 ** 3, "IsSystem": False, "IsBoot": False,
             "OthersWithLetter": 0, "OthersSize": 0}


@pytest.fixture()
def win(monkeypatch):
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: mock.MagicMock(), raising=False)
    sys.modules.pop("app.usb_utils_win", None)
    module = importlib.import_module("app.usb_utils_win")
    module._kernel32.GetOEMCP.return_value = 866
    module._kernel32.GetDiskFreeSpaceExW.side_effect = None  # объём тома 0 — проверка «FAT32 до 32 ГБ» проходит
    monkeypatch.setattr(module, "assert_safe_to_format", lambda letter, base_dir: None)
    monkeypatch.setattr(module, "find_powershell_path", lambda: "powershell.exe")
    yield module
    sys.modules.pop("app.usb_utils_win", None)


def _repartition(outcomes, calls):
    """Подмена _run_repartition: запоминает (текст скрипта, elevated) и отдаёт заготовленные результаты."""
    def run(script, result_path, elevated):
        calls.append((script.read_text(encoding="utf-8-sig"), elevated, script.read_bytes()[:3]))
        return outcomes.pop(0)
    return run


def test_mbr_flash_is_left_alone(win, monkeypatch):
    monkeypatch.setattr(win, "_disk_info", lambda letter: ({**GPT_FLASH, "Style": "MBR"}, ""))
    monkeypatch.setattr(win, "_run_repartition", mock.Mock(side_effect=AssertionError("не должен вызываться")))
    log = []
    assert win.ensure_mbr("E", "FAT32", "Coolray", log.append) is False
    assert log == []


def test_gpt_flash_repartitioned_and_formatted(win, monkeypatch):
    calls = []
    monkeypatch.setattr(win, "_disk_info", lambda letter: (GPT_FLASH, ""))
    monkeypatch.setattr(win, "_run_repartition", _repartition([{"ok": True, "stage": "done", "error": ""}], calls))
    runs = []
    monkeypatch.setattr(win.subprocess, "run", lambda *a, **k: runs.append(a))  # Format-Volume больше не нужен
    log = []
    win.format_drive("E:", "FAT32", "Кулрей", Path("C:/app"), log.append)
    assert runs == []
    script, elevated, bom = calls[0]
    assert elevated is False and bom == b"\xef\xbb\xbf"  # с BOM — иначе PowerShell 5.1 читает кириллицу как ANSI
    assert "Get-Partition -DriveLetter E | Get-Disk" in script and "$d.Number -ne 3" in script
    assert "-MbrType FAT32" in script and "Format-Volume -FileSystem FAT32 -NewFileSystemLabel 'Кулрей'" in script
    assert "Set-Partition -NewDriveLetter E" in script and "__" not in script
    assert log == ["Флешка размечена в GPT — многие магнитолы читают только MBR. Переразмечаю флешку в MBR и "
                   "форматирую в FAT32...", "Флешка переразмечена в MBR.", "Форматирование завершено."]


def test_exfat_partition_type_is_ifs(win, monkeypatch):
    calls = []
    monkeypatch.setattr(win, "_disk_info", lambda letter: ({**GPT_FLASH, "Size": 64 * 1024 ** 3}, ""))
    monkeypatch.setattr(win, "_run_repartition", _repartition([{"ok": True, "stage": "done"}], calls))
    assert win.ensure_mbr("F", "EXFAT", "X", lambda m: None) is True
    assert "-MbrType IFS" in calls[0][0] and "-FileSystem exFAT" in calls[0][0]


def test_access_denied_retries_elevated(win, monkeypatch):
    calls = []
    monkeypatch.setattr(win, "_disk_info", lambda letter: (GPT_FLASH, ""))
    monkeypatch.setattr(win, "_run_repartition", _repartition(
        [{"ok": False, "stage": "check", "error": "Clear-Disk : Отказано в доступе."},
         {"ok": True, "stage": "done", "error": ""}], calls))
    log = []
    assert win.ensure_mbr("E", "FAT32", "X", log.append) is True
    assert [c[1] for c in calls] == [False, True]
    assert log[1] == ("Без прав администратора не вышло (Clear-Disk : Отказано в доступе.) — подтвердите запрос "
                      "Windows на изменение флешки.")


def test_uac_refused_falls_back_to_plain_format(win, monkeypatch):
    monkeypatch.setattr(win, "_disk_info", lambda letter: (GPT_FLASH, ""))
    monkeypatch.setattr(win, "_run_repartition", _repartition(
        [{"ok": False, "stage": "check", "error": "Clear-Disk : Отказано в доступе."},
         {"ok": False, "stage": "check", "error": "Start-Process : Операция была отменена пользователем."}], []))
    runs = []
    monkeypatch.setattr(win.subprocess, "run",
                        lambda cmd, **k: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    log = []
    win.format_drive("E:", "FAT32", "X", Path("C:/app"), log.append)
    assert len(runs) == 1 and "Format-Volume -DriveLetter E" in runs[0][-1]
    assert log[-3:] == ["Сменить разметку на MBR не удалось (Start-Process : Операция была отменена пользователем.) — "
                        "форматирую без смены разметки.", "Форматирование E:\\ в FAT32...", "Форматирование завершено."]


def test_changed_disk_is_not_retried_elevated(win, monkeypatch):
    calls = []
    monkeypatch.setattr(win, "_disk_info", lambda letter: (GPT_FLASH, ""))
    monkeypatch.setattr(win, "_run_repartition", _repartition(
        [{"ok": False, "stage": "check", "error": win._MBR_DISK_CHANGED}], calls))
    assert win.ensure_mbr("E", "FAT32", "X", lambda m: None) is False
    assert len(calls) == 1


@pytest.mark.parametrize("stage, fragment", [("cleared", "Старая разметка флешки стёрта"),
                                             ("partitioned", "Старая разметка флешки стёрта"),
                                             ("formatted", "не получила букву E")])
def test_failure_after_wipe_is_an_error(win, monkeypatch, stage, fragment):
    monkeypatch.setattr(win, "_disk_info", lambda letter: (GPT_FLASH, ""))
    monkeypatch.setattr(win, "_run_repartition", _repartition(
        [{"ok": False, "stage": stage, "error": "New-Partition : Not Supported"}], []))
    with pytest.raises(RuntimeError) as error:
        win.ensure_mbr("E", "FAT32", "X", lambda m: None)
    assert fragment in str(error.value) and "New-Partition : Not Supported" in str(error.value)


@pytest.mark.parametrize("change, reason", [
    ({"Bus": "SATA"}, "это не флешка (шина SATA)"),
    ({"IsBoot": True}, "это системный диск"),
    ({"OthersWithLetter": 1}, "на ней есть другие разделы с буквой диска"),
    ({"OthersSize": 5 * 1024 ** 3}, "на ней есть другие разделы с данными"),
    ({"Size": 3 * 1024 ** 4}, "объём больше 2 ТБ"),
    ({"Size": 64 * 1024 ** 3}, "весь накопитель — 64.0 ГБ, а Windows форматирует в FAT32 только до 32 ГБ"),
])
def test_unsafe_disks_are_not_repartitioned(win, monkeypatch, change, reason):
    monkeypatch.setattr(win, "_disk_info", lambda letter: ({**GPT_FLASH, **change}, ""))
    monkeypatch.setattr(win, "_run_repartition", mock.Mock(side_effect=AssertionError("не должен вызываться")))
    log = []
    assert win.ensure_mbr("E", "FAT32", "X", log.append) is False
    assert log == [f"Флешка размечена в GPT, но {reason} — разметку не трогаю, только форматирую."]


def test_small_service_partitions_allowed(win):
    assert win._mbr_skip_reason({**GPT_FLASH, "OthersSize": 128 * 1024 ** 2}, "FAT32") is None


def test_unknown_disk_info_falls_back(win, monkeypatch):
    monkeypatch.setattr(win, "_disk_info", lambda letter: (None, "Get-Partition : нет такого"))
    log = []
    assert win.ensure_mbr("E", "FAT32", "X", log.append) is False
    assert log == ["Не удалось узнать разметку флешки (Get-Partition : нет такого) — форматирую без её проверки."]


def test_disk_info_parses_last_json_line(win, monkeypatch):
    out = "WARNING: что-то\n" + json.dumps(GPT_FLASH) + "\n"
    monkeypatch.setattr(win.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, out, ""))
    assert win._disk_info("E") == (GPT_FLASH, "")
    err = ('Get-Partition : Не найдены объекты MSFT_Partition со свойством "DriveLetter", равным "Q".\n'
           "строка:1 знак:80\n+ FullyQualifiedErrorId : CmdletizationQuery_NotFound_DriveLetter,Get-Partition\n")
    monkeypatch.setattr(win.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, "", err))
    assert win._disk_info("Q") == (None, 'Get-Partition : Не найдены объекты MSFT_Partition со свойством '
                                         '"DriveLetter", равным "Q".')


def test_run_repartition_reads_result_or_reports_untouched(win, monkeypatch, tmp_path):
    script, result = tmp_path / "s.ps1", tmp_path / "r.json"
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        result.write_text(json.dumps({"ok": True, "stage": "done", "error": ""}), encoding="utf-8-sig")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(win.subprocess, "run", run)
    assert win._run_repartition(script, result, elevated=False)["ok"] is True
    assert commands[0][-3:] == ["-File", str(script), str(result)]
    assert win._run_repartition(script, result, elevated=True)["ok"] is True
    assert "-Verb RunAs" in commands[1][-1] and f'-File "{script}" "{result}"' in commands[1][-1]

    # UAC отклонили — файла результата нет: считаем, что диск не тронут.
    monkeypatch.setattr(win.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(
        cmd, 1, "", "Start-Process : Операция была отменена пользователем.\nстрока:1 знак:1\n"))
    assert win._run_repartition(script, result, elevated=True) == {
        "ok": False, "stage": "check", "error": "Start-Process : Операция была отменена пользователем."}
