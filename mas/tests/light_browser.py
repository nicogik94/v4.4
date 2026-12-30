"""Windows acceptance test. Start a real process; replace only the vault, browser opening and SDK."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


ROOT = Path(__file__).resolve().parents[2]
NOTE = "Se registraron dieciséis reservas azules y cuatro verdes. Fin de la ficha."
DECISION = "¿Conviene una tirada azul o verde para la feria del papel?"
SECRET = "invented-credential-only"


def exercise_draft_save(page, title):
    """Check the actual pending interval without using a timing delay."""
    origin = page.evaluate("location.origin")
    editors = page.locator("#brief, #name, #data, #language, #format, #risk, #save")
    pending = []

    def inspect_write(route):
        locked = editors.evaluate_all("fields => fields.length === 7 && fields.every(f => f.disabled)")
        pending.append((route.request.method, locked, page.locator("#save").inner_text()))
        if route.request.method == "PATCH":
            route.fulfill(status=503, json={"detail": "No se pudo guardar el cambio."})
        else:
            route.continue_()

    page.route(origin + "/projects", inspect_write, times=1)
    page.locator("#save").click()
    page.locator('#notice[data-kind="ok"]').wait_for()
    assert pending == [("POST", True, "Guardando…")]
    assert editors.evaluate_all("fields => fields.every(f => !f.disabled)")
    assert page.locator("#save").inner_text() == "Guardado"

    page.locator("#name").fill(title)
    assert not page.locator("#notice").is_visible()
    page.route(origin + "/projects/*/input", inspect_write, times=1)
    page.locator("#save").click()
    page.locator('#notice[data-kind="warning"]').wait_for()
    assert pending == [("POST", True, "Guardando…"), ("PATCH", True, "Guardando…")]
    assert editors.evaluate_all("fields => fields.every(f => !f.disabled)")
    assert page.locator("#name").input_value() == title
    assert page.locator("#save").inner_text() == "Guardar cambios"
    # The normal navigation retries the edit. Reopening must show the new title.


def server(folder):
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            host = args[1][0] if event == "socket.connect" else args[0]
            if host not in {"127.0.0.1", "::1", "localhost"}:
                (folder / "outbound").touch()
                raise RuntimeError("External connection blocked")

    sys.addaudithook(offline)
    module = runpy.run_path(str(ROOT / "scripts" / "start_light.pyw"))["main"].__globals__
    serve = module["serve"]

    class SyntheticVault:
        def read(self):
            return SECRET if (folder / "configured").exists() else ""

        def write(self, value):
            assert value == SECRET
            (folder / "configured").touch()

    async def simulate(*args):
        import llm_client
        from tests.test_light_flow import SyntheticAnthropic

        fake = SyntheticAnthropic()

        def record(phase):
            with (folder / "calls").open("a", encoding="ascii") as log:
                print(phase, file=log, flush=True)
            if phase in {"audit", "strategy", "report"} and NOTE not in fake.prompts[-1]:
                (folder / "missing-note").touch()

        fake.observer = record
        fake.wait = .12
        llm_client._get_anthropic = lambda: fake
        await serve(*args)

    def opened(url):
        (folder / "listening").write_text(url, encoding="ascii")

    module.update(Vault=SyntheticVault, serve=simulate)
    os.startfile = opened
    module["main"]()


@contextmanager
def opened_browser(browser, folder, args, boots):
    ready = folder / "listening"
    ready.unlink(missing_ok=True)
    system = {k: os.environ[k] for k in (
        "WINDIR", "SystemRoot", "COMSPEC", "SystemDrive", "PATHEXT", "OS", "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE", "ProgramFiles", "ProgramFiles(x86)",
    ) if k in os.environ}
    system.update({k: str(folder) for k in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP")})
    system["PATH"] = os.pathsep.join([str(args.pythonw.parent), str(Path(os.environ["SystemRoot"]) / "System32")])
    start = time.monotonic()
    child = subprocess.Popen(
        [str(args.pythonw), "-IB", "-X", "utf8", str(Path(__file__).resolve()), "--server", str(folder)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=folder, env=system,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    context = browser.new_context(locale="es-MX", viewport={"width": 1280, "height": 800}, service_workers="block")
    try:
        while not ready.exists() or not ready.stat().st_size:
            if child.poll() is not None or time.monotonic() - start > 35:
                errors = folder / "error.txt"
                raise AssertionError(errors.read_text(encoding="utf8") if errors.exists() else "Startup failed")
            time.sleep(.05)
        origin = ready.read_text(encoding="ascii")
        assert origin.startswith("http://127.0.0.1:") and origin.split(":")[-1].isdigit()
        problems = []

        def local_only(route):
            if not route.request.url.startswith(origin + "/"):
                problems.append("external navigation")
                route.abort()
            else:
                route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.set_default_timeout(15_000)
        page.on("pageerror", lambda exc: problems.append(str(exc)[:200]))
        page.goto(origin, wait_until="domcontentloaded")
        page.locator("#brief").wait_for()
        page.locator('#workspace[aria-busy="true"]').wait_for(state="hidden")
        boots.append(time.monotonic() - start)
        assert boots[-1] < 20, f"Slow startup: {boots[-1]:.2f}s"
        yield page
        page.locator("#quit").click()
        page.get_by_text("V4 está cerrado", exact=False).wait_for()
        assert child.wait(20) == 0
        assert not problems, problems
        assert not (folder / "outbound").exists()
    finally:
        context.close()
        if child.poll() is None:
            child.terminate()
            child.wait(15)


def screen(page, args, label):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), label
    action = {"1-question": "next", "2-documents": "to-review", "3-review": "run"}.get(label)
    if action and not page.locator("#notice").is_visible():
        bounds = page.locator("#" + action).bounding_box()
        assert bounds["height"] + bounds["y"] <= page.viewport_size["height"], (label, bounds)
    if args.screens:
        page.screenshot(path=args.screens / (label + ".png"), full_page=True)
    if label != "3-progress":
        size = page.viewport_size
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), label
        page.set_viewport_size(size)


def run_cycle(browser, folder, args, boots, number):
    from docx import Document
    from pypdf import PdfReader

    title = f"Feria de papel {number}"
    with opened_browser(browser, folder, args, boots) as page:
        screen(page, args, "1-question")
        page.locator("#brief").fill(DECISION)
        page.locator("#more summary").click()
        page.locator("#name").fill(title)
        if number == 1:
            page.locator("#name").fill("Borrador de feria")
            exercise_draft_save(page, title)
        page.locator("#next").click()
        page.locator("#p2").wait_for()
        page.locator("#featured textarea").fill("Dentro de dos semanas.")
        page.locator("#picker").set_input_files({
            "name": "Reservas.txt", "mimeType": "text/plain", "buffer": NOTE.encode(),
        })
        page.locator("#files li").first.wait_for()
        screen(page, args, "2-documents")
        page.locator("#to-review").click()
        page.locator("#p3").wait_for()
        assert page.locator("#limit").input_value() == "2.00"
        page.locator("#limit").fill("1.95")
        page.locator("#key-inline").click()
        page.locator("#credential").fill(SECRET)
        page.locator("#key-form button").click()
        page.locator("#run:enabled").wait_for()
        page.locator("#preview-label").click()
        assert NOTE in page.locator("#preview").inner_text()
        assert page.locator("#limit").input_value() == "1.95"
        page.locator("#preview-label").click()
        screen(page, args, "3-review")
        assert not (folder / "calls").exists()
        page.locator("#run").click()
        page.locator("#in-progress").wait_for()
        screen(page, args, "3-progress")
        page.locator("#p4").wait_for(timeout=45_000)
        screen(page, args, "4-result")
        assert "Prueba los cuadernos azules" in page.locator("#recommendation").inner_text()
        for hidden in ("DQ", "SQI", "Brier", "preflight", "classify", "gauntlet"):
            assert hidden not in page.locator("#p4").inner_text()
        for fmt in ("pdf", "docx"):
            with page.expect_download() as info:
                page.locator("#" + fmt).click()
            download = info.value
            assert download.suggested_filename.endswith("." + fmt)
            if fmt == "pdf":
                assert len(PdfReader(str(download.path())).pages) > 0
            else:
                assert Document(download.path()).paragraphs
    calls = (folder / "calls").read_text(encoding="ascii").splitlines()
    assert calls == "classify hypotheses gauntlet audit strategy sqi monitor report".split(), calls
    assert not (folder / "missing-note").exists()
    with opened_browser(browser, folder, args, boots) as page:
        page.locator("#recent button").filter(has_text=title).click()
        page.locator("#p4").wait_for()
        assert "Prueba los cuadernos azules" in page.locator("#recommendation").inner_text()
        page.locator('[data-page="2"]').first.click()
        page.locator("#files li").first.wait_for()
        assert "Reservas.txt" in page.locator("#files").inner_text()
        assert page.locator("#featured textarea").input_value() == "Dentro de dos semanas."
        page.locator('[data-page="1"]').first.click()
        assert page.locator("#brief").input_value() == DECISION
        assert page.locator("#name").input_value() == title
    assert calls == (folder / "calls").read_text(encoding="ascii").splitlines()
    assert len(list((folder / "V4/Light/backups").glob("v4-*.sqlite3"))) == 1


def run(args):
    from playwright.sync_api import sync_playwright

    boots = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, channel=args.channel, args=[
            "--disable-background-networking", "--disable-component-update", "--no-first-run",
            "--disable-sync", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ])
        try:
            for number in range(1, args.cycles + 1):
                with TemporaryDirectory(prefix="light-") as directory:
                    run_cycle(browser, Path(directory), args, boots, number)
                print(f"Cycle {number}/{args.cycles} passed. Startup {boots[-2]:.2f}s, reopen {boots[-1]:.2f}s", flush=True)
        finally:
            browser.close()
    print(f"{len(boots)} process starts. Slowest {max(boots):.2f}s", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", type=Path)
    parser.add_argument("--cycles", type=int, default=1)
    parser.add_argument("--channel")
    parser.add_argument("--pythonw", type=Path, default=Path(sys.executable).with_name("pythonw.exe"))
    parser.add_argument("--screens", type=Path)
    args = parser.parse_args()
    if args.server:
        try:
            server(args.server)
        except BaseException:
            import traceback
            (args.server / "error.txt").write_text(traceback.format_exc(), encoding="utf8")
            raise
    else:
        run(args)
