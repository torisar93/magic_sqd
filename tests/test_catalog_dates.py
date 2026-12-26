"""Одна дата с часовым поясом не должна прерывать чтение списка машин."""
import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import catalog_key, scanner


@pytest.fixture(params=["desktop", "android"])
def catalog(request, monkeypatch):
    if request.param == "desktop":
        return scanner
    path = Path(__file__).resolve().parents[1] / "android/app/src/main/python/scanner.py"
    spec = importlib.util.spec_from_file_location("android_date_scanner", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "catalog_key", catalog_key)
    spec.loader.exec_module(module)
    return module


def test_catalog_handles_mixed_dates(tmp_path, catalog):
    now = datetime.now(timezone(timedelta(hours=3)))
    cases = {
        "Monjaro": (now.isoformat(), "blue"),
        "Atlas": (datetime.now().isoformat(), "blue"),
        "K40": ((now - timedelta(days=365)).isoformat(), "green"),
        "C50": ("bad date", "green"),
    }
    for name, (date, _) in cases.items():
        folder = tmp_path / "Brand" / name
        folder.mkdir(parents=True)
        (folder / "version.json").write_text(json.dumps({"updated_at": date}), encoding="utf-8")
        for file in ("stages.py", "install.py", "_wizard_spec.json"):
            (folder / file).write_text("{}", encoding="utf-8")
    groups = catalog.scan_cars(tmp_path)["Brand"]
    assert {g.name: catalog.model_status_color(g.leaf) for g in groups} == {
        name: color for name, (_, color) in cases.items()
    }
