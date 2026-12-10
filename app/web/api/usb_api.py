"""Обёртка usb_utils.py/usb_context.py для диалога "Через USB-флешку" внутри
stage wizard (этап type="usb"). Портировано из app/usb_dialog.py — тот же
воркер-поток и порядок операций (докачка files/выбранных APK, опциональное
форматирование, затем run_fn(ctx)), только прогресс идёт через
app/web/events.py вместо queue.Queue+self.after(100, ...)."""
from __future__ import annotations
import errno
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from ... import closed_stages, flash_writer
from ..events import event_bridge
from ...content_sync import (FOLDER_INCOMPLETE_MARK, ensure_apks_downloaded, fetch_manifest, get_base_url,
                             shared_folder_missing_files, sync_model_files, sync_shared_folder,
                             usb_step_missing_files)
from ...install_context import InstallCancelled
from ...stage_runner import load_stages
from ...usb_context import (SERVICE_FILES, UsbContext, remove_flash_files, remove_other_trigger_flags,
                            verify_flash_files, write_flash_files)
from ...usb_utils import list_drives as _list_drives, format_drive, UsbSafetyError


def _mb(size: int) -> str:
    """Как Android (DownloadSink.megabytes): до 10 МБ — с десятыми."""
    return f"{size / 1048576:.1f} МБ".replace(".", ",") if size < 10 * 1048576 else f"{size // 1048576} МБ"


def _files(n: int) -> str:
    """«1 файл», «3 файла», «11 файлов» — как Android (DownloadSink.files)."""
    tail = n % 100
    word = "файлов" if 11 <= tail <= 14 else {1: "файл", 2: "файла", 3: "файла", 4: "файла"}.get(n % 10, "файлов")
    return f"{n} {word}"


def _of_files(n: int) -> str:
    """После «из»: «из 1 файла», «из 3 файлов», «из 21 файла»."""
    return f"{n} {'файла' if n % 10 == 1 and n % 100 != 11 else 'файлов'}"


def _took(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s} с"
    if s < 3600:
        return f"{s // 60} мин {s % 60} с"
    return f"{s // 3600} ч {s % 3600 // 60} мин"


def _drive_writable(root: Path) -> bool:
    """Можно ли уже писать в корень флешки: создаём и удаляем крошечный файл-пробу. Сразу после форматирования
    том иногда ещё не примонтирован, и первый настоящий файл падает с «[WinError 2] … не найден» (лог №1865,
    Windows 11, Emgrand — первая запись 0 из 24 за 0 с, вторая через минуту прошла)."""
    probe = root / ".magicsqd_ready"
    try:
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


def _await_drive_ready(root: Path, log=lambda m: None, attempts: int = 30, delay: float = 0.5,
                       is_ready=_drive_writable, sleep=time.sleep) -> bool:
    """Ждёт, пока в корень флешки можно писать (до attempts×delay ≈ 15 с). Пишет строку в журнал, только если
    пришлось подождать. Не готова к сроку — не срываем запись (вернём False), пусть падает как раньше с понятной
    ошибкой файла."""
    for i in range(max(1, attempts)):
        if is_ready(root):
            if i:
                log(f"Флешка готова к записи (ждали {_took(i * delay)} после форматирования).")
            return True
        sleep(delay)
    log("Флешка всё ещё не отвечает после форматирования — пробую писать как есть.")
    return False


class _DownloadMeter:
    """Докачка перед записью (файлы модели, выбранные APK, общая папка — по очереди) — в кольцо окна записи (фаза
    download, «X из Y МБ») и итог в журнал. Раньше ход докачки уходил только в полосу мастера под окном записи, и
    кольцо всё это время стояло: техники останавливали запись, решив, что она зависла (ПК 1.0.46, 28.09).
    content_sync зовёт колбэк из потоков закачки — счёт под замком."""

    def __init__(self, stage_index: int, progress):
        self._stage_index = stage_index
        self._progress = progress
        self._lock = threading.Lock()
        self.bytes = 0

    def step(self):
        last = [0]

        def report(done: int, total: int, files_done=None, files_total=None) -> None:
            self._progress(done, total, files_done, files_total)  # полоса мастера — как раньше
            bytes_mode = files_total is not None and total != files_total  # иначе done/total — число файлов
            with self._lock:
                if bytes_mode and done > last[0]:
                    self.bytes += done - last[0]
                    last[0] = done
            if total > 0:
                event = {"kind": "apk_progress", "stage_index": self._stage_index, "path": "", "completed": 0,
                         "total": 0, "state": "running", "phase": "download", "determinate": True}
                event.update({"bytes_done": done, "bytes_total": total} if bytes_mode
                             else {"percent": done * 100 / total})
                event_bridge.push(event)
        return report


_NO_SPACE = re.compile(r"No space left on device|Errno 28\b|WinError 112\b|ENOSPC|Недостаточно места на диске", re.I)


def _out_of_space(exc: BaseException) -> bool:
    """Кончилось место: OSError ENOSPC где-то в цепочке причин или тот же текст (обёртки скачивания пересказывают)."""
    seen = exc
    for _ in range(5):
        if seen is None:
            break
        if isinstance(seen, OSError) and seen.errno == errno.ENOSPC or _NO_SPACE.search(str(seen)):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


def _computer_out_of_space(base_dir: Path, exc: BaseException) -> str:
    """Место кончилось ДО записи на флешку — на диске компьютера: программа сначала скачивает файлы к себе. Раньше
    окно говорило «На флешке не хватает места», и техник трижды повторял запись на ту же флешку (лог №7407, ПК 1.1.11:
    метка флешки не сменилась — до форматирования не дошло). Текст ловит окно pc_no_space (user_errors.js)."""
    drive = Path(base_dir).anchor.rstrip("\\/")  # «C:» на Windows, на macOS — пусто
    try:
        free = f"свободно {_mb(shutil.disk_usage(base_dir).free)}"
    except OSError:
        free = ""
    where = ", ".join(part for part in (drive, free) if part)
    return (f"На диске компьютера{f' ({where})' if where else ''} не хватает места для файлов программы — она "
            f"скачивает их к себе, а потом пишет на флешку. Запись на флешку не начиналась. ({exc})")


def _nothing_to_write(problems: list[str]) -> str:
    """Итог, когда для флешки нет ни одного файла. Раньше программа форматировала флешку, писала 0 файлов и говорила
    «Флешка: записано» (лог №4505, ПК 1.1.1: список файлов этапа — 403; так же без интернета — №1878, №2597, №2941).
    Теперь флешку не трогаем вовсе, а причина — из того, что не скачалось (problems — строки «Не удалось…»)."""
    if any("ошибку 403" in problem for problem in problems):
        # Так отвечает закрытый каталог программе без ключа сборки — например, запущенной прямо во время обновления.
        return ("Сервер не пустил к файлам модели (ошибка 403) — перезапустите программу и нажмите «Записать» ещё "
                "раз. Флешку программа не трогала.")
    if problems:
        first = problems[0].strip().rstrip(".")
        first = first if len(first) <= 200 else first[:200] + "…"
        return (f"Файлы для флешки не скачались ({first}). Проверьте интернет и нажмите «Записать» ещё раз. "
                "Флешку программа не трогала.")
    return "Записывать нечего: у этого шага нет файлов для флешки, и приложения не выбраны. Флешку программа не трогала."


def _drive_to_dict(d) -> dict:
    return {"letter": d.letter, "label": d.label, "total_bytes": d.total_bytes,
            "free_bytes": d.free_bytes, "display": d.display}


def _file_items(path: Path) -> list[dict]:
    if path.is_dir():
        paths = sorted(p for p in path.rglob("*") if p.is_file() and p.name not in SERVICE_FILES)
    else:
        paths = [path] if path.is_file() and path.name not in SERVICE_FILES else []
    return [{"name": p.name, "path": str(p), "size": p.stat().st_size} for p in paths]


def _plan_items(plan: dict) -> list[dict]:
    """Очередь окна записи из плана (flash_plan.py) — в том порядке, в каком файлы пойдут на флешку."""
    items = []
    for item in plan["files"]:
        path = Path(item["local"])
        size = path.stat().st_size if path.is_file() else item.get("size", 0)
        items.append({"name": path.name, "path": item["local"], "size": size})
    return items


def _flash_write_block(stage: dict, block_index) -> dict | None:
    """Блок «Запись на флешку» этапа «Флешка» (см. car_generator.py:
    FlashBlockSpec) по номеру из JS; None — запись всего этапа по-старому
    (stage["run"])."""
    if block_index is None:
        return None
    blocks = stage.get("flash_blocks") or []
    block = blocks[block_index] if isinstance(block_index, int) and 0 <= block_index < len(blocks) else None
    if not block or block.get("kind") != "write":
        raise ValueError("Этот блок этапа не записывает файлы — обновите модель и повторите.")
    return block


def _scan_flash_block_items(base_dir: Path, block: dict, selected_apk_paths: list[str]) -> list[dict]:
    """Как _scan_usb_items, но для одного блока — в том же порядке, в каком его
    записывает usb_context.write_flash_files."""
    items: list[dict] = []
    for raw in block.get("files") or []:
        items += _file_items(Path(raw))
    if block.get("copy_selected_apks"):
        for raw in selected_apk_paths:
            items += _file_items(Path(raw))
    if block.get("shared_folder"):
        items += _file_items(base_dir / "cars" / "_shared" / block["shared_folder"])
    return items


def _scan_usb_items(base_dir: Path, model, stage: dict, stage_index: int, variant,
                     selected_apk_paths: list[str]) -> list[dict]:
    """Список файлов, которые в ЦЕЛОМ запишутся на флешку за этот запуск —
    отражает РОВНО ТУ ЖЕ структуру, что сгенерированный usb_step_N(ctx)
    фактически копирует (см. app/car_generator.py: _render_install_py,
    ветка "usb" — usb_dir → выбранные APK → общая папка _shared, в этом же
    порядке), но посчитан ЗАРАНЕЕ, до старта записи: технику нужно увидеть
    список файлов и общий счётчик ДО первого события прогресса (см.
    UsbApi.list_items). stage_index — 0-based позиция в load_stages(model),
    совпадает с (i-1) генератора (оба перебирают spec.steps/STAGES в одном
    и том же порядке, см. app/stage_runner.py:load_stages). Не гарантирует
    точность для ручной правки install.py — это чисто визуальная сводка, не
    влияет на саму запись (см. план)."""
    items: list[dict] = []
    root, number = closed_stages.stage_location(model.dir, stage, stage_index)  # закрытый этап — в _closed/
    usb_step_dir = root / "usb_files" / f"step_{number}"
    if variant:
        usb_step_dir = usb_step_dir / str(variant)
    if usb_step_dir.is_dir():
        for path in sorted(usb_step_dir.rglob("*")):
            if path.is_file() and path.name not in SERVICE_FILES:
                items.append({"name": path.name, "path": str(path), "size": path.stat().st_size})
    if stage.get("usb_copy_selected_apks"):
        for raw in selected_apk_paths:
            path = Path(raw)
            if path.is_file():
                items.append({"name": path.name, "path": str(path), "size": path.stat().st_size})
    shared_folder = stage.get("usb_shared_folder")
    if shared_folder:
        shared_dir = base_dir / "cars" / "_shared" / shared_folder
        if shared_dir.is_dir():
            for path in sorted(shared_dir.rglob("*")):
                if path.is_file() and path.name not in SERVICE_FILES:
                    items.append({"name": path.name, "path": str(path), "size": path.stat().st_size})
    return items


def _check_shared_kit_ready(base_dir: Path, shared_folder: str | None, manifest: dict[str, dict] | None) -> str | None:
    """Проверяет полноту комплекта cars/_shared/<shared_folder>/ ДО форматирования и записи флешки.
    Не даёт записать «огрызок» (например CarKit без carkit.apk), который потом не сработает на магнитоле."""
    if not shared_folder:
        return None
    cars_dir = base_dir / "cars"
    folder = cars_dir / "_shared" / shared_folder
    if manifest is not None:
        missing = shared_folder_missing_files(manifest, cars_dir, shared_folder)
        if missing:
            sample = ", ".join(missing[:2])
            return (f"Комплект «{shared_folder}» скачался не весь — не хватает файлов: {len(missing)} "
                    f"({sample}). Проверьте интернет и повторите запись. Флешку программа не трогала.")
    if (folder / FOLDER_INCOMPLETE_MARK).exists():
        return (f"Комплект «{shared_folder}» был скачан не полностью, а связи с сервером нет — "
                "проверьте интернет и повторите запись. Флешку программа не трогала.")
    has_files = folder.is_dir() and any(p.is_file() and p.name not in SERVICE_FILES for p in folder.rglob("*"))
    if not has_files:
        return (f"Комплект «{shared_folder}» не скачан — проверьте интернет и повторите запись. "
                "Флешку программа не трогала.")
    return None


def _expected_shared_files(base_dir: Path, shared_folder: str | None) -> list[tuple[str, int]]:
    if not shared_folder:
        return []
    folder = base_dir / "cars" / "_shared" / shared_folder
    if not folder.is_dir():
        return []
    result: list[tuple[str, int]] = []
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path.name not in SERVICE_FILES:
            result.append((path.relative_to(folder).as_posix(), path.stat().st_size))
    return result


class UsbApi:
    def __init__(self, base_dir, scanner_api):
        self.base_dir = base_dir
        self._scanner_api = scanner_api
        self._cancel_flag = threading.Event()
        self._thread: threading.Thread | None = None
        # Сколько файлов уже записано — для строки «Техник нажал «Остановить»» и итога прерванной записи.
        self._written: tuple[int, int] | None = None

    @property
    def _running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def list_drives(self, include_all: bool = False) -> list[dict]:
        return [_drive_to_dict(d) for d in _list_drives(include_all, self.base_dir)]

    def list_items(self, model_key: str, stage_index: int, variant, selected_apk_paths: list[str],
                   block: int | None = None) -> dict:
        """Считает список файлов, которые запишутся на флешку — вызывается
        ДО start(), чтобы фронтенд успел показать очередь в окне прогресса
        (см. app/web/frontend/js/screens/dialogs.js) раньше, чем начнётся
        сама запись. Быстрый, синхронный (только stat() файлов, уже
        докачанных ранее содержимым модели — см. sync_model_files в
        load_spec/_worker ниже), ничего не запускает. block — номер блока
        записи этапа «Флешка» (0-based), None — весь этап по-старому."""
        model = self._scanner_api.get_model(model_key)
        if model is None:
            return {"ok": False, "error": "unknown model key"}
        stage = load_stages(model)[stage_index]
        try:
            flash_block = _flash_write_block(stage, block)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if flash_block:
            plan = self._block_plan(flash_block, selected_apk_paths, with_manifest=False)
            items = (_plan_items(plan) if plan is not None
                     else _scan_flash_block_items(self.base_dir, flash_block, selected_apk_paths))
        else:
            items = _scan_usb_items(self.base_dir, model, stage, stage_index, variant, selected_apk_paths)
        return {"ok": True, "items": items}

    def _block_plan(self, block: dict, selected_apk_paths: list[str], with_manifest: bool,
                    log=lambda message: None) -> dict | None:
        """План записи блока этапа «Флешка» общим кодом каталога (flash_writer.make_plan: серверный
        cars/_shared/flash_plan.py или встроенный). None — план не сложился: пишем по-старому (write_flash_files).
        Обычный этап «Флешка» по-прежнему пишет install.py модели — он и так приходит с сервера."""
        try:
            url = get_base_url(self.base_dir) if with_manifest else None
            shared = block.get("shared_folder")
            request = {
                "roots": {"cars": str(self.base_dir / "cars"), "apk": str(self.base_dir / "apk")},
                "manifest": fetch_manifest(url) if url else None,
                "files": [str(path) for path in block.get("files") or []],
                "selected_apks": [str(path) for path in selected_apk_paths] if block.get("copy_selected_apks") else [],
                "apks_dest": block.get("apks_dest") or "",
                "shared": str(self.base_dir / "cars" / "_shared" / shared) if shared else None,
            }
            return flash_writer.make_plan(request, self.base_dir / "cars" / "_shared", self.base_dir, log=log)
        except Exception as exc:  # noqa: BLE001 — и встроенный не сложился: по-старому
            log(f"Список файлов для флешки не составлен ({exc}) — пишу по-старому.")
            return None

    def start(self, model_key: str, stage_index: int, variant, selected_apk_paths: list[str],
              drive_letter: str, do_format: bool, filesystem: str, block: int | None = None) -> dict:
        if self._running:
            return {"ok": False, "error": "Копирование уже выполняется."}
        model = self._scanner_api.get_model(model_key)
        if model is None:
            return {"ok": False, "error": "unknown model key"}
        stage = load_stages(model)[stage_index]
        try:
            flash_block = _flash_write_block(stage, block)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        self._cancel_flag = threading.Event()
        self._thread = threading.Thread(
            target=self._worker,
            args=(model, stage, stage_index, variant, selected_apk_paths, drive_letter, do_format, filesystem,
                  flash_block),
            daemon=True,
        )
        self._thread.start()
        return {"ok": True}

    def cancel(self) -> dict:
        if self._running:
            self._cancel_flag.set()
            written = self._written
            self._journal("Техник нажал «Остановить»" + (f": записано {written[0]} из {_of_files(written[1])}."
                                                          if written else " во время подготовки файлов (скачивание)."))
            self._log("Останавливаю... (завершится на ближайшей проверке)")
        return {"ok": True}

    def _check_cancelled(self):
        if self._cancel_flag.is_set():
            raise InstallCancelled("Копирование остановлено пользователем.")

    def _worker(self, model, stage, stage_index, variant, selected_apk_paths, drive_letter, do_format, filesystem,
                flash_block: dict | None = None):
        self._written = None
        items: list[dict] = []
        write_started: float | None = None
        problems: list[str] = []  # что не скачалось («Не удалось…») — для итога, если писать окажется нечего

        def prepare_log(message) -> None:
            if str(message).startswith("Не удалось"):
                problems.append(str(message))
            self._log(message)

        try:
            prepare_started = time.monotonic()
            meter = _DownloadMeter(stage_index, self._progress)
            url = get_base_url(self.base_dir)
            manifest = fetch_manifest(url) if url else None
            sync_model_files(self.base_dir, model, log=prepare_log,
                             check_cancelled=self._check_cancelled,
                             manifest=manifest,
                             on_progress=meter.step())
            ensure_apks_downloaded(self.base_dir, self.base_dir / "apk", selected_apk_paths,
                                    log=prepare_log, check_cancelled=self._check_cancelled,
                                    on_progress=meter.step())
            shared_folder = flash_block.get("shared_folder") if flash_block else stage.get("usb_shared_folder")
            if shared_folder:
                sync_shared_folder(self.base_dir, shared_folder,
                                    log=prepare_log, check_cancelled=self._check_cancelled,
                                    manifest=manifest,
                                    on_progress=meter.step())
            if meter.bytes:
                self._journal(f"Скачано перед записью: {_mb(meter.bytes)} за {_took(time.monotonic() - prepare_started)}.")

            # Блок этапа «Флешка» — по плану общим кодом каталога (flash_plan.py): папки комплекта по манифесту,
            # недостающие файлы докачиваются, на флешку — по путям плана. Не сложился — по-старому (write_flash_files).
            plan = self._block_plan(flash_block, selected_apk_paths, True, self._log) if flash_block else None
            if plan is not None:
                if plan.get("source") == "server":
                    self._journal("Список файлов для флешки — общим кодом каталога.")
                for local in plan["local_cleanup"]:
                    try:
                        Path(local).unlink()
                    except OSError:
                        pass
                ensure_apks_downloaded(self.base_dir, self.base_dir / "apk", [f["local"] for f in plan["files"]],
                                        log=prepare_log, check_cancelled=self._check_cancelled,
                                        on_progress=meter.step())
                missing = [f for f in plan["files"]
                           if not Path(f["local"]).is_file()
                           or (f.get("size", 0) > 0 and Path(f["local"]).stat().st_size != f["size"])]
                if missing and len(missing) < len(plan["files"]):
                    # «Файл не скачан» — тот же текст, что на Android: по нему окно «Нет интернета» (user_errors.js).
                    self._finish(False, f"Файл не скачан: «{Path(missing[0]['local']).name}» — проверьте интернет и "
                                        "повторите запись. Флешку программа не трогала.")
                    return
                if missing:
                    plan["files"] = []
            # Список файлов (тот же, что list_items() уже отдал фронтенду до старта, см. её докстринг) — ДО
            # форматирования: если писать нечего, флешку не трогаем вовсе (см. _nothing_to_write).
            if plan is not None:
                items = _plan_items(plan)
            else:
                items = (_scan_flash_block_items(self.base_dir, flash_block, selected_apk_paths) if flash_block
                         else _scan_usb_items(self.base_dir, model, stage, stage_index, variant, selected_apk_paths))
            if not items:
                self._finish(False, _nothing_to_write(problems))
                return
            # Комплект (например, CarKit) и файлы этапа должны скачаться ЦЕЛИКОМ — без одного файла флешка
            # на магнитоле не сработает. Останавливаемся ДО форматирования и записи.
            kit_problem = _check_shared_kit_ready(self.base_dir, shared_folder, manifest)
            if kit_problem:
                self._journal(kit_problem)
                self._finish(False, kit_problem)
                return
            if not flash_block and manifest is not None:
                step_missing = usb_step_missing_files(manifest, self.base_dir / "cars", model.dir,
                                                      stage, stage_index, variant)
                if step_missing:
                    sample = ", ".join(step_missing[:2])
                    msg = (f"Файлы этапа скачались не полностью — не хватает: {len(step_missing)} "
                           f"({sample}). Проверьте интернет и повторите запись. Флешку программа не трогала.")
                    self._journal(msg)
                    self._finish(False, msg)
                    return
            if problems:
                self._journal("Скачалось не всё (подробности выше) — на флешку пойдут только скачанные файлы.")
            # Сценарий записи (UsbContext → stage["run"]) копирует ВЕСЬ выбор техника — и нескачанное тоже: «пойдут
            # только скачанные», а запись падала WinError 2 на нескачанном APK, уже после форматирования (ПК 1.1.24,
            # №15281; так с 1.1.3 — №9120, №9256, №12497, №14089, №14483). Дальше — только то, что есть на диске.
            selected_apk_paths = [p for p in selected_apk_paths if Path(p).is_file()]

            new_mount = None
            if do_format:
                try:
                    new_mount = format_drive(drive_letter, filesystem, model.name, self.base_dir, log=self._log)
                except UsbSafetyError as exc:
                    self._finish(False, str(exc))
                    return
                if self._cancel_flag.is_set():
                    self._finish(False, "Остановлено пользователем после форматирования.")
                    return

            # На Windows буква диска не меняется после форматирования
            # (format_drive там ничего не возвращает — new_mount всегда
            # None). На macOS diskutil eraseDisk стирает ВЕСЬ физический
            # диск и монтирует новый том по новому пути — см.
            # usb_utils_mac.py:format_drive, drive_letter выше уже
            # недействителен.
            if new_mount:
                drive_root = Path(new_mount)
            elif sys.platform == "win32":
                drive_root = Path(f"{drive_letter}\\")
            else:
                drive_root = Path(drive_letter)

            # После форматирования том иногда не сразу готов к записи — ждём (см. _await_drive_ready, лог №1865).
            if do_format:
                _await_drive_ready(drive_root, log=self._log)
                if self._cancel_flag.is_set():
                    self._finish(False, "Остановлено пользователем после форматирования.")
                    return

            # Пишем svlog.flag — со флешки уходит svengmode.flag прошлого шага (и наоборот), см. TRIGGER_FLAGS.
            if plan is not None:
                remove_flash_files(drive_root, plan["remove_on_flash"], self._log)
            else:
                remove_other_trigger_flags(drive_root, [item["name"] for item in items], self._log)
            self._journal(f"Пишу на флешку {drive_root}: {_files(len(items))}, {_mb(sum(i['size'] for i in items))}"
                          + (f", после форматирования в {filesystem}" if do_format else "") + ".")
            self._written = (0, len(items))

            def on_written(path, bytes_done, bytes_total, files_done, files_total, state):
                self._written = (files_done, files_total)
                self._progress_apk(stage_index, path, files_done, files_total, state, bytes_done, bytes_total)

            ctx = UsbContext(
                drive_root=drive_root,
                model_dir=model.dir,
                selected_apks=selected_apk_paths,
                log_fn=self._log,
                cancel_flag=self._cancel_flag,
                variant=variant,
                shared_dir=self.base_dir / "cars" / "_shared",
                on_progress=on_written,
                files_total=len(items),
            )
            write_started = time.monotonic()
            if plan is not None:
                for item in plan["files"]:
                    ctx.copy_file(item["local"], item["dest"])
            elif flash_block:
                write_flash_files(ctx, flash_block)
            else:
                stage["run"](ctx)

            # Пост-проверка на самой флешке: каждый записанный файл (и весь комплект shared_folder)
            # должен реально присутствовать на флешке с точным размером, иначе флешка не сработает.
            if plan is not None:
                expected_on_flash = [(item["dest"], Path(item["local"]).stat().st_size) for item in plan["files"]]
            else:
                expected_on_flash = list(ctx.written_files)
                expected_on_flash.extend(_expected_shared_files(self.base_dir, shared_folder))
            verify_problems = verify_flash_files(drive_root, expected_on_flash, log=self._log)
            if verify_problems:
                sample = ", ".join(verify_problems[:3])
                msg = (f"Проверка флешки не пройдена: на флешке не хватает или повреждены файлы "
                       f"({len(verify_problems)} шт.: {sample}). Отформатируйте флешку или возьмите другую и повторите запись.")
                self._journal(msg)
                self._finish(False, msg)
                return
        except InstallCancelled as exc:
            self._journal_write_stopped("остановлена техником", write_started)
            self._finish(False, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - показываем пользователю любую ошибку
            # Traceback больше не льём в видимый лог — см. app/runner.py за
            # тем же решением и обоснованием.
            self._journal_write_stopped(f"прервалась ({exc})", write_started)
            if write_started is None and _out_of_space(exc):
                self._finish(False, _computer_out_of_space(self.base_dir, exc))
            else:
                self._finish(False, f"Ошибка: {exc}")
            return
        total = sum(item["size"] for item in items)
        self._journal(f"Запись на флешку закончена: {_files(len(items))}, {_mb(total)} за "
                      f"{_took(time.monotonic() - (write_started or time.monotonic()))}.")
        self._finish(True, "Копирование на флешку завершено.")

    def _journal_write_stopped(self, how: str, write_started: float | None) -> None:
        if write_started is None or self._written is None:
            return  # запись не начиналась — причина и так в итоговой строке
        done, total = self._written
        self._journal(f"Запись на флешку {how}: записано {done} из {_of_files(total)} за "
                      f"{_took(time.monotonic() - write_started)}.")

    def _log(self, message) -> None:
        event_bridge.push({"kind": "usb_log", "text": str(message)})

    def _journal(self, message: str) -> None:
        """И в журнал окна записи, и в журнал сессии, который уходит на сервер (stage_wizard.js: событие install_log).
        Раньше там была одна итоговая строка «записано / остановлена» — что происходило, по логу было не понять."""
        self._log(message)
        event_bridge.push({"kind": "install_log", "text": str(message)})

    @staticmethod
    def _progress(done: int, total: int, files_done: int | None = None,
                  files_total: int | None = None) -> None:
        event_bridge.push({"kind": "sync_progress", "done": done, "total": total,
                           "files_done": files_done, "files_total": files_total})

    @staticmethod
    def _progress_apk(stage_index: int, path: str, completed: int, total: int, state: str,
                       bytes_done: int, bytes_total: int) -> None:
        """Тот же формат события "apk_progress", что уже используют
        установка приложений на Android (см. WebBridge.kt: pushApkProgress) и
        общий UI-компонент app/web/frontend/js/progress08.js — переиспользуем
        готовое кольцо с процентом и очередь файлов вместо изобретения
        нового индикатора специально для записи на флешку (см. dialogs.js)."""
        event_bridge.push({
            "kind": "apk_progress", "stage_index": stage_index, "path": path,
            "completed": completed, "total": total, "state": state,
            "phase": "write", "determinate": bytes_total > 0,  # «Запись на флешку» (progress08.js), не «Передача приложения»
            "bytes_done": bytes_done, "bytes_total": bytes_total,
        })

    def _finish(self, success: bool, message: str) -> None:
        self._progress(0, 0)
        event_bridge.push({"kind": "usb_finished", "success": success, "message": message})
