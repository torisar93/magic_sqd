"""Тонкая склейка content_sync.py/scanner.py под WebBridge.kt — принимает
простые типы (строки), отдаёт JSON-строки (проще и надёжнее гонять через
Chaquopy, чем сложные dict/dataclass через границу Kotlin<->Python)."""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import access_gate
import catalog_key

from content_sync import (sync_scripts, sync_model_subfolder, sync_shared_folder, fetch_manifest,
                           prune_removed_models, prune_model_to_server, set_auth_cookie as _set_auth_cookie,
                           sync_early_access, sync_tree, model_on_server, prune_closed_stages, open_url,
                           sync_model_definition, shared_folder_missing, shared_folder_missing_files,
                           _update_incomplete_marker)
from scanner import scan_cars, model_status_color, rollup_status_color, _read_version, read_early_access
import offline_pack
import apk_catalog
import flash_writer
from wizard_spec import load_wizard_spec
import catalog_i18n as _catalog_i18n
from apk_library import list_apks as _list_apks, ensure_apks_downloaded as _ensure_apks_downloaded

# Прогресс текущей закачки (sync_cars/sync_payload) — пишется из фонового
# потока WebBridge.startSync/syncModelPayload, читается через get_sync_progress
# (см. WebBridge.kt "get_sync_progress"), которую JS опрашивает раз в ~300мс,
# пока идёт синхронизация (см. app.js: раньше во время скачивания был только
# статичный текст без индикации хода дела). Простой dict под лock вместо
# честного callback через границу Kotlin<->Python — синхронный call/return,
# как и все остальные методы моста, никакой новой машинерии.
_progress_lock = threading.Lock()
_progress = {"phase": "", "done": 0, "total": 0}


def _progress_cb(phase: str):
    def cb(done: int, total: int) -> None:
        with _progress_lock:
            _progress["phase"] = phase
            _progress["done"] = done
            _progress["total"] = total
    return cb


def get_sync_progress() -> str:
    with _progress_lock:
        return json.dumps(dict(_progress))


# -- проверка обновлений самого приложения (не cars/, см. sync_cars выше) --
# Desktop-версия (app/web/api/update_api.py) умеет тихо переустановить себя
# через собственный .exe — на Android так нельзя (нет прав тихо заменить
# APK без root), поэтому здесь только ссылка на скачивание, установка —
# руками техника через системный установщик пакетов (см. WebBridge.kt:
# startUpdateCheck/MainActivity.kt: shouldOverrideUrlLoading открывает её во
# внешнем браузере). Один и тот же GitHub-релиз несёт оба продукта разом
# (см. server/README.md §9), поэтому версия сравнивается не с тегом релиза
# (это версия desktop-сборки), а с версией, зашитой в имя самого apk-ассета.
# Планируется переход на RuStore для обновлений — тогда этот путь перестанет
# быть единственным, но прямая ссылка остаётся рабочим запасным вариантом.
_GITHUB_API_URL = "https://api.github.com/repos/torisar93/magic_sqd/releases"
# Своё зеркало (см. scripts/mirror_release.sh в репозитории приложения): version.json с картой assets
# {"android": "MagicSQD_Android.apk", ...}. GitHub из РФ доступен через раз, поэтому оба источника
# опрашиваются параллельно и берётся более новая версия (как в desktop update_api.check).
_OWN_SERVER_VERSION_URL = "https://magicsqd.ru/download/version.json"
_OWN_SERVER_DOWNLOAD_BASE = "https://magicsqd.ru/download/"
_REQUEST_TIMEOUT_SECONDS = 8
_APK_ASSET_RE = re.compile(r"^MagicSQD_Android_(.+)\.apk$", re.IGNORECASE)
# Обязательный релиз — как desktop update_api.py: строка «Обязательное обновление» в описании релиза,
# действует на все версии ниже помеченной ("min_version" в version.json зеркала, описания релизов на GitHub).
_MANDATORY_RE = re.compile(r"^\s*обязательное обновление\s*[.!]?\s*$", re.IGNORECASE | re.MULTILINE)


def _is_mandatory_changelog(text) -> bool:
    return bool(_MANDATORY_RE.search(str(text or "")))


def _parse_version(text: str) -> tuple:
    parts = []
    for chunk in text.strip().split("."):
        match = re.match(r"\d+", chunk)
        parts.append(int(match.group()) if match else 0)
    return tuple(parts) or (0,)


def device_models_refresh(base_url: str, cache_path: str) -> bool:
    """Таблица «магнитола → модель» для подсказки «Похоже, это другая машина» (content/device_models.json, см.
    server/device_models.py и desktop app/device_models.py) — копия в файлах приложения: при подключении по Wi-Fi ADB
    телефон в сети магнитолы, без интернета. Сбой — остаётся прежняя копия. Через open_url — с токеном сборки:
    с закрытым каталогом голый urlopen получал 403 (08.10.2026)."""
    try:
        with open_url(f"{base_url}/device_models.json", timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
            raw = resp.read()
        data = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
            json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(data, dict) or not isinstance(data.get("devices"), dict):
        return False
    tmp = cache_path + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, cache_path)
    except OSError:
        return False
    return True


def client_config_refresh(base_url: str, cache_path: str, app_version: str) -> bool:
    """Настройки и правила с сервера (client_config.py, content/config/client.json; desktop — sync_api.startup_sync):
    сначала configure — apk_check сразу берёт правила из копии в файлах приложения, даже без сети; потом свежий файл.
    True — копия поменялась (WebBridge шлёт интерфейсу client_config_updated)."""
    import client_config
    client_config.configure(cache_path, app_version, "android")
    return client_config.refresh(base_url)


def ui_bundle_refresh(base_url: str, root: str, app_version: str) -> str:
    """Интерфейс с сервера (ui_bundle.py, content/ui/manifest.json; desktop — sync_api._refresh_ui_bundle): убрать
    папки старых бандлов (действующий — тот, что выбрал MainActivity по state.json, — остаётся) и скачать новый, если
    он есть. Применится со следующего запуска. Возвращает итог ui_bundle.refresh ("updated", "disabled", …)."""
    import ui_bundle
    ui_bundle.cleanup(root, "android", app_version)
    return ui_bundle.refresh(base_url, root, "android", app_version)


def ui_bundle_mark_bad(root: str, rev: int) -> None:
    """Интерфейс с сервера не дошёл до ui_ready (MainActivity) — к этому выпуску больше не возвращаться."""
    import ui_bundle
    ui_bundle.mark_bad(root, int(rev))


def supporters_fetch(base_url: str) -> str:
    """Список «Спасибо вам» (content/supporters.json, см. desktop app/supporters_client.py) — только
    имена и цвет карточки. Любой сбой — {} (например, телефон в Wi-Fi магнитолы без интернета): окно
    «Всё готово» тогда покажет последний сохранённый в приложении список или обойдётся без блока. Через
    open_url — с токеном сборки (закрытый каталог, см. device_models_refresh)."""
    try:
        with open_url(f"{base_url}/supporters.json", timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
            json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return "{}"
    people = []
    if isinstance(data, dict) and isinstance(data.get("people"), list):
        for item in data["people"][:500]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()[:40]
            if name:
                people.append({"name": name, "kind": "sub" if item.get("kind") == "sub" else "don",
                               "top": item.get("top") is True})
        return json.dumps({"people": people}, ensure_ascii=False)
    return "{}"


def apk_icons(base_url: str) -> str:
    """Поле "apk_icons" манифеста (путь APK → icons/<sha>.png) — значки ещё не скачанных APK в списке приложений
    (WebBridge.serverApkIcon). Через open_url — с токеном сборки и cookie вошедшего (значки его скрытых моделей):
    прямой запрос из Kotlin без токена с закрытым каталогом получал 403 (08.10.2026). Сбой — "" (Kotlin повторит
    позже), иначе JSON-объект."""
    try:
        with open_url(f"{base_url}/manifest.json", timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
            json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return ""
    icons = data.get("apk_icons") if isinstance(data, dict) else None
    return json.dumps(icons if isinstance(icons, dict) else {}, ensure_ascii=False)


def check_update(current_version: str) -> str:
    """Молча возвращает {"available": false} при любой сетевой ошибке или если ни один источник не
    нашёл версию новее — сбой проверки не должен ничего ломать в интерфейсе."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        own = pool.submit(_check_update_own_server, current_version)
        github = pool.submit(_check_update_github, current_version)
        results = [r for r in (own.result(), github.result()) if r]
    if not results:
        return json.dumps({"available": False})
    best = dict(max(results, key=lambda r: _parse_version(r["version"])))
    # Обязательность — про нашу версию (ниже помеченного релиза): достаточно одного источника.
    best["mandatory"] = any(r.get("mandatory") for r in results)
    # Описание — на языке программы (английская часть выпуска после «[en]», с 1.1.4; ui_lang.py).
    import ui_lang
    best["changelog"] = ui_lang.localized_changelog(best.get("changelog", ""))
    return json.dumps(best)


def _sha256_or_empty(value) -> str:
    """Шестнадцатеричный sha256 или пусто: кривое значение с сервера не должно ломать обновление."""
    text = str(value or "").strip().lower()
    return text if re.fullmatch(r"[0-9a-f]{64}", text) else ""


def _check_update_own_server(current_version: str):
    try:
        with urllib.request.urlopen(_OWN_SERVER_VERSION_URL, timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
            json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    assets = data.get("assets") if isinstance(data.get("assets"), dict) else {}
    name = assets.get("android")
    if not isinstance(name, str) or not name or "/" in name:
        return None  # зеркала APK нет (version.json от старой карточки админки) — только GitHub
    version = str(data.get("version") or "").strip().lstrip("vV")
    if not version or _parse_version(version) <= _parse_version(current_version):
        return None
    min_version = str(data.get("min_version") or "").strip().lstrip("vV")
    mandatory = (bool(min_version) and _parse_version(current_version) < _parse_version(min_version)) \
        or _is_mandatory_changelog(data.get("changelog"))
    # sha256 файла (mirror_release.sh) — обновление из самой программы (AppSelfUpdate.kt) сверяет скачанный APK.
    hashes = data.get("sha256") if isinstance(data.get("sha256"), dict) else {}
    return {"available": True, "version": version,
            "changelog": str(data.get("changelog") or "").strip(),
            "download_url": _OWN_SERVER_DOWNLOAD_BASE + name, "mandatory": mandatory,
            "sha256": _sha256_or_empty(hashes.get(name))}


def _check_update_github(current_version: str):
    try:
        req = urllib.request.Request(
            _GITHUB_API_URL, headers={"Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT_SECONDS) as resp:
            releases = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
            json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return None
    if not releases:
        return None

    # releases[0] (не /releases/latest) — та же причина, что и у desktop
    # (см. update_api.py:_check_github) — включает prerelease, проект в альфе.
    latest = releases[0]
    apk_asset = None
    apk_version = None
    for asset in latest.get("assets", []):
        match = _APK_ASSET_RE.match(str(asset.get("name") or ""))
        if match:
            apk_asset = asset
            apk_version = match.group(1)
            break
    if not apk_asset or not apk_version:
        return None
    if _parse_version(apk_version) <= _parse_version(current_version):
        return None
    mandatory = any(
        isinstance(release, dict) and _is_mandatory_changelog(release.get("body"))
        and _parse_version(str(release.get("tag_name") or "").lstrip("vV")) > _parse_version(current_version)
        for release in releases)
    return {
        "available": True,
        "version": apk_version,
        "changelog": str(latest.get("body") or "").strip(),
        "download_url": apk_asset["browser_download_url"],
        "mandatory": mandatory,
        # GitHub отдаёт «sha256:…» у файлов релиза (поле digest) — та же сверка, что и с зеркалом.
        "sha256": _sha256_or_empty(str(apk_asset.get("digest") or "").removeprefix("sha256:")),
    }


def set_auth_cookie(cookie: str, host: str) -> str:
    """Сессия техника для каталога (скрытые модели его групп) — см. content_sync.set_auth_cookie.
    Пустая строка — не вошёл."""
    _set_auth_cookie(cookie or None, host or None)
    return "{}"


def access_check(base_dir: str, base_url: str, invalidate: bool = False) -> str:
    """Доступ по региону (access_gate.py, с 1.1.4) — JSON для WebBridge: нужна подписка — каталог закрывает окно
    «Нужна подписка» (js/access_gate.js); без сети — последнее известное решение."""
    if invalidate:
        access_gate.invalidate()
    return json.dumps(access_gate.check(base_dir, base_url), ensure_ascii=False)


def access_invalidate() -> str:
    """После входа и выхода — следующий access_check заново у сервера."""
    access_gate.invalidate()
    return "{}"


def sync_cars(cars_dir: str, base_url: str) -> str:
    lines = []
    cars_path = Path(cars_dir)
    manifest = fetch_manifest(base_url)
    downloaded = sync_scripts(base_url, cars_path, log=lambda m: lines.append(m),
                               on_progress=_progress_cb("cars"), manifest=manifest)
    # sync_scripts выше только докачивает — модели, переименованные/убранные
    # на сервере (см. desktop app/car_generator.py:update_car), сами собой
    # локально не пропадают, поэтому отдельно подчищаем их здесь (см.
    # content_sync.prune_removed_models — не трогает то, что техник только
    # что создал локально и ещё не опубликовал).
    prune_removed_models(cars_path.parent, cars_path, manifest, log=lambda m: lines.append(m))
    # Ранний доступ: подписчику — отметка, остальным — витрина модели под замком
    sync_early_access(base_url, cars_path, manifest, log=lambda m: lines.append(m))
    # Закрытые этапы, к которым больше нет доступа, — с телефона долой
    prune_closed_stages(cars_path, manifest, log=lambda m: lines.append(m))
    # Скачанные заранее модели: «офлайн» или «обновить» по свежему манифесту (значок в списке)
    offline_pack.refresh_all(manifest, cars_path, log=lambda m: lines.append(m))
    return json.dumps({"downloaded": downloaded, "log": lines})


def _model_to_dict(model) -> dict:
    return {
        "key": str(model.dir),
        "brand": model.brand,
        "name": model.name,
        "modification": model.modification,
        "display_label": model.display_label,
        "no_instruction": model.no_instruction,
        "has_wizard_spec": (model.dir / "_wizard_spec.json").exists(),
        "status": model.status,
        "status_color": model_status_color(model),
        "submission_status": model.submission_status,
        "submission_status_label": {"pending": "На модерации", "rejected": "Отклонена модератором"}.get(model.submission_status, ""),
        "logo": _logo_rel_path(model.logo_path),
        "hero": _logo_rel_path(model.hero_path),
        "early_open_at": model.early_open_at,
        "early_locked": model.early_locked,
        # «Скачать заранее» (offline_pack.py): "done" — офлайн, "update" — на сервере новые файлы
        "offline_state": offline_pack.marker_state(model.dir),
    }


def _group_to_dict(group) -> dict:
    leaf_dict = _model_to_dict(group.leaf) if group.leaf else None
    mod_dicts = [_model_to_dict(m) for m in group.modifications]
    colors = ([leaf_dict["status_color"]] if leaf_dict else []) + [m["status_color"] for m in mod_dicts]
    return {
        "name": group.name,
        "logo": _logo_rel_path(group.logo_path),
        "hero": _logo_rel_path(group.hero_path),
        "has_modifications": bool(group.modifications),
        "leaf": leaf_dict,
        "modifications": mod_dicts,
        "status_color": rollup_status_color(colors),
        "early_open_at": group.early_open_at,
        "early_locked": group.early_locked,
    }


def _logo_rel_path(path):
    """Путь к логотипу/большой фотографии модели относительно filesDir для
    WebViewAssetLoader (используется и для logo_path, и для hero_path —
    оба одинаково лежат прямо в cars/<Марка>/<Модель>/)."""
    if not path:
        return None
    for ancestor in path.parents:
        if ancestor.name == "cars":
            try:
                return path.relative_to(ancestor.parent).as_posix()
            except ValueError:
                return None
    return None


def list_cars(cars_dir: str) -> str:
    brands_tree = scan_cars(Path(cars_dir))
    brands = []
    for brand, groups in brands_tree.items():
        group_dicts = [_group_to_dict(g) for g in groups]
        brands.append({
            "name": brand,
            "groups": group_dicts,
            "status_color": rollup_status_color([g["status_color"] for g in group_dicts]),
            # cars/<brand>/logo.png уже качается вместе со скриптами (см.
            # content_sync.sync_scripts — logo.png не внутри files/
            # usb_files, значит не попадает под skip_dirs), путь тут — то,
            # что фронтенд подставит в WebViewAssetLoader "/data/" handler
            # (см. MainActivity.kt), картинка просто не отрисуется, если
            # ещё не скачалась (img onerror скрывает).
            "logo": _brand_logo_path(Path(cars_dir), brand),
        })
    return json.dumps({"brands": brands})


def _brand_logo_path(cars_dir: Path, brand: str):
    for filename in ("logo.png", "logo.svg", "logo.jpg", "logo.jpeg"):
        if (cars_dir / brand / filename).is_file():
            return f"cars/{brand}/{filename}"
    return None


def select_model(key: str, brand: str, name: str, modification: str = None) -> str:
    """key — полный путь модели (см. _model_to_dict:"key"). brand/name/
    modification фронтенд передаёт сам (уже знает их из list_cars() —
    ре-парсить обратно из пути не нужно, там необязательный третий
    уровень модификации, легко ошибиться)."""
    model_dir = Path(key)
    if not model_dir.is_dir():
        return json.dumps({"error": "модель не найдена (папка отсутствует)"})
    revision, changelog, status, updated_at = _read_version(model_dir)
    stages_script = model_dir / "stages.py"
    no_instruction = (model_dir / "no_instruction.txt").exists()
    display_label = f"{brand} / {name} — {modification}" if modification else f"{brand} / {name}"
    return json.dumps({
        "key": key,
        "brand": brand,
        "name": name,
        "modification": modification,
        "display_label": display_label,
        "no_instruction": no_instruction,
        "has_wizard_spec": (model_dir / "_wizard_spec.json").exists(),
        "has_stages_script": stages_script.exists(),
        "status": status,
    })


def sync_payload(cars_dir: str, base_url: str, model_key: str) -> str:
    """Точечно скачивает ТОЛЬКО то, что нужно сразу при открытии модели —
    свои files/instruction_N/ подпапки (текст+картинки инструкций), а не всю
    files/+usb_files модели разом, как было раньше (портовая копия desktop
    app/web/api/install_api.py: load_stages() — тот же переход на ленивую
    докачку по этапам). APK apps-этапа/файлы usb-этапа/прикреплённые к
    adb-actions файлы качаются точечно прямо перед запуском соответствующего
    этапа (см. apk_library.ensure_apks_downloaded и sync_shared_folder_for
    ниже, вызываются из WebBridge.kt: adbInstallApks/usbRunStage/
    adbRunStage) — здесь их разом больше не трогаем."""
    lines = []
    log = lambda m: lines.append(m)
    cars_path = Path(cars_dir)
    model_dir = Path(model_key)
    downloaded = 0

    manifest = fetch_manifest(base_url)
    if manifest is None:
        log("Не удалось получить manifest.json с сервера — работаем с тем, что уже скачано локально.")
        return json.dumps({"downloaded": 0, "log": lines})

    # Сначала сверка с сервером: старые и чужие версии файлов прошлой инструкции убираются, нужные скачаются заново
    # перед использованием (content_sync.prune_model_to_server; как ПК: install_api.load_stages). И само описание
    # модели (спека, stages.py) — по тому же манифесту: со старым этап просил бы уже убранные файлы (№8650–8660).
    prune_model_to_server(cars_path, model_dir, manifest, log=log)
    downloaded += sync_model_definition(base_url, cars_path, model_dir, manifest, log=log)

    # Читаем _wizard_spec.json напрямую (не через load_wizard_spec — та сама
    # читает содержимое instruction.html, то есть требует, чтобы файл уже
    # был на диске; здесь наоборот, решаем, что докачать, ДО чтения).
    try:
        raw = json.loads(catalog_key.read_text(model_dir / "_wizard_spec.json"))
    except (OSError, json.JSONDecodeError):
        raw = {"steps": []}

    # Закрытые этапы (wizard_spec._merge_closed): их инструкции — в _closed/files/…, нумерация — своя
    sources = [(model_dir, raw)]
    try:
        closed_raw = json.loads(catalog_key.read_text(model_dir / "_closed" / "_wizard_spec.json"))
        closed_raw = {"steps": [step if step.get("closed") else {} for step in closed_raw.get("steps", [])]}
        sources.append((model_dir / "_closed", closed_raw))
    except (OSError, json.JSONDecodeError):
        pass
    for root, spec_raw in sources:
        files_dir = root / "files"
        for i, step_data in enumerate(spec_raw.get("steps", []), start=1):
            instr_dirs = [files_dir / f"instruction_{i}"] if step_data.get("type") == "instruction" else []
            # Инструкции блоков этапа «Флешка» (files/flash_<id>/, см. wizard_spec._flash_blocks).
            for block in step_data.get("flash_blocks") or []:
                block_id = str(block.get("id") or "")
                if block.get("kind") == "instruction" and re.fullmatch(r"[0-9a-f]{8}", block_id):
                    instr_dirs.append(files_dir / f"flash_{block_id}")
            for instr_dir in instr_dirs:
                downloaded += sync_model_subfolder(base_url, cars_path, instr_dir, log=log,
                                                    on_progress=_progress_cb("model"), manifest=manifest)
    files_dir = model_dir / "files"

    # Сертификат переподписи модели (files/resign_cert, см. ApkResign.kt) —
    # не APK и не инструкция, поэтому раньше его не качало ничто (apps-этап
    # берёт только отмеченные APK): InstallEngine молча ставил APK без
    # переподписи, а магнитолы Changan отвечали «-118 ... is not auth».
    # Два крошечных файла, у моделей без сертификата вызов ничего не качает.
    downloaded += sync_model_subfolder(base_url, cars_path, files_dir / "resign_cert", log=log,
                                        on_progress=_progress_cb("model"), manifest=manifest)

    return json.dumps({"downloaded": downloaded, "log": lines})


# -- «Скачать заранее» (подписчики Boosty, владелец 2026-10-05) --------------
# Состав пакета, отметка и удаление — offline_pack.py (тот же файл, что на ПК); вызывается из WebBridge.kt в фоновом
# потоке, ход дела — DownloadSink (событие offline_progress), итог — событием offline_finished.
_offline_cancel = threading.Event()


class _OfflineCancelled(Exception):
    pass


# Манифест для состояния кнопки — на 20 с: карточка модели спрашивает его при каждом открытии и смене версии
_offline_manifest = {"at": 0.0, "data": None}


def _offline_status_manifest(base_url: str):
    now = time.monotonic()
    if _offline_manifest["data"] is None or now - _offline_manifest["at"] > 20:
        _offline_manifest["data"] = fetch_manifest(base_url)
        _offline_manifest["at"] = now
    return _offline_manifest["data"]


def _offline_locked(model_dir: Path) -> bool:
    early = read_early_access(model_dir) or read_early_access(model_dir.parent)
    return bool(early and early[1])


def offline_status(cars_dir: str, base_url: str, model_key: str) -> str:
    cars_path, model_dir = Path(cars_dir), Path(model_key)
    if not model_dir.is_dir() or _offline_locked(model_dir):
        return json.dumps({"key": model_key, "state": "none", "available": False})
    manifest = _offline_status_manifest(base_url)
    result = offline_pack.status(manifest, cars_path, model_dir)
    if manifest is None:
        result["available"] = result["state"] != "none"
    else:
        result["available"] = model_on_server(cars_path, model_dir, manifest) and result.get("files", 0) > 0
    result["key"] = model_key
    return json.dumps(result)


def offline_cancel() -> str:
    _offline_cancel.set()
    return "{}"


def offline_download(cars_dir: str, base_url: str, model_key: str, sink=None) -> str:
    """Весь пакет модели на телефон. sink (WebBridge.kt: DownloadSink) — байты по мере прихода."""
    _offline_cancel.clear()
    cars_path, model_dir = Path(cars_dir), Path(model_key)
    log = sink.line if sink is not None else (lambda m: None)
    if not model_dir.is_dir() or _offline_locked(model_dir):
        return json.dumps({"key": model_key, "ok": False, "error": "Модель не найдена."})
    manifest = fetch_manifest(base_url)
    if manifest is None:
        return json.dumps({"key": model_key, "ok": False, "state": offline_pack.marker_state(model_dir) or "none",
                           "error": "Нет связи с сервером — скачать заранее можно, пока есть интернет."})
    # Сначала сверка с сервером, как при открытии модели: старые версии файлов убираются
    prune_model_to_server(cars_path, model_dir, manifest, log=log)
    current = offline_pack.plan(manifest, cars_path, model_dir)

    def on_bytes(done, total):
        if _offline_cancel.is_set():
            raise _OfflineCancelled()
        if sink is not None:
            sink.progress(done, total)

    on_bytes(0, current["missing_bytes"])
    if current["missing"]:
        missing = {item["path"]: {"size": item["size"], "mtime": item["mtime"]} for item in current["missing"]}
        try:
            # Пакет — список путей от content/: корень = filesDir (там же cars/)
            sync_tree(base_url, "", cars_path.parent, missing, log=log, on_bytes=on_bytes)
        except _OfflineCancelled:
            return json.dumps({"key": model_key, "ok": False, "cancelled": True,
                               "state": offline_pack.marker_state(model_dir) or "none"})
    after = offline_pack.plan(manifest, cars_path, model_dir)
    state = offline_pack.write_marker(model_dir, after)
    _offline_manifest["data"] = manifest
    _offline_manifest["at"] = time.monotonic()
    failed = len(after["missing"])
    return json.dumps({"key": model_key, "ok": not failed, "state": state, "failed": failed,
                       "total_bytes": after["total_bytes"], "missing_bytes": after["missing_bytes"]})


# Каталог APK целиком — подписчикам (владелец 14.10.2026): кнопка «Каталог APK» рядом со «Скачать заранее»
# (js/offline.js), состав и отметка — apk_catalog.py (общий с ПК). Подписку проверяет WebBridge.kt по серверу.
_catalog_cancel = threading.Event()


def apk_catalog_status(apk_dir: str, base_url: str) -> str:
    return json.dumps(apk_catalog.status(_offline_status_manifest(base_url), Path(apk_dir)))


def apk_catalog_cancel() -> str:
    _catalog_cancel.set()
    return "{}"


def apk_catalog_download(apk_dir: str, base_url: str, sink=None) -> str:
    """Все APK общей библиотеки на телефон. sink (WebBridge.kt: DownloadSink) — байты по мере прихода."""
    _catalog_cancel.clear()
    apk_path = Path(apk_dir)
    log = sink.line if sink is not None else (lambda m: None)
    state = "update" if apk_catalog.downloaded_once(apk_path) else "none"
    manifest = fetch_manifest(base_url)
    if manifest is None:
        return json.dumps({"ok": False, "state": state,
                           "error": "Нет связи с сервером — каталог можно скачать, пока есть интернет."})
    current = apk_catalog.plan(manifest, apk_path)
    apk_catalog.prepare(apk_path, current)  # положенное не программой — в apk/_unverified/, качаем заново

    def on_bytes(done, total):
        if _catalog_cancel.is_set():
            raise _OfflineCancelled()
        if sink is not None:
            sink.progress(done, total)

    on_bytes(0, current["missing_bytes"])
    if current["missing"]:
        missing = {item["path"]: {"size": item["size"], "mtime": item["mtime"]} for item in current["missing"]}
        try:
            sync_tree(base_url, "", apk_path.parent, missing, log=log, on_bytes=on_bytes)  # корень = filesDir
        except _OfflineCancelled:
            return json.dumps({"ok": False, "cancelled": True, "state": state})
    after = apk_catalog.plan(manifest, apk_path)
    failed = len(after["missing"])
    if not failed:
        apk_catalog.write_marker(apk_path)
    _offline_manifest["data"] = manifest
    _offline_manifest["at"] = time.monotonic()
    return json.dumps({"ok": not failed, "state": "done" if not failed else state, "failed": failed,
                       "total_bytes": after["total_bytes"], "missing_bytes": after["missing_bytes"]})


def apk_catalog_forget(apk_dir: str) -> str:
    apk_catalog.forget(Path(apk_dir))
    return "{}"


def offline_delete_info(cars_dir: str, model_key: str) -> str:
    return json.dumps({"key": model_key, "bytes": offline_pack.delete_size(Path(cars_dir), Path(model_key))})


def offline_delete(cars_dir: str, model_key: str) -> str:
    freed = offline_pack.delete(Path(cars_dir), Path(model_key))
    return json.dumps({"key": model_key, "ok": True, "freed": freed, "state": "none"})


def sync_shared_folder_for(cars_dir: str, base_url: str, folder_name: str, sink=None) -> str:
    """cars/_shared/<folder_name>/ целиком (см. content_sync.sync_shared_folder)
    — вызывается прямо перед записью usb-этапа с usb_shared_folder (см.
    WebBridge.kt: usbRunStage), а не при открытии модели. sink (WebBridge.kt: DownloadSink) — строки журнала
    сразу, а не списком после всего скачивания, и байты по мере прихода; без него — как раньше."""
    lines = []
    log = sink.line if sink is not None else lines.append
    on_bytes = (lambda done, total: sink.progress(done, total)) if sink is not None else None
    # Скачан ли комплект весь — WebBridge.kt не пишет флешку без него (логи №12893, №12896: 0 файлов и «успешно»).
    # manifest=false — сервер не ответил, что в комплекте должно быть, неизвестно; missing — сколько файлов не скачалось.
    manifest = fetch_manifest(base_url)
    if manifest is None:
        log("Не удалось получить manifest.json с сервера — работаем с тем, что уже скачано локально.")
        return json.dumps({"downloaded": 0, "log": lines, "manifest": False, "missing": None})
    downloaded = sync_shared_folder(base_url, Path(cars_dir), folder_name, log=log,
                                     on_progress=_progress_cb("model"), on_bytes=on_bytes, manifest=manifest)
    missing_files = shared_folder_missing_files(manifest, Path(cars_dir), folder_name)
    _update_incomplete_marker(Path(cars_dir) / "_shared" / folder_name, bool(missing_files))
    return json.dumps({"downloaded": downloaded, "log": lines, "manifest": True,
                       "missing": len(missing_files), "missing_names": missing_files[:5]})


def load_install_stages(model_key: str, files_root: str = "", ui_language: str = "ru") -> str:
    """key -> нормализованный список этапов из _wizard_spec.json (см.
    wizard_spec.load_wizard_spec) для мастера установки. Файлы, на которые
    ссылаются этапы, должны быть уже скачаны (см. sync_payload выше) —
    здесь просто разрешаются пути, существование не проверяется. files_root
    — context.filesDir с Kotlin-стороны, только для картинок в
    instruction.html (см. wizard_spec._rewrite_instruction_images)."""
    model_dir = Path(model_key)
    # ui_language — язык интерфейса (WebBridge.uiLanguage): «en» — инструкции в переводе, если он есть.
    spec = load_wizard_spec(model_dir, Path(files_root) if files_root else None, ui_language or "ru")
    if spec is None:
        return json.dumps({"unsupported": True})
    return json.dumps(spec)


def set_ui_language(language: str) -> str:
    """Язык интерфейса — в запросы к серверу (ui_lang.py): письма, ответы ИИ, ответ на обращение (с 1.1.4)."""
    import ui_lang
    ui_lang.set_language(language)
    return ui_lang.language()


def catalog_i18n_strings(cars_dir: str, apk_dir: str) -> str:
    """Переводы текстов каталога (модели, библиотека APK) — переводчику интерфейса js/i18n.js
    (catalog_i18n.load_strings); только для английского интерфейса — решает WebBridge."""
    return json.dumps({"strings": _catalog_i18n.load_strings(Path(cars_dir), Path(apk_dir), "en")}, ensure_ascii=False)


def list_apks(apk_dir: str, base_url: str) -> str:
    """Общая библиотека приложений (apk/) — см. apk_library.list_apks.
    Дёшево (имена/размеры из manifest.json), сами .apk не качает."""
    return _list_apks(Path(apk_dir), base_url)


def usb_plan(files_root: str, base_url: str, args_json: str, with_manifest: bool) -> str:
    """План записи на флешку для WebBridge.kt (usbRunStage — с манифестом сервера, usbListItems — без, быстро):
    flash_writer.make_plan — общий код каталога (cars/_shared/flash_plan.py с подписью) или встроенный flash_plan.py.
    → JSON {"ok": true, "plan": {...}, "log": [...]} или {"ok": false, "error": "...", "log": [...]} — тогда Kotlin
    пишет по-старому (writeUsbStage)."""
    logs: list = []
    try:
        args = json.loads(args_json)
        root = Path(files_root)
        request = {
            "roots": {"cars": str(root / "cars"), "apk": str(root / "apk")},
            "manifest": fetch_manifest(base_url) if with_manifest and base_url else None,
            "files": [str(path) for path in args.get("files") or []],
            "selected_apks": [str(path) for path in args.get("selected_apks") or []],
            "apks_dest": args.get("apks_dest") or "",
            "shared": args.get("shared") or None,
        }
        plan = flash_writer.make_plan(request, root / "cars" / "_shared", root, log=logs.append)
        return json.dumps({"ok": True, "plan": plan, "log": logs}, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 — Kotlin пишет по-старому
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}", "log": logs}, ensure_ascii=False)


def ensure_apks_downloaded(apk_dir: str, cars_dir: str, base_url: str, paths_json: str,
                           progress=None, sink=None) -> str:
    """Докачивает то, чего ещё нет на диске, из paths_json — общую
    библиотеку (apk/) И "свои" файлы конкретной модели (files/pack*/...,
    files/adb_N/..., files/actions_i_j/...) теперь одинаково — см.
    apk_library.ensure_apks_downloaded. Вызывается перед adb_run_stage/
    adb_install_apks/usb_run_stage, для любых путей, которые этап реально
    использует. paths_json — JSON-массив абсолютных локальных путей (как и
    весь остальной мост, строка, не нативный список — см. WebBridge.kt). sink — как у sync_shared_folder_for:
    строки журнала сразу и байты текущего файла (запись на флешку, где окна скачивания приложений нет)."""
    lines = []
    paths = json.loads(paths_json)
    if progress is not None:
        on_file_progress = lambda path, done, total: progress.update(path, done, total)
    elif sink is not None:
        on_file_progress = lambda path, done, total: sink.progress(done, total)
    else:
        on_file_progress = None
    not_on_server = []
    downloaded = _ensure_apks_downloaded(Path(apk_dir), Path(cars_dir), base_url, paths,
                                          log=sink.line if sink is not None else lines.append,
                                          on_file_progress=on_file_progress,
                                          check_cancelled=(lambda: progress.checkCancelled())
                                          if progress is not None else lambda: None,
                                          not_on_server=not_on_server)
    return json.dumps({"downloaded": downloaded, "log": lines, "not_on_server": not_on_server})
