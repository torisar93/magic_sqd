"""Понятное окно вместо трассировки, когда программа не запускается из-за повреждённой установки. Скриншот техника
(Honor на Windows 11, 30.09): после автообновления — «Unhandled exception in script … Cannot find win-arm64» и
трассировка; техник удалил программу и поставил начисто, потеряв модели и настройки, хотя хватило бы запустить
установщик поверх. Отдельный модуль без pywebview — чтобы его проверяли тесты (tests/test_startup_errors.py)."""
from __future__ import annotations

REINSTALL_HINT = ("Скачайте установщик с сайта magicsqd.ru и запустите его — удалять программу не нужно: "
                  "модели, приложения и настройки сохранятся.")


def _exception_chain(exc: BaseException):
    seen = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def is_winforms_clr_error(exc: BaseException) -> bool:
    """True, если pywebview на Windows не смог инициализировать .NET / pythonnet / WinForms
    (например RuntimeError: Failed to resolve Python.Runtime.Loader.Initialize из clr_loader/netfx.py —
    отсутствует/сломан .NET Framework 4.8, заблокирован Python.Runtime.dll политикой Zone.Identifier или
    антивирусом). Для такого сбоя работает резервный Qt-движок, который вообще не зависит от .NET."""
    for item in _exception_chain(exc):
        name = type(item).__name__
        text = str(item)
        low = text.lower()
        if isinstance(item, RuntimeError) and ("python.runtime" in low or "clr_loader" in low or "netfx" in low):
            return True
        if name == "WebViewException" and any(k in low for k in ("pythonnet", "winforms", "clr", "python.runtime")):
            return True
    return False


def broken_install_message(exc: BaseException) -> str | None:
    """Текст для техника, если запуск упал на недостающем файле самой программы или сбое .NET/pythonnet;
    иначе None (прежнее окно). FileNotFoundError — pywebview не нашёл свои файлы (webview/util.py:
    interop_dll_path, «Cannot find win-arm64»); ImportError — нет модуля программы; RuntimeError /
    WebViewException с pythonnet — .NET не смог загрузить Python.Runtime.dll."""
    if is_winforms_clr_error(exc):
        return (
            "Не удалось запустить графический движок Windows (.NET / WebView2).\n\n"
            "Обычно это бывает, если на компьютере не установлен .NET Framework 4.8, антивирус или Windows "
            "заблокировали Python.Runtime.dll, либо прервалось обновление.\n\n"
            "Попробуйте:\n"
            "1) Запустить программу с резервным движком (magic_sqd.exe --qt-fallback), или\n"
            "2) Установить Microsoft .NET Framework 4.8 и запустить установщик Magic SQD поверх "
            "(модели, приложения и настройки сохранятся).\n\n"
            f"Подробности: {exc}"
        )
    broken = isinstance(exc, (FileNotFoundError, ImportError))
    if not broken:
        return None
    return ("Файлы программы повреждены — скорее всего, прервалось обновление.\n\n"
            f"{REINSTALL_HINT}\n\nПодробности: {exc}")
