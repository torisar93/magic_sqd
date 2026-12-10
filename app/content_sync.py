"""Тихая синхронизация с собственным сервером (см. server/README.md) —
замена старой синхронизации с публичной папкой Я.Диска. Адрес настраивается
один раз через server.json (см. content_config.py), дальше программа сама
решает, что и когда скачивать:
    - скрипты/инструкции моделей (cars/) — автоматически при каждом
      запуске программы, сами APK при этом не трогаются;
    - файлы конкретной модели (files/, usb_files/) — прямо перед
      установкой этой модели (то есть по факту запроса пользователя).

Сервер отдаёт содержимое папки через nginx `autoindex_format json;`
(см. server/nginx_magicsqd.conf) — вместо API конкретного облака тут
достаточно обычного рекурсивного обхода JSON-листингов директорий.

Тяжёлые payload'ы (APK, прошивки) НЕ подтягиваются автоматически при
запуске — только по явному действию пользователя (кнопка "Скачать файлы
модели"/"Скачать всё" в gui.py) или непосредственно перед использованием
конкретного файла (см. model_needs_download/sync_model_files/
sync_shared_apks/ensure_apks_downloaded). Исключение — список (не сами
файлы) общей библиотеки apk/: его лёгкий обход (list_shared_apk_catalog)
тоже идёт при каждом запуске, как и cars/-скрипты, — иначе дерево выбора
приложений было бы пустым, пока пользователь не нажмёт "Скачать" сам."""
from __future__ import annotations
import http.client
import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import quote, urlparse

from . import apk_registry, catalog_crypto, catalog_key, closed_stages, offline_pack
from .content_config import get_base_url

CHUNK_SIZE = 1024 * 1024

# Обход дерева cars/ на сервере — сколько параллельных запросов листинга
# папок держим одновременно (см. list_files_recursive). cars/ у нас всего
# 2 уровня вложенности (марка/модель), так что обход идёт волнами по
# уровням, а не рекурсивно по потокам — ограничение здесь просто чтобы не
# бомбардировать маленький VPS/nginx сотней одновременных соединений сразу.
_LISTING_WORKERS = 16

# Собственно скачивание файлов (см. sync_tree) — при первом запуске
# программы (пустой cars/) это сотни мелких файлов (stages.py/install.py/
# instruction.html на модель), каждый — отдельное HTTP-соединение. Раньше
# качались строго по одному — при round-trip до VPS в 100-200мс это и
# давало те самые 30-40 секунд первого запуска, хотя сам объём данных
# крошечный. Тот же пул, что и для листинга, по той же причине (не больше
# одновременных соединений, чем нужно, чтобы не забить маленький nginx).
_DOWNLOAD_WORKERS = 16


# Скрытые (тестовые) модели — группы пользователей, см. server/user_groups.py: вошедший
# в аккаунт техник присылает cookie сессии со всеми запросами к каталогу, и сервер отдаёт
# ему каталог с моделями его групп и пускает к их файлам. Ставит AuthApi при входе/выходе
# (см. app/web/api/auth_api.py); cookie уходит только на сервер аккаунтов (host).
_auth_cookie: str | None = None
_auth_host: str | None = None


def set_auth_cookie(cookie: str | None, host: str | None = None) -> None:
    global _auth_cookie, _auth_host
    _auth_cookie, _auth_host = (cookie, host) if cookie and host else (None, None)


# Токен официальной сборки (app/app_token.py): сервер отдаёт каталог только с ним. Ставит запуск программы
# (sync_api), если в сборке есть секрет; без секрета (из исходников) — None, запрос идёт без токена.
_app_token = None


def set_app_token(token) -> None:
    global _app_token
    _app_token = token


def app_token_header() -> dict:
    """Заголовок токена официальной сборки для своих запросов к серверу (ИИ-мастер, ai_client.py); {} — без токена."""
    return _app_token.header() if _app_token is not None else {}


def open_url(url: str, timeout: float):
    """urlopen для запросов к каталогу — с токеном официальной сборки и cookie сессии техника, если он вошёл.
    Сервер не принял токен (403) — один повтор с новым: часы устройства после выдачи токена могли уйти назад, и программа
    ещё считала его годным (№10419: файл модели — 403 и окно «Нет интернета»)."""
    for attempt in range(2):
        request = urllib.request.Request(url)
        if _app_token is not None:
            for name, value in _app_token.header().items():
                request.add_header(name, value)
        if _auth_cookie and urlparse(url).hostname == _auth_host:
            request.add_header("Cookie", _auth_cookie)
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code != 403 or attempt or not hasattr(_app_token, "invalidate"):
                raise
            _app_token.invalidate()


class ContentSyncError(RuntimeError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code  # код HTTP-ответа, если ошибка из-за него (см. _get_json) — иначе None


def _encode_path(path: str) -> str:
    return "/".join(quote(part) for part in path.split("/") if part)


def _get_json(url: str) -> list[dict]:
    try:
        with open_url(url, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ContentSyncError(f"Сервер вернул ошибку {exc.code} для {url}", code=exc.code) from exc
    except urllib.error.URLError as exc:
        raise ContentSyncError(f"Не удалось обратиться к серверу: {exc.reason}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ContentSyncError(f"Сервер вернул не-JSON для {url}: {exc}") from exc


def list_files_recursive(base_url: str, subpath: str = "", skip_dirs: tuple = (),
                          no_recurse_dirs: tuple = (), log=lambda m: None) -> list[dict]:
    """Плоский список всех файлов (без папок), рекурсивно по всем подпапкам.
    skip_dirs — имена подпапок, в которые не заходим вовсе, где бы они ни
    встретились (не просто фильтруем результат — экономим отдельный запрос
    листинга на каждую). no_recurse_dirs — точные пути (относительно
    subpath/корня), у которых листингуются только СВОИ файлы, но не их
    подпапки — в отличие от skip_dirs, сама эта папка не пропускается
    целиком, просто её подпапки не разворачиваются вглубь (см. sync_scripts:
    cars/_shared/ — лёгкие *.py-хелперы лежат прямо в ней, а тяжёлые
    payload-наборы техника — в её подпапках, см. usb_shared_folder).
    Каждый элемент: {"path": "<путь от корня content/>", "size": int}.

    Обход идёт ВОЛНАМИ по уровням вложенности (level-order), а не строго
    рекурсивно по одной папке за раз: все листинги очередного уровня (все
    марки разом, потом все модели разом и т.д.) запрашиваются параллельно
    через пул потоков (см. _LISTING_WORKERS) — при паре десятков марок и
    ~сотне моделей это ~100 листингов, и последовательно (старое поведение,
    по HTTP-запросу за раз) обход cars/ при старте программы становится
    заметно долгим по мере роста каталога моделей. cars/ у нас всего 2
    уровня вложенности (марка/модель), так что этот подход почти всегда
    укладывается в 2-3 волны запросов вместо ~100 запросов подряд.
    log получает по одной строке на папку ВЕРХНЕГО уровня (например каждую
    марку внутри cars/), как и раньше, просто теперь пачкой перед началом
    следующей волны, а не по одной непосредственно перед заходом в неё."""
    top = subpath.strip("/")
    top_depth = top.count("/") + 1 if top else 0
    files: list[dict] = []

    # Листинг САМОГО subpath — как и раньше, ошибка (в т.ч. 404 "такой папки
    # на сервере нет вовсе") пробрасывается вызывающему как есть (см.
    # sync_tree: различает 404 корня от прочих ошибок). Ошибки где-то ГЛУБЖЕ
    # дерева (одна подпапка недоступна) — уже не повод обрывать весь обход,
    # см. _list_one ниже, это не было принципиальной гарантией и раньше
    # такое поведение (одна плохая подпапка рушит весь sync_tree) было скорее
    # побочным эффектом рекурсии, чем осознанным решением.
    root_entries = _get_json(f"{base_url}/{_encode_path(top)}/" if top else f"{base_url}/")

    def _consume(rel_path: str, entries: list[dict], next_level: list[str]) -> None:
        no_recurse = rel_path in no_recurse_dirs
        for entry in entries:
            name = entry.get("name", "")
            if not name:
                continue
            child_rel = f"{rel_path}/{name}" if rel_path else name
            if entry.get("type") == "directory":
                if name in skip_dirs or no_recurse:
                    continue
                next_level.append(child_rel)
            else:
                files.append({"path": child_rel, "size": entry.get("size", -1)})

    level_dirs: list[str] = []
    _consume(top, root_entries, level_dirs)

    with ThreadPoolExecutor(max_workers=_LISTING_WORKERS) as executor:
        while level_dirs:
            if top_depth and level_dirs[0].count("/") + 1 == top_depth + 1:
                for rel_path in level_dirs:
                    log(f"Проверяю {rel_path}...")
            next_level: list[str] = []
            listings = executor.map(lambda rp: _list_one(base_url, rp), level_dirs)
            for rel_path, entries in zip(level_dirs, listings):
                if entries is None:
                    continue  # 404/сетевая ошибка на этой подпапке — просто пропускаем её
                _consume(rel_path, entries, next_level)
            level_dirs = next_level
    return files


def _list_one(base_url: str, rel_path: str) -> list[dict] | None:
    """Листинг одной папки — None при 404/сетевой ошибке (папки может не
    быть на сервере вовсе, это не повод рушить обход остального дерева,
    см. list_files_recursive/sync_tree: 404 самого корня — отдельный
    случай "такой папки нет", а 404 где-то в глубине дерева просто
    пропускаем, как и раньше делал бы вызывающий на верхнем уровне)."""
    url = f"{base_url}/{_encode_path(rel_path)}/" if rel_path else f"{base_url}/"
    try:
        return _get_json(url)
    except ContentSyncError:
        return None


def fetch_manifest(base_url: str) -> dict[str, dict] | None:
    """Скачивает единый манифест content/manifest.json (см. server/backend.py:
    write_manifest) — ОДИН HTTP-запрос вместо рекурсивного обхода директорий
    через nginx autoindex (см. list_files_recursive), который иначе
    приходится повторять для каждого вида синхронизации отдельно (cars-
    скрипты при старте, files/usb_files конкретной модели перед установкой,
    cars/_shared/<набор> перед USB-этапом, каталог apk/ и его *.json
    сайдкары) — на разросшемся дереве моделей это было десятки-сотни
    запросов на один запуск программы. Возвращает {"<путь от content/>":
    {"size": int, "mtime": float | None}} или None, если манифеста на
    сервере нет (старый бэкенд, ещё не обновлённый) или сеть недоступна —
    тогда вызывающий код откатывается на list_files_recursive для конкретно
    нужного ему поддерева, как раньше."""
    global _last_early_access
    try:
        with open_url(f"{base_url}/manifest.json", timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    # Таймаут и обрыв на чтении (resp.read) — не URLError: «TimeoutError: The read operation timed out» уходил наверх
    # необработанной ошибкой интерфейса (ПК 1.1.21, BAIC, №15424; разбор 12.11.2026). Любой сбой сети/ответа — «нет
    # манифеста», вызывающий откатывается как раньше.
    except (OSError, ValueError, http.client.HTTPException):
        return None
    files = data.get("files")
    if not isinstance(files, dict):
        return None
    early = data.get("early_access")
    _last_early_access = early if isinstance(early, dict) else {}
    result = {}
    for path, entry in files.items():
        if isinstance(entry, dict) and isinstance(entry.get("size"), int):
            result[path] = {"size": entry["size"], "mtime": entry.get("mtime")}
    return result


# Раздел "early_access" последнего скачанного манифеста (см. server/user_groups.py:
# filter_manifest): {"Марка/Модель": {"open_at": когда откроется всем, "files": витрина}}.
# fetch_manifest возвращает только "files" (так его ждут все вызывающие), поэтому этот
# раздел запоминается здесь и забирается sync_early_access.
_last_early_access: dict = {}


def last_early_access() -> dict:
    return _last_early_access


def filter_manifest(manifest: dict[str, dict], subpath: str, skip_dirs: tuple = (),
                     no_recurse_dirs: tuple = ()) -> list[dict]:
    """То же самое, что list_files_recursive(base_url, subpath, skip_dirs,
    no_recurse_dirs), но без единого сетевого запроса — берёт срез уже
    скачанного манифеста (см. fetch_manifest). skip_dirs — имя ЛЮБОГО
    компонента пути (кроме самого файла) исключает запись, где бы он ни
    встретился на пути к файлу. no_recurse_dirs — точные пути (от корня
    content/), у которых в результат попадают только файлы ПРЯМО в них, но
    не из более глубоких подпапок — семантика идентична list_files_recursive,
    манифест просто уже содержит всё дерево целиком, фильтрация локальная."""
    prefix = subpath.strip("/")
    result = []
    for path, entry in manifest.items():
        if prefix and path != prefix and not path.startswith(f"{prefix}/"):
            continue
        dir_segments = path.split("/")[:-1]
        if any(seg in skip_dirs for seg in dir_segments):
            continue
        if any(path.startswith(f"{nr}/") and "/" in path[len(nr) + 1:] for nr in no_recurse_dirs):
            continue
        result.append({"path": path, "size": entry["size"], "mtime": entry.get("mtime")})
    return result


def _is_stale(local_path: Path, item: dict) -> bool:
    """Файл нужно перекачать, если его нет локально, отличается размер,
    либо (при известном mtime с сервера) сохранённая при прошлой закачке
    mtime не совпадает с текущей mtime на сервере — раньше сверяли только
    size, из-за чего правка файла без изменения байтовой длины (например
    правка instruction.html той же длины) тихо не перекачивалась, см.
    download_file (штампует mtime сервера на скачанный файл)."""
    if not local_path.exists():
        return True
    st = local_path.stat()
    # Зашифрованный файл модели (catalog_key) больше на catalog_crypto.OVERHEAD — это не повод перекачивать.
    if not catalog_crypto.stored_size_matches(local_path, st.st_size, item.get("size", -1)):
        return True
    remote_mtime = item.get("mtime")
    if remote_mtime is not None and abs(st.st_mtime - remote_mtime) > 2:
        return True
    return False


def local_copy_is_current(path: Path, item: dict) -> bool:
    """Локальная копия — та же версия, что на сервере (item — запись манифеста): тот же размер и время изменения. Время
    сервера ставится при скачивании (download_file(mtime=…)); APK, докачанные до 1.0.56, его не получали — у них время
    скачивания: скачан ПОСЛЕ последней правки файла на сервере — та же версия (время сервера ставим, дальше сверка
    точная), раньше — устарел. Сервер времени не знает — сверяем только размер."""
    try:
        st = path.stat()
    except OSError:
        return False
    if not catalog_crypto.stored_size_matches(path, st.st_size, item.get("size", -1)):
        return False
    remote_mtime = item.get("mtime")
    if remote_mtime is None or abs(st.st_mtime - remote_mtime) <= 2:
        return True
    if st.st_mtime > remote_mtime:
        try:
            os.utime(path, (st.st_atime, remote_mtime))
        except OSError:
            pass
        return True
    return False


def _replace_with_retry(tmp_dest: Path, dest: Path, attempts: int = 6, delay: float = 0.4) -> None:
    """Подменяет dest скачанным .part. На Windows файл-приёмник, который в этот
    момент открыт (окно с инструкцией показывает картинку, антивирус или
    индексатор сканирует свежий файл), не даёт себя заменить — WinError 32 —
    и раньше .part оставался лежать, а весь этап проверки обновлений падал
    (реальные логи двух разных пользователей). Такая занятость почти всегда
    краткая — повторяем; если не отпустило, убираем .part и сообщаем
    понятной ошибкой: старый файл на месте, следующая синхронизация повторит."""
    for attempt in range(attempts):
        try:
            tmp_dest.replace(dest)
            return
        except PermissionError as exc:
            if attempt + 1 < attempts:
                time.sleep(delay * (attempt + 1))
                continue
            tmp_dest.unlink(missing_ok=True)
            raise ContentSyncError(
                f"Не удалось обновить {dest.name}: файл занят другой программой "
                f"(останется прежняя версия, обновится при следующей проверке): {exc}") from exc


def download_file(base_url: str, remote_path: str, dest: Path,
                   log=lambda m: None, chunk_size: int = CHUNK_SIZE,
                   check_cancelled=lambda: None, mtime: float | None = None,
                   on_progress=lambda done, total, *args: None) -> None:
    """Скачивает один файл в dest (атомарно — через .part)."""
    url = f"{base_url}/{_encode_path(remote_path)}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Своё имя .part у каждого скачивания: две синхронизации одной папки (инструкция открывается, пока идёт проверка
    # обновлений) писали в один «картинка.png.part» — первая его переименовывала, вторая падала WinError 2
    # «не удается найти … .part» (№17583, ПК 1.1.25). Теперь каждая подменяет итоговый файл своим целым .part.
    tmp_dest = dest.with_name(f"{dest.name}.{os.getpid()}-{threading.get_ident()}.part")
    try:
        with open_url(url, timeout=60) as resp, open(tmp_dest, "wb") as f:
            try:
                total_bytes = int(resp.headers.get("Content-Length") or 0)
            except ValueError:
                total_bytes = 0
            received = 0
            last_report = 0.0
            if total_bytes:
                on_progress(0, total_bytes)
            while True:
                check_cancelled()
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                received += len(chunk)
                now = time.monotonic()
                # Не засоряем очередь UI тысячами событий, но обновляем
                # длинный APK достаточно часто, чтобы процент был живым.
                if total_bytes and (received >= total_bytes or now - last_report >= 0.12):
                    on_progress(received, total_bytes)
                    last_report = now
            # Реальный случай: обрыв интернета на середине скачивания
            # многосотмегабайтного .apk — urllib на некоторых обрывах
            # соединения молча возвращает "конец потока" вместо исключения,
            # без этой проверки получаем НЕПОЛНЫЙ файл, который выглядит как
            # успешно скачанный (ensure_apks_downloaded ниже раньше проверял
            # только факт существования файла — обрубленный .apk оставался
            # навсегда и раз за разом проваливал установку на магнитоле с
            # непонятной ошибкой парсинга).
            if total_bytes and received != total_bytes:
                raise ContentSyncError(
                    f"Скачано {received} из {total_bytes} байт — соединение оборвалось")
    except (urllib.error.HTTPError, urllib.error.URLError) as exc:
        tmp_dest.unlink(missing_ok=True)
        raise ContentSyncError(f"Ошибка скачивания {remote_path}: {exc}") from exc
    except (TimeoutError, ConnectionError, http.client.HTTPException) as exc:
        # Обрыв посреди скачивания (ПК 1.1.25, №17173: «Скачиваю YK_MonjaroMOD…», 7 мин, «Ошибка установки: The read
        # operation timed out» — упал весь этап): как обрыв HTTP — «Не удалось скачать X», остальные файлы качаются
        # дальше. Текст исключения остаётся в сообщении — по нему окно «Нет интернета» (user_errors.js).
        tmp_dest.unlink(missing_ok=True)
        raise ContentSyncError(f"Ошибка скачивания {remote_path}: связь оборвалась ({exc})") from exc
    except BaseException:
        tmp_dest.unlink(missing_ok=True)
        raise
    # Собственные файлы модели (спека, скрипты, инструкции — catalog_key.is_encrypted_path) храним
    # зашифрованными ключом этой установки; без ключа (запуск из исходников) — как есть.
    if catalog_key.is_configured() and catalog_key.is_encrypted_path(remote_path):
        tmp_dest.write_bytes(catalog_key.encrypt_bytes(tmp_dest.read_bytes()))
    _replace_with_retry(tmp_dest, dest)
    if mtime is not None:
        # Штампуем mtime сервера на локальный файл — это то, с чем следующий
        # sync сравнит manifest.json (см. _is_stale), а не время скачивания.
        try:
            os.utime(dest, (mtime, mtime))
        except OSError:
            pass
    # APK общей библиотеки скачала сама программа — запомнить (apk_registry: положенные вручную не считаются).
    where = apk_registry.apk_dir_and_rel(dest, remote_path) if remote_path.endswith(".apk") else None
    if where is not None:
        apk_registry.record(where[0], where[1], dest)


def _download_one(base_url: str, remote_path: str, local_path: Path,
                   log, check_cancelled, mtime: float | None = None,
                   on_progress=lambda done, total, *args: None) -> bool:
    """Один файл для параллельного скачивания в sync_tree — обёртка над
    download_file с логом и обработкой ошибки конкретно этого файла (не
    должна рушить скачивание остальных, см. вызов через ThreadPoolExecutor
    ниже). Раньше логировала "Скачиваю <файл>..." на КАЖДЫЙ файл — при
    первой синхронизации модели (сотни мелких файлов) это превращало лог в
    сплошной технический список; теперь ход дела показывает прогресс-бар
    (см. on_progress в sync_tree), а не текст построчно."""
    check_cancelled()
    try:
        download_file(base_url, remote_path, local_path, log=log, check_cancelled=check_cancelled,
                      mtime=mtime, on_progress=on_progress)
        return True
    except ContentSyncError as exc:
        log(f"Не удалось скачать {remote_path}: {exc}")
        return False


LOCAL_EDIT_MARKER_FILENAME = "_local_edit.json"


def mark_local_edit(model_dir: Path) -> None:
    """Ставится car_editor_api.py сразу после локального сохранения правки
    моделью, которая НЕ ушла напрямую на сервер (обычный техник — заявка
    уходит на модерацию, сама папка модели на сервере пока не тронута, см.
    _worker() в car_editor_api.py). Пока маркер стоит, sync_model_files/
    sync_scripts ниже не перекачивают файлы этой модели с сервера — иначе
    старая (домодерационная) версия с сервера тихо перезаписывала бы поверх
    только что сделанную правку при следующей же попытке установки или при
    следующем запуске программы (реальный баг: техник убрал APK из
    обязательных, сохранил, а этап установки продолжал его ставить — файл
    возвращался обратно из sync_model_files прямо перед стартом этапа)."""
    try:
        (model_dir / LOCAL_EDIT_MARKER_FILENAME).write_text(
            json.dumps({"saved_at": time.time()}), encoding="utf-8")
    except OSError:
        pass  # не смертельно — просто в редком случае старое содержимое может вернуться из sync


def clear_local_edit_marker(model_dir: Path) -> None:
    """Обратное к mark_local_edit — вызывается после успешной публикации
    (см. _worker(): ветка admin_base_url and admin_session_cookie), когда
    локальная копия и так только что стала совпадать с сервером."""
    try:
        (model_dir / LOCAL_EDIT_MARKER_FILENAME).unlink()
    except OSError:
        pass


def _local_edit_superseded(marker_path: Path, model_rel: str, manifest: dict[str, dict]) -> bool:
    """True, если на сервере уже лежит _wizard_spec.json НОВЕЕ момента
    локальной правки (см. mark_local_edit: "saved_at") — значит эту правку
    либо уже одобрили и переопубликовали, либо администратор внёс не
    связанное с ней изменение уже ПОСЛЕ неё. В обоих случаях держать
    модель отрезанной от sync дальше неправильно: реальный случай — техник
    когда-то убрал APK из обязательных через редактор (маркер встал,
    заявка ушла на модерацию), а спустя недели админ поправил ТЕКСТ
    описания того же этапа и опубликовал — без этой проверки техник не
    увидел бы новый текст никогда, сколько бы ни перезапускал программу и
    ни жал "Обновить" в настройках (clear_cache чистит files/usb_files, но
    не трогает сам маркер — он не про кэш, он про несогласованную с
    сервером правку, см. докстринг mark_local_edit)."""
    try:
        saved_at = json.loads(marker_path.read_text(encoding="utf-8")).get("saved_at")
    except (OSError, ValueError):
        return False
    if not isinstance(saved_at, (int, float)):
        return False
    spec_entry = manifest.get(f"{model_rel}/{_MODEL_MARKER}")
    if spec_entry is None:
        return False
    remote_mtime = spec_entry.get("mtime")
    return isinstance(remote_mtime, (int, float)) and remote_mtime > saved_at


def _has_local_edit(model_dir: Path, cars_dir: Path | None = None,
                     manifest: dict[str, dict] | None = None) -> bool:
    marker_path = model_dir / LOCAL_EDIT_MARKER_FILENAME
    if not marker_path.exists():
        return False
    if manifest is not None and cars_dir is not None:
        rel = "cars/" + model_dir.relative_to(cars_dir).as_posix()
        if _local_edit_superseded(marker_path, rel, manifest):
            marker_path.unlink(missing_ok=True)
            return False
    return True


def model_on_server(base_dir: Path, model_dir: Path, manifest: dict[str, dict] | None) -> bool:
    """Модель опубликована на сервере, и у техника нет её неотправленной правки — её файлы те же, что на сервере
    (локальный файл, которого там уже нет, переименован или убран в админке)."""
    if manifest is None:
        return False
    cars_dir = base_dir / "cars"
    try:
        rel = "cars/" + model_dir.relative_to(cars_dir).as_posix()
    except ValueError:
        return False
    return f"{rel}/{_MODEL_MARKER}" in manifest and not _has_local_edit(model_dir, cars_dir, manifest)


def _locally_edited_prefixes(cars_dir: Path, manifest: dict[str, dict] | None = None) -> set[str]:
    """Все "cars/<Марка>/<Модель>[/<Модификация>]" с маркером локальной
    правки (см. mark_local_edit) — для sync_scripts ниже, который в отличие
    от sync_model_files обходит все модели разом одним sync_tree. manifest
    — см. _local_edit_superseded: если передан, устаревшие маркеры (сервер
    уже ушёл вперёд) снимаются тут же, а не остаются блокировать sync
    навсегда."""
    prefixes = set()
    for marker_path in cars_dir.rglob(LOCAL_EDIT_MARKER_FILENAME):
        model_dir = marker_path.parent
        rel = "cars/" + model_dir.relative_to(cars_dir).as_posix()
        if manifest is not None and _local_edit_superseded(marker_path, rel, manifest):
            marker_path.unlink(missing_ok=True)
            continue
        prefixes.add(rel)
    return prefixes


def _inside_local_edit(path: Path, cars_dir: Path, manifest: dict[str, dict] | None = None) -> bool:
    """path лежит в модели с неопубликованной локальной правкой (см. mark_local_edit, _has_local_edit)."""
    cars_dir = cars_dir.resolve()
    path = Path(path).resolve()
    for parent in (path, *path.parents):
        if parent == cars_dir or cars_dir not in parent.parents:
            return False
        if (parent / LOCAL_EDIT_MARKER_FILENAME).exists():
            return _has_local_edit(parent, cars_dir, manifest)
    return False


def sync_tree(base_url: str, remote_subpath: str, local_dir: Path,
              log=lambda m: None, check_cancelled=lambda: None, skip_dirs: tuple = (),
              no_recurse_dirs: tuple = (), manifest: dict[str, dict] | None = None,
              on_progress=lambda done, total, *args: None,
              skip_prefixes: tuple = (), keep_existing: bool = False) -> int:
    """Скачивает из remote_subpath в local_dir всё, чего там ещё нет (или
    что отличается по размеру). keep_existing — уже лежащие файлы не трогать вовсе, только докачать
    недостающие (модель с неопубликованной локальной правкой, см. sync_model_subfolder). skip_dirs/no_recurse_dirs — см.
    list_files_recursive. Возвращает число скачанных файлов; сетевые ошибки
    не бросает наружу — только логирует, чтобы недоступный сервер не мешал
    работе программы. Исключение — 404 на листинге самой remote_subpath: это
    означает "такой папки на сервере просто нет" (например, техник в этапе
    ничего своего не добавлял, только общую библиотеку — см.
    _model_wants_own_files) и не более ошибка, чем пустая папка, поэтому не
    засоряет лог.

    Ход дела — через on_progress(done, total), а не построчным логом на
    каждый файл (раньше "Скачиваю <файл>..." на сотнях мелких файлов
    превращало лог в стену технического текста — см. UI-слой, который рисует
    по этому колбэку прогресс-бар, например app/web/api/install_api.py).
    on_progress(0, total) вызывается один раз перед стартом скачивания (если
    вообще есть что качать), дальше — после каждого завершённого файла.

    manifest — уже скачанный content/manifest.json (см. fetch_manifest),
    если он есть у вызывающего — тогда список получаем локальной фильтрацией
    (filter_manifest) вместо отдельного сетевого обхода remote_subpath.
    None (по умолчанию) — старое поведение, обходим сами через
    list_files_recursive (для старых серверов без манифеста и как фолбэк).

    skip_prefixes — полные "cars/<Марка>/<Модель>[/<Модификация>]" моделей с
    несогласованной с сервером локальной правкой (см. mark_local_edit) —
    их содержимое целиком пропускаем, а не только сверяем по размеру/mtime,
    иначе домодерационная версия с сервера тихо перезаписывала бы правку."""
    remote_subpath = remote_subpath.strip("/")
    if manifest is not None:
        items = filter_manifest(manifest, remote_subpath, skip_dirs=skip_dirs,
                                 no_recurse_dirs=no_recurse_dirs)
    else:
        log(f"Проверяю файлы на сервере ({remote_subpath})...")
        try:
            items = list_files_recursive(base_url, remote_subpath, skip_dirs=skip_dirs,
                                          no_recurse_dirs=no_recurse_dirs, log=log)
        except ContentSyncError as exc:
            if exc.code != 404:
                log(f"Не удалось получить список файлов с сервера ({remote_subpath}): {exc}")
            return 0

    if skip_prefixes:
        items = [item for item in items
                 if not any(item["path"] == p or item["path"].startswith(p + "/") for p in skip_prefixes)]

    to_download: list[tuple[str, Path, float | None, int]] = []
    for item in items:
        check_cancelled()
        rel = item["path"][len(remote_subpath):].lstrip("/") if remote_subpath else item["path"]
        if not rel:
            continue
        local_path = local_dir / rel
        if keep_existing and local_path.exists():
            continue
        if not _is_stale(local_path, item):
            continue
        to_download.append((item["path"], local_path, item.get("mtime"), item.get("size", 0)))

    downloaded = 0
    if to_download:
        total_files = len(to_download)
        total_bytes = sum(size for _, _, _, size in to_download)
        byte_progress = total_bytes > 0
        if byte_progress:
            # Каждый поток обновляет только свой счётчик; общий процент
            # складываем под lock, поэтому несколько параллельных APK не
            # заставляют индикатор прыгать назад.
            received = [0] * total_files
            progress_lock = threading.Lock()

            def report(index: int, done: int, _total: int) -> None:
                with progress_lock:
                    received[index] = min(done, to_download[index][3])
                    bytes_done = sum(received)
                    files_done = sum(
                        value >= to_download[i][3] for i, value in enumerate(received)
                    )
                on_progress(bytes_done, total_bytes, files_done, total_files)

            on_progress(0, total_bytes, 0, total_files)
        else:
            on_progress(0, total_files, 0, total_files)
        # Параллельно (см. _DOWNLOAD_WORKERS) — иначе первый запуск на
        # пустом cars/ качает сотни мелких файлов по одному, каждый со
        # своим round-trip до VPS. check_cancelled() внутри _download_one
        # при отмене бросает исключение в future — оно всплывёт наружу из
        # цикла ниже, как и раньше прерывая sync_tree.
        with ThreadPoolExecutor(max_workers=_DOWNLOAD_WORKERS) as executor:
            futures = [executor.submit(
                _download_one, base_url, path, local_path, log, check_cancelled, mtime,
                (lambda done, total, index=index: report(index, done, total)) if byte_progress else (lambda *_: None),
            ) for index, (path, local_path, mtime, _size) in enumerate(to_download)]
            # as_completed, а не порядок отправки — иначе один медленный файл
            # в начале списка держит done на месте, пока десятки уже готовых
            # за ним ждут своей очереди, и бар потом разом доскакивает до
            # конца вместо равномерного хода (см. отчёт пользователя: "на
            # половине долго стоит и потом резко доходит до конца").
            done = 0
            for future in as_completed(futures):
                done += 1
                if future.result():
                    downloaded += 1
                if not byte_progress:
                    on_progress(done, total_files, done, total_files)
    if downloaded:
        log(f"Скачано файлов ({remote_subpath}): {downloaded}.")
    return downloaded


def sync_scripts(base_dir: Path, cars_dir: Path, log=lambda m: None,
                  manifest: dict[str, dict] | None = None,
                  on_progress=lambda done, total, *args: None) -> int:
    """Автообновление скриптов/инструкций всех моделей (cars/) при
    запуске программы — install.py/stages.py/instruction.html и т.п., но
    БЕЗ содержимого files/ и usb_files/ (там как раз и лежат тяжёлые
    payload'ы — APK, прошивки — их только по кнопке "Скачать", см.
    sync_model_files/sync_shared_apks). cars/_shared/ — особый случай:
    сами *.py-хелперы (load_sibling.py и т.п.) лежат прямо в ней и нужны
    ВСЕГДА (stages.py каждой модели их импортирует), а вот ПОДПАПКИ внутри
    неё — это общие payload-наборы техника (см. StepSpec.usb_shared_folder,
    app/web/api/car_editor_api.py:save_shared_usb_files) произвольного
    размера и с произвольной структурой (не обязательно "files"/
    "usb_files" — сам техник называет папки как нужно его скрипту), поэтому
    их не ловит skip_dirs выше — используем no_recurse_dirs, чтобы не
    разворачивать их вглубь: они подтягиваются точечно прямо перед
    использованием конкретного USB-этапа (см. sync_shared_folder,
    app/web/api/usb_api.py). Молча ничего не делает, если server.json не
    настроен. Модели с несогласованной локальной правкой (см.
    mark_local_edit/_locally_edited_prefixes) пропускаются целиком — иначе
    домодерационная версия stages.py/_wizard_spec.json с сервера тихо
    затёрла бы правку уже при следующем запуске программы."""
    url = get_base_url(base_dir)
    if not url:
        return 0
    downloaded = sync_tree(url, "cars", cars_dir, log=log, skip_dirs=("files", "usb_files"),
                           no_recurse_dirs=("cars/_shared",), manifest=manifest, on_progress=on_progress,
                           skip_prefixes=tuple(_locally_edited_prefixes(cars_dir, manifest)))
    for name in STARTUP_SHARED_FOLDERS:
        downloaded += sync_tree(url, f"cars/_shared/{name}", cars_dir / "_shared" / name, log=log,
                                manifest=manifest)
    return downloaded


# Служебные подпапки cars/_shared, без которых не работают кнопки «Доп. действий» (не payload usb-этапов): их
# качаем при каждом запуске вместе со скриптами — перед нажатием кнопки программа может быть уже без интернета
# (в Wi-Fi магнитолы). Лог №1985 (Dargo, 1.0.53): ключ «Работы в движении» не доходил до программы — no_recurse_dirs
# пропускал его, как любую подпапку _shared. Копия — android/.../python/content_sync.py.
STARTUP_SHARED_FOLDERS = ("motion_cert",)


_KNOWN_MODELS_FILENAME = "known_models.json"
_MODEL_MARKER = "_wizard_spec.json"  # см. car_generator.py: SPEC_FILENAME — не импортируем
# оттуда напрямую, чтобы content_sync.py оставался лёгким и порт-совместимым
# с android/app/src/main/python/content_sync.py (та же константа продублирована там).


def _model_prefixes_from_manifest(manifest: dict[str, dict]) -> set[str]:
    """Множество путей вида "cars/<Марка>/<Модель>[/<Модификация>]" — по
    одному на каждую реальную модель в манифесте. Узнаём модель по наличию
    _MODEL_MARKER — единственного файла, который пишет ТОЛЬКО этот редактор
    (car_generator.py:_write_model_files), есть у каждой модели, созданной
    через него (подтверждено регрессией по всем моделям проекта)."""
    suffix = f"/{_MODEL_MARKER}"
    return {path[:-len(suffix)] for path in manifest
            if path.startswith("cars/") and path.endswith(suffix)}


def _known_models_path(base_dir: Path) -> Path:
    return base_dir / _KNOWN_MODELS_FILENAME


def _load_known_models(base_dir: Path) -> set[str]:
    try:
        data = json.loads(_known_models_path(base_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return set(data) if isinstance(data, list) else set()


def _save_known_models(base_dir: Path, prefixes: set[str]) -> None:
    try:
        _known_models_path(base_dir).write_text(
            json.dumps(sorted(prefixes), ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass  # не смертельно — просто не подчистим один раз, попробуем снова в следующий запуск


def _prune_empty_ancestors(start: Path, stop_at: Path) -> None:
    """Как car_generator.py:_prune_empty_parents (независимая копия — по той
    же причине, что и _MODEL_MARKER выше: этот модуль не должен зависеть от
    car_generator.py)."""
    stop_at = stop_at.resolve()
    current = start.resolve()
    while current != stop_at and stop_at in current.parents:
        try:
            if any(current.iterdir()):
                return
            current.rmdir()
        except OSError:
            return
        current = current.parent


def prune_removed_models(base_dir: Path, cars_dir: Path, manifest: dict[str, dict] | None,
                          log=lambda m: None) -> list[str]:
    """После sync_scripts (который только докачивает — см. его докстринг:
    "тяжёлые payload'ы... НЕ подтягиваются автоматически", то же верно и для
    удаления — sync_tree в принципе никогда ничего не стирает) убирает
    локальные папки моделей, пропавших из манифеста сервера с прошлого
    успешного запуска — например, админ переименовал модель в редакторе
    (см. car_generator.py:update_car — физически переносит папку и на
    сервере при публикации), а у уже установленных техников старое название
    продолжало бы висеть в списке марок вечно, задваивая машину.

    Осторожность: сравниваем не "есть в cars_dir, но нет в манифесте
    СЕЙЧАС" (тогда под удаление попала бы и модель, которую сам техник
    только что создал локально через редактор/мастер и ещё не опубликовал —
    её тоже пока нет в манифесте), а с сохранённым СНИМКОМ прошлого
    манифеста (base_dir/known_models.json) — удаляем только то, что раньше
    реально БЫЛО в манифесте и с тех пор из него пропало. Первый запуск
    после обновления программы (снимка ещё нет) ничего не удаляет — только
    заводит базовую линию, чтобы само обновление не могло неожиданно снести
    что-то знакомое технику."""
    if manifest is None:
        return []
    current = _model_prefixes_from_manifest(manifest)
    previous = _load_known_models(base_dir)
    removed: list[str] = []
    if previous:
        for prefix in sorted(previous - current):
            model_dir = base_dir / prefix
            if not (model_dir / _MODEL_MARKER).exists():
                continue  # уже не похоже на синхронизированную модель — не трогаем
            log(f"Модель больше не публикуется на сервере, убираю локальную копию: {prefix}")
            shutil.rmtree(model_dir, ignore_errors=True)
            _prune_empty_ancestors(model_dir.parent, cars_dir)
            removed.append(prefix)
    _save_known_models(base_dir, current)
    return removed


EARLY_ACCESS_MARKER = "_early_access.json"  # то же имя в app/scanner.py (не импортируем — см. _MODEL_MARKER)


def _early_marker_dirs(cars_dir: Path) -> list[Path]:
    return [marker.parent for pattern in (f"*/*/{EARLY_ACCESS_MARKER}", f"*/*/*/{EARLY_ACCESS_MARKER}")
            for marker in cars_dir.glob(pattern)]


def sync_early_access(base_dir: Path, cars_dir: Path, manifest: dict[str, dict] | None,
                      early: dict | None = None, log=lambda m: None) -> None:
    """Модели раннего доступа (см. server/user_groups.py) — после sync_scripts и
    prune_removed_models. У подписчика модель уже скачана целиком (она есть в
    manifest), здесь ей только ставится отметка EARLY_ACCESS_MARKER (метка «ранний
    доступ» в каталоге). У остальных — качается витрина (version.json, logo, hero
    модели и версий) и отметка с locked=true: каталог показывает модель под замком.
    Если здесь остались файлы инструкции (подписка снята, вышли из аккаунта) — они
    удаляются: без подписки модель открыть нельзя. Отметки моделей, у которых ранний
    доступ закончился, снимаются. early — раздел early_access манифеста (по умолчанию
    из последнего fetch_manifest)."""
    url = get_base_url(base_dir)
    if not url or manifest is None:
        return
    early = last_early_access() if early is None else early
    wanted: set[Path] = set()
    for path, entry in (early or {}).items():
        parts = [part for part in str(path).split("/") if part]
        if (not isinstance(entry, dict) or isinstance(entry.get("open_at"), bool)
                or not isinstance(entry.get("open_at"), (int, float)) or not 2 <= len(parts) <= 3
                or any(part in (".", "..") or part.startswith((".", "_")) for part in parts)):
            continue
        model_rel = "cars/" + "/".join(parts)
        teaser = {rel: meta for rel, meta in (entry.get("files") or {}).items()
                  if isinstance(meta, dict) and isinstance(meta.get("size"), int)
                  and rel.startswith(model_rel + "/") and ".." not in rel.split("/")}
        locked = not any(rel.startswith(model_rel + "/") and rel not in teaser for rel in manifest)
        model_dir = cars_dir.joinpath(*parts)
        teaser_local = {cars_dir / rel[len("cars/"):] for rel in teaser}
        if locked and model_dir.is_dir() and not _has_local_edit(model_dir, cars_dir, manifest):
            removed = 0
            for file in sorted(model_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                if file.is_file() and file not in teaser_local and file.name != EARLY_ACCESS_MARKER:
                    file.unlink(missing_ok=True)
                    removed += 1
                elif file.is_dir():
                    try:
                        file.rmdir()  # только пустые
                    except OSError:
                        pass
            if removed:
                log(f"Ранний доступ без подписки — убираю файлы инструкции: {model_rel}")
        for rel, meta in teaser.items():
            local = cars_dir / rel[len("cars/"):]
            if _is_stale(local, meta):
                try:
                    download_file(url, rel, local, log=log, mtime=meta.get("mtime"))
                except (urllib.error.URLError, OSError) as exc:
                    log(f"Не удалось скачать {rel}: {exc}")
        model_dir.mkdir(parents=True, exist_ok=True)
        marker = {"open_at": float(entry["open_at"]), "locked": locked}
        marker_path = model_dir / EARLY_ACCESS_MARKER
        try:
            if not marker_path.exists() or json.loads(marker_path.read_text(encoding="utf-8")) != marker:
                marker_path.write_text(json.dumps(marker), encoding="utf-8")
        except (OSError, ValueError):
            marker_path.write_text(json.dumps(marker), encoding="utf-8")
        wanted.add(model_dir)
    for model_dir in _early_marker_dirs(cars_dir):
        if model_dir not in wanted and model_dir.is_dir():
            (model_dir / EARLY_ACCESS_MARKER).unlink(missing_ok=True)
            # витрина без инструкции (ранний доступ сняли, модель снова скрыта) — убрать целиком
            if not any((d / name).exists() for d in (model_dir, *model_dir.iterdir()) if d.is_dir()
                       for name in ("stages.py", "install.py")) and not _has_local_edit(model_dir, cars_dir, manifest):
                shutil.rmtree(model_dir, ignore_errors=True)
                _prune_empty_ancestors(model_dir.parent, cars_dir)


def prune_closed_stages(base_dir: Path, cars_dir: Path, manifest: dict[str, dict] | None,
                        log=lambda m: None) -> list[str]:
    """Закрытые этапы (app/closed_stages.py): доступ сняли (подписка, группа) или этапы открыли всем —
    скачанная прежде _closed/ модели убирается: в каталоге этого пользователя её больше нет. Без сети и
    у модели с неотправленной правкой (её _closed/ — своя, ещё не на сервере) — не трогаем."""
    if manifest is None or not cars_dir.is_dir():
        return []
    removed = []
    for closed in sorted(cars_dir.rglob(closed_stages.CLOSED_DIR)):
        model_dir = closed.parent
        if not closed.is_dir() or "_shared" in closed.relative_to(cars_dir).parts or model_dir == cars_dir:
            continue
        if _has_local_edit(model_dir, cars_dir, manifest):
            continue
        rel = "cars/" + closed.relative_to(cars_dir).as_posix()
        if any(path.startswith(rel + "/") for path in manifest):
            continue
        shutil.rmtree(closed, ignore_errors=True)
        removed.append(model_dir.relative_to(cars_dir).as_posix())
    if removed:
        log(f"Закрытые этапы больше не доступны — убраны: {', '.join(removed)}")
    return removed


_KNOWN_APKS_FILENAME = "known_apks.json"


def _known_apks_path(base_dir: Path) -> Path:
    return base_dir / _KNOWN_APKS_FILENAME


def _load_known_apks(base_dir: Path) -> set[str]:
    try:
        data = json.loads(_known_apks_path(base_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return set(data) if isinstance(data, list) else set()


def _save_known_apks(base_dir: Path, paths: set[str]) -> None:
    try:
        _known_apks_path(base_dir).write_text(
            json.dumps(sorted(paths), ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def prune_removed_apks(base_dir: Path, apk_dir: Path, manifest: dict[str, dict] | None,
                        log=lambda m: None) -> list[str]:
    """Аналог prune_removed_models, но на уровне отдельных файлов общей
    библиотеки apk/ — sync_shared_apks/sync_shared_apk_metadata (см. выше)
    только докачивают, никогда не удаляют, а scanner.py:scan_apks() при
    построении списка приложений всегда отдаёт предпочтение уже скачанному
    локальному файлу перед записью из манифеста сервера — значит, APK,
    удалённый на сервере (например через веб-админку), продолжал бы
    показываться и предлагаться к установке до посинения, пока кто-то не
    удалит его на диске руками (реальный случай: админ удалил Fmplay из не
    той категории на сервере, а в программе он остался).

    Снимок предыдущего манифеста — base_dir/known_apks.json (тот же приём,
    что known_models.json у prune_removed_models): удаляем только то, что
    раньше реально БЫЛО в манифесте и с тех пор пропало, а не "есть
    локально, но нет в манифесте прямо сейчас" — иначе под удаление попал
    бы файл, который админ только что добавил локально и ещё не
    опубликовал. Первый запуск после обновления программы (снимка ещё нет)
    ничего не удаляет — только заводит базовую линию."""
    if manifest is None:
        return []
    current = {path for path in manifest if path == "apk" or path.startswith("apk/")}
    previous = _load_known_apks(base_dir)
    removed: list[str] = []
    if previous:
        for path in sorted(previous - current):
            rel = path[len("apk/"):] if path.startswith("apk/") else ""
            if not rel:
                continue
            local_path = apk_dir / rel
            if not local_path.is_file():
                continue
            log(f"Файл удалён на сервере, убираю локальную копию: {path}")
            try:
                local_path.unlink()
            except OSError:
                continue
            removed.append(path)
            _prune_empty_ancestors(local_path.parent, apk_dir)
    _save_known_apks(base_dir, current)
    return removed


_KNOWN_MODEL_FILES_FILENAME = "_known_files.json"


def is_local_only_file(path: Path) -> bool:
    """Пометка только этого устройства — на сервер её не выкладывать (публикация из редактора, заявка):
    неотправленная правка, «Скачать заранее», ранний доступ, прежний снимок файлов модели. Попади она
    в каталог — у всех остальных модель значилась бы скачанной или исправленной."""
    return path.name in (LOCAL_EDIT_MARKER_FILENAME, offline_pack.MARKER, EARLY_ACCESS_MARKER,
                         _KNOWN_MODEL_FILES_FILENAME)


def prune_model_stale_files(base_dir: Path, model_dir: Path, manifest: dict[str, dict] | None,
                             log=lambda m: None) -> list[str]:
    """Сверка опубликованной модели с сервером — при КАЖДОМ открытии модели (install_api.load_stages) и при полной
    докачке (sync_model_files). Владелец, 2026-10-02: «при открытии программа должна всегда сверяться с сервером,
    удалять локально всякие старые апк, если они были скачаны в прошлой версии инструкции, и быть готовой загрузить
    новые; файлы не должны дублироваться». Из files/ и usb_files/ убирается всё, чего на сервере нет (переименовано
    или убрано в админке), и то, что отличается от серверного (старая версия, local_copy_is_current), — нужное
    скачается заново прямо перед использованием. Своя модель техника (её нет на сервере), его неотправленная правка
    (_local_edit.json) и работа без сети — не трогаем (model_on_server).
    Раньше — снимок _known_files.json: убиралось только то, что пропало с сервера после прошлой сверки, и только при
    полной докачке (редактор, флешка), а старая версия того же файла оставалась и ставилась."""
    if not model_on_server(base_dir, model_dir, manifest):
        return []
    remote_base = "cars/" + model_dir.relative_to(base_dir / "cars").as_posix()
    removed: list[str] = []
    for subfolder in ("files", "usb_files"):
        root = model_dir / subfolder
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            # .part — идущая сейчас докачка: download_file сам её подменит или перезапишет
            if not path.is_file() or path.name.endswith(".part"):
                continue
            # Переподписанная копия (у Android рядом с APK: X_resigned.apk) живёт, пока жив свой исходный APK
            if path.name.endswith("_resigned.apk") and path.with_name(path.name[:-len("_resigned.apk")] + ".apk").is_file():
                continue
            rel = path.relative_to(model_dir).as_posix()
            item = manifest.get(f"{remote_base}/{rel}")
            if item is not None and local_copy_is_current(path, item):
                continue
            try:
                path.unlink()
            except OSError:
                continue
            removed.append(rel)
            _prune_empty_ancestors(path.parent, model_dir)
    (model_dir / _KNOWN_MODEL_FILES_FILENAME).unlink(missing_ok=True)  # снимок прежней схемы больше не нужен
    if removed:
        names = ", ".join(rel.rsplit("/", 1)[-1] for rel in removed[:5])
        more = f" и ещё {len(removed) - 5}" if len(removed) > 5 else ""
        log(f"Модель сверена с сервером: убраны устаревшие файлы ({names}{more}) — нужные скачаются заново.")
        # Скачанная заранее модель — теперь «обновить», а не «офлайн» (иначе у машины без сети файла не окажется)
        offline_pack.refresh_marker(manifest, base_dir / "cars", model_dir)
    return removed


FOLDER_INCOMPLETE_MARK = ".msqd_incomplete"


def shared_folder_missing_files(manifest: dict[str, dict], cars_dir: Path, folder_name: str) -> list[str]:
    """Относительные пути файлов cars/_shared/<folder_name>/, которых нет локально или чей размер/версия
    не совпадают с манифестом сервера — не даёт писать на флешку неполный комплект (например CarKit без carkit.apk)."""
    remote = f"cars/_shared/{folder_name}"
    local_dir = Path(cars_dir) / "_shared" / folder_name
    missing: list[str] = []
    for item in filter_manifest(manifest, remote):
        rel = item["path"][len(remote):].lstrip("/")
        if rel and _is_stale(local_dir / rel, item):
            missing.append(rel)
    return sorted(missing)


def shared_folder_missing(manifest: dict[str, dict], cars_dir: Path, folder_name: str) -> int:
    return len(shared_folder_missing_files(manifest, cars_dir, folder_name))


def usb_step_missing_files(manifest: dict[str, dict], cars_dir: Path, model_dir: Path,
                           stage: dict, stage_index: int, variant: str | None = None) -> list[str]:
    """Относительные пути файлов usb_files/step_N[/variant] модели из манифеста, которые не скачались или устарели."""
    root, number = closed_stages.stage_location(Path(model_dir), stage, stage_index)
    local_dir = root / "usb_files" / f"step_{number}"
    if variant:
        local_dir = local_dir / str(variant)
    try:
        rel_prefix = "cars/" + local_dir.resolve().relative_to(Path(cars_dir).resolve()).as_posix()
    except ValueError:
        return []
    missing: list[str] = []
    for item in filter_manifest(manifest, rel_prefix):
        rel = item["path"][len(rel_prefix):].lstrip("/")
        if rel and _is_stale(local_dir / rel, item):
            missing.append(rel)
    return sorted(missing)


def _update_incomplete_marker(folder: Path, incomplete: bool) -> None:
    marker = folder / FOLDER_INCOMPLETE_MARK
    try:
        if incomplete:
            folder.mkdir(parents=True, exist_ok=True)
            marker.write_text("incomplete\n", encoding="utf-8")
        else:
            marker.unlink(missing_ok=True)
    except OSError:
        pass


def sync_shared_folder(base_dir: Path, name: str, log=lambda m: None,
                       check_cancelled=lambda: None, manifest: dict[str, dict] | None = None,
                       on_progress=lambda done, total, *args: None) -> int:
    """Подтягивает cars/_shared/<name>/ целиком с сервера — точечно, прямо
    перед выполнением USB-этапа, который на неё ссылается (см.
    StepSpec.usb_shared_folder, app/web/api/usb_api.py), а НЕ при каждом
    старте программы (см. sync_scripts: no_recurse_dirs специально не
    разворачивает такие папки — они могут быть сколь угодно тяжёлыми, как
    files/usb_files конкретной модели). Молча ничего не делает, если
    server.json не настроен."""
    url = get_base_url(base_dir)
    if not url:
        return 0
    if manifest is None:
        manifest = fetch_manifest(url)
    cars_dir = base_dir / "cars"
    local_dir = cars_dir / "_shared" / name
    downloaded = sync_tree(url, f"cars/_shared/{name}", local_dir,
                           log=log, check_cancelled=check_cancelled, manifest=manifest,
                           on_progress=on_progress)
    if manifest is not None:
        missing = shared_folder_missing_files(manifest, cars_dir, name)
        if missing:
            check_cancelled()
            log(f"Комплект «{name}»: не скачались {len(missing)} файл(ов) ({missing[0]}) — повторяю скачивание...")
            time.sleep(1.0)
            downloaded += sync_tree(url, f"cars/_shared/{name}", local_dir,
                                    log=log, check_cancelled=check_cancelled, manifest=manifest,
                                    on_progress=on_progress)
            missing = shared_folder_missing_files(manifest, cars_dir, name)
        _update_incomplete_marker(local_dir, bool(missing))
    return downloaded


def _model_wants_own_files(model_dir: Path) -> tuple[bool, bool]:
    """Смотрит в _wizard_spec.json (если модель сделана мастером "Добавить/
    Изменить машину") и решает, декларирует ли она СВОИ файлы в files/ и/или
    usb_files/ — то есть есть ли вообще смысл спрашивать сервер об этих
    подпапках. Если техник в usb-этапе выбрал только общую библиотеку
    (usb_copy_selected_apks/usb_shared_folder), а свои файлы не добавлял —
    usb_files/ никогда не создаётся car_generator._write_model_files, и
    попытка её синхронизировать всегда упрётся в 404 (папки нет и на
    сервере). Читаем "сырой" JSON напрямую, а не через
    car_generator.load_car_spec — тот для этапов "instruction" перечитывает
    instruction.html С ДИСКА, а на клиенте, который ещё не скачал files/,
    этого файла ещё нет: получилась бы курица-и-яйцо (вопрос как раз в том,
    нужно ли качать files/). Для "instruction" поэтому консервативно
    считаем files/ нужным всегда — надёжно определить это без похода на
    сервер нельзя, а у usb/apps/exe/adb список имён файлов и так лежит прямо
    в JSON (см. car_generator._render_spec_json), их непустота — надёжный
    сигнал безо всякого обращения к диску.
    Возвращает (needs_files, needs_usb_files); (True, True), если спеки нет
    или её не удалось прочитать — не рискуем и ведём себя как раньше."""
    spec_path = model_dir / "_wizard_spec.json"
    if not spec_path.exists():
        return True, True
    try:
        data = json.loads(catalog_key.read_text(spec_path))
    except (json.JSONDecodeError, OSError):
        return True, True
    needs_files = False
    needs_usb_files = False
    for step in data.get("steps", []):
        step_type = step.get("type", "manual")
        variants = step.get("variants") or []
        if step.get("flash_blocks"):
            # Этап «Флешка» из блоков (может быть сохранён и как "qr_adb"): свои
            # файлы — в usb_files, инструкции блоков — в files/flash_<id>/.
            needs_usb_files = needs_usb_files or bool(step.get("usb_files"))
            needs_files = needs_files or any(b.get("kind") == "instruction" for b in step["flash_blocks"])
        elif step_type == "usb":
            if step.get("usb_files") or any(v.get("usb_files") for v in variants):
                needs_usb_files = True
        elif step_type == "apps":
            if step.get("standard_apks") or any(v.get("standard_apks") for v in variants):
                needs_files = True
        elif step_type == "exe" and step.get("exe_file"):
            needs_files = True
        elif step_type == "adb" and step.get("adb_files"):
            needs_files = True
        elif step_type == "instruction":
            needs_files = True
    return needs_files, needs_usb_files


def sync_model_files(base_dir: Path, model, log=lambda m: None, check_cancelled=lambda: None,
                      manifest: dict[str, dict] | None = None,
                      on_progress=lambda done, total, *args: None) -> int:
    """Подтягивает files/ и usb_files/ конкретной модели с сервера — по
    кнопке "Скачать файлы модели" (gui.py) и на всякий случай ещё раз прямо
    перед установкой этой модели. Молча ничего не делает (возвращает 0),
    если server.json не настроен. Подпапку, которую модель по своей спеке
    вообще не использует (см. _model_wants_own_files), даже не запрашивает —
    иначе на сервере, где её никогда не было, каждый раз получали бы 404.

    manifest — см. sync_tree; если не передан, сами один раз запрашиваем
    content/manifest.json (см. fetch_manifest) — так files/ и usb_files/
    (когда нужны оба) достаются из одного запроса вместо двух отдельных
    обходов, а на сервере без манифеста (старый бэкенд) fetch_manifest
    вернёт None и sync_tree сам откатится на обход по HTTP, как раньше."""
    url = get_base_url(base_dir)
    if not url:
        return 0
    if manifest is None:
        manifest = fetch_manifest(url)
    if _has_local_edit(model.dir, base_dir / "cars", manifest):
        # См. mark_local_edit — модель только что отредактирована локально
        # и ещё не одобрена/опубликована, старая версия с сервера не должна
        # затирать правку прямо перед установкой. manifest тут же снимает
        # маркер, если сервер уже ушёл вперёд момента правки (см.
        # _local_edit_superseded) — иначе застрявший маркер блокировал бы
        # докачку файлов этой модели навсегда, даже когда правку давно
        # одобрили или админ поправил что-то не связанное с ней.
        return 0
    # Путь строим из model.dir (а не brand+name), чтобы одинаково работать
    # и для обычных моделей (cars/<Марка>/<Модель>/), и для модификаций
    # (cars/<Марка>/<Модель>/<Модификация>/, см. scanner.py:ModelGroup) —
    # реальная глубина папки модели на диске тут единственный источник
    # истины, brand+name её не определяют однозначно.
    remote_base = "cars/" + model.dir.relative_to(base_dir / "cars").as_posix()
    needs_files, needs_usb_files = _model_wants_own_files(model.dir)
    downloaded = 0
    folders = [("files", needs_files), ("usb_files", needs_usb_files)]
    # Закрытые этапы (app/closed_stages.py) — их файлы в _closed/, если она есть (есть доступ)
    if (model.dir / closed_stages.CLOSED_DIR / "stages.py").is_file():
        folders += [(f"{closed_stages.CLOSED_DIR}/files", True), (f"{closed_stages.CLOSED_DIR}/usb_files", True)]
    for subfolder, needed in folders:
        if not needed:
            continue
        local_dir = model.dir / subfolder
        downloaded += sync_tree(url, f"{remote_base}/{subfolder}", local_dir, log=log,
                                 check_cancelled=check_cancelled, manifest=manifest,
                                 on_progress=on_progress)
    # См. prune_model_stale_files — APK/файл, убранный из спеки уже
    # опубликованной модели, иначе продолжал бы висеть локально у техника,
    # который его уже когда-то скачивал (та же причина, что и
    # prune_removed_apks выше для общей библиотеки apk/).
    prune_model_stale_files(base_dir, model.dir, manifest, log=log)
    return downloaded


def sync_model_subfolder(base_dir: Path, local_dir: Path, log=lambda m: None,
                          check_cancelled=lambda: None, manifest: dict[str, dict] | None = None,
                          on_progress=lambda done, total, *args: None) -> int:
    """Синхронизирует ОДНУ конкретную подпапку модели (например
    files/instruction_2, files/exe_1) — в отличие от sync_model_files (вся
    files/+usb_files модели разом), для случаев, когда заранее известно, что
    нужен только конкретный этап (см. app/web/api/install_api.py:
    load_stages/run_exe — инструкция показывается сразу, .exe-инсталлятор
    докачивается по клику "Запустить", а не вся модель целиком при простом
    открытии — раньше "выбор приложений"/усб-этап/прошивка качались заодно,
    даже если техник до них ещё не дошёл)."""
    url = get_base_url(base_dir)
    if not url:
        return 0
    if manifest is None:
        manifest = fetch_manifest(url)
    remote_subpath = "cars/" + local_dir.relative_to(base_dir / "cars").as_posix()
    # Модель с неопубликованной локальной правкой: её файлы версией с сервера не затираем (как sync_model_files/
    # sync_scripts), только докачиваем недостающие. Раньше открытие модели прямо во время публикации из редактора
    # возвращало старую инструкцию с сервера поверх только что сохранённой (2026-10-03, Haval H3), а у техника с
    # заявкой на модерацию правка инструкции пропадала при каждом открытии модели.
    keep_existing = _inside_local_edit(local_dir, base_dir / "cars", manifest)
    return sync_tree(url, remote_subpath, local_dir, log=log, check_cancelled=check_cancelled,
                     manifest=manifest, on_progress=on_progress, keep_existing=keep_existing)


def sync_model_definition(base_dir: Path, model_dir: Path, manifest: dict[str, dict] | None,
                          log=lambda m: None) -> int:
    """Описание опубликованной модели — stages.py, _wizard_spec.json, version.json, _i18n/… (всё, кроме files/ и
    usb_files/) — по свежему манифесту при ОТКРЫТИИ модели, до чтения этапов. Раньше оно обновлялось только при запуске
    программы (sync_scripts), а сверка при открытии (prune_model_stale_files) уже убирала старые файлы прошлой версии
    модели: программа, открытая с прошлой недели, со старым описанием просила удалённые файлы — HTTP 404 и окно «Нет
    интернета» (Android, логи №8650–8660, Atlas New, 22.10.2026). Модель с неопубликованной правкой не трогаем."""
    url = get_base_url(base_dir)
    if not url or not model_on_server(base_dir, model_dir, manifest):
        return 0
    remote_subpath = "cars/" + model_dir.relative_to(base_dir / "cars").as_posix()
    return sync_tree(url, remote_subpath, model_dir, log=log, manifest=manifest, skip_dirs=("files", "usb_files"))


def sync_model_apk_metadata(base_dir: Path, folders: list[Path], log=lambda m: None,
                            check_cancelled=lambda: None,
                            manifest: dict[str, dict] | None = None,
                            on_progress=lambda done, total: None) -> int:
    """Подтягивает только JSON-сайдкары APK конкретной модели.

    Сами APK остаются ленивыми: они скачиваются лишь по нажатию «Установить».
    Но имя и описание нужны уже в списке выбора, поэтому лёгкие ``*.json``
    рядом с required/optional забираем отдельно. Это аналог
    :func:`sync_shared_apk_metadata` для пакетов внутри cars/.
    """
    url = get_base_url(base_dir)
    if not url:
        return 0
    if manifest is None:
        manifest = fetch_manifest(url)
    if manifest is None:
        return 0

    cars_dir = (base_dir / "cars").resolve()
    pending: list[tuple[str, Path, dict]] = []
    for folder in folders:
        check_cancelled()
        folder = Path(folder).resolve()
        try:
            remote_dir = "cars/" + folder.relative_to(cars_dir).as_posix()
        except ValueError:
            continue
        prefix = remote_dir.rstrip("/") + "/"
        for item in filter_manifest(manifest, remote_dir):
            remote_path = item["path"]
            if not remote_path.lower().endswith(".json"):
                continue
            relative_path = remote_path[len(prefix):]
            local_path = folder / relative_path
            if not _is_stale(local_path, item):
                continue
            pending.append((remote_path, local_path, item))

    if not pending:
        return 0
    on_progress(0, len(pending), 0, len(pending))
    downloaded = 0
    for done, (remote_path, local_path, item) in enumerate(pending, start=1):
        check_cancelled()
        relative_path = local_path.name
        try:
            download_file(url, remote_path, local_path, log=log,
                          check_cancelled=check_cancelled, mtime=item.get("mtime"))
            downloaded += 1
        except ContentSyncError as exc:
            log(f"Не удалось скачать метаданные {relative_path}: {exc}")
        finally:
            on_progress(done, len(pending), done, len(pending))
    return downloaded


def sync_shared_apk_metadata(base_dir: Path, apk_dir: Path, log=lambda m: None,
                              items: list[dict] | None = None) -> int:
    """Скачивает только *.json сайдкары общей библиотеки apk/ (имя/описание,
    см. app/scanner.py:_read_apk_meta) — лёгкие текстовые файлы, тянутся при
    каждом запуске вместе с list_shared_apk_catalog, в отличие от самих
    *.apk (тяжёлые, только по кнопке/JIT — см. sync_shared_apks/
    ensure_apks_downloaded). Без этого список ещё не скачанных общих
    приложений показывал бы голое имя файла вместо "красивого" имени из
    JSON (см. scanner.scan_apks: remote_only). Молча ничего не делает при
    сетевой ошибке или ненастроенном server.json.

    items — уже полученный список файлов apk/ (см. list_files_recursive),
    если он у вызывающего уже есть (см. sync_api.startup_sync: та же папка
    иначе обходилась бы ПОВТОРНО следом за list_shared_apk_catalog — на
    крупной библиотеке apk/ это удваивает время обхода при каждом запуске
    программы без всякой пользы). None — обойти самостоятельно, как раньше
    (сохраняет обратную совместимость для остальных вызывающих)."""
    url = get_base_url(base_dir)
    if not url:
        return 0
    if items is None:
        try:
            items = list_files_recursive(url, "apk")
        except ContentSyncError as exc:
            log(f"Не удалось получить список файлов с сервера (apk метаданные): {exc}")
            return 0
    downloaded = 0
    for item in items:
        if not item["path"].lower().endswith(".json"):
            continue
        rel = item["path"][len("apk"):].lstrip("/")
        if not rel:
            continue
        local_path = apk_dir / rel
        if not _is_stale(local_path, item):
            continue
        try:
            download_file(url, item["path"], local_path, log=log, mtime=item.get("mtime"))
            downloaded += 1
        except ContentSyncError as exc:
            log(f"Не удалось скачать {item['path']}: {exc}")
    return downloaded


def sync_shared_apks(base_dir: Path, apk_dir: Path, log=lambda m: None,
                      check_cancelled=lambda: None) -> int:
    """Подтягивает общую библиотеку apk/ (категории/файлы) с сервера — по
    кнопке "Скачать" (gui.py). Молча ничего не делает, если server.json не
    настроен."""
    url = get_base_url(base_dir)
    if not url:
        return 0
    return sync_tree(url, "apk", apk_dir, log=log, check_cancelled=check_cancelled)


def list_shared_apk_catalog(base_dir: Path, items: list[dict] | None = None) -> list[dict]:
    """Список файлов общей библиотеки apk/ на сервере — ИМЕНА/РАЗМЕРЫ,
    без скачивания (лёгкий обход через autoindex_format json, см.
    list_files_recursive). Вызывается при каждом запуске (см. gui.py), в
    отличие от sync_shared_apks (полное скачивание — только по кнопке или
    непосредственно перед установкой конкретных выбранных APK, см.
    ensure_apks_downloaded) — иначе дерево выбора приложений было бы пустым
    для ещё не скачанных APK. Каждый элемент — {"rel_path": "<путь
    относительно apk/, например 'Категория/файл.apk'>", "size": int}.
    Молча возвращает [] при сетевой ошибке или ненастроенном server.json —
    отсутствие удалённого каталога не должно ломать запуск.

    items — уже полученный список файлов apk/, см. sync_shared_apk_metadata
    (та же папка при старте программы иначе обходилась бы дважды подряд)."""
    url = get_base_url(base_dir)
    if not url:
        return []
    if items is None:
        try:
            items = list_files_recursive(url, "apk")
        except ContentSyncError:
            return []
    catalog = []
    for item in items:
        rel = item["path"][len("apk"):].lstrip("/")
        if rel:
            catalog.append({"rel_path": rel, "size": item.get("size", -1)})
    return catalog


def _set_aside_unverified(apk_dir: Path, rel: Path, path: Path, log) -> None:
    """APK общей библиотеки, положенный не программой и не перекачанный с сервера, — в apk/_unverified/: ставить и
    писать на флешку его нельзя (владелец 14.10.2026), а удалять чужой файл молча не будем."""
    if apk_registry.quarantine(apk_dir, rel.as_posix(), path) is not None:
        log(f"{path.name}: файл положен не программой, а скачать его сейчас нельзя — не используется")


def ensure_apks_downloaded(base_dir: Path, apk_dir: Path, paths, log=lambda m: None,
                            check_cancelled=lambda: None,
                            on_progress=lambda done, total, *args: None,
                            on_file_progress=lambda path, done, total: None,
                            not_on_server: list | None = None) -> int:
    """Докачивает из paths (обычно ctx.selected_apks) только те файлы,
    которых ещё нет локально, — по одному, а не всю папку разом (см.
    list_shared_apk_catalog/scanner.scan_apks/scan_apk_dir_with_remote:
    ApkInfo.remote_only). Вызывается прямо перед фактическим использованием
    — из runner.py и usb_api.py. Понимает пути и из общей библиотеки apk/,
    и из "своих" файлов конкретного apps-этапа модели (files/pack*/..., см.
    app/car_generator.py: StepSpec.standard_apks) — качает именно то, что
    отмечено галочками, а не всю папку required/optional разом (см.
    app/web/api/install_api.py: standard_apks — список строится по
    манифесту, без докачки, реальные файлы попадают на диск только здесь).
    Молча ничего не делает, если server.json не настроен.

    on_file_progress(путь, скачано, всего) — байты ТЕКУЩЕГО файла, путь —
    ровно та строка, что пришла в paths (по ней окно установки находит
    строку своей очереди, см. progress08.js: LabUI.progress). on_progress —
    как раньше, суммарно по всем файлам (полоса в логе)."""
    url = get_base_url(base_dir)
    if not url:
        return 0
    apk_dir = apk_dir.resolve()
    cars_dir = (base_dir / "cars").resolve()
    manifest = fetch_manifest(url)
    pending: list[tuple[Path, str, Path, int, str]] = []
    for raw_path in paths:
        check_cancelled()
        path = Path(raw_path).resolve()
        try:
            rel = path.relative_to(apk_dir)
            remote_path = f"apk/{rel.as_posix()}"
        except ValueError:
            try:
                rel = path.relative_to(cars_dir)
                remote_path = f"cars/{rel.as_posix()}"
            except ValueError:
                continue
        item = (manifest or {}).get(remote_path)
        size = (item or {}).get("size", 0)
        # Файла нет ни на диске, ни в каталоге сервера (манифест получен) — не интернет техника, а устаревший список
        # файлов модели: вызывающий скажет «нет на сервере» (как Android, логи №8650–8660: HTTP 404, «нет интернета»).
        if not_on_server is not None and manifest and item is None and not path.exists():
            not_on_server.append(path.name)
        if path.exists():
            # Не просто "уже есть": обрыв на середине скачивания оставлял обрубленный .apk, а замена файла на сервере —
            # старую версию, которая потом и ставилась. Сверяем размер и время (local_copy_is_current); файла нет в
            # манифесте или сети нет — берём, что есть. Файл модели с неопубликованной правкой — тоже свой (см.
            # mark_local_edit): техник мог положить другую версию APK под тем же именем.
            # Файл общей библиотеки, скачанный не программой (положили вручную, владелец 14.10), — не свой: только с сервера.
            trusted = not remote_path.startswith("apk/") or apk_registry.is_trusted(apk_dir, rel.as_posix(), path)
            if trusted and (item is None or local_copy_is_current(path, item) or (
                    remote_path.startswith("cars/") and _inside_local_edit(path, cars_dir, manifest))):
                continue
            if not trusted:
                if item is None:
                    _set_aside_unverified(apk_dir, rel, path, log)  # с сервера не взять — и такой не ставим
                    continue
                log(f"{path.name}: файл положен не программой — скачиваю с сервера")
            else:
                log(f"{path.name}: на диске не та версия, что на сервере (или недокачан) — скачиваю заново")
        pending.append((path, remote_path, rel, size, str(raw_path), (item or {}).get("mtime")))

    if not pending:
        return 0
    total_files = len(pending)
    total_bytes = sum(size for _, _, _, size, _, _ in pending)
    byte_progress = total_bytes > 0
    if byte_progress:
        on_progress(0, total_bytes, 0, total_files)
    else:
        on_progress(0, total_files, 0, total_files)
    downloaded = 0
    completed_bytes = 0
    for done, (path, remote_path, rel, size, raw_path, mtime) in enumerate(pending, start=1):
        check_cancelled()
        # Как на Android (apk_library.ensure_apks_downloaded): без этой строки долгое скачивание в журнале выглядело
        # как зависание — заголовок этапа и тишина, пока программу не закрыли (лог №2571).
        log(f"Скачиваю {path.name}...")
        try:
            def report(file_done: int, file_total: int, *, base=completed_bytes, file_size=size,
                       raw=raw_path) -> None:
                on_file_progress(raw, file_done, file_total or file_size)
                if byte_progress:
                    on_progress(base + min(file_done, file_size), total_bytes, done - 1, total_files)

            download_file(url, remote_path, path, log=log, check_cancelled=check_cancelled,
                          mtime=mtime, on_progress=report)  # время сервера — для сверки в следующий раз
            downloaded += 1
        except ContentSyncError as exc:
            log(f"Не удалось скачать {rel.as_posix()}: {exc}")
            if remote_path.startswith("apk/") and path.exists() and not apk_registry.is_trusted(apk_dir, rel.as_posix(), path):
                _set_aside_unverified(apk_dir, rel, path, log)
        finally:
            if byte_progress:
                completed_bytes += size
                on_progress(completed_bytes, total_bytes, done, total_files)
            else:
                on_progress(done, total_files, done, total_files)
    return downloaded


def not_on_server_message(names) -> str:
    """Текст для окна user_errors.js «file_not_on_server» (как Android: WebBridge.notOnServerMessage)."""
    return ("Этих файлов нет на сервере: " + ", ".join(names) + ". Модель изменили — выйдите из неё и откройте заново "
            "(или перезапустите программу), список приложений обновится.")


def model_needs_download(model) -> bool:
    """Локальная эвристика без обращения к серверу (чтобы не дёргать сеть
    при каждом выборе модели в списке): похоже ли, что тяжёлые файлы этой
    модели ещё не скачаны. Проверяем не просто "папка существует" — у
    каждой модели уже есть files/pack/README.txt-заглушка даже без единого
    реального APK (см. cars/*/files/pack/README.txt) — а есть ли там
    что-то настоящее. Не отличает "всё скачано" от "на сервере появилось
    новое" — точная проверка требует сетевого запроса, кнопка просто
    перезапускает sync и в худшем случае скачивает 0 файлов."""
    pack_root = model.dir / "files"
    has_apks = pack_root.exists() and any(pack_root.rglob("*.apk"))

    usb_root = model.dir / "usb_files"
    has_usb_files = usb_root.exists() and any(
        p for p in usb_root.rglob("*") if p.is_file() and p.name.lower() != "readme.txt"
    )
    return not has_apks and not has_usb_files
