"""Разбор логов 20.12.2026: переподпись APK с символами вне кодовой страницы Windows в имени (№26857)."""
import subprocess
from pathlib import Path
from types import SimpleNamespace

from app import apk_signer


def _tree(tmp_path: Path, apk_name: str):
    java = tmp_path / ("tools/jre_minimal/bin/java.exe" if apk_signer.sys.platform == "win32" else "tools_mac/jre_minimal/bin/java")
    jar = tmp_path / ("tools/apksigner.jar" if apk_signer.sys.platform == "win32" else "tools_mac/apksigner.jar")
    for p in (java, jar):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")
    cert = tmp_path / "cert"
    cert.mkdir()
    (cert / "private.pk8").write_bytes(b"key")
    (cert / "certificate.crt").write_bytes(b"crt")
    apk = tmp_path / apk_name
    apk.write_bytes(b"apk-bytes")
    return apk, cert, tmp_path / "out" / ("resigned_" + apk_name)


def test_unsafe_name_is_signed_through_ascii_copy(tmp_path, monkeypatch):
    apk, cert, out = _tree(tmp_path, "FrҽeZσna MOD v3.0.75.apk")
    monkeypatch.setattr(apk_signer, "bundled_tools_root", lambda base: base)
    monkeypatch.setattr(apk_signer, "_cmdline_safe", lambda p: str(p).isascii())
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        args = cmd[cmd.index("sign") + 1:]
        assert all(a.isascii() for a in args), args
        src = Path(args[-1])
        Path(args[args.index("--out") + 1]).write_bytes(b"signed:" + src.read_bytes())
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    apk_signer.resign_apk(tmp_path, apk, cert, out)
    assert out.read_bytes() == b"signed:apk-bytes"
    assert len(seen) == 1
    staging = Path(seen[0][-1]).parent
    assert not staging.exists()  # временная папка убрана


def test_unsafe_name_error_mentions_original_name(tmp_path, monkeypatch):
    apk, cert, out = _tree(tmp_path, "FrҽeZσna.apk")
    monkeypatch.setattr(apk_signer, "bundled_tools_root", lambda base: base)
    monkeypatch.setattr(apk_signer, "_cmdline_safe", lambda p: str(p).isascii())
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="boom"))
    try:
        apk_signer.resign_apk(tmp_path, apk, cert, out)
    except apk_signer.ApkSignError as e:
        assert "FrҽeZσna.apk" in str(e) and "boom" in str(e)
    else:
        raise AssertionError("ожидали ApkSignError")
    assert not out.exists()


def test_safe_paths_are_passed_as_is(tmp_path, monkeypatch):
    apk, cert, out = _tree(tmp_path, "Яндекс Музыка.apk")
    out.parent.mkdir()
    monkeypatch.setattr(apk_signer, "bundled_tools_root", lambda base: base)
    monkeypatch.setattr(apk_signer, "_cmdline_safe", lambda p: True)
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        out.write_bytes(b"signed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    apk_signer.resign_apk(tmp_path, apk, cert, out)
    assert seen[0][-1] == str(apk)


def test_cmdline_safe_on_windows_rejects_chars_outside_ansi(monkeypatch):
    if apk_signer.sys.platform != "win32":
        return
    assert apk_signer._cmdline_safe(Path("C:/Users/Андрей/a.apk"))
    assert not apk_signer._cmdline_safe(Path("C:/x/FrҽeZσna.apk"))
