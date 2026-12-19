"""Временный локальный маршрут только для ISS. Не требуется при прямом доступе."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from prime.fetch import FetchError


def _unprotect(data: bytes) -> bytes:
    """Закрытый профиль доступен учётной записи Windows, которая его сохранила."""
    import ctypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    original = Blob(len(data), ctypes.addressof(buf))
    out = Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(original), None, None, None, None, 1, ctypes.byref(out)):
        raise FetchError("Не удалось открыть профиль Мосбиржи в этой учётной записи", 0)
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(out.data))


@contextmanager
def local_route(root: Path):
    """Конфигурация поступает в Xray по stdin. Без изменений системной сети."""
    profile = root / "secrets" / "moex.dpapi"
    if os.name != "nt" or not profile.is_file() or os.environ.get("MOEX_PROXY"):
        yield
        return
    exe = Path(os.environ["ProgramFiles"]) / "FlyFrogLLC/Happ/core/xray.exe"
    if not exe.is_file():
        raise FetchError("Не найден локальный клиент Happ", 0)
    cfg = json.loads(_unprotect(profile.read_bytes()))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg["inbounds"] = [{"listen": "127.0.0.1", "port": port, "protocol": "http", "settings": {}}]
    with tempfile.TemporaryDirectory() as folder:
        proc = subprocess.Popen([str(exe), "run", "-c", "stdin:"], cwd=folder,
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        previous_ca = os.environ.get("MOEX_CA_FILE")
        try:
            proc.stdin.write(json.dumps(cfg).encode())
            proc.stdin.close()
            for _ in range(50):
                if proc.poll() is not None:
                    raise FetchError("Не удалось запустить локальный маршрут Мосбиржи", 0)
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise FetchError("Локальный маршрут не ответил", 0)
            os.environ["MOEX_PROXY"] = f"http://127.0.0.1:{port}"
            os.environ.setdefault("MOEX_CA_FILE", str(profile.with_name("moex-ca.pem")))
            yield
        finally:
            os.environ.pop("MOEX_PROXY", None)
            if previous_ca is None:
                os.environ.pop("MOEX_CA_FILE", None)
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)
