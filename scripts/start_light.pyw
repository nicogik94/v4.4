"""Double-click entry point. Bind first, serve locally, then open the browser."""
import asyncio
import ctypes as c
from ctypes import wintypes as w
import hashlib
import logging
import os
from pathlib import Path
import socket
import sys


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
PORT = 8765


class Credential(c.Structure):
    _fields_ = [
        ("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", w.LPWSTR),
        ("Comment", w.LPWSTR), ("LastWritten", w.FILETIME), ("CredentialBlobSize", w.DWORD),
        ("CredentialBlob", c.c_void_p), ("Persist", w.DWORD), ("AttributeCount", w.DWORD),
        ("Attributes", c.c_void_p), ("TargetAlias", w.LPWSTR), ("UserName", w.LPWSTR),
    ]


class Vault:
    """The generic credential belongs to the signed-in Windows user on this PC."""

    def __init__(self, target="V4/Light/Anthropic"):
        self.target = target
        self.lib = c.WinDLL("advapi32", use_last_error=True)
        self.lib.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(c.POINTER(Credential))]
        self.lib.CredReadW.restype = w.BOOL
        self.lib.CredWriteW.argtypes = [c.POINTER(Credential), w.DWORD]
        self.lib.CredWriteW.restype = w.BOOL
        self.lib.CredFree.argtypes = [c.c_void_p]
        self.lib.CredFree.restype = None

    def read(self):
        result = c.POINTER(Credential)()
        if not self.lib.CredReadW(self.target, 1, 0, c.byref(result)):
            if c.get_last_error() == 1168:  # ERROR_NOT_FOUND
                return ""
            raise c.WinError(c.get_last_error())
        item = result.contents
        try:
            return c.string_at(item.CredentialBlob, item.CredentialBlobSize).decode("utf-16-le")
        finally:
            c.memset(item.CredentialBlob, 0, item.CredentialBlobSize)
            self.lib.CredFree(result)

    def write(self, value):
        blob = c.create_string_buffer(value.encode("utf-16-le"))
        item = Credential(Type=1, TargetName=self.target, Persist=2, UserName="V4",
                          CredentialBlob=c.addressof(blob), CredentialBlobSize=c.sizeof(blob) - 1)
        try:
            if not self.lib.CredWriteW(c.byref(item), 0):
                raise c.WinError(c.get_last_error())
        finally:
            c.memset(c.addressof(blob), 0, c.sizeof(blob))


class Reopen:
    """Signal a running copy without trusting a PID file or a port's occupant."""

    def __init__(self, home):
        self.lib = c.WinDLL("kernel32", use_last_error=True)
        self.lib.CreateEventW.argtypes = [c.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR]
        self.lib.CreateEventW.restype = w.HANDLE
        self.lib.SetEvent.argtypes = [w.HANDLE]
        self.lib.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        self.lib.CloseHandle.argtypes = [w.HANDLE]
        suffix = hashlib.sha256(str(home).casefold().encode()).hexdigest()[:24]
        c.set_last_error(0)
        self.handle = self.lib.CreateEventW(None, False, False, "Local\\V4Light-" + suffix)
        error = c.get_last_error()
        if not self.handle:
            raise c.WinError(error)
        self.running = error == 183  # ERROR_ALREADY_EXISTS

    def request(self):
        if not self.lib.SetEvent(self.handle):
            raise c.WinError(c.get_last_error())

    def pending(self):
        return self.lib.WaitForSingleObject(self.handle, 0) == 0

    def close(self):
        self.lib.CloseHandle(self.handle)


def bind(port=PORT):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind((HOST, port))
        except OSError:
            listener.bind((HOST, 0))
        listener.setblocking(False)
        return listener
    except BaseException:
        listener.close()
        raise


def prepare(home):
    # Keep the OS plumbing, never provider configuration, a database URL,
    # a tracing backend, development proxies or alternate API destinations.
    keep = {
        "ALLUSERSPROFILE", "APPDATA", "COMSPEC", "HOME", "HOMEDRIVE", "HOMEPATH",
        "LOCALAPPDATA", "NUMBER_OF_PROCESSORS", "OS", "PATH", "PATHEXT", "PROGRAMDATA",
        "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "SYSTEMDRIVE", "SYSTEMROOT",
        "TEMP", "TMP", "USERPROFILE", "WINDIR",
    }
    for name in tuple(os.environ):
        if name.upper() not in keep:
            del os.environ[name]
    os.environ["V4_LIGHT_HOME"] = str(home)
    os.environ["SCENARIO_SHADOW_SQLITE_PATH"] = str(home / "scenario_shadow.sqlite3")
    home.mkdir(parents=True, exist_ok=True)
    os.chdir(home)
    sys.path.insert(0, str(ROOT / "mas"))
    logging.disable(sys.maxsize)


async def serve(listener, vault, reopen, launch):
    import uvicorn
    import api
    import llm_client
    import store

    assert store.light_home() and not store.DATABASE_URL
    llm_client.ANTHROPIC_API_KEY = vault.read()
    llm_client.OPENAI_API_KEY = ""
    port = listener.getsockname()[1]
    origin = f"http://{HOST}:{port}"

    class LightServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            if self.started:
                launch(origin)

        async def on_tick(self, counter):
            if reopen.pending() and not self.should_exit:
                launch(origin)
            return await super().on_tick(counter)

    config = uvicorn.Config(
        api.app, host=HOST, port=port, access_log=False, log_config=None, proxy_headers=False,
        server_header=False, ws="none", lifespan="on",
    )
    server = LightServer(config)
    api.app.state.light = server
    server.origin = origin
    server.vault = vault
    server.alternate = port != PORT
    await server.serve(sockets=[listener])
    if not server.started:
        raise RuntimeError("Failed to start.")


def main():
    home = Path(os.environ["LOCALAPPDATA"]) / "V4" / "Light"
    reopen = Reopen(home)
    try:
        if reopen.running:
            reopen.request()
            return
        prepare(home)
        with bind() as listener:
            asyncio.run(serve(listener, Vault(), reopen, os.startfile))
    finally:
        reopen.close()


if __name__ == "__main__":
    try:
        main()
    except (Exception, SystemExit):
        c.windll.user32.MessageBoxW(
            None, "No se pudo abrir V4. Comprueba el espacio libre y el acceso al Administrador de "
            "credenciales de Windows. Si acabas de cerrar V4, espera unos segundos y vuelve a abrirlo. "
            "Puedes repetir la instalación sin borrar tus proyectos.",
            "V4", 0x10,
        )
