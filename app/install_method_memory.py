"""Память «какой способ установки APK сработал на этой магнитоле» между запусками (владелец, 21.12.2026).

На Android программа помнит способ по магнитоле давно (InstallEngine.kt, SharedPreferences "install_methods"), а на ПК
способ держался только в пределах одного запуска этапа: каждый новый запуск «Выбора приложений» снова перебирал
adb install → push + pm install → pm install -S → localinstall. На Haval H7 по Wi-Fi каждый медленный способ на 100-МБ
Яндекс Навигаторе ждал по 2–2,5 минуты (лог №26862, «висела 15 минут»).

Состояние — base_dir/install_methods.json (рядом с cars/, как seen_versions.json): {"<ro.product.name>/<ro.product.model>":
{"method": "<ключ INSTALL_METHOD_KEYS>", "time": unix}}. Это только порядок перебора: если запомненный способ не сработает,
программа пойдёт дальше по остальным и запомнит тот, что сработал."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

STATE_FILENAME = "install_methods.json"
MAX_DEVICES = 200  # техник за год видит много магнитол — самые давние забываем


class MethodMemory:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def recall(self, device: str | None) -> str | None:
        if not device:
            return None
        entry = self._load().get(device)
        method = entry.get("method") if isinstance(entry, dict) else None
        return method if isinstance(method, str) and method else None

    def remember(self, device: str | None, method: str) -> bool:
        """Записать способ; True — если запись изменилась (для строки «Запомнил…» в логе)."""
        if not device or not method:
            return False
        data = self._load()
        entry = data.get(device)
        if isinstance(entry, dict) and entry.get("method") == method:
            return False
        data[device] = {"method": method, "time": int(time.time())}
        if len(data) > MAX_DEVICES:
            oldest = sorted(data, key=lambda k: (data[k] or {}).get("time", 0) if isinstance(data[k], dict) else 0)
            for key in oldest[:len(data) - MAX_DEVICES]:
                data.pop(key, None)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            return False  # не записалось (нет прав, диск) — установка от этого не страдает
        return True


def device_key(product_name: str, product_model: str) -> str | None:
    """Ключ магнитолы: ro.product.name/ro.product.model. У Haval H7 и H9 модель одна («HAVAL»), а имя разное
    (sa8155_v35_b16ovs / sa8155_v35_p11ovs) — поэтому оба. Ничего не узнали — None (память не используется)."""
    name, model = (product_name or "").strip(), (product_model or "").strip()
    if not name and not model:
        return None
    return f"{name}/{model}"
