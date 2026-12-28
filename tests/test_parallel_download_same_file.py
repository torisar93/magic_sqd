"""Две синхронизации одной папки (окно инструкции открылось, пока шла проверка обновлений) качают один и тот же файл.
Раньше обе писали в «картинка.png.part»: первая переименовывала его в итоговый, вторая — «[WinError 2] Не удается
найти указанный файл: '….png.part'» и «Не удалось проверить обновления инструкции» (№17583, ПК 1.1.25). Теперь у
каждого скачивания свой .part. ПК (app/content_sync.py) и Android (android/.../python/content_sync.py)."""
from __future__ import annotations

import importlib
import sys
import threading
from pathlib import Path, PureWindowsPath

import pytest

ROOT = Path(__file__).resolve().parents[1]
ANDROID_PY = ROOT / "android/app/src/main/python"
BODY = b"PNG-bytes"


class _Resp:
    """Ответ сервера: первое чтение ждёт, пока второе скачивание тоже откроет свой файл — гонка гарантирована."""

    def __init__(self, barrier):
        self.barrier, self.sent = barrier, False
        self.headers = {"Content-Length": str(len(BODY))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        if self.sent:
            return b""
        self.barrier.wait(timeout=5)
        self.sent = True
        return BODY


def _race(module, monkeypatch, dest: Path):
    barrier = threading.Barrier(2)
    monkeypatch.setattr(module, "open_url", lambda url, timeout=60: _Resp(barrier))
    errors = []

    def one():
        try:
            module.download_file("https://example.invalid/content", "cars/A/B/files/instruction_2/images/x.png", dest)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=one) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return errors


def test_pc_parallel_downloads_of_one_file_both_succeed(tmp_path, monkeypatch):
    from app import content_sync
    dest = tmp_path / "images" / "x.png"
    assert _race(content_sync, monkeypatch, dest) == []
    assert dest.read_bytes() == BODY
    assert not list(dest.parent.glob("*.part"))


@pytest.mark.parametrize("version,language,filename", [
    ("02.13.00", "Arabic", "arabic_qirui_arabic_wwliu10_custom_patch_wwliu10_20251125_bbca.bin"),
    ("02.09.00", "Spanish", "spanish_single_test_qr_0703_custom_patch_ssyan2_20230703_e0bb.bin"),
], ids=["02.13.00", "02.09.00"])
def test_pc_short_part_for_tiggo_firmware(tmp_path, monkeypatch, version, language, filename):
    """№29027, №29031. Проверяем длину пути из лога и на ПК с включёнными длинными путями."""
    from app import content_sync

    remote = (f"cars/Chery/Tiggo 8 Pro Max/Рест/usb_files/step_2/"
              f"703000765AA — SW {version} (Dreamline, Ultimate)/vr/iflytek/res/SRRes/Res{language}/esr/{filename}")
    installed = PureWindowsPath(r"C:\Users\user\AppData\Local\Programs\Magic SQD") / remote
    assert len(str(installed)) == 245
    dest = tmp_path / filename
    dest.write_bytes(b"old")
    monkeypatch.setattr(content_sync, "open_url", lambda url, timeout: _Resp(threading.Barrier(1)))
    parts = set()

    def check_part(done, total):
        part, = tmp_path.glob("*.part")
        parts.add(part.name)
        assert len(str(installed.with_name(part.name))) < len(str(installed)) < 260
        assert dest.read_bytes() == b"old"

    content_sync.download_file("https://example.invalid/content", remote, dest, on_progress=check_part)
    assert len(parts) == 1
    assert dest.read_bytes() == BODY
    assert not list(tmp_path.glob("*.part"))


@pytest.fixture
def android_content_sync(monkeypatch):
    monkeypatch.syspath_prepend(str(ANDROID_PY))
    sys.modules.pop("content_sync", None)
    module = importlib.import_module("content_sync")
    yield module
    sys.modules.pop("content_sync", None)


def test_android_parallel_downloads_of_one_file_both_succeed(tmp_path, monkeypatch, android_content_sync):
    dest = tmp_path / "images" / "x.png"
    assert _race(android_content_sync, monkeypatch, dest) == []
    assert dest.read_bytes() == BODY
    assert not list(dest.parent.glob("*.part"))
