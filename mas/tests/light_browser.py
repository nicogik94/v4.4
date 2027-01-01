"""Windows acceptance test. Start a real process; replace only the vault, browser opening and SDK."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import os
from pathlib import Path
import runpy
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


ROOT = Path(__file__).resolve().parents[2]
NOTE = "Se registraron dieciséis reservas azules y cuatro verdes. Fin de la ficha."
DECISION = "¿Conviene una tirada azul o verde para la feria del papel?"
SECRET = "invented-credential-only"


def exercise_quote_ownership(page):
    """Changing the compared pair must never transfer a removed option's quote."""
    page.locator("#compare-panel summary").click()
    page.locator("#start-options").click()
    names = page.locator("#options .option-name")
    for i, name in enumerate(("Norte", "Sur")):
        names.nth(i).fill(name)
    compare = page.locator("#compare-cost")
    compare.check()
    for i, cost in enumerate(("106", "100")):
        offer = page.locator("#quotes .offer").nth(i)
        offer.locator(".cost").fill(cost)
        offer.locator(".duration").fill(str(12 + 2 * i))
    page.locator("#usable-time").fill("2")
    compare.uncheck()
    page.locator("#add-option").click()
    names.nth(2).fill("Este")
    page.locator(".remove-option").first.click()
    compare.check()
    assert page.locator("#quotes legend").all_text_contents() == ["Sur", "Este"]
    data = page.evaluate("optionData()")
    assert [o["name"] for o in data["options"]] == ["Sur", "Este"]
    quotes = data["economics"]["quotes"]
    assert [(q["cost"], q["duration"]) for q in quotes] == [("100", "14"), (None, None)]
    assert data["economics"]["usable_time"] is None
    page.locator("#clear-options").click()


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
        if (folder / "public-case").exists():
            from tests.test_optional_web_search import response, stub
            requests = stub(fake, response())
            fake.outputs["report"] = "## Recomendación\nElegir Azul.\n\n## Por qué se recomienda\nEntrega antes."

        def record(phase):
            with (folder / "calls").open("a", encoding="ascii") as log:
                print(phase, file=log, flush=True)
            if phase == "audit" and (folder / "interrupt").exists():
                (folder / "interrupt").unlink()
                os._exit(77)  # Simulate a power loss without cleanup in this test child only.
            if phase == "audit" and (folder / "public-case").exists():
                assert len(requests) == 1 and NOTE not in str(requests)
            if phase in {"audit", "strategy", "report"}:
                expected = [NOTE]
                if (folder / "trio").exists():
                    expected.extend(["First sheet", "Last sheet", "Table label"])
                if any(text not in fake.prompts[-1] for text in expected):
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
def opened_browser(browser, folder, args, boots, *, crash=False):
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
    page = None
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
        assert page.evaluate("""() => {
          const ids = [...document.querySelectorAll('[id]')].map(element => element.id);
          return ids.length === new Set(ids).size;
        }""")
        page.locator("#brief").wait_for()
        page.locator('#workspace[aria-busy="true"]').wait_for(state="hidden")
        boots.append(time.monotonic() - start)
        assert boots[-1] < 20, f"Slow startup: {boots[-1]:.2f}s"
        yield page
        if crash:
            assert child.wait(30) == 77
        else:
            page.locator("#quit").click()
            page.get_by_text("V4 está cerrado", exact=False).wait_for()
            assert child.wait(20) == 0
        assert not problems, problems
        assert not (folder / "outbound").exists()
    finally:
        if child.poll() is None and page is not None:
            # On Windows a venv executable can be a redirector. Ask the actual
            # server to release SQLite before disposing the synthetic profile.
            try:
                page.locator("#quit").click(timeout=2500)
                child.wait(10)
            except Exception:
                pass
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


def exercise_documents(page, folder, args):
    """Run negative cases once per suite, without using the system clipboard."""
    from io import BytesIO
    from reportlab.pdfgen.canvas import Canvas

    def choose(name, content, media_type):
        page.locator("#picker").set_input_files({"name": name, "buffer": content, "mimeType": media_type})
        page.locator('#workspace[aria-busy="true"]').wait_for(state="hidden")

    choose("Too large.txt", b"A" * 5_000_001, "text/plain")
    assert "5 MB" in page.locator("#upload-status").inner_text()
    blank = BytesIO()
    document = Canvas(blank)
    document.showPage()
    document.save()
    choose("Scan.pdf", blank.getvalue(), "application/pdf")
    problem = page.locator("#upload-status").inner_text()
    assert "OCR" in problem and "(1)" in problem
    assert not page.locator("#files li").count()
    # No clipboard read/write permissions. Ordinary form paste must not be intercepted.
    assert page.locator("#featured textarea").evaluate("""field => {
      const transfer = new DataTransfer();
      transfer.setData('text/plain', 'reservas');
      return field.dispatchEvent(new ClipboardEvent('paste',
        { bubbles: true, cancelable: true, clipboardData: transfer }));
    }""")
    for event in ("drop", "paste"):
        page.locator("#upload-box").evaluate("""(box, event) => {
          const data = new DataTransfer();
          data.items.add(new File(['Blue'], event + '.txt', {type: 'text/plain'}));
          const opts = {bubbles: true, cancelable: true, dataTransfer: data, clipboardData: data};
          box.dispatchEvent(event === 'drop' ? new DragEvent(event, opts) : new ClipboardEvent(event, opts));
        }""", event)
        item = page.locator("#files li").filter(has_text=event + ".txt")
        item.wait_for()
        item.get_by_role("button").click()
        item.wait_for(state="detached")
    # Simulate the browser's native permission response. Do not enumerate any user folder.
    page.evaluate("""() => {
      window.showDirectoryPicker = async ({mode}) => {
        if (mode !== 'read') throw Error('Write access requested');
        return {name:'Synthetic', async *values() {
          yield {name:'Other.txt', kind:'file', getFile() { throw Error('Unselected file'); }};
          yield {name:'Volume', kind:'directory', async *values() {
            yield {name:'Índice.txt', kind:'file', async getFile() {
              return new File(['Ink'], 'Índice.txt', {type:'text/plain'});
            }};
          }};
        }};
      };
    }""")
    page.locator("#find").click()
    page.locator("#filename").fill("indice")
    page.locator("#choose-folder").click()
    page.locator("#matches button").filter(has_text="Índice.txt").click()
    page.locator("#files li").filter(has_text="Índice.txt").wait_for()
    assert page.locator("#files li").count() == 1
    page.locator("#files button").click()
    page.locator("#files li").wait_for(state="detached")

    # Exercise an actual, explicitly selected temporary directory as the browser fallback.
    uploaded = []

    def uploads(request):
        if request.method == "POST" and request.url.endswith("/files"):
            uploaded.append(request.url)

    page.on("request", uploads)
    root = folder / "Synthetic"
    nested = root / "Notas"
    nested.mkdir(parents=True)
    (root / "Ignore.txt").write_text("Never upload me", encoding="utf8")
    (nested / "Catálogo.txt").write_text("Some paper", encoding="utf8")
    page.evaluate("window.showDirectoryPicker = undefined")
    page.locator("#find").click()
    page.locator("#filename").fill("catalogo")
    with page.expect_file_chooser() as chooser:
        page.locator("#choose-folder").click()
    chooser.value.set_files(str(root))
    page.locator("#matches button").filter(has_text="Catálogo.txt").wait_for()
    assert page.locator("#matches button").count() == 1
    if args.screens:
        page.screenshot(path=args.screens / "2-search.png", full_page=True)
    page.locator("#matches button").click()
    page.locator("#files li").filter(has_text="Catálogo.txt").wait_for()
    assert page.locator("#files li").count() == 1
    page.remove_listener("request", uploads)
    assert len(uploaded) == 1
    # Browser request logs can omit multipart file bytes. Verify the received
    # payload and names on disk instead, before removing this attachment.
    database = folder / "V4/Light/v4.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT content FROM files").fetchall() == [(b"Some paper",)]
        snapshot = db.execute("SELECT snapshot FROM projects").fetchone()[0]
        assert "Catálogo.txt" in snapshot
        assert not any(value in snapshot for value in ("Ignore.txt", "Never upload me", "Synthetic", "Notas/"))
    page.locator("#files button").click()
    page.locator("#files li").wait_for(state="detached")
    assert page.locator("#featured textarea").input_value() == "Dentro de dos semanas."
    assert not (folder / "calls").exists()


def run_interrupted(browser, folder, args, boots):
    """Lose the entire server process during request four, then recover in a new one."""
    (folder / "configured").touch()
    (folder / "interrupt").touch()
    with opened_browser(browser, folder, args, boots, crash=True) as page:
        assert "otro libre" in page.locator("#notice").inner_text()
        page.locator("#brief").fill(DECISION)
        page.locator("#next").click()
        page.locator("#p2").wait_for()
        page.locator("#picker").set_input_files({"name": "Paper.txt", "buffer": NOTE.encode(), "mimeType": "text/plain"})
        page.locator("#files li").wait_for()
        page.locator("#to-review").click()
        page.locator("#run:enabled").click()
    before = (folder / "calls").read_text(encoding="ascii").splitlines()
    assert before == ["classify", "hypotheses", "gauntlet", "audit"], before
    with opened_browser(browser, folder, args, boots) as page:
        page.locator("#recent button").first.click()
        page.locator("#problem").wait_for()
        assert "reanuda" in page.locator("#problem").inner_text()
        assert "Reserva" in page.locator("#consumed").inner_text()
        assert "reanudar" in page.locator("#run").inner_text()
        page.locator("#preview-label").click()
        assert NOTE in page.locator("#preview").inner_text()
        assert (folder / "calls").read_text(encoding="ascii").splitlines() == before
        page.locator("#run").click()
        page.locator("#p4").wait_for(timeout=45_000)
        assert "Prueba los cuadernos azules" in page.locator("#recommendation").inner_text()
    calls = (folder / "calls").read_text(encoding="ascii").splitlines()
    assert calls == before + ["audit", "strategy", "sqi", "monitor", "report"], calls
    assert not (folder / "missing-note").exists()


def exercise_recovery(browser, args, boots):
    with TemporaryDirectory(prefix="light-recovery-") as directory, socket.socket() as occupied:
        try:
            occupied.bind(("127.0.0.1", 8765))
        except OSError as exc:
            if exc.winerror not in {10048, 10013}:
                raise
        else:
            occupied.listen()
        run_interrupted(browser, Path(directory), args, boots)
    print(f"Recovered after process loss. Starts {boots[-2]:.2f}s, {boots[-1]:.2f}s", flush=True)


def run_cycle(browser, folder, args, boots, number):
    from docx import Document
    from pypdf import PdfReader

    title = f"Feria de papel {number}"
    (folder / "trio").touch()
    with opened_browser(browser, folder, args, boots) as page:
        screen(page, args, "1-question")
        page.locator("#brief").fill(DECISION)
        page.locator("#more summary").click()
        page.locator("#name").fill(title)
        if number == 1:
            exercise_quote_ownership(page)
            page.locator("#name").fill("Borrador de feria")
            exercise_draft_save(page, title)
        page.locator("#next").click()
        page.locator("#p2").wait_for()
        page.locator("#featured textarea").fill("Dentro de dos semanas.")
        if number == 1:
            exercise_documents(page, folder, args)
        from io import BytesIO
        from reportlab.pdfgen.canvas import Canvas
        pdf = BytesIO()
        report = Canvas(pdf)
        for text in ("First sheet", "Last sheet"):
            report.drawString(20, 120, text)
            report.showPage()
        report.save()
        doc = Document()
        doc.add_paragraph("Paper")
        doc.add_table(rows=1, cols=1).cell(0, 0).text = "Table label"
        word = BytesIO()
        doc.save(word)
        page.locator("#picker").set_input_files([
            {"name": "Reservas.txt", "mimeType": "text/plain", "buffer": NOTE.encode()},
            {"name": "Plan.pdf", "mimeType": "application/pdf", "buffer": pdf.getvalue()},
            {"name": "Papel.docx", "mimeType": "application/octet-stream", "buffer": word.getvalue()},
        ])
        page.locator("#files li").nth(2).wait_for()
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
        preview = page.locator("#preview").inner_text()
        assert all(text in preview for text in (NOTE, "First sheet", "Last sheet", "Table label"))
        assert "Never upload me" not in preview and "Ignore.txt" not in preview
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
        files = page.locator("#files").inner_text()
        assert all(name in files for name in ("Reservas.txt", "Papel.docx", "Plan.pdf"))
        assert page.locator("#files li").count() == 3
        assert page.locator("#featured textarea").input_value() == "Dentro de dos semanas."
        page.locator('[data-page="1"]').first.click()
        assert page.locator("#brief").input_value() == DECISION
        assert page.locator("#name").input_value() == title
    assert calls == (folder / "calls").read_text(encoding="ascii").splitlines()
    home = folder / "V4/Light"
    backups = list((home / "backups").glob("v4-*.sqlite3"))
    assert len(backups) == 1
    for database in [home / "v4.sqlite3", *backups]:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
            original = [r[0] for r in db.execute("SELECT content FROM files")]
            assert sorted(original) == sorted([NOTE.encode(), pdf.getvalue(), word.getvalue()])
            assert SECRET not in db.execute("SELECT snapshot FROM projects").fetchone()[0]
            assert db.execute("SELECT status FROM runs").fetchall() == [("succeeded",)]


def exercise_public_choice(browser, folder, args, boots):
    """Review a public question, withhold private context and veto a fictional offer."""
    (folder / "configured").touch()
    (folder / "public-case").touch()
    with opened_browser(browser, folder, args, boots) as page:
        page.locator("#brief").fill(DECISION)
        page.locator("#more summary").click()
        assert page.locator("#confidential").is_checked()
        page.locator("#data").fill(NOTE)
        page.locator("#confidential").uncheck()
        page.locator("#compare-panel summary").click()
        page.locator("#start-options").click()
        for index, color in enumerate(("Azul", "Verde")):
            option = page.locator("#options .option").nth(index)
            option.locator(".option-name").fill(color)
            option.locator(".add-condition").click()
            option.locator(".condition-name").fill("Muestra aprobada")
            option.locator(".condition-status").select_option("failed" if index == 0 else "met")
            option.locator(".condition-evidence").fill("Registro de papel")
        page.locator("#compare-cost").check()
        page.locator("#deadline").fill("14")
        for index, cost in enumerate(("106", "100")):
            row = page.locator("#quotes .offer").nth(index)
            row.locator(".cost").fill(cost)
            row.locator(".duration").fill(str(12 + index * 2))
        page.locator("#usable-time").fill("2")
        page.locator("#time-value").fill("1")
        page.locator("#owner").fill("Coordinación")
        page.locator("#next").click()
        page.locator("#to-review").click()
        page.locator("#web-option").wait_for()
        assert not page.locator("#web-search").is_checked()
        page.locator("#web-preview summary").click()
        assert page.locator("#web-question").inner_text() == DECISION
        assert NOTE not in page.locator("#web-option").inner_text()
        page.locator("#web-preview summary").click()
        initial = page.locator("#cost").inner_text()
        page.locator("#web-search").check()
        assert page.locator("#cost").inner_text() != initial
        screen(page, args, "3-public")
        button = page.locator("#run").bounding_box()
        assert button["y"] + button["height"] <= page.viewport_size["height"], button
        page.locator("#run").click()
        page.locator("#p4").wait_for(timeout=45_000)
        assert page.locator("#recommendation").inner_text() == "Aplazar la decisión."
        page.locator("#decision-details").evaluate("el => el.open = true")
        assert "Coordinación" in page.locator("#decision-context").inner_text()
        assert "Descartada" in page.locator("#decision-context").inner_text()
        page.locator("#calculation summary").click()
        assert "MXN" in page.locator("#cost-detail").inner_text()
        page.locator("#web-evidence summary").click()
        assert page.locator("#web-sources a").get_attribute("href") == "https://example.org/fictional-paper"
        assert page.locator("#web-sources a").get_attribute("referrerpolicy") == "no-referrer"
        screen(page, args, "4-public")
    print("Public opt-in and mandatory veto passed offline.", flush=True)


def run(args):
    from playwright.sync_api import sync_playwright

    boots = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, channel=args.channel, args=[
            "--disable-background-networking", "--disable-component-update", "--no-first-run",
            "--disable-sync", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ])
        try:
            exercise_recovery(browser, args, boots)
            with TemporaryDirectory(prefix="light-public-") as directory:
                exercise_public_choice(browser, Path(directory), args, boots)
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
