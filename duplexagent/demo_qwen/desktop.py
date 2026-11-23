"""Desktop floating window.

``--surface pet`` starts the same server, then a borderless macOS window that
stays above other apps. The character is a web view inside that window, so
the user never opens a browser. qwen-audio-agent's orb is the same kind of
window, built with Electron; this one uses the system WebKit.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from duplexagent.demo_qwen.config import DemoQwenConfig

log = logging.getLogger("duplexagent.demo_qwen")

_SRC = Path(__file__).resolve().parent / "pet_shell"


def _app_dir(cfg: DemoQwenConfig) -> Path:
    return cfg.trace_root.parent / "pet-shell" / "DuplexPet.app"


def _binary(app: Path) -> Path:
    return app / "Contents" / "MacOS" / "DuplexPet"


def ensure_shell(cfg: DemoQwenConfig) -> Path:
    """Compile the window helper when the source is newer than the binary."""
    app = _app_dir(cfg)
    binary = _binary(app)
    swift = _SRC / "main.swift"
    plist = _SRC / "Info.plist"
    fresh = binary.is_file() and binary.stat().st_mtime >= swift.stat().st_mtime and binary.stat().st_mtime >= plist.stat().st_mtime
    if fresh:
        return binary
    (app / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
    (app / "Contents" / "Info.plist").write_bytes(plist.read_bytes())
    log.info("building desktop companion window")
    subprocess.run(
        ["xcrun", "swiftc", "-O", "-o", str(binary), str(swift), "-framework", "AVFoundation", "-framework", "Cocoa", "-framework", "WebKit"],
        check=True,
    )
    # An ad-hoc signature makes macOS treat this bundle as its own app, so the
    # microphone prompt is for DuplexAgent and not for the editor that launched it.
    subprocess.run(["codesign", "--force", "--sign", "-", "--identifier", "com.duplexagent.pet", str(app)], check=True)
    return binary


def _wait_ready(port: int) -> None:
    url = f"http://127.0.0.1:{port}/pet"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + 20
    last = "not started"
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=0.5) as resp:
                if getattr(resp, "status", 200) == 200:
                    return
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
            time.sleep(0.15)
    raise SystemExit(f"companion server did not answer {url}: {last}")


def open_pet(cfg: DemoQwenConfig, ssl: dict[str, str]) -> None:
    import uvicorn

    from duplexagent.demo_qwen.server import create_app

    binary = ensure_shell(cfg)
    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host=cfg.host, port=cfg.port, log_level="info", **ssl))
    server.install_signal_handlers = lambda: None  # the window owns the process; this thread cannot take signals
    thread = threading.Thread(target=server.run, name="qdemo-http", daemon=True)
    thread.start()
    try:
        _wait_ready(cfg.port)
        state = cfg.trace_root.parent / "pet-window.json"
        url = f"http://127.0.0.1:{cfg.port}/pet?shell=1"
        log.info("desktop companion at %s", url)
        # Launch Services, not a child of this process. Otherwise the microphone
        # prompt is swallowed by whatever app started the server.
        app = binary.parents[2]
        proc = subprocess.Popen(["/usr/bin/open", "-n", "-W", str(app), "--args", url, str(state)])
        proc.wait()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
