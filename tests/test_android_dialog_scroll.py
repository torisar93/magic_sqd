"""В WebView без dvh длинный список APK растягивал окно за край экрана."""
import re
from pathlib import Path


CSS = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/css"


def test_android_viewport_defaults_to_vh_before_enabling_dvh():
    css = (CSS / "style.css").read_text(encoding="utf-8")
    # Неизвестные единицы внутри CSS-переменной допустимы, нужен @supports на height.
    assert re.search(
        r":root\s*\{\s*--viewport-height:\s*100vh;\s*\}\s*"
        r"@supports\s*\(height:\s*100dvh\)\s*\{\s*:root\s*\{\s*--viewport-height:\s*100dvh;",
        css,
    )


def test_apk_dialog_limits_height_on_both_phone_and_tablet():
    css = (CSS / "ui07.css").read_text(encoding="utf-8")
    rules = re.findall(r"dialog\.apps-picker-dialog\s*\{([^}]+)\}", css)
    assert len(rules) >= 2
    for rule in rules:
        assert re.search(r"(?:^|;)\s*height:[^;]*var\(--viewport-height\)", rule)
    assert re.search(r"\.apps-picker-body\s*\{[^}]*overflow-y:\s*auto", css)
