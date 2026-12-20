"""Переподпись APK своим сертификатом (см. app/install_context.py:
InstallContext._maybe_resign) — нужна для платформ, где ГУ проверяет
устанавливаемый APK по конкретному сертификату (совпадение по serial
number, а не по реальной криптографической цепочке доверия — так
устроена проверка на прошивках Changan WutongOS, см. research/Changan/
notes.md) и НЕ пускает "adb install" произвольного APK без такой подписи.

Технически — обычная переподпись через официальный apksigner (схемы
v1+v2+v3 разом, как по умолчанию делает сам инструмент) — тот же самый
Google-инструмент, каким пользуется сторонний платный сервис
(ChanganInstall), а не своя реализация формата APK Signing Block (v2/v3
имеют небанальный бинарный формат — рисковать собственной реализацией
без возможности проверить результат на живой магнитоле не стали).
apksigner.jar сам по себе from Android SDK build-tools, требует только
JRE — вместо полноценного JDK/JRE с установщиком в комплект вшит
минимальный рантайм, собранный через jlink (только java.base+java.logging,
модули, которые реально использует apksigner.jar — см. tools/jre_minimal/,
~31МБ вместо сотен)."""
from __future__ import annotations
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import client_config
from .adb_utils import CREATE_NO_WINDOW
from .platform_paths import bundled_tools_root

DEFAULT_RESIGN_TIMEOUT = 180


class ApkSignError(RuntimeError):
    pass


def find_java_path(base_dir: Path) -> Path | None:
    """Путь к java(.exe) внутри вшитого минимального JRE (см. tools/
    jre_minimal/ на Windows, tools_mac/jre_minimal/ на macOS — см.
    tools_mac/README.txt, та же команда jlink) — None, если почему-то
    отсутствует (старая установка до появления этой функции, или ручной
    запуск из исходников без tools/)."""
    if sys.platform == "win32":
        candidate = base_dir / "tools" / "jre_minimal" / "bin" / "java.exe"
    else:
        candidate = bundled_tools_root(base_dir) / "tools_mac" / "jre_minimal" / "bin" / "java"
    return candidate if candidate.exists() else None


def find_apksigner_jar(base_dir: Path) -> Path | None:
    if sys.platform == "win32":
        candidate = base_dir / "tools" / "apksigner.jar"
    else:
        candidate = bundled_tools_root(base_dir) / "tools_mac" / "apksigner.jar"
    return candidate if candidate.exists() else None


def resign_cert_dir_for_model(model_dir: Path) -> Path | None:
    """cars/<Марка>/<Модель>/files/resign_cert/{private.pk8,certificate.crt}
    — если оба файла на месте, apps-этап автоматически переподписывает
    каждый устанавливаемый APK этим сертификатом ПЕРЕД установкой (см.
    install_context.py: InstallContext._maybe_resign). Никакого отдельного
    поля в редакторе не заводили — конкретной модели либо нужен свой
    сертификат (тогда просто кладут оба файла в её files/), либо нет."""
    d = model_dir / "files" / "resign_cert"
    if (d / "private.pk8").is_file() and (d / "certificate.crt").is_file():
        return d
    return None


def _cmdline_safe(path: Path) -> bool:
    """Дойдёт ли путь до java.exe без порчи. На Windows java получает аргументы командной строки в кодировке ANSI
    (cp1251 и т.п.): символ вне неё становится «?», и apksigner падает с «IOException: Invalid file path»
    (лог №26857, ПК 1.1.31: «FrҽeZσna MOD v3.0.75.apk»). Кириллица в cp1251 есть — с ней всё в порядке."""
    if sys.platform != "win32":
        return True
    try:
        str(path).encode("mbcs")
    except UnicodeEncodeError:
        return False
    return True


def _short_path(path: Path) -> Path:
    """Короткое имя 8.3 (только ASCII) — если на диске они включены; иначе путь как есть."""
    if sys.platform != "win32":
        return path
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf)):
            return Path(buf.value)
    except Exception:
        pass
    return path


def _ascii_staging_dir() -> Path:
    staging = Path(tempfile.mkdtemp(prefix="msqd_sign_"))
    return staging if _cmdline_safe(staging) else _short_path(staging)


def resign_apk(base_dir: Path, apk_path: Path, cert_dir: Path, out_path: Path,
                timeout: int | None = None) -> None:
    """См. _resign_apk. Если хоть один путь не передать java.exe без порчи (символы вне кодовой страницы Windows
    в имени APK или папке), подписывает копии во временной папке с ASCII-именами и переносит результат на место."""
    private_key = cert_dir / "private.pk8"
    certificate = cert_dir / "certificate.crt"
    if all(_cmdline_safe(p) for p in (apk_path, private_key, certificate, out_path)):
        _resign_apk(base_dir, apk_path, cert_dir, out_path, timeout, display_name=apk_path.name)
        return
    staging = _ascii_staging_dir()
    try:
        staged_cert = staging / "cert"
        staged_cert.mkdir()
        shutil.copyfile(private_key, staged_cert / "private.pk8")
        shutil.copyfile(certificate, staged_cert / "certificate.crt")
        staged_apk = staging / "in.apk"
        shutil.copyfile(apk_path, staged_apk)
        staged_out = staging / "out.apk"
        _resign_apk(base_dir, staged_apk, staged_cert, staged_out, timeout, display_name=apk_path.name)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staged_out), str(out_path))
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _resign_apk(base_dir: Path, apk_path: Path, cert_dir: Path, out_path: Path,
                timeout: int | None = None, display_name: str | None = None) -> None:
    """Переподписывает apk_path сертификатом из cert_dir (private.pk8 —
    PKCS#8 DER, certificate.crt — X.509 PEM), результат — out_path.
    Бросает ApkSignError с понятным текстом, если JRE/apksigner.jar не
    найдены или сам apksigner вернул ошибку (например файл — не валидный
    zip/APK). Таймаут берётся из client.json (settings.apksigner_timeout_sec,
    по умолчанию 180 с — 60 с не хватало на медленных ПК для крупных APK,
    логи №19185, №19201)."""
    java_path = find_java_path(base_dir)
    if java_path is None:
        raise ApkSignError("Не найден встроенный JRE (tools/jre_minimal) — "
                            "переустановите программу или соберите заново.")
    apksigner_jar = find_apksigner_jar(base_dir)
    if apksigner_jar is None:
        raise ApkSignError("Не найден tools/apksigner.jar — переустановите программу.")
    if not _cmdline_safe(apksigner_jar):  # папка программы в профиле с именем вне кодовой страницы
        apksigner_jar = _short_path(apksigner_jar)

    name = display_name or apk_path.name
    effective_timeout = max(30, int(timeout if timeout is not None
                                    else client_config.setting("apksigner_timeout_sec", DEFAULT_RESIGN_TIMEOUT)))
    private_key = cert_dir / "private.pk8"
    certificate = cert_dir / "certificate.crt"

    try:
        result = subprocess.run(
            [str(java_path), "-jar", str(apksigner_jar), "sign",
             "--key", str(private_key), "--cert", str(certificate),
             "--out", str(out_path), str(apk_path)],
            capture_output=True, text=True, timeout=effective_timeout, creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise ApkSignError(
            f"apksigner не успел переподписать {name} за {effective_timeout} с — повторите установку."
        ) from exc
    if result.returncode != 0 or not out_path.is_file():
        detail = (result.stdout + result.stderr).strip() or f"код возврата {result.returncode}"
        raise ApkSignError(f"apksigner не смог переподписать {name}: {detail}")
