"""Комплект CarKit / USB-этап: строгая проверка полноты ДО форматирования и пост-проверка ПОСЛЕ записи на флешку
(ПК + Android). Раньше при обрыве скачивания части файлов комплекта (логи №22572, №21227, №24095) программа
молча записывала неполный набор и рапортовала «записано», из-за чего флешка на магнитоле не работала."""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from app import content_sync
from app.usb_context import SERVICE_FILES, verify_flash_files
from app.web.api import usb_api

REPO = Path(__file__).resolve().parents[1]
ANDROID_PY = REPO / "android" / "app" / "src" / "main" / "python"
ANDROID_KT = REPO / "android" / "app" / "src" / "main" / "java" / "ru" / "magicsqd" / "mobile"


def _carkit_manifest() -> dict:
    return {
        "cars/_shared/carkit/carkit.sh": {"size": 10, "mtime": None},
        "cars/_shared/carkit/carkit/for_install/carkit.apk": {"size": 20, "mtime": None},
        "cars/_shared/carkit/plugin/carkit_bridge.apk": {"size": 15, "mtime": None},
        "cars/Belgee/X50/usb_files/step_1/trigger.bin": {"size": 8, "mtime": None},
        "cars/Belgee/X50/usb_files/step_1/readme.txt": {"size": 6, "mtime": None},
    }


def test_pc_sync_shared_folder_retries_once_and_manages_incomplete_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(content_sync.time, "sleep", lambda _s: None)
    monkeypatch.setattr(content_sync, "get_base_url", lambda _base: "https://example.test/content")
    manifest = _carkit_manifest()
    attempts = {"carkit.apk": 0}

    def fake_download(_base_url: str, rel_path: str, dest: Path, **_kw):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if rel_path.endswith("carkit.apk"):
            attempts["carkit.apk"] += 1
            if attempts["carkit.apk"] == 1:
                raise content_sync.ContentSyncError("connection reset")
        size = manifest[rel_path]["size"]
        dest.write_bytes(b"x" * size)

    monkeypatch.setattr(content_sync, "download_file", fake_download)
    # 1. Первый проход роняет carkit.apk, автоповтор внутри sync_shared_folder докачивает его → метки нет!
    content_sync.sync_shared_folder(tmp_path, "carkit", manifest=manifest)
    carkit_dir = tmp_path / "cars" / "_shared" / "carkit"
    assert attempts["carkit.apk"] == 2
    assert not (carkit_dir / content_sync.FOLDER_INCOMPLETE_MARK).exists()
    assert content_sync.shared_folder_missing_files(manifest, tmp_path / "cars", "carkit") == []

    # 2. Если файл падает на обоих проходах — ставится метка .msqd_incomplete и список недостающих непустой.
    (carkit_dir / "carkit" / "for_install" / "carkit.apk").unlink()

    def always_fail_apk(_base_url: str, rel_path: str, dest: Path, **_kw):
        if rel_path.endswith("carkit.apk"):
            raise content_sync.ContentSyncError("timed out")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x" * manifest[rel_path]["size"])

    monkeypatch.setattr(content_sync, "download_file", always_fail_apk)
    content_sync.sync_shared_folder(tmp_path, "carkit", manifest=manifest)
    assert (carkit_dir / content_sync.FOLDER_INCOMPLETE_MARK).exists()
    assert content_sync.shared_folder_missing_files(manifest, tmp_path / "cars", "carkit") == [
        "carkit/for_install/carkit.apk"
    ]


def _make_carkit_stage_env(tmp_path, monkeypatch, *, manifest, stage_run=None):
    base = tmp_path / "app"
    carkit_dir = base / "cars" / "_shared" / "carkit"
    (carkit_dir / "plugin").mkdir(parents=True)
    (carkit_dir / "carkit.sh").write_bytes(b"s" * 10)
    (carkit_dir / "plugin" / "carkit_bridge.apk").write_bytes(b"b" * 15)

    model_dir = base / "cars" / "Belgee" / "X50"
    step_dir = model_dir / "usb_files" / "step_1"
    step_dir.mkdir(parents=True)
    (step_dir / "trigger.bin").write_bytes(b"t" * 8)
    (step_dir / "readme.txt").write_bytes(b"r" * 6)

    model = types.SimpleNamespace(
        dir=model_dir,
        stages_script=model_dir / "stages.py",
        key="Belgee/X50",
        brand="Belgee",
        name="X50",
        modification="",
    )

    def default_run(ctx):
        ctx.copy_dir(step_dir, "")
        ctx.copy_dir(ctx.shared_dir / "carkit", "")

    stage = {
        "type": "usb",
        "title": "Запись флешки CarKit",
        "usb_shared_folder": "carkit",
        "usb_dir": "usb_files/step_1",
        "run": stage_run or default_run,
    }
    events = []
    formatted = []
    monkeypatch.setattr(usb_api.event_bridge, "push", events.append)
    monkeypatch.setattr(usb_api, "get_base_url", lambda _base: "https://example.test/content")
    monkeypatch.setattr(usb_api, "fetch_manifest", lambda *_a, **_kw: manifest)
    monkeypatch.setattr(usb_api, "sync_model_files", lambda *a, **k: 0)
    monkeypatch.setattr(usb_api, "sync_shared_folder", lambda *a, **k: 0)
    monkeypatch.setattr(usb_api, "ensure_apks_downloaded", lambda *a, **k: 0)
    monkeypatch.setattr(usb_api, "format_drive", lambda *a, **k: formatted.append(a))

    drive = tmp_path / "drive"
    drive.mkdir()
    api = usb_api.UsbApi(base, types.SimpleNamespace(get_model=lambda key: model))
    return types.SimpleNamespace(
        api=api, model=model, stage=stage, drive=drive, events=events, formatted=formatted, carkit_dir=carkit_dir, step_dir=step_dir
    )


def test_pc_carkit_partial_download_blocks_before_format_online(tmp_path, monkeypatch):
    # Имитируем реальный баг №22572 / №21227: 2 файла CarKit скачались, а carkit.apk — нет.
    env = _make_carkit_stage_env(tmp_path, monkeypatch, manifest=_carkit_manifest())
    env.api._worker(env.model, env.stage, 0, None, [], str(env.drive), True, "FAT32", None)

    assert env.formatted == []  # флешку НЕ форматировали
    assert list(env.drive.rglob("*")) == []  # на флешку ничего не писали
    finished = env.events[-1]
    assert finished["kind"] == "usb_finished" and finished["success"] is False
    assert "carkit" in finished["message"] and "carkit.apk" in finished["message"]


def test_pc_carkit_incomplete_marker_blocks_even_offline(tmp_path, monkeypatch):
    # Интернета нет (manifest=None), но прошлый сбой оставил .msqd_incomplete в папке комплекта.
    env = _make_carkit_stage_env(tmp_path, monkeypatch, manifest=None)
    (env.carkit_dir / content_sync.FOLDER_INCOMPLETE_MARK).write_text("carkit/for_install/carkit.apk\n", encoding="utf-8")

    env.api._worker(env.model, env.stage, 0, None, [], str(env.drive), True, "FAT32", None)

    assert env.formatted == []
    assert list(env.drive.rglob("*")) == []
    finished = env.events[-1]
    assert finished["kind"] == "usb_finished" and finished["success"] is False
    assert "не полностью" in finished["message"]


def test_pc_usb_step_missing_file_blocks_before_format(tmp_path, monkeypatch):
    env = _make_carkit_stage_env(tmp_path, monkeypatch, manifest=_carkit_manifest())
    # Комплект carkit полный, но в usb_files/step_1 не хватает readme.txt.
    apk = env.carkit_dir / "carkit" / "for_install" / "carkit.apk"
    apk.parent.mkdir(parents=True)
    apk.write_bytes(b"a" * 20)
    (env.step_dir / "readme.txt").unlink()

    env.api._worker(env.model, env.stage, 0, None, [], str(env.drive), True, "FAT32", None)

    assert env.formatted == []
    finished = env.events[-1]
    assert finished["kind"] == "usb_finished" and finished["success"] is False
    assert "readme.txt" in finished["message"]


def test_pc_post_write_verification_catches_missing_and_truncated_files(tmp_path, monkeypatch):
    # 1. Сценарий тихо пропустил carkit.apk при копировании на флешку → пост-проверка обязана уронить этап.
    def buggy_run_skip_apk(ctx):
        ctx.copy_file(ctx.shared_dir / "carkit" / "carkit.sh", "carkit.sh")
        ctx.copy_file(ctx.shared_dir / "carkit" / "plugin" / "carkit_bridge.apk", "plugin/carkit_bridge.apk")

    env = _make_carkit_stage_env(tmp_path / "case1", monkeypatch, manifest=_carkit_manifest(), stage_run=buggy_run_skip_apk)
    apk = env.carkit_dir / "carkit" / "for_install" / "carkit.apk"
    apk.parent.mkdir(parents=True)
    apk.write_bytes(b"a" * 20)

    env.api._worker(env.model, env.stage, 0, None, [], str(env.drive), False, "FAT32", None)
    finished = env.events[-1]
    assert finished["kind"] == "usb_finished" and finished["success"] is False
    assert "Проверка флешки не пройдена" in finished["message"]
    assert "carkit.apk" in finished["message"]

    # 2. Файл записался, но оказался усечён на флешке → пост-проверка ловит несовпадение размера.
    def buggy_run_truncate(ctx):
        ctx.copy_dir(ctx.shared_dir / "carkit", "")
        (ctx.drive_root / "carkit" / "for_install" / "carkit.apk").write_bytes(b"short")

    env2 = _make_carkit_stage_env(tmp_path / "case2", monkeypatch, manifest=_carkit_manifest(), stage_run=buggy_run_truncate)
    apk2 = env2.carkit_dir / "carkit" / "for_install" / "carkit.apk"
    apk2.parent.mkdir(parents=True)
    apk2.write_bytes(b"a" * 20)

    env2.api._worker(env2.model, env2.stage, 0, None, [], str(env2.drive), False, "FAT32", None)
    finished2 = env2.events[-1]
    assert finished2["kind"] == "usb_finished" and finished2["success"] is False
    assert "Проверка флешки не пройдена" in finished2["message"]

    # 3. Все файлы записались честно — пост-проверка пропускает, .msqd_incomplete на флешку не попадает.
    env3 = _make_carkit_stage_env(tmp_path / "case3", monkeypatch, manifest=_carkit_manifest())
    apk3 = env3.carkit_dir / "carkit" / "for_install" / "carkit.apk"
    apk3.parent.mkdir(parents=True)
    apk3.write_bytes(b"a" * 20)

    env3.api._worker(env3.model, env3.stage, 0, None, [], str(env3.drive), False, "FAT32", None)
    finished3 = env3.events[-1]
    assert finished3["kind"] == "usb_finished" and finished3["success"] is True
    assert not any(p.name in SERVICE_FILES for p in env3.drive.rglob("*"))
    assert verify_flash_files(env3.drive, [("carkit/for_install/carkit.apk", 20)]) == []


def _load_android_module(name: str):
    if str(ANDROID_PY) not in sys.path:
        sys.path.insert(0, str(ANDROID_PY))
    spec = importlib.util.spec_from_file_location(f"_android_{name}", ANDROID_PY / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_android_sync_shared_folder_for_reports_missing_names_and_marker(tmp_path, monkeypatch):
    # Подгружаем android content_sync.py и mobile_bridge.py в изолированном sys.modules.
    saved = {k: sys.modules.get(k) for k in ("content_sync", "mobile_bridge")}
    try:
        sys.path.insert(0, str(ANDROID_PY))
        sys.modules.pop("content_sync", None)
        sys.modules.pop("mobile_bridge", None)
        import content_sync as a_sync
        import mobile_bridge as a_bridge

        monkeypatch.setattr(a_sync.time, "sleep", lambda _s: None)
        manifest = _carkit_manifest()
        monkeypatch.setattr(a_bridge, "fetch_manifest", lambda *_a, **_kw: manifest)
        cars_dir = tmp_path / "cars"

        # 1. carkit.apk постоянно падает → missing=1, missing_names содержит carkit.apk, стоит .msqd_incomplete.
        def fail_apk(_base_url: str, rel_path: str, dest: Path, **_kw):
            if rel_path.endswith("carkit.apk"):
                raise a_sync.ContentSyncError("EOF")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"x" * manifest[rel_path]["size"])

        monkeypatch.setattr(a_sync, "download_file", fail_apk)
        res = json.loads(a_bridge.sync_shared_folder_for(str(cars_dir), "https://example.test/content", "carkit"))
        assert res["manifest"] is True
        assert res["missing"] == 1
        assert res["missing_names"] == ["carkit/for_install/carkit.apk"]
        marker = cars_dir / "_shared" / "carkit" / a_sync.FOLDER_INCOMPLETE_MARK
        assert marker.exists()

        # 2. Повторная синхронизация докачивает carkit.apk → missing=0, missing_names=[], метка снята.
        def ok_all(_base_url: str, rel_path: str, dest: Path, **_kw):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"x" * manifest[rel_path]["size"])

        monkeypatch.setattr(a_sync, "download_file", ok_all)
        res2 = json.loads(a_bridge.sync_shared_folder_for(str(cars_dir), "https://example.test/content", "carkit"))
        assert res2["manifest"] is True
        assert res2["missing"] == 0
        assert res2["missing_names"] == []
        assert not marker.exists()
    finally:
        if str(ANDROID_PY) in sys.path:
            sys.path.remove(str(ANDROID_PY))
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_android_sources_enforce_pre_and_post_write_verification():
    write_kt = (ANDROID_KT / "usb" / "UsbFlashWrite.kt").read_text(encoding="utf-8")
    bridge_kt = (ANDROID_KT / "WebBridge.kt").read_text(encoding="utf-8")

    # Обе функции записи на Android проверяют записанные файлы на самой флешке до StageRunResult.Success.
    plan_body = write_kt[write_kt.index("fun writeUsbPlan("):write_kt.index("fun writeUsbStage(")]
    stage_body = write_kt[write_kt.index("fun writeUsbStage("):]
    for name, body in (("writeUsbPlan", plan_body), ("writeUsbStage", stage_body)):
        assert "verifyWrittenFilesOnUsb(" in body[:body.index("StageRunResult.Success")], name
        assert "проверке записанных файлов" in body[:body.index("StageRunResult.Success")], name

    # writeUsbStage и scanUsbStageItems не копируют служебную метку .msqd_incomplete из sharedFolderDir.
    scan_body = write_kt[write_kt.index("fun scanUsbStageItems("):write_kt.index("fun writeFileToUsb(")]
    assert "folderFiles(sharedFolderDir)" in scan_body
    assert "folderFiles(sharedFolderDir)" in stage_body
    assert "File(sharedFolderDir, FOLDER_INCOMPLETE_MARK).exists()" in stage_body

    # WebBridge.kt учитывает .msqd_incomplete даже офлайн и показывает имена недостающих файлов.
    kit_check = bridge_kt[bridge_kt.index("private fun kitNotReady("):bridge_kt.index("private fun kitNotReady(") + 1200]
    assert ".msqd_incomplete" in kit_check
    assert "missingNames" in kit_check

    # AdbInstall.kt: если monji вернул Success при >1 новом пакете (лог №23488) — это успех, а не отказ.
    adb_kt = (ANDROID_KT / "usb" / "AdbInstall.kt").read_text(encoding="utf-8")
    dex_body = adb_kt[adb_kt.index("fun installApkViaDexShell("):]
    assert "newPackages.size > 1 && helperReportedSuccess(text)" in dex_body


def test_macos_format_drive_uses_uppercase_ascii_label(tmp_path, monkeypatch):
    from app import usb_utils_mac

    calls = []
    monkeypatch.setattr(usb_utils_mac, "assert_safe_to_format", lambda letter, base: "disk4")
    monkeypatch.setattr(usb_utils_mac.subprocess, "run",
                        lambda cmd, **kw: (calls.append(cmd), types.SimpleNamespace(returncode=0, stdout="", stderr=""))[1])
    monkeypatch.setattr(usb_utils_mac.Path, "is_mount", lambda _self: True)

    # Лог №23495: «Tiggo7L» в смешанном регистре ронял diskutil eraseDisk FAT32; кириллица тоже недопустима.
    mount = usb_utils_mac.format_drive("/Volumes/OLD", "FAT32", "Tiggo 7L Рест", tmp_path)
    assert calls[0] == ["diskutil", "eraseDisk", "FAT32", "TIGGO7L", "MBR", "/dev/disk4"]
    assert mount == "/Volumes/TIGGO7L"

    # Если в имени только кириллица — откат на CARINSTALL.
    calls.clear()
    usb_utils_mac.format_drive("/Volumes/OLD", "FAT32", "Монжаро", tmp_path)
    assert calls[0][3] == "CARINSTALL"


def test_pc_dex_shell_accepts_success_with_concurrent_second_package(tmp_path, monkeypatch):
    import threading
    from app.install_context import InstallContext

    apk = tmp_path / "FreeZona.apk"
    apk.write_bytes(b"apk")
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "dex_shell_helper.dex").write_bytes(b"dex")

    ctx = InstallContext(
        adb_path="adb",
        device_serial="dev",
        model_dir=tmp_path,
        selected_apks=[],
        log_fn=lambda _m: None,
        cancel_flag=threading.Event(),
        shared_dir=shared,
    )
    pkg_calls = iter([{"com.android.settings"}, {"com.android.settings", "ru.fmplay", "free.zona"}])
    monkeypatch.setattr(ctx, "_installed_packages", lambda: next(pkg_calls))
    monkeypatch.setattr(ctx, "push", lambda *a, **k: None)
    monkeypatch.setattr(ctx, "sleep", lambda _s: None)
    monkeypatch.setattr(
        ctx,
        "shell",
        lambda cmd, **k: types.SimpleNamespace(
            stdout="monji: session=854487855 flags=0x116\nmonji: wrote 100 bytes\nSuccess\n" if "MonjiShellInstaller" in cmd else "",
            stderr="",
        ),
    )
    # Не должно бросать AdbError (лог №23488).
    ctx.install_apk_dex_shell(apk)


def test_pc_jdwp_detects_silent_disconnect_and_falls_back_to_ps(tmp_path, monkeypatch):
    import threading
    from app.install_context import AdbError, InstallContext, device_unavailable_message

    ctx = InstallContext(
        adb_path="adb",
        device_serial="x9h_a01g",
        model_dir=tmp_path,
        selected_apks=[],
        log_fn=lambda _m: None,
        cancel_flag=threading.Event(),
        device_confirmed=True,
    )

    # 1. Тихий отвал (логи #25211, #25240): pidof вернул пусто без stderr, а get-state говорит device not found →
    # ошибка обязана распознаваться device_unavailable_message(), чтобы очередь остановилась и не пропустила 10 APK.
    monkeypatch.setattr(ctx, "shell", lambda cmd, **k: types.SimpleNamespace(stdout="", stderr="", returncode=1))
    monkeypatch.setattr(
        ctx._adb,
        "run",
        lambda *a, **k: types.SimpleNamespace(stdout="", stderr="error: device 'x9h_a01g' not found", returncode=1),
    )
    with pytest.raises(AdbError) as exc_info:
        ctx._jdwp_whitelist_packages(["org.smarttube.stable"])
    assert device_unavailable_message(str(exc_info.value), during=True) is not None

    # 2. Магнитола жива, но pidof пуст → запасной ps -A находит PID system_server (734) и доходит до forward.
    forwarded = []

    def fake_shell(cmd, **k):
        if cmd == "pidof system_server":
            return types.SimpleNamespace(stdout="", stderr="", returncode=1)
        if cmd == "ps -A":
            return types.SimpleNamespace(
                stdout="USER PID PPID VSZ RSS WCHAN ADDR S NAME\nsystem 734 1 123 456 0 0 S system_server\n",
                stderr="",
                returncode=0,
            )
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)

    def fake_run(*a, **k):
        if a and a[0] == "get-state":
            return types.SimpleNamespace(stdout="device\n", stderr="", returncode=0)
        if a and a[0] == "forward":
            forwarded.append(a)
            return types.SimpleNamespace(stdout="", stderr="stop-after-pid-check", returncode=1)
        return types.SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(ctx, "shell", fake_shell)
    monkeypatch.setattr(ctx._adb, "run", fake_run)
    with pytest.raises(AdbError):
        ctx._jdwp_whitelist_packages(["org.smarttube.stable"])
    assert ("forward", "tcp:0", "jdwp:734") in forwarded


def test_android_jdwp_preserves_shell_failure_and_uses_ps_fallback():
    session_kt = (ANDROID_KT / "usb" / "AdbSession.kt").read_text(encoding="utf-8")
    jdwp_body = session_kt[session_kt.index("fun installApkJdwpWhitelist("):session_kt.index("fun installApkJdwpWhitelist(") + 1800]
    assert "is AdbShellResult.Failed -> return AdbInstallResult.Failed(pidResult.reason)" in jdwp_body
    assert 'runAdbShellCommand(transport, "ps -A", log)' in jdwp_body


