"""Список установленных приложений + выдача разрешений/спецдоступов и
включение/отключение приложений через ADB для "actions"-этапа (см.
app/car_generator.py: StepSpec.actions, ActionSpec.kind ==
"grant_permissions"/"mock_location"/"disable_app"/"enable_app"). На многих
китайских магнитолах нет стандартного экрана "Разрешения приложения" в
настройках — единственный способ дать приложению доступ (камера,
местоположение, показ поверх других окон, спецвозможности и т.п.) или
отключить мешающее предустановленное приложение (конкурирующая навигация,
голосовой ассистент) — руками через adb shell, что и делает этот модуль
вместо техника."""
from __future__ import annotations
import json
import re

# Полный список разрешений на устройстве заранее неизвестен, поэтому
# основной путь — разобрать "requested permissions:" из dumpsys package
# конкретного приложения (что оно само просило в манифесте) и выдать именно
# их. Этот список — запасной вариант на случай, если разбор не сработал
# (нестандартный формат dumpsys на части прошивок) — тогда выдаём разрешения
# "вслепую" из самых частых, pm grant просто молча ничего не сделает для тех,
# что приложение не запрашивало.
_COMMON_DANGEROUS_PERMISSIONS = [
    "android.permission.CAMERA",
    "android.permission.RECORD_AUDIO",
    "android.permission.ACCESS_FINE_LOCATION",
    "android.permission.ACCESS_COARSE_LOCATION",
    "android.permission.ACCESS_BACKGROUND_LOCATION",
    "android.permission.READ_CONTACTS",
    "android.permission.WRITE_CONTACTS",
    "android.permission.READ_CALENDAR",
    "android.permission.WRITE_CALENDAR",
    "android.permission.READ_SMS",
    "android.permission.SEND_SMS",
    "android.permission.RECEIVE_SMS",
    "android.permission.READ_PHONE_STATE",
    "android.permission.READ_PHONE_NUMBERS",
    "android.permission.CALL_PHONE",
    "android.permission.READ_CALL_LOG",
    "android.permission.WRITE_CALL_LOG",
    "android.permission.READ_EXTERNAL_STORAGE",
    "android.permission.WRITE_EXTERNAL_STORAGE",
    "android.permission.READ_MEDIA_IMAGES",
    "android.permission.READ_MEDIA_VIDEO",
    "android.permission.READ_MEDIA_AUDIO",
    "android.permission.BODY_SENSORS",
    "android.permission.ACTIVITY_RECOGNITION",
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.BLUETOOTH_CONNECT",
    "android.permission.BLUETOOTH_SCAN",
    "android.permission.BLUETOOTH_ADVERTISE",
    "android.permission.NEARBY_WIFI_DEVICES",
]

# "Спецдоступы" — НЕ обычные runtime-разрешения (pm grant их не выдаёт),
# управляются через AppOpsManager. android:mock_location — отдельно, см.
# set_mock_location_app ниже (сам по себе бесполезен без выбора приложения).
# MANAGE_EXTERNAL_STORAGE ("доступ ко всем файлам") сюда добавлен не сразу —
# первая версия выдавала его через pm grant вместе с обычными runtime-
# разрешениями (он тоже попадает в "requested permissions:" из dumpsys), и
# это тихо ничего не давало: с Android 11 это appops-доступ, pm grant для
# него не предназначен и код возврата не отражает, что реального эффекта
# не было. Баг всплыл на Geely Cityray/Monji (OneOS, приложения ставятся не
# штатным adb install, а через dex-хелпер — см. apk_install.py:
# dex_shell_install) — файловому менеджеру не давался доступ ко всем
# файлам, хотя лог показывал "разрешения выданы".
_APPOPS = {
    "android.permission.SYSTEM_ALERT_WINDOW": "SYSTEM_ALERT_WINDOW",
    "android.permission.WRITE_SETTINGS": "WRITE_SETTINGS",
    "android.permission.PACKAGE_USAGE_STATS": "GET_USAGE_STATS",
    "android.permission.MANAGE_EXTERNAL_STORAGE": "MANAGE_EXTERNAL_STORAGE",
}

# На части прошивок (подтверждено на Geely Cityray/Monji, OneOS) обычная
# форма "appops set <пакет> MANAGE_EXTERNAL_STORAGE allow" молча не
# применяется именно после установки через dex-хелпер (см. apk_install.py:
# dex_shell_install) — похоже, резолвинг package -> uid для этого op не
# успевает обновиться. Техник вручную нашёл рабочую команду с --uid (не
# стандартный флаг AOSP appops, добавлен в прошивку этого OEM) — она заново
# резолвит uid и реально применяет доступ. Выполняем оба варианта: на
# прошивках без --uid вторая команда просто молча завершится ошибкой
# (check=False), первая уже сработала.
_MANAGE_EXTERNAL_STORAGE_OP = "MANAGE_EXTERNAL_STORAGE"

# Доп. appops без прямого аналога в списке "запрошенных разрешений" из
# манифеста (не permission, а именно op) — выдаются безусловно всем, не
# только по совпадению с requested-permissions, как и _APPOPS выше:
#   REQUEST_INSTALL_PACKAGES — приложению можно ставить APK без диалога
#   "Установка из неизвестных источников" (актуально для магазинов вроде
#   RuStore, которые сами ставят другие приложения).
#   ACTIVATE_VPN — VPN-клиент может поднять соединение без системного
#   диалога подтверждения VPN.
#   ACCESS_RESTRICTED_SETTINGS — с Android 13 система блокирует включение
#   спецвозможностей и доступа к уведомлениям для приложений, поставленных
#   не через "доверенный" магазин (в т.ч. через adb/сторонний sideload) —
#   ровно наш случай. Без этого appops _enable_accessibility_service/
#   _enable_notification_listener ниже пишут нужные settings, но система
#   их не применяет, и в самом приложении провал выглядит как обычный
#   "нужно открыть", будто мы вообще не пытались. Безвредно для приложений,
#   которым это не нужно.
#   SCHEDULE_EXACT_ALARM — точные будильники/таймеры (Android 12+: без
#   этого op приложение не может ставить точные срабатывания по времени).
#   RUN_ANY_IN_BACKGROUND / RUN_IN_BACKGROUND — работа в фоне без
#   ограничений (дополняет белый список Doze ниже: сам Doze-список не
#   снимает "фоновые ограничения" приложения из настроек Android 9+).
#   MANAGE_MEDIA — изменение/удаление медиафайлов без запроса подтверждения
#   (Android 12+). Незнакомый прошивке op просто молча не применится
#   (check=False), остальные сработают.
_EXTRA_APPOPS = ["REQUEST_INSTALL_PACKAGES", "ACTIVATE_VPN", "ACCESS_RESTRICTED_SETTINGS",
                 "SCHEDULE_EXACT_ALARM", "RUN_ANY_IN_BACKGROUND", "RUN_IN_BACKGROUND", "MANAGE_MEDIA"]

# WRITE_SECURE_SETTINGS — обычное (не appops) разрешение, но с protection
# level signature|privileged — недоступно приложению через диалог, зато
# выдаётся через adb shell pm grant (shell сам обладает этой привилегией),
# что и есть единственный практический способ дать его сторонним программам.
_WRITE_SECURE_SETTINGS = "android.permission.WRITE_SECURE_SETTINGS"

_REQUESTED_PERMISSIONS_RE = re.compile(r"^requested permissions:\s*$")
_PERMISSION_LINE_RE = re.compile(r"^([\w.]+)(?::.*)?$")
_COMPONENT_NAME_RE = re.compile(r"name=([\w.]+)")
# Компонент в коротком виде (ComponentName.flattenToShortString) — так он
# стоит в "Service Resolver Table" реального dumpsys package, в той же строке,
# что и разрешение службы:
#   "5c52dd ace.jun.simplecontrol/.service.AccService filter cef2b51 permission
#    android.permission.BIND_ACCESSIBILITY_SERVICE"
_SHORT_COMPONENT_RE = re.compile(r"([\w.]+)/([\w.$]+)")


# Метка «поставлено программой» в /system/app/<пакет>/ (app/install_context.py: SYSTEM_APP_MARKER): одна строка,
# «magicsqd» или «magicsqd mock_location» — приложению нужно фиктивное местоположение (GPS-приложение с пометкой).
_SYSTEM_APP_MARKERS_COMMAND = 'for f in /system/app/*/.magicsqd; do [ -f "$f" ] && echo "$f $(cat "$f")"; done'
_OUR_SYSTEM_APP_RE = re.compile(r"^/system/app/([\w.]+)/\.magicsqd(?:[ \t]+(.*))?$", re.MULTILINE)


# Магнитола иногда отвечает на pm list packages пустым выводом — ни одной строки «package:» (Android, кнопки «Доп.
# действий»: ~16% нажатий с №3600, на Haval H3/H7 ~39%; №4374, №4533 — 12 раз подряд, №4543 — 8). Что именно она
# ответила, раньше не писалось. Теперь — повтор с паузой и, если так и не вышло, её ответ и код возврата в журнал.
_PM_LIST_TRIES = 3
_PM_LIST_PAUSE = 2.0  # секунд между попытками
_PM_LIST_TIMEOUT = 20  # секунд на одну попытку


def _packages_in(result) -> list[str]:
    packages = []
    for line in (getattr(result, "stdout", "") or "").splitlines():
        line = line.strip()
        if line.startswith("package:"):
            packages.append(line[len("package:"):].strip())
    return packages


def _answer_for_log(result) -> str:
    text = ((getattr(result, "stdout", "") or "") + (getattr(result, "stderr", "") or "")).strip()
    head = " ⏎ ".join(text.splitlines())[:300] if text else "пусто"
    code = getattr(result, "returncode", None)
    return f"ответ «{head}»" + (f", код {code}" if code is not None else "")


def _pause(ctx, seconds: float) -> None:
    sleep = getattr(ctx, "sleep", None)  # ctx.sleep следит за «Остановить»; у старых и тестовых ctx его нет
    if callable(sleep):
        sleep(seconds)
    else:
        import time
        time.sleep(seconds)


def _pm_packages(ctx, flag: str = "", tries: int = _PM_LIST_TRIES) -> list[str]:
    command = f"pm list packages {flag}".strip()
    result = None
    for attempt in range(tries):
        if attempt:
            _pause(ctx, _PM_LIST_PAUSE)
        result = ctx.shell(command, check=False, timeout=_PM_LIST_TIMEOUT)
        packages = _packages_in(result)
        if packages:
            if attempt:
                ctx.log(f"Список приложений получен с {attempt + 1}-й попытки ({command}).")
            return packages
    ctx.log(f"Магнитола не отдала список приложений ({command}, попыток: {tries}): {_answer_for_log(result)}.")
    return []


def _system_app_markers(ctx) -> dict[str, str]:
    """Приложения, которые программа сама положила в /system/app (способ «в системную папку», BAIC U5 Plus):
    пакет → текст метки. Android считает их системными, но это не штатные приложения магнитолы: их можно
    запускать, выдавать им разрешения, отключать и удалять, как сторонние."""
    result = ctx.shell(_SYSTEM_APP_MARKERS_COMMAND, check=False)
    return {m.group(1): (m.group(2) or "").strip() for m in _OUR_SYSTEM_APP_RE.finditer(result.stdout or "")}


def _system_apps_by_us(ctx) -> set[str]:
    return set(_system_app_markers(ctx))


def ensure_root(ctx) -> None:
    """BAIC U5 Plus (логи №9875/9882, 27.10.2026): после перезагрузки adbd снова работает без root, а прошивка не даёт
    shell почти ничего — dumpsys package пуст (выдавался запасной список: «0 из 29»), am start и monkey —
    SecurityException INTERACT_ACROSS_USERS_FULL, pm enable — «Attempt to change component state». Под root то же самое
    работает (№2083; №9875 сразу после adb root). Зовётся на магнитоле, куда программа сама писала в /system/app
    (способ system_app: там root уже давали при установке), и кнопкой модели «#py adb_permissions.ensure_root» перед
    командой, которой без root нельзя (BAIC: «Открыть настройки Android»). Root уже есть — ничего не делает."""
    if _shell_text(ctx, "id -u") == "0":
        return
    answer = _adb_output(ctx, "root")
    if "cannot run as root" in answer.lower() or "root access is disabled" in answer.lower():
        ctx.log(f"Магнитола не дала права root ({answer}) — пробую без них.")
        return
    if "already running as root" not in answer.lower():
        _pause(ctx, 1)  # adbd перезапускается — ждём, пока магнитола снова на связи
        ctx.wait_for_device(timeout=60)
    ctx.log("Включил права root: без них прошивка этой магнитолы не даёт открывать настройки, выдавать разрешения, "
            "запускать и включать приложения.")


def grant_system_apps_permissions(ctx) -> None:
    """Все разрешения приложениям, которые программа положила в /system/app, — всем сразу, без выбора. Android
    видит их только после перезагрузки магнитолы, а ADB на BAIC U5 Plus перезагрузку не переживает (владелец,
    2026-09-27): поэтому это отдельный этап — после перезагрузки и повторного включения ADB. Приложению с
    пометкой GPS (метка «mock_location») — ещё и фиктивное местоположение, как после обычной установки."""
    markers = _system_app_markers(ctx)
    if not markers:
        raise _stop("На магнитоле нет приложений, записанных программой в системную папку — сначала этап установки.")
    ensure_root(ctx)
    known = set(_pm_packages(ctx, "-s"))
    waiting = sorted(package for package in markers if package not in known)
    for package in sorted(markers):
        if package in waiting:
            continue
        grant_all_permissions(ctx, package)
        if "mock_location" in markers[package].split():
            set_mock_location_app(ctx, package)
    if waiting:
        raise _stop("Android ещё не видит " + ", ".join(waiting) + " — приложения появятся после перезагрузки "
                    "магнитолы. Перезагрузите её, снова включите ADB в инженерном меню и повторите.")


def _stop(message: str) -> Exception:
    """Понятный итог этапа без «Ошибка установки:» — InstallCancelled программы (ПК); вне её — RuntimeError."""
    try:
        from app.install_context import InstallCancelled
    except ImportError:
        return RuntimeError(message)
    return InstallCancelled(message)


def list_installed_packages(ctx, third_party_only=True):
    """Список пакетов, установленных на магнитоле (для диалога выбора
    приложения — ctx.ask_choice). third_party_only=True (по умолчанию) —
    без системных пакетов производителя/Android, иначе список из сотен
    записей неудобно листать ради обычно нужных технику сторонних APK.
    Поставленные программой в /system/app — в списке (см. _system_apps_by_us),
    если Android их уже видит (после перезагрузки). На такой магнитоле — сначала root (ensure_root): список
    открывает «Запустить», «Выдать разрешения», «Включить» и другие действия, без root прошивка BAIC их не даёт."""
    ours = _system_apps_by_us(ctx)
    if ours:
        ensure_root(ctx)
    if not third_party_only:
        return sorted(_pm_packages(ctx, ""))
    packages = _pm_packages(ctx, "-3")
    system = None
    if not packages:
        # Haval H3/H7 (sa8155) иногда отвечают на «pm list packages -3» пустым списком с кодом 0 — и телефону, и ПК
        # (логи №4374, №4780), хотя сторонние приложения стоят. Тогда — все пакеты минус штатные: тот же список,
        # спрошенный иначе. Только если список штатных пришёл — иначе в выбор попали бы и штатные.
        everything = _pm_packages(ctx, "", tries=1)
        system = set(_pm_packages(ctx, "-s", tries=1))
        if everything and system:
            packages = sorted(set(everything) - system)
            if packages:
                ctx.log(f"Список сторонних приложений собран иначе — все приложения минус штатные ({len(packages)}).")
    if ours:
        if system is None:
            system = set(_pm_packages(ctx, "-s"))
        packages += sorted((ours & system) - set(packages))
    return sorted(packages)


def _parse_requested_permissions(dumpsys_output: str) -> list[str]:
    lines = dumpsys_output.splitlines()
    result = []
    in_block = False
    for raw in lines:
        line = raw.strip()
        if not in_block:
            if _REQUESTED_PERMISSIONS_RE.match(line):
                in_block = True
            continue
        if not line:
            break
        m = _PERMISSION_LINE_RE.match(line)
        if m and "." in m.group(1):
            result.append(m.group(1))
        else:
            break
    return result


def _full_class_name(package: str, cls: str) -> str:
    if cls.startswith("."):
        return package + cls
    if "." not in cls:
        return f"{package}.{cls}"
    return cls


def _find_service_component(package: str, dumpsys_output: str, marker: str) -> str | None:
    """Best-effort поиск класса службы (спецвозможности/слушателя
    уведомлений — marker разный, логика одна) в dumpsys package.

    Основной путь — компонент в той же строке, что и marker (см.
    _SHORT_COMPONENT_RE): так выглядит реальный вывод Android 8+, проверено
    на эмуляторе Android 9 и сверено с исходниками AOSP 12. Раньше здесь был
    только поиск "name=..." в 15 строках ВЫШЕ marker — в реальном dumpsys
    package такого нет, и служба не находилась ни у одного приложения
    (жалоба 2026-09-23, Haval Jolion 2026: Simple Control и оригинальный
    Floating Dock — "Служба спецвозможностей не найдена в dumpsys", хотя
    Simple Control её объявляет). Старый разбор оставлен запасным на случай
    нестандартного формата прошивки. Если не нашли ни так, ни так — просто
    не включаем эту часть (остальные разрешения всё равно выдаются, а
    вызывающие честно логируют, что именно не получилось найти)."""
    lines = dumpsys_output.splitlines()
    for line in lines:
        if marker not in line:
            continue
        for m in _SHORT_COMPONENT_RE.finditer(line):
            if m.group(1) == package:
                return f"{package}/{_full_class_name(package, m.group(2))}"
    for i, line in enumerate(lines):
        if marker not in line:
            continue
        for back in reversed(lines[max(0, i - 15):i]):
            m = _COMPONENT_NAME_RE.search(back.strip())
            if m:
                return f"{package}/{_full_class_name(package, m.group(1))}"
    return None


def _service_declared(dumpsys_output: str, marker: str) -> bool:
    """Объявляет ли приложение такую службу: у службы в dumpsys package строка вида «… filter …
    permission android.permission.BIND_…» (у старых прошивок — «permission=…»). Строка из «requested
    permissions» — не служба."""
    return re.search(rf"\bpermission[\s=]+android\.permission\.{marker}\b", dumpsys_output) is not None


def _enable_accessibility_service(ctx, package: str, dumpsys_output: str) -> None:
    component = _find_service_component(package, dumpsys_output, "BIND_ACCESSIBILITY_SERVICE")
    if not component:
        # У большинства приложений такой службы нет вовсе — это не ошибка, и в лог это не пишется: раньше
        # «Служба … не найдена в dumpsys» шла у каждого приложения дважды и выглядела как сбой (лог #799).
        # Предупреждаем, только если служба объявлена, а определить её не удалось.
        if _service_declared(dumpsys_output, "BIND_ACCESSIBILITY_SERVICE"):
            ctx.log(f"Внимание: у {package} есть служба спецвозможностей, но определить её не удалось — "
                    "включите её вручную (Настройки → Спецвозможности).")
        return
    current = (ctx.shell("settings get secure enabled_accessibility_services", check=False).stdout or "").strip()
    existing = list(dict.fromkeys(c for c in current.split(":") if c)) if current and current != "null" else []
    if component not in existing:
        existing.append(component)
        ctx.shell(f"settings put secure enabled_accessibility_services {':'.join(existing)}", check=False)
    ctx.shell("settings put secure accessibility_enabled 1", check=False)
    ctx.log(f"Служба специальных возможностей включена: {component}")


def _enable_notification_listener(ctx, package: str, dumpsys_output: str) -> None:
    """Доступ к уведомлениям (NotificationListenerService) — тот же
    принцип, что и спецвозможности выше: обычно даётся только через экран
    настроек, тут выставляем settings secure напрямую. cmd notification
    allow_listener — более новый и надёжный путь (Android 11+), settings
    put secure enabled_notification_listeners ниже — для более старых
    прошивок, где этой команды ещё нет. См. также ACCESS_RESTRICTED_SETTINGS
    в _EXTRA_APPOPS — без него на Android 13+ ни то, ни другое не
    применяется для приложений, поставленных не через "доверенный" магазин."""
    component = _find_service_component(package, dumpsys_output, "BIND_NOTIFICATION_LISTENER_SERVICE")
    if not component:
        # См. _enable_accessibility_service: службы нет — молчим, есть, но не разобрали — предупреждаем.
        if _service_declared(dumpsys_output, "BIND_NOTIFICATION_LISTENER_SERVICE"):
            ctx.log(f"Внимание: у {package} есть служба доступа к уведомлениям, но определить её не удалось — "
                    "включите доступ вручную (Настройки → Уведомления → Доступ к уведомлениям).")
        return
    current = (ctx.shell("settings get secure enabled_notification_listeners", check=False).stdout or "").strip()
    existing = [c for c in current.split(":") if c] if current and current != "null" else []
    if component not in existing:
        existing.append(component)
        ctx.shell(f"settings put secure enabled_notification_listeners {':'.join(existing)}", check=False)
    ctx.shell(f"cmd notification allow_listener {component}", check=False)
    ctx.log(f"Доступ к уведомлениям включён: {component}")


def _many(package) -> "list | None":
    """Несколько приложений сразу: окно с галочками (интерфейс с 09.11.2026 — бандлы 1.1.21–1.1.23; владелец: «можно
    такой же список сделать и для кнопок выдать права, вкл откл приложения») отвечает JSON-списком вместо одного имени
    пакета. None — одно приложение, как раньше."""
    text = str(package or "").strip()
    if not text.startswith("["):
        return None
    try:
        items = json.loads(text)
    except ValueError:
        return None
    return [p for p in items if isinstance(p, str) and _PACKAGE_NAME_RE.fullmatch(p)] if isinstance(items, list) else None


def _for_each(ctx, packages: list, action) -> None:
    for number, one in enumerate(packages, 1):
        ctx.log(f"— {number} из {len(packages)}: {one}")
        action(ctx, one)
    ctx.log(f"Все выбранные приложения ({len(packages)}) обработаны — итог по каждому выше.")


def grant_all_permissions(ctx, package: str) -> None:
    """Выдаёт приложению все разрешения, которые оно запрашивает в
    манифесте (обычные runtime + WRITE_SECURE_SETTINGS), плюс "спецдоступы"
    через AppOps (показ поверх других окон, изменение системных настроек,
    статистика использования, доступ ко всем файлам, установка APK без
    диалога, активация VPN без диалога, снятие ограничения Android 13+ на
    включение спецвозможностей/уведомлений для не-"доверенных" приложений)
    и, если удалось найти, включает его службу специальных возможностей и
    доступ к уведомлениям — то, что на большинстве магнитол нельзя сделать
    штатным экраном настроек. Плюс освобождает приложение от ограничений
    энергосбережения (Doze/App Standby) — иначе Android рано или поздно
    убивает его в фоне, частая жалоба именно на магнитолах."""
    many = _many(package)
    if many is not None:
        _for_each(ctx, many, grant_all_permissions)
        return
    ctx.log(f"Выдаю разрешения: {package}")
    dumpsys_output = ctx.shell(f"dumpsys package {package}", check=False).stdout or ""
    requested = _parse_requested_permissions(dumpsys_output)
    if not requested:
        requested = list(_COMMON_DANGEROUS_PERMISSIONS)
    to_grant = [perm for perm in requested if perm not in _APPOPS]  # _APPOPS выдаются ниже через appops

    # Ход по шагам — в кольцо окна установки («Разрешение N из M»): у крупных приложений тут десятки команд,
    # и без хода окно выглядело зависшим (владелец, 2026-09-28). ctx.permission_progress есть у программы
    # 1.0.47+; у старых его нет — выдаём как раньше, без хода.
    report = getattr(ctx, "permission_progress", None)
    # dumpsys; pm grant; appops (+ --uid для MANAGE_EXTERNAL_STORAGE); доп. appops; WRITE_SECURE_SETTINGS, Doze,
    # спецвозможности, уведомления — ровно столько вызовов step() ниже.
    steps_total = (1 + len(to_grant) + len(_APPOPS) + list(_APPOPS.values()).count(_MANAGE_EXTERNAL_STORAGE_OP)
                   + len(_EXTRA_APPOPS) + 4)
    steps_done = 0

    def step():
        nonlocal steps_done
        steps_done += 1
        if report is not None:
            report(steps_done, steps_total)

    step()  # dumpsys

    # pm grant молча ничего не делает для разрешения, которое приложение не
    # запрашивало (обычное дело для запасного списка _COMMON_DANGEROUS_
    # PERMISSIONS) — код возврата это честно отражает, поэтому здесь (в
    # отличие от остальных вызовов ниже) стоит посчитать реальный итог, а
    # не просто отрапортовать "выдано" вслепую.
    granted = failed = 0
    for perm in to_grant:
        result = ctx.shell(f"pm grant {package} {perm}", check=False)
        if result.returncode == 0:
            granted += 1
        else:
            failed += 1
        step()

    for op in _APPOPS.values():
        ctx.shell(f"appops set {package} {op} allow", check=False)
        step()
        if op == _MANAGE_EXTERNAL_STORAGE_OP:
            ctx.shell(f"appops set --uid {package} {op} allow", check=False)
            step()
    for op in _EXTRA_APPOPS:
        ctx.shell(f"appops set {package} {op} allow", check=False)
        step()
    ctx.shell(f"pm grant {package} {_WRITE_SECURE_SETTINGS}", check=False)
    step()
    ctx.shell(f"dumpsys deviceidle whitelist +{package}", check=False)
    step()

    _enable_accessibility_service(ctx, package, dumpsys_output)
    step()
    _enable_notification_listener(ctx, package, dumpsys_output)
    step()
    if failed:
        # "Внимание" в начале — сознательно (см. app/web/frontend/js/
        # log_format.js: classifyLogLevel), чтобы эта строка красилась как
        # предупреждение, а не как обычный успех — частичная выдача не
        # обязательно проблема (запасной список permissions включает и то,
        # что приложение не запрашивало), но стоит внимания технику.
        ctx.log(f"Внимание: разрешения выданы частично — {granted} из {granted + failed} "
                f"(остальные приложению не нужны или недоступны на этой прошивке).")
    else:
        ctx.log(f"Все разрешения выданы ({granted}).")


def set_mock_location_app(ctx, package: str) -> None:
    """Назначает приложение "приложением для фиктивных местоположений"
    (имитация GPS, как в Настройки → Для разработчиков → Выбор приложения
    для фиктивных местоположений) и включает саму возможность. appops —
    актуальный механизм (Android 6+); settings put secure mock_location —
    для более старых прошивок, где appops эту операцию не знает."""
    ctx.log(f"Приложение для фиктивных местоположений: {package}")
    ctx.shell(f"appops set {package} android:mock_location allow", check=False)
    ctx.shell("settings put secure mock_location 1", check=False)
    ctx.log("Готово.")


_RESUMED_COMPONENT_RE = re.compile(r"u\d+ (\S+/\S+)")
_DISPLAY_HEADER_RE = re.compile(r"Display #(\d+)")


def _shell_text(ctx, command: str) -> str:
    result = ctx.shell(command, check=False)
    return ((result.stdout or "") + (result.stderr or "")).strip()


def _on_screen(ctx, package: str) -> tuple[int | None, list[str]] | None:
    """Что сейчас на экранах магнитолы: (номер экрана с нашим приложением или None, приложения на основном экране).
    None — магнитола не ответила (нечего проверять). «Display #N» — заголовок экрана, строки mResumedActivity
    (Android 9) / ResumedActivity (10+) — приложение на нём; topResumedActivity не берём — он печатается после
    всех экранов и приписался бы последнему."""
    out = _shell_text(ctx, "dumpsys activity activities | grep -E 'Display #|ResumedActivity'")
    if not out:
        return None
    display, ours, main = 0, None, []
    for line in out.splitlines():
        header = _DISPLAY_HEADER_RE.search(line)
        if header:
            display = int(header.group(1))
            continue
        if "ResumedActivity" not in line or "topResumedActivity" in line:
            continue
        found = _RESUMED_COMPONENT_RE.search(line)
        if not found:
            continue
        component = found.group(1)
        if display == 0 and component not in main:
            main.append(component)
        if ours is None and component.startswith(package + "/"):
            ours = display
    return ours, main


def launch_main_activity(ctx, package: str) -> None:
    """Запускает главную activity приложения (как тап по иконке в лаунчере) —
    "monkey -p ... -c android.intent.category.LAUNCHER 1": сам находит launcher-activity. Раньше здесь всегда
    писалось «Готово.», что бы ни ответила магнитола: у техника на Geely Preface приложения «не запускались»,
    а в журнале — «Готово.» по десять раз (лог #1348: GInputBridge четыре раза подряд; у MicroG значка для
    запуска нет вовсе). Теперь: нет значка — так и пишем; monkey не сработал — запускаем activity напрямую
    (am start); через полторы секунды смотрим, есть ли приложение на экране, и если нет — что там вместо него."""
    ctx.log(f"Запускаю приложение: {package}")
    monkey = _shell_text(ctx, f"monkey -p {package} -c android.intent.category.LAUNCHER 1")
    if "No activities found" in monkey:
        ctx.log("Не удалось запустить: у приложения нет значка для запуска — оно работает в фоне "
                "или открывается из другого приложения.")
        return
    if "Events injected: 1" not in monkey:
        resolved = _shell_text(ctx, "cmd package resolve-activity --brief -a android.intent.action.MAIN "
                                    f"-c android.intent.category.LAUNCHER {package}")
        component = next((line.strip() for line in reversed(resolved.splitlines())
                          if "/" in line and " " not in line.strip()
                          and "ResolverActivity" not in line), None)
        if not component:
            # На части прошивок (Tenet T4 / chery_t19fl3, разбор ИИ 24.11) resolve-activity отдаёт
            # android/com.android.internal.app.ResolverActivity или пусто (например, у NS нет LAUNCHER) —
            # ищем реальную activity самого пакета через query-activities.
            for extra_cat in ("-c android.intent.category.LAUNCHER ", ""):
                queried = _shell_text(ctx, f"cmd package query-activities --brief -a android.intent.action.MAIN {extra_cat}{package}")
                component = next((line.strip() for line in queried.splitlines()
                                  if line.strip().startswith(package + "/") and " " not in line.strip()), None)
                if component:
                    break
        if not component and "No activity found" in resolved:
            # Monji (лог №5218): monkey отвечает лишь «bash arg: …», а «No activities found» туда не попадает.
            ctx.log("Не удалось запустить: у приложения нет значка для запуска — оно работает в фоне "
                    "или открывается из другого приложения.")
            return
        if not component:
            answer = (monkey.splitlines() or ["магнитола не ответила"])[-1][:200]
            ctx.log(f"Не удалось запустить: {answer}")
            return
        # В кавычках: «$» во вложенном классе activity (YouTube/ReVanced: …honeycomb.Shell$HomeActivity) shell
        # магнитолы съедал как переменную — «Activity class {…Shell} does not exist» (лог №12569).
        started = _shell_text(ctx, f"am start -n '{component}'")
        if "Error" in started:
            ctx.log(f"Не удалось запустить: {started.splitlines()[-1][:200]}")
            return
    ctx.sleep(1.5)
    screen = _on_screen(ctx, package)
    if screen is None or screen[0] == 0:
        ctx.log("Готово.")
    elif screen[0] is not None:
        ctx.log(f"Готово: приложение открылось на дополнительном экране магнитолы (экран {screen[0]}), "
                "а не на основном.")
    else:
        now = f" (на экране: {', '.join(screen[1][:2])})" if screen[1] else ""
        ctx.log(f"Команда запуска прошла, но через полторы секунды приложения на экране нет{now}. Если оно не "
                "открылось — его закрывает прошивка магнитолы или у него нет окна.")


def _is_system_package(ctx, package: str) -> "bool | None":
    """Штатное (системное) приложение магнитолы. Владелец, 2026-09-26: удалять и отключать их через
    программу нельзя — в списке выбора их больше нет (list_installed_packages без third_party_only=False),
    а это — на случай ручного ввода имени («Ввести вручную...») и старых моделей. Раньше техники так
    отключили сам «android» (лог #1013 — pm ответил «new state: disabled-user»).
    None — не узнать: магнитола не отдала список штатных (пустым он не бывает, см. _pm_packages), и в списке
    сторонних приложения тоже нет. Раньше пустой ответ значил «не штатное» — и введённое вручную штатное
    приложение удалилось бы."""
    system = _pm_packages(ctx, "-s")
    if not system:
        return False if package in _pm_packages(ctx, "-3") else None
    if package not in system:
        return False
    return package not in _system_apps_by_us(ctx)


_STOCK_UNKNOWN = ("магнитола не отдала список штатных приложений, а без него программа не трогает приложение — "
                  "вдруг оно штатное. Подождите несколько секунд и повторите.")


def _adb_output(ctx, *args) -> str:
    result = ctx.adb(*args, check=False, timeout=60)
    return " ".join(((result.stdout or "") + " " + (result.stderr or "")).split())


def _remove_system_app(ctx, package: str) -> None:
    """Удаляет приложение, поставленное программой в /system/app: pm uninstall системное не удаляет — нужны
    root и запись в системный раздел, как при установке. Android забудет приложение после перезагрузки."""
    root = _adb_output(ctx, "root")
    if "cannot run as root" in root.lower():
        ctx.log(f"Не удалось удалить: магнитола не дала права root ({root}).")
        return
    ctx.wait_for_device(timeout=60)
    remount = _adb_output(ctx, "remount")
    if "remount succeeded" not in remount.lower():
        ctx.log(f"Не удалось удалить: системный раздел не открылся на запись (adb remount: {remount or 'нет ответа'}).")
        return
    ctx.shell(f"rm -rf /system/app/{package}", check=False)
    if "LEFT" in (ctx.shell(f"[ -e /system/app/{package} ] && echo LEFT", check=False).stdout or ""):
        ctx.log("Не удалось удалить: файлы приложения остались в /system/app.")
        return
    ctx.log("Готово: приложение удалено из системной папки — оно исчезнет с магнитолы после перезагрузки.")


# Свой dex-хелпер удаления (helpers/uninstall_helper: PackageInstaller от имени shell, как pm) — для магнитол, где
# закрыт pm uninstall. В именах файла и класса НЕТ слова «uninstall»: эти прошивки (Geely OneOS/Monji, VOLGA/N155,
# Jetour T2) отклоняют ЛЮБУЮ shell-команду с ним. Хелпер программы (uninstall_helper.dex, класс MagicSqdUninstaller)
# поэтому за 21 попытку в 1.0.51–1.1.1 не сработал ни разу — отклонялись даже chmod и rm его файла (лог №4649), а те же
# команды с dex_shell_helper.dex проходят. Файл приходит с каталогом в cars/_shared рядом с этим модулем.
_PKG_HELPER_DEX = "msqd_pkg_helper.dex"
_PKG_HELPER_REMOTE = "/data/local/tmp/" + _PKG_HELPER_DEX
_PKG_HELPER_CLASS = "MagicSqdPkgHelper"
_PACKAGE_NAME_RE = re.compile(r"[A-Za-z0-9_.]+")


def _remove_with_helper(ctx, package: str, refusal: list | None = None):
    """Удалить своим dex-хелпером. True — удалено, False — не вышло (причина в журнале), None — хелпера нет (файл ещё не
    скачан или у программы нет ctx.adb) — тогда прежний путь."""
    from pathlib import Path
    shared = getattr(ctx, "shared_dir", None)
    local = (Path(shared) if shared else Path(__file__).resolve().parent) / _PKG_HELPER_DEX
    if not local.is_file() or not callable(getattr(ctx, "adb", None)) or not _PACKAGE_NAME_RE.fullmatch(package or ""):
        return None
    ctx.log("Магнитола не пускает pm uninstall — удаляю через dex-хелпер...")
    try:
        pushed = ctx.adb("push", str(local), _PKG_HELPER_REMOTE, check=False, timeout=60)
    except Exception as exc:  # noqa: BLE001 — на телефоне сбой заливки — AdbError
        ctx.log(f"dex-хелпер не удалил: не записался на магнитолу ({exc})")
        return False
    if getattr(pushed, "returncode", 0) not in (0, None):
        ctx.log("dex-хелпер не удалил: не записался на магнитолу (" + (_answer_text(pushed) or "adb push не сработал") + ")")
        return False
    ctx.shell(f"chmod 644 {_PKG_HELPER_REMOTE}", check=False)
    # Changan CS75 Plus S311_G1 (ПК 1.1.25, №17166): хелпер молчал 90 с — исключение таймаута уходило наверх, этап падал
    # «Ошибка установки: Команда не ответила за 90 сек». Не ответил — значит не удалил: дальше, как при отказе.
    result = _shell_or_timeout(
        ctx, f"CLASSPATH={_PKG_HELPER_REMOTE} app_process /data/local/tmp {_PKG_HELPER_CLASS} {package}", 90)
    ctx.shell(f"rm -f {_PKG_HELPER_REMOTE}", check=False)
    if result is None:
        ctx.log("dex-хелпер не удалил: магнитола не ответила за 90 с")
        return False
    text = _answer_text(result)
    if "success" in text.lower() and "failure" not in text.lower():
        return True
    ctx.log(f"dex-хелпер не удалил: {text or 'хелпер не ответил'}")
    if refusal is not None and text:
        refusal.append(text)
    return False


# Ответ прошивки «это приложение удалять нельзя»: Changan UNI-V (№9335, 24.10.2026) — «Failure [-7: ru.yandex.music is
# auth app, not allow delete!]» (её «авторизованные» Яндекс Музыка и Навигатор; pm uninstall на них молчит), и штатные
# запреты Android (администратор устройства, владелец, ограничения пользователя).
_PROTECTED_RE = re.compile(r"not allow delete|auth app|DELETE_FAILED_(?:DEVICE_POLICY_MANAGER|OWNER_BLOCKED|USER_RESTRICTED)",
                           re.IGNORECASE)
_PROTECTED_TEXT = ("прошивка магнитолы запрещает удалять это приложение (оно у неё в списке защищённых). Удалить его "
                   "можно только штатно на самой магнитоле, если она это позволяет.")


def _remove_by_helper(ctx, package: str, refusal: list | None = None) -> bool:
    """Удалить без pm: свой dex-хелпер (_remove_with_helper); нет его — хелпер программы (InstallContext.
    uninstall_via_helper, с 1.0.51; до 1.1.2 — с именем со словом «uninstall», на закрытых прошивках не срабатывал).
    refusal — сюда попадает ответ хелпера, если он отказал (по нему — «прошивка запрещает», а не «не ответила»)."""
    removed = _remove_with_helper(ctx, package, refusal)
    if removed is None:
        via_helper = getattr(ctx, "uninstall_via_helper", None)
        removed = via_helper is not None and via_helper(package)
    return bool(removed)


def _answer_text(result) -> str:
    return " ".join(((getattr(result, "stdout", "") or "") + " " + (getattr(result, "stderr", "") or "")).split())


# Changan CS75 Plus (S311_MCA_GULF, ПК 1.1.9, логи №7872, №8289, №8290 — две магнитолы): pm uninstall simple_control
# молчал 120 с без запроса пароля, приложение оставалось. Перед удалением служба спецвозможностей выключается и
# приложение останавливается (безвредно), но №8722 (24.10) показал: pm uninstall там молчит и у обычных приложений —
# дело не в службе. Поэтому ждём меньше, не дождавшись — проверяем по магнитоле, удалено ли, и пробуем свой dex-хелпер
# (PackageInstaller от имени shell, без pm); не вышло — говорим, что удалить штатно.
_UNINSTALL_TIMEOUT = 60
_PRESENCE_TIMEOUT = 30
_PRESENT_MARK = "msqd_pkg_present"
_GONE_MARK = "msqd_pkg_gone"


def _release_before_uninstall(ctx, package: str) -> None:
    current = (ctx.shell("settings get secure enabled_accessibility_services", check=False).stdout or "").strip()
    existing = [c for c in current.split(":") if c] if current and current != "null" else []
    # Changan UNI-S (№18415/18416/18693, 24.11.2026): в настройке копятся тысячи дублей системных служб
    # (до 2,3 МБ) — запись обратно без дедупликации превышает лимит ADB shell и падает с AdbError.
    left = list(dict.fromkeys(c for c in existing if c.split("/", 1)[0] != package))
    if any(c.split("/", 1)[0] == package for c in existing):
        ctx.log("Выключаю службу спецвозможностей приложения перед удалением...")
        ctx.shell("settings put secure enabled_accessibility_services " + (":".join(left) or "''"), check=False)
    ctx.shell(f"am force-stop {package}", check=False)


def _shell_or_timeout(ctx, command: str, timeout: int):
    """Ответ команды или None — не ответила за timeout. На ПК это AdbTimeoutError (класс не импортируем: файл приходит
    и в старые версии программы), на телефоне — пустой ответ без исключения."""
    try:
        return ctx.shell(command, check=False, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ != "AdbTimeoutError":
            raise
        return None


# Haval Dargo (GWM V3, Android 9; лог №9503, 25.10.2026): pm uninstall ответил «Success» на ru.krutskikh.wifi и
# ru.krutskikh.settings_access, а через несколько минут оба стояли на магнитоле (pm list packages -3 в разговоре
# ИИ-мастера; три Яндекс-приложения в том же запуске удалились по-настоящему). Поэтому «Готово.» после «Success» — только
# если приложения на магнитоле и правда нет (магнитола не ответила на проверку — как раньше, «Готово.»).
_SUCCESS_BUT_PRESENT_TEXT = ("магнитола ответила «Success», но приложение осталось на ней — прошивка не даёт удалить его "
                             "через ADB. Удалите штатно на самой магнитоле (Настройки → Приложения).")


def _is_installed(ctx, package: str) -> "bool | None":
    """Стоит ли приложение: True/False, None — магнитола не ответила. Без grep — его нет на части прошивок."""
    result = _shell_or_timeout(ctx, f'case "$(pm path {package})" in *package:*) echo {_PRESENT_MARK};; '
                                    f'*) echo {_GONE_MARK};; esac', _PRESENCE_TIMEOUT)
    text = _answer_text(result)
    if _PRESENT_MARK in text:
        return True
    return False if _GONE_MARK in text else None


def uninstall_app(ctx, package: str) -> None:
    """Удаляет стороннее приложение (pm uninstall) — в отличие от disable_app,
    СТИРАЕТ его с магнитолы полностью. Штатные удалять нельзя (см.
    _is_system_package). Раньше здесь безусловно писалось "Готово."
    независимо от того, что реально ответило устройство (лог #536: техник попробовал
    "pm uninstall android" — ядро системы, заведомо защищено от удаления —
    и всё равно увидел "Готово.", хотя pm команду отклонила). Настоящий
    результат смотрим в тексте, как выводит сама pm ("Success"/"Failure
    [...]") — тот же приём, что и install_context.py:_check_pm_install_result
    на десктопе."""
    ctx.log(f"Удаляю приложение: {package}")
    if package in _system_apps_by_us(ctx):
        _remove_system_app(ctx, package)
        return
    stock = _is_system_package(ctx, package)
    if stock is None:
        ctx.log(f"Не удалось удалить: {_STOCK_UNKNOWN}")
        return
    if stock:
        ctx.log("Не удалось удалить: это штатное приложение магнитолы — удалять его через программу нельзя.")
        return
    _release_before_uninstall(ctx, package)
    result = _shell_or_timeout(ctx, f"pm uninstall {package}", _UNINSTALL_TIMEOUT)
    text = ((result.stdout or "") + (result.stderr or "")).strip() if result is not None else ""
    if not text:
        # Не ответила (Changan, см. _UNINSTALL_TIMEOUT) или ответ потерялся — по самой магнитоле, удалено ли; нет — dex-хелпер.
        refusal = []
        if _is_installed(ctx, package) is False or _remove_by_helper(ctx, package, refusal):
            ctx.log("Готово.")
        elif refusal and _PROTECTED_RE.search(refusal[0]):
            ctx.log("Не удалось удалить: " + _PROTECTED_TEXT)
        else:
            ctx.log("Не удалось удалить: магнитола не ответила на удаление — удалите приложение штатно на самой "
                    "магнитоле (Настройки → Приложения).")
    elif "success" in text.lower() and "failure" not in text.lower():
        if _is_installed(ctx, package):
            ctx.log("Не удалось удалить: " + _SUCCESS_BUT_PRESENT_TEXT)
        else:
            ctx.log("Готово.")
    elif "error: closed" in text.lower():
        # Geely OneOS/Monji, VOLGA/N155, Jetour T2: pm закрыт прошивкой (логи #797, #962, №1746) — удаляем своим
        # dex-хелпером (_remove_by_helper); у старых версий нет и его — как раньше, владелец (2026-09-25): пусть
        # удаляют штатно на самой магнитоле.
        if _remove_by_helper(ctx, package):
            ctx.log("Готово.")
        else:
            ctx.log("Не удалось удалить: эта магнитола не даёт удалять приложения через программу — "
                    "удалите штатно на самой магнитоле (Настройки → Приложения).")
    else:
        ctx.log(f"Не удалось удалить: {text or 'устройство не ответило'}")


def remove_for_rollback(ctx, package: str) -> str:
    """«Откатить в сток» (ПК — app/rollback.py, Android — WebBridge.appsRollback, с 1.1.2): удалить то, что поставил
    этот же запуск этапа «Приложения» — без проверки «штатное ли» (ставили сами). Итог строкой: "removed" — удалено,
    "blocked" — прошивка не даёт удалять через ADB (техник удаляет штатно на самой магнитоле), "failed: <причина>" — не
    вышло. Итог в журнал пишет вызывающий; здесь — только ход (dex-хелпер)."""
    _release_before_uninstall(ctx, package)
    result = _shell_or_timeout(ctx, f"pm uninstall {package}", _UNINSTALL_TIMEOUT)
    text = _answer_text(result)
    if not text:  # как в uninstall_app
        refusal = []
        if _is_installed(ctx, package) is False or _remove_by_helper(ctx, package, refusal):
            return "removed"
        if refusal and _PROTECTED_RE.search(refusal[0]):
            return "blocked"
        return "failed: магнитола не ответила на удаление"
    if "success" in text.lower() and "failure" not in text.lower():
        return "blocked" if _is_installed(ctx, package) else "removed"  # см. _SUCCESS_BUT_PRESENT_TEXT
    if "error: closed" in text.lower():
        # pm закрыт прошивкой (Geely OneOS/Monji, VOLGA/N155, Jetour T2) — свой dex-хелпер, как у uninstall_app.
        return "removed" if _remove_by_helper(ctx, package) else "blocked"
    return "failed: " + (text or "устройство не ответило")


def _set_enabled_state(ctx, command: str, fail_verb: str) -> None:
    """Общая часть disable_app/enable_app. Об успехе pm сообщает строкой
    «Package <пакет> new state: disabled-user|enabled»; раньше здесь, как и в
    uninstall_app до лога #536, безусловно писалось «Готово.» — даже когда
    устройство отказало (системный пакет, SecurityException, опечатка в
    имени пакета)."""
    result = ctx.shell(command, check=False)
    text = ((result.stdout or "") + (result.stderr or "")).strip()
    if "new state" in text.lower():
        ctx.log("Готово.")
    else:
        ctx.log(f"Не удалось {fail_verb}: {text or 'устройство не ответило'}")


def disable_app(ctx, package: str) -> None:
    """Отключает стороннее приложение (--user 0 — на всех наблюдавшихся
    магнитолах единственный профиль, id 0). Штатные отключать нельзя (см.
    _is_system_package). Не путать с pm uninstall — приложение остаётся
    установленным, просто не запускается и пропадает из лаунчера, обратимо
    через enable_app ниже."""
    many = _many(package)
    if many is not None:
        _for_each(ctx, many, disable_app)
        return
    ctx.log(f"Отключаю приложение: {package}")
    stock = _is_system_package(ctx, package)
    if stock is None:
        ctx.log(f"Не удалось отключить: {_STOCK_UNKNOWN}")
        return
    if stock:
        ctx.log("Не удалось отключить: это штатное приложение магнитолы — отключать его через программу нельзя.")
        return
    _set_enabled_state(ctx, f"pm disable-user --user 0 {package}", "отключить")


def enable_app(ctx, package: str) -> None:
    """Обратное disable_app — включает ранее отключённое приложение."""
    many = _many(package)
    if many is not None:
        _for_each(ctx, many, enable_app)
        return
    ctx.log(f"Включаю приложение: {package}")
    _set_enabled_state(ctx, f"pm enable {package}", "включить")


def optimize_for_motion(ctx, package: str) -> None:
    """«Работа в движении» (владелец, 2026-09-30: на Haval Dargo 2026 не работает видео в движении). Помечает окна
    приложения distractionOptimized=true и ставит его заново — служба машины пускает в движении только помеченные
    окна. Вся работа (снять APK, пометить, переподписать, поставить) — на стороне программы (InstallContext.
    optimize_for_motion на ПК, AdbPermissions.motionOptimize на Android): формат APK и переподпись у каждой
    платформы свои. У старых версий программы метода нет — тогда честно об этом говорим (как uninstall_via_helper)."""
    run = getattr(ctx, "optimize_for_motion", None)
    if run is None:
        ctx.log("Не удалось: эта версия программы не умеет включать работу в движении — обновите программу.")
        return
    _fetch_motion_cert(ctx)
    run(package)


def _fetch_motion_cert(ctx) -> None:
    """ПК 1.0.53 не скачивал ключ подписи cars/_shared/motion_cert (подпапки _shared качались только перед usb-этапом)
    и сразу писал «нет ключа подписи» (лог №1985) — докачиваем ключ здесь. С 1.0.54 программа делает это сама.
    Android эту функцию не вызывает: кнопка там встроена в программу."""
    shared = getattr(ctx, "shared_dir", None)
    if shared is None:
        return
    cert = shared / "motion_cert"
    if (cert / "private.pk8").is_file() and (cert / "certificate.crt").is_file():
        return
    try:
        from app.content_sync import sync_shared_folder
        sync_shared_folder(shared.parent.parent, "motion_cert", log=ctx.log)
    except Exception:  # noqa: BLE001 — не мешаем самой кнопке: без ключа она честно скажет, что его нет
        pass
