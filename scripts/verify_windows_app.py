"""Exercise a locally built setup in a disposable, redirected Windows profile."""
from __future__ import annotations

import argparse
import ctypes
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import proc
from core.paths import ROOT_DIR, get_data_dir
from scripts.build_windows_app import check_file, sha256, test_environment


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def hashes(folder: Path):
    return {p.relative_to(folder).as_posix(): sha256(p) for p in folder.rglob("*") if p.is_file()}


def check_child():
    user = Path(os.environ["LOCALAPPDATA"])
    require((user / ".jarvis-setup-test").is_file() and os.getenv("JARVIS_TEST_MODE") == "1"
            and ROOT_DIR == user / "Programs/Jarvis/engine"
            and get_data_dir(auto_bootstrap=False) == user / "JarvisOS", "Not an isolated test installation")
    return user


def overview():
    """Serve real HTML over an ephemeral loopback port without starting a personal browser."""
    user = check_child()
    data = get_data_dir()
    from app import backends, cockpit_window, config, game_guard, model_sync, policy
    from core import ipc_bus, isolation_guard, lineage
    from scripts import build_cockpit, cockpit_server, remind_ctl

    paths = [config.ENV_FILE, config.THESIS_DIR, game_guard.LOGS_DIR, model_sync.CACHE_FILE,
             backends.DEFERRED_MAINT_FILE, policy.BUTLER_LEDGER_PATH, cockpit_server.AUTH_FILE,
             ipc_bus.DEFAULT_BUS_TOKEN_PATH, lineage.DEFAULT_SEAL_PATH, isolation_guard.DEFAULT_RING0_MANIFEST_PATH,
             build_cockpit.OUT_HTML, build_cockpit.BUTLER_LEDGER_DB]
    require(all(p.is_relative_to(data) for p in paths), "A writable path overlaps the engine")
    require((data / "memory/profile.md").is_file(), "Missing starter profile")
    config.ENV_FILE.write_bytes(b"WINDOWS_SMOKE=1\n")
    item = remind_ctl.add_reminder("offline fixture", "+30m")
    require(item in remind_ctl.list_reminders() and (data / "memory/reminders.json").is_file(), "Reminder store")
    with patch.object(cockpit_server, "maybe_trigger_background_radar_check"), \
            cockpit_server.CockpitHttpServer(("127.0.0.1", 0), enable_auto_shutdown=False) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            require(cockpit_window.is_server_ready(server.server_port, timeout=4), "Overview ping failed")
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with client.open(f"http://127.0.0.1:{server.server_port}/", timeout=30) as response:
                html = response.read()
            require(b"<html" in html.lower() and len(html) > 10000, "Missing live HTML")
            print("overview", len(html), "bytes, reminder stored,", len(paths), "data paths verified")
        finally:
            server.shutdown()
            thread.join(timeout=5)
    require(not (user / "Programs/Jarvis/engine/.git").exists(), "Unexpected Git bootstrap")


def hud():
    """Run the repository's real Tk/layered HWND benchmark on a noninteractive desktop."""
    check_child()
    from ctypes import wintypes
    win = ctypes.WinDLL("user32", use_last_error=True)
    win.CreateDesktopW.restype = wintypes.HANDLE
    win.SetThreadDesktop.argtypes = [wintypes.HANDLE]
    desktop = win.CreateDesktopW("JarvisProbe" + str(os.getpid()), None, None, 0, 0x1FF, None)
    if not desktop or not win.SetThreadDesktop(desktop):
        raise ctypes.WinError(ctypes.get_last_error())
    from scripts import hud_orb_perf_bench

    sys.argv = ["hud_orb_perf_bench", "--cycles", "2", "--idle-seconds", "1"]
    hud_orb_perf_bench.main()


def signed_update():
    """Use an ephemeral trust root in this process only. Do not load a release key."""
    user = check_child()
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from core import release_integrity as integrity, update_recovery, updater

    root = ROOT_DIR
    data = get_data_dir()
    prior = hashes(data)
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw().hex()
    stage = user / "incoming"
    for rel, src in integrity.iter_managed_engine_files(root):
        file = stage / rel
        file.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(src, file)
    (stage / "docs/windows-fixture.md").write_bytes(b"offline update\n")
    baseline = json.loads((root / ".setup-baseline.json").read_bytes())
    (major, minor, patch_no), _, _ = update_recovery.version_key(baseline["version"])
    test_version = f"{major}.{minor}.{patch_no + 1}-test"
    integrity.sign_release_manifest(stage, version=test_version, private_key_bytes=key.private_bytes_raw())
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in stage.rglob("*"):
            if path.is_file():
                archive.write(path, "test/" + path.relative_to(stage).as_posix())
    raw = stream.getvalue()
    require(not updater.apply_update(archive_bytes=raw, verify_sig=False, restart_hud=False)["ok"],
            "Untrusted update accepted")
    def verification(path):
        # The live destination changes signers during this test. Trust the test key only here.
        current = integrity.verify_release_manifest(path)
        if current["status"] == "invalid_signature":
            return integrity.verify_release_manifest(path, pubkey_hex=public)
        return current

    with patch.object(updater, "verify_release_manifest", side_effect=verification):
        result = updater.apply_update(archive_bytes=raw, restart_hud=False)
    require(result["ok"], result.get("error"))
    require((root / "docs/windows-fixture.md").is_file() and hashes(data) == prior, "Unsafe engine update")
    print("untrusted rejected, temporary Ed25519 update verified, user files unchanged")


def verify(setup: Path):
    record = json.loads(setup.with_suffix(".manifest.json").read_text(encoding="utf-8"))
    digest = sha256(setup)
    checksum = setup.with_suffix(".exe.sha256").read_text(encoding="utf-8")
    require(record["installer"]["sha256"] == digest == checksum.split()[0], "Installer hash mismatch")
    base = ROOT_DIR / "build"
    base.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="verify-", dir=base) as directory:
        profile = Path(directory).resolve()
        (profile / ".jarvis-setup-test").touch()
        env = test_environment(profile)
        install = profile / "Programs/Jarvis"
        data = profile / "JarvisOS"

        def invoke(executable, *args, child=False):
            settings = dict(env)
            if child:
                settings.update(JARVIS_INSTALLED="1", JARVIS_AUTO_BOOTSTRAP="1", JARVIS_DATA_DIR=str(data),
                                JARVIS_ENV_FILE=str(data / ".env"), JARVIS_CONFIG_TOML=str(data / "config.toml"))
            p = proc.run([str(executable), *args], env=settings, cwd=install / "engine" if child else profile,
                         timeout=180, capture_output=True, encoding="utf-8", errors="replace")
            if p.returncode:
                failures = [f.read_text(encoding="utf-8") for f in profile.glob("error-*.txt")]
                raise RuntimeError(f"{executable.name} exited {p.returncode}: {p.stderr[-2000:]} {failures}")
            if p.stdout:
                print(p.stdout.strip(), flush=True)
            return p.stdout

        def probe(action):
            return invoke(install / "runtime/python.exe", "-B", "-X", "utf8", "-c",
                          f"from scripts.verify_windows_app import {action}; {action}()", child=True)

        options = ("/S", "/TESTROOT=" + str(profile))
        invoke(setup, *options, "/AUTOSTART")
        if record.get("engine_signed"):
            from core.release_integrity import MANIFEST_FILENAME, verify_release_manifest
            engine = install / "engine"
            require(verify_release_manifest(engine)["status"] == "official_intact", "Invalid installed signature")
            require(json.loads((engine / MANIFEST_FILENAME).read_bytes())["version"] == record["version"],
                    "Installed version mismatch")
            print("Installed release signature verified", flush=True)
        initial = hashes(install)
        expected = record["payload"]["sha256"]
        require(set(initial) - set(expected) == {".jarvis-windows-install", "Uninstall.exe"}
                and all(initial.get(f) == h for f, h in expected.items()), "Installed inventory mismatch")
        for name in initial:
            check_file(name, (install / name).read_bytes())
        require((profile / "Startup/Jarvis OS.lnk").exists(), "No startup link")
        invoke(install / "Jarvis.exe", "--self-test")
        invoke(install / "Jarvis.exe", "--hidden")
        require(not (data / ".initialized").exists(), "Sign-in claimed a new profile")
        print("setup, installed inventory and launcher OK", len(initial), flush=True)
        probe("overview")
        hud_failure = None
        try:
            require('"native_suspend_resume": true' in probe("hud"), "Native HUD probe skipped")
        except (RuntimeError, TimeoutError) as exc:
            hud_failure = exc
        require(hashes(install) == initial, "Opening the overview or HUD changed installed files")
        kept = hashes(data)
        probe("signed_update")
        require(hashes(install / "runtime") == {k[8:]: v for k, v in initial.items() if k.startswith("runtime/")},
                "Engine update touched runtime")
        invoke(setup, *options, "/NOAUTOSTART")
        require(hashes(install) == initial and hashes(data) == kept, "Reinstall changed user data or package")
        invoke(install / "Uninstall.exe", *options)
        require(not install.exists() and hashes(data) == kept and not (profile / "Uninstall.txt").exists()
                and not list(profile.rglob("*.lnk")), "Uninstall failed to preserve data or remove integration")
        print("runtime unchanged, reinstall and uninstall OK", digest, flush=True)
        if hud_failure:
            raise hud_failure


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("setup", type=Path)
    verify(parser.parse_args().setup.resolve())
