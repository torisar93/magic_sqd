"""ПК помнит способ установки по магнитоле между запусками, как Android (владелец, 21.12.2026; лог №26862: Haval H7 по
Wi-Fi, каждый новый запуск этапа снова перебирал медленные способы — по 2–2,5 минуты на Яндекс Навигаторе)."""
from __future__ import annotations
import json
import subprocess
import threading

from conftest import fake_apk
from app.adb_utils import AdbError
from app.install_context import INSTALL_METHOD_KEYS, InstallContext
from app.install_method_memory import MAX_DEVICES, MethodMemory, device_key

LOCALINSTALL = INSTALL_METHOD_KEYS.index("localinstall")
H7 = "sa8155_v35_b16ovs/HAVAL"


def _ctx(tmp_path, log, memory, product="sa8155_v35_b16ovs|HAVAL", preferred=""):
    apk = tmp_path / "navi.apk"
    fake_apk(apk)
    ctx = InstallContext(adb_path="fake-adb", device_serial="fake-device", model_dir=tmp_path, selected_apks=[apk],
                         log_fn=log.append, cancel_flag=threading.Event(), shared_dir=None,
                         preferred_install_method=preferred, method_memory=memory)
    ctx._after_app_installed = lambda apk, mock, installed_now=True: None
    shells = []

    def shell(command, **kwargs):
        shells.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=product + "\n", stderr="")
    ctx.shell = shell
    ctx.shells = shells
    return ctx, apk


def _works_only(method_ok, calls):
    def fake_install(method, path, extra_args):
        calls.append(method)
        if method != method_ok:
            raise AdbError("pm install не подтвердил успех (пустой вывод)")
    return fake_install


def test_second_run_starts_with_the_method_that_worked(tmp_path):
    memory = MethodMemory(tmp_path / "install_methods.json")
    log, calls = [], []
    ctx, apk = _ctx(tmp_path, log, memory)
    ctx._install_with_method = _works_only(LOCALINSTALL, calls)
    ctx.install_apk_auto(apk)
    assert calls == [0, 1, 2, LOCALINSTALL]  # первый раз — обычный перебор
    assert memory.recall(H7) == "localinstall"
    assert any("Запомнил" in line and H7 in line for line in log)

    log2, calls2 = [], []
    ctx2, apk2 = _ctx(tmp_path, log2, memory)  # новый запуск этапа — новый InstallContext
    ctx2._install_with_method = _works_only(LOCALINSTALL, calls2)
    ctx2.install_apk_auto(apk2)
    assert calls2 == [LOCALINSTALL]
    assert any("в прошлый раз сработал способ «localinstall»" in line for line in log2)
    assert not any("Запомнил" in line for line in log2)  # то же самое заново не пишем


def test_remembered_method_goes_before_model_hint_and_falls_back(tmp_path):
    memory = MethodMemory(tmp_path / "install_methods.json")
    memory.remember(H7, "localinstall")
    log, calls = [], []
    ctx, apk = _ctx(tmp_path, log, memory, preferred="pm_install")
    ctx._install_with_method = _works_only(0, calls)  # на этой прошивке работает обычный adb install
    ctx.install_apk_auto(apk)
    assert calls == [LOCALINSTALL, 1, 0]  # запомненный → подсказка модели → остальные
    assert memory.recall(H7) == "adb_install"


def test_other_head_unit_is_not_affected(tmp_path):
    memory = MethodMemory(tmp_path / "install_methods.json")
    memory.remember(H7, "localinstall")
    log, calls = [], []
    ctx, apk = _ctx(tmp_path, log, memory, product="sa8155_v35_p11ovs|HAVAL")  # H9: та же модель «HAVAL»
    ctx._install_with_method = _works_only(0, calls)
    ctx.install_apk_auto(apk)
    assert calls == [0]
    assert memory.recall("sa8155_v35_p11ovs/HAVAL") == "adb_install"
    assert memory.recall(H7) == "localinstall"


def test_without_memory_nothing_extra_is_asked(tmp_path):
    log, calls = [], []
    ctx, apk = _ctx(tmp_path, log, None)
    ctx._install_with_method = _works_only(LOCALINSTALL, calls)
    ctx.install_apk_auto(apk)
    assert ctx.shells == []  # getprop не спрашиваем
    assert calls == [0, 1, 2, LOCALINSTALL]


def test_device_key_is_asked_once_and_unknown_device_is_not_remembered(tmp_path):
    memory = MethodMemory(tmp_path / "install_methods.json")
    log, calls = [], []
    ctx, apk = _ctx(tmp_path, log, memory, product="|")
    ctx._install_with_method = _works_only(LOCALINSTALL, calls)
    ctx.install_apk_auto(apk)
    ctx._install_method = None
    ctx.install_apk_auto(apk)
    assert len(ctx.shells) == 1
    assert not (tmp_path / "install_methods.json").exists()


def test_memory_file_survives_garbage_and_keeps_recent_devices(tmp_path):
    path = tmp_path / "install_methods.json"
    path.write_text("{битый", encoding="utf-8")
    memory = MethodMemory(path)
    assert memory.recall(H7) is None
    assert memory.remember(H7, "localinstall")
    assert not memory.remember(H7, "localinstall")
    data = json.loads(path.read_text(encoding="utf-8"))
    for i in range(MAX_DEVICES + 5):
        data[f"dev{i}/x"] = {"method": "adb_install", "time": i}
    path.write_text(json.dumps(data), encoding="utf-8")
    memory.remember("new/x", "pm_install")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data) == MAX_DEVICES and "new/x" in data and "dev0/x" not in data
    assert device_key("", "") is None and device_key("a", "") == "a/"
