"""Регрессионные тесты правок от 28.11.2026 (краш Python.Runtime.dll, UART Intel AMT SOL,
уборка /data/local/tmp/*.apk, ResolverActivity в launch_main_activity)."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.startup_errors import broken_install_message, is_winforms_clr_error
from app.install_context import AdbError, InstallContext

ROOT = Path(__file__).resolve().parent.parent


def _load_shared(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "cars" / "_shared" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_python_runtime_loader_error_detected_and_friendly():
    exc = RuntimeError(
        r"Failed to resolve Python.Runtime.Loader.Initialize from "
        r"C:\Users\croco\Favorites\Magic SQD\_internal\pythonnet\runtime\Python.Runtime.dll"
    )
    assert is_winforms_clr_error(exc) is True
    msg = broken_install_message(exc)
    assert msg is not None
    assert ".NET Framework 4.8" in msg
    assert "--qt-fallback" in msg

    # Chained exception ("During handling of the above exception, another exception occurred")
    outer = RuntimeError("other wrapper")
    outer.__context__ = exc
    assert is_winforms_clr_error(outer) is True

    # Ordinary RuntimeError must NOT be misclassified
    assert is_winforms_clr_error(RuntimeError("generic failure")) is False
    assert broken_install_message(RuntimeError("generic failure")) is None


def _load_uart_adb(monkeypatch, fake_ports, fake_serial=None):
    """Загружает cars/_shared/uart_adb.py с подменой pyserial (в CI requirements-dev.txt нет pyserial)."""
    import sys
    import types

    serial_mod = types.ModuleType("serial")
    serial_mod.SerialException = RuntimeError
    serial_mod.Serial = fake_serial or (lambda *a, **kw: None)
    tools_mod = types.ModuleType("serial.tools")
    list_ports_mod = types.ModuleType("serial.tools.list_ports")
    list_ports_mod.comports = lambda: fake_ports
    tools_mod.list_ports = list_ports_mod
    serial_mod.tools = tools_mod
    monkeypatch.setitem(sys.modules, "serial", serial_mod)
    monkeypatch.setitem(sys.modules, "serial.tools", tools_mod)
    monkeypatch.setitem(sys.modules, "serial.tools.list_ports", list_ports_mod)
    return _load_shared("uart_adb")


def test_uart_skips_intel_amt_sol_port(monkeypatch):
    fake_ports = [
        SimpleNamespace(device="COM3", description="Intel(R) Active Management Technology - SOL (COM3)"),
    ]
    uart_adb = _load_uart_adb(monkeypatch, fake_ports)
    ctx = SimpleNamespace(log=lambda m: None, ask_choice=lambda *a, **kw: "COM3")
    with pytest.raises(RuntimeError, match="USB-UART переходник не найден"):
        uart_adb.open_uart(ctx, baudrate=921600)


def test_uart_autopicks_usb_uart_ignoring_intel_amt(monkeypatch):
    fake_ports = [
        SimpleNamespace(device="COM3", description="Intel(R) Active Management Technology - SOL (COM3)"),
        SimpleNamespace(device="COM5", description="USB-SERIAL CH340 (COM5)"),
    ]
    opened = {}

    def fake_serial(port, baudrate, timeout):
        opened["port"] = port
        opened["baudrate"] = baudrate
        return "SERIAL_OK"

    uart_adb = _load_uart_adb(monkeypatch, fake_ports, fake_serial)
    logs = []
    ctx = SimpleNamespace(log=logs.append)
    assert uart_adb.open_uart(ctx, baudrate=921600) == "SERIAL_OK"
    assert opened == {"port": "COM5", "baudrate": 921600}


def test_launch_main_activity_skips_resolver_activity_and_uses_query_activities():
    adb_perms = _load_shared("adb_permissions")
    commands = []

    def fake_shell(cmd, check=False):
        commands.append(cmd)
        if cmd.startswith("monkey "):
            return SimpleNamespace(stdout="** SYS_KEYS has no physical keys", stderr="")
        if "resolve-activity" in cmd:
            return SimpleNamespace(stdout="priority=0\nandroid/com.android.internal.app.ResolverActivity\n", stderr="")
        if "query-activities" in cmd and "LAUNCHER" in cmd:
            return SimpleNamespace(stdout="No activities found\n", stderr="")
        if "query-activities" in cmd:
            return SimpleNamespace(stdout="priority=0\ncom.example.navistart/.LauncherMainActivity\n", stderr="")
        if cmd.startswith("am start -n "):
            return SimpleNamespace(stdout="Starting: Intent { cmp=com.example.navistart/.LauncherMainActivity }\n", stderr="")
        if cmd.startswith("dumpsys activity"):
            return SimpleNamespace(stdout="Display #0\n  mResumedActivity: ActivityRecord{1 u0 com.example.navistart/.LauncherMainActivity t1}\n", stderr="")
        return SimpleNamespace(stdout="", stderr="")

    logs = []
    ctx = SimpleNamespace(shell=fake_shell, log=logs.append, sleep=lambda _s: None)
    adb_perms.launch_main_activity(ctx, "com.example.navistart")

    assert any("am start -n 'com.example.navistart/.LauncherMainActivity'" in c for c in commands)
    assert not any("ResolverActivity" in c for c in commands)
    assert "Готово." in logs


def test_jdwp_and_spoofed_install_always_cleanup_remote_apk(tmp_path, monkeypatch):
    import threading
    apk = tmp_path / "test_app.apk"
    apk.write_bytes(b"PK\x03\x04dummy")
    cmds = []

    ctx = InstallContext("adb", "dev1", tmp_path, [], lambda _m: None, threading.Event())
    monkeypatch.setattr(ctx, "check_cancelled", lambda: None)
    monkeypatch.setattr(ctx, "push", lambda src, dst: cmds.append(("push", dst)))
    monkeypatch.setattr(ctx, "_jdwp_whitelist_packages", lambda pkgs: None)
    monkeypatch.setattr("app.install_context.read_package_name", lambda p: "com.example.app")

    def fake_shell(cmd, check=False):
        cmds.append(("shell", cmd))
        if cmd.startswith("pm install"):
            return SimpleNamespace(stdout="Failure [INSTALL_FAILED_ABORTED]", stderr="", returncode=1)
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(ctx, "shell", fake_shell)

    with pytest.raises(AdbError):
        ctx.install_apk_jdwp_whitelist(apk)
    assert ("shell", "rm -f /data/local/tmp/test_app.apk") in cmds

    cmds.clear()
    with pytest.raises(AdbError):
        ctx.install_apk_pm_spoofed(apk)
    assert ("shell", "rm -f /data/local/tmp/test_app.apk") in cmds


def test_video_file_types_valid_in_pywebview():
    webview_util = pytest.importorskip("webview.util")
    from app.web.api.car_editor_api import VIDEO_FILE_TYPES, _FILE_TYPE_LABELS_EN
    for item in VIDEO_FILE_TYPES:
        webview_util.parse_file_type(item)
    for ru, en in _FILE_TYPE_LABELS_EN.items():
        webview_util.parse_file_type(f"{en} (*.mp4)")


def test_apk_package_handles_zip_unicode_decode_error(tmp_path):
    """Лог №21868: ZIP с флагом UTF-8 (0x800) и не-UTF-8 именем файла внутри APK бросал UnicodeDecodeError."""
    import io
    import zipfile
    from app.apk_package import read_package_name, why_unreadable

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("aaaaaaaaaaa", b"x")
    raw = bytearray(buf.getvalue())
    # Ставим бит UTF-8 (0x800) в central directory и портим последний байт имени на 0xc8
    idx = raw.rfind(b"PK\x01\x02")
    raw[idx + 8] |= 0x00
    raw[idx + 9] |= 0x08
    name_pos = idx + 46
    raw[name_pos + 10] = 0xC8
    apk = tmp_path / "bad_utf8.apk"
    apk.write_bytes(bytes(raw))

    with pytest.raises(UnicodeDecodeError):
        zipfile.ZipFile(apk)
    assert read_package_name(apk) is None
    assert "повреждено" in why_unreadable(apk)

