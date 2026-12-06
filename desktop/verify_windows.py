"""Exercise the actual NSIS package on a Windows desktop runner."""

import argparse
import ctypes
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

import win32con
import win32gui
import win32gui_struct
import win32process
from playwright.sync_api import expect, sync_playwright
from websockets.sync.client import connect as connect_devtools

from scripts.network_baseline import write_json
from scripts.network_candidate import ADDRESS, ENVIRONMENT, connect, inventory

ROOT = Path(__file__).resolve().parents[1]


def install(package, destination):
    # NSIS requires /D= to be last and unquoted even if the path contains spaces.
    args = subprocess.list2cmdline([str(package), "/S"]) + f" /D={destination}"
    subprocess.run(args, check=True, timeout=240)
    assert (destination / "Garden.exe").is_file()
    assert (destination / "uninstall.exe").is_file()


def run_engine(executable, args, *, cwd):
    return json.loads(subprocess.check_output([executable, *args], cwd=cwd, timeout=120))


def control_engine(executable, home, operation, *, cwd):
    args = ["control", "--home", str(home), "--operation", operation]
    return run_engine(executable, args, cwd=cwd)


def webview_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_for_webview(process, endpoint):
    deadline = time.monotonic() + 45
    while process.poll() is None and time.monotonic() < deadline:
        try:
            with urlopen(endpoint + "/json/version", timeout=1) as response:  # noqa: S310
                if json.load(response).get("webSocketDebuggerUrl"):
                    return
        except (URLError, TimeoutError):
            time.sleep(0.3)
    raise RuntimeError(f"WebView2 CDP unavailable. Garden exit status: {process.poll()}")


def workbench_window(process):
    windows = []

    def collect(hwnd, _):
        if win32process.GetWindowThreadProcessId(hwnd)[
            1
        ] == process.pid and "资产工作台" in win32gui.GetWindowText(hwnd):
            windows.append(hwnd)

    win32gui.EnumWindows(collect, None)
    assert len(windows) == 1, windows
    return windows[0]


def wait_for_page(browser, match, description):
    # The WebView2 debugging endpoint may listen before it has any page targets.
    cdp = browser.new_browser_cdp_session()
    deadline = time.monotonic() + 30
    try:
        while time.monotonic() < deadline:
            cdp.send("Target.getTargets")
            for context in browser.contexts:
                for page in context.pages:
                    if match(urlsplit(page.url)):
                        return page
            time.sleep(0.2)
    finally:
        cdp.detach()
    raise AssertionError(f"WebView2 did not open {description}")


def connect_workbench(session, setup, state):
    output = setup.locator("#output")
    previous = output.text_content()
    setup.locator("#initialize").check()
    setup.locator("#connect").click()
    setup.wait_for_function(
        "(previous) => document.querySelector('#output').textContent !== previous",
        arg=previous,
        timeout=45_000,
    )
    result = output.text_content()
    assert '"connected": true' in result, f"Garden could not connect: {result}"
    assert state.is_file()
    port = json.loads(state.read_text(encoding="utf-8"))["port"]
    page = wait_for_page(
        session,
        lambda address: address.netloc == f"127.0.0.1:{port}" and address.path == "/",
        "the connected workbench",
    )
    page.get_by_role("heading", name="创建资产扫描").wait_for(timeout=15_000)
    return page


def open_network_menu(hwnd):
    menu = win32gui.GetMenu(hwnd)
    for index in range(win32gui.GetMenuItemCount(menu)):
        submenu = win32gui.GetSubMenu(menu, index)
        for position in range(win32gui.GetMenuItemCount(submenu)):
            buffer, text_buffer = win32gui_struct.EmptyMENUITEMINFO()
            win32gui.GetMenuItemInfo(submenu, position, True, buffer)
            item = win32gui_struct.UnpackMENUITEMINFO(buffer)
            del text_buffer
            if item.text == "网络扫描":
                win32gui.PostMessage(hwnd, win32con.WM_COMMAND, item.wID, 0)
                return
    raise AssertionError("Could not find 网络扫描 in the native workbench menu")


def native_dialogs(process):
    dialogs = {}

    def collect(hwnd, _):
        if (
            win32gui.IsWindowVisible(hwnd)
            and win32gui.GetClassName(hwnd) == "#32770"
            and win32process.GetWindowThreadProcessId(hwnd)[1] == process.pid
        ):
            dialogs[win32gui.GetWindowText(hwnd)] = hwnd

    win32gui.EnumWindows(collect, None)
    return dialogs


def accept_dialog(hwnd):
    button = win32gui.GetDlgItem(hwnd, win32con.IDOK)
    win32gui.PostMessage(button, win32con.BM_CLICK, 0, 0)


def dialog_controls(dialog):
    controls = []

    def collect(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            label = ctypes.create_unicode_buffer(256)
            win32gui.SendMessage(hwnd, win32con.WM_GETTEXT, len(label), ctypes.addressof(label))
            if label.value:
                controls.append((win32gui.GetClassName(hwnd), label.value))

    win32gui.EnumChildWindows(dialog, collect, None)
    return controls


def save_native_report(process, home, expected):
    # The native panel starts in the Chinese/space data path's reports folder.
    filename = expected.headers["Content-Disposition"].split('"')[1]
    destination = home / "reports" / filename
    assert not destination.exists()
    deadline = time.monotonic() + 20
    seen = {}
    while time.monotonic() < deadline:
        save = None
        for title, dialog in native_dialogs(process).items():
            controls = dialog_controls(dialog)
            seen[title] = controls
            if title == "Save As" or any(
                kind == "Button" and label.replace("&", "") == "Save" for kind, label in controls
            ):
                save = dialog
                break
            if any("下载失败" in label or "保存失败" in label for _, label in controls):
                raise AssertionError(f"Garden reported a download failure: {controls}")
        if save:
            accept_dialog(save)
            break
        time.sleep(0.1)
    else:
        staging = (home / "runtime/downloads").is_dir()
        raise AssertionError(f"Native Save As did not appear: dialogs={seen}, staging={staging}")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if destination.is_file() and destination.read_bytes() == expected.content:
            if confirmation := native_dialogs(process).get("Garden"):
                accept_dialog(confirmation)
                return destination
        time.sleep(0.1)
    raise AssertionError("Native save did not complete with the expected report and confirmation")


def network_in_workbench(page, process, home, save):
    hwnd = workbench_window(process)
    open_network_menu(hwnd)
    expect(page.get_by_role("heading", name="网络扫描", exact=True)).to_be_visible()
    page.get_by_role("link", name="主机清单与范围预览").click()
    page.locator('[name="environment"]').first.fill(ENVIRONMENT)
    page.get_by_role("button", name="应用筛选").click()
    page.get_by_label("已获授权的 IP 或主机名").fill(ADDRESS)
    page.locator('form:has([value="explicit"]) button').click()
    page.get_by_role("button", name="确认加入清单").click()
    host_page = page.url

    def observe(specs):
        page.goto(host_page)
        page.get_by_label(f"选择 {ADDRESS}").check()
        tcp = [str(spec["port"]) for spec in specs if spec["protocol"] == "tcp"]
        page.locator('[name="ports"]').fill(",".join(tcp))
        page.locator('[name="expected_service"]').select_option("http")
        for spec in specs:
            if spec["protocol"] == "udp":
                page.locator('[name="udp_ports"]').fill(str(spec["port"]))
                page.locator('[name="dns_name"]').fill(spec["dns_name"])
        page.locator('[name="location"]').fill("Windows App loopback")
        page.get_by_role("button", name="预览选中端点").click()
        expect(page.get_by_role("heading", name="冻结的端点")).to_be_visible()
        page.get_by_role("button", name="确认并开始").click()
        expect(page.get_by_role("heading", name="网络运行", exact=False)).to_be_visible()
        return int(urlsplit(page.url).path.rsplit("/", 1)[-1])

    with connect(home) as client:
        return inventory(client, "Windows App loopback", observe=observe, save=save)


@contextmanager
def installed_app(destination, home, directory, profile):
    port = webview_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": f"--remote-debugging-port={port}",
        "WEBVIEW2_USER_DATA_FOLDER": str(directory / profile),
    }
    process = subprocess.Popen(
        [destination / "Garden.exe", "--config", directory / "settings.json"],
        cwd=directory,
        env=env,
    )
    executable = destination / "engine/garden-engine.exe"
    state = home / "runtime/server.json"
    try:
        wait_for_webview(process, endpoint)
        yield process, endpoint, state
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=15)
        if state.exists():
            control_engine(executable, home, "stop", cwd=directory)


def quit_workbench(process, state):
    win32gui.PostMessage(workbench_window(process), win32con.WM_CLOSE, 0, 0)
    assert process.wait(timeout=45) == 0
    assert not state.exists(), "Closing the App should stop its owned engine and clear state"


def workbench_devtools(endpoint, expected_url):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with urlopen(endpoint + "/json/list", timeout=2) as response:  # noqa: S310
            for target in json.load(response):
                if target["type"] == "page" and target["url"] == expected_url:
                    address = target["webSocketDebuggerUrl"]
                    assert urlsplit(address).hostname == ADDRESS
                    return address
        time.sleep(0.1)
    raise AssertionError("The reopened WebView2 did not reach the workbench")


def cdp(connection, method, **params):
    connection.send(json.dumps(dict(id=1, method=method, params=params)))
    while True:
        message = json.loads(connection.recv(timeout=15))
        if message.get("id") == 1:
            assert "error" not in message, message.get("error")
            return message["result"]


def save_from_clean_webview(installed, home, directory, before, after):
    # Playwright configures downloads when it attaches. Reopen the saved runs
    # in a fresh profile and drive the existing native link with page CDP only.
    with installed_app(installed, home, directory, "report-webview") as (process, endpoint, state):
        state_deadline = time.monotonic() + 30
        while not state.is_file() and time.monotonic() < state_deadline:
            time.sleep(0.1)
        assert state.is_file(), "The reopened App did not start its engine"
        with connect(home) as client:
            origin = str(client.base_url).rstrip("/")
            params = dict(run_id=before, after_run_id=after)
            expected = client.get("/api/network/reports", params=params | dict(format="json"))
            expected.raise_for_status()
            query = urlencode(dict(before_run_id=before, after_run_id=after))
            target = workbench_devtools(endpoint, origin + "/")
            comparison = f"{origin}/network/comparisons?{query}"
            with connect_devtools(target, open_timeout=10, proxy=None) as connection:
                cdp(connection, "Page.navigate", url=comparison)
                workbench_devtools(endpoint, comparison)
                ready = """(async () => {
                    const until = Date.now() + 10000;
                    const report = () => document.querySelector('a[download][href*="format=json"]');
                    while (Date.now() < until && !report())
                        await new Promise(resolve => setTimeout(resolve, 100));
                    return !!report();
                })()"""
                result = cdp(connection, "Runtime.evaluate", expression=ready, awaitPromise=True)
                assert result["result"]["value"], "The comparison page did not render the download"
                cdp(
                    connection,
                    "Runtime.evaluate",
                    expression="""document.querySelector('a[download][href*="format=json"]').click()""",
                    userGesture=True,
                )
                path = save_native_report(process, home, expected)
            evidence = ROOT / ".verification/network"
            (evidence / "windows-saved-report.json").write_bytes(path.read_bytes())
            offline = client.get("/api/network/reports", params=params | dict(format="html"))
            offline.raise_for_status()
            assert offline.headers["X-Network-Snapshot"] == expected.headers["X-Network-Snapshot"]
            report = evidence / "windows-offline-report.html"
            report.write_bytes(offline.content)
        quit_workbench(process, state)
    return report


def serve_and_close(destination, home, directory, version):
    with installed_app(destination, home, directory, "inventory-webview") as (
        process,
        endpoint,
        state,
    ):
        with sync_playwright() as playwright:
            session = playwright.chromium.connect_over_cdp(endpoint)
            setup = wait_for_page(
                session, lambda address: address.hostname == "tauri.localhost", "the setup page"
            )
            setup.wait_for_function(
                "(version) => document.querySelector('#version')?.textContent === version",
                arg=version,
            )
            setup.locator("#home").fill(str(home))
            setup.locator("#inspect").click()
            setup.locator("#output").filter(has_text='"exists": false').wait_for()
            page = connect_workbench(session, setup, state)

            def save(before, after):
                quit_workbench(process, state)
                return save_from_clean_webview(destination, home, directory, before, after)

            return network_in_workbench(page, process, home, save) | {"engine_stopped": True}


def verify_files(work):
    from app.core.local_files import local_file_lock
    from app.services.collection_storage import CollectionStorage

    storage = CollectionStorage(work / "资料" / "collection")
    payload = {"url": "http://127.0.0.1/example", "label": "合成材料"}
    ref, digest = storage.write(payload)
    assert storage.read(ref, digest) == payload
    lock = work / "executor.lock"
    with local_file_lock(lock, blocking=False):
        try:
            with local_file_lock(lock, blocking=False):
                raise AssertionError("A second handle acquired an exclusive lock")
        except BlockingIOError:
            pass
    with local_file_lock(lock, blocking=False):
        pass


def verify_engine_start(executable):
    with tempfile.TemporaryDirectory(prefix="garden-engine-") as path:
        directory = Path(path).resolve(strict=True)
        home = directory / "引擎 数据"
        args = ["connect", "--home", str(home), "--initialize"]
        instance = run_engine(executable, args, cwd=directory)
        try:
            assert instance["owned"]
            assert control_engine(executable, home, "activity", cwd=directory)["idle"]
        finally:
            assert control_engine(executable, home, "stop", cwd=directory)["stopped"]
        assert not (home / "runtime/server.json").exists()
        print("Frozen Windows engine started and stopped successfully", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", type=Path, help="Check the frozen engine before bundling")
    args = parser.parse_args()
    if args.engine:
        verify_engine_start(args.engine.resolve(strict=True))
        return
    version = json.loads((ROOT / "desktop/package.json").read_text())["version"]
    report = json.loads((ROOT / ".verification/package-report.json").read_text())
    package = Path(report["artifacts"][0]["file"])
    with package.open("rb") as handle:
        assert hashlib.file_digest(handle, "sha256").hexdigest() == report["artifacts"][0]["sha256"]

    with tempfile.TemporaryDirectory(prefix="garden-install-") as path:
        # Windows may supply a DOS short path for TEMP; the engine resolves it.
        directory = Path(path).resolve(strict=True)
        verify_files(directory)
        # Exercise quoting and Unicode in both program and data paths.
        installed = directory / "Garden 安装"
        home = directory / "工作台 数据"
        install(package, installed)
        assert (installed / "notices/inventory.json").is_file()
        probe = run_engine(installed / "engine/garden-engine.exe", ["probe"], cwd=directory)
        assert probe["version"] == version
        assert probe["frozen"] and probe["offline_download"] and probe["migration"]
        chromium = Path(probe["chromium_path"]).resolve(strict=True)
        browsers = (installed / "browsers").resolve(strict=True)
        assert chromium.is_relative_to(browsers), f"{chromium} is outside {browsers}"
        print(f"Installed engine and bundled Chromium {probe['chromium']} passed", flush=True)

        evidence = serve_and_close(installed, home, directory, version)
        print(
            "WebView2 workbench, two-round native inventory, save and shutdown passed", flush=True
        )
        database = home / "garden.db"
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (
                "0022",
            )
        original = hashlib.sha256(database.read_bytes()).hexdigest()
        install(package, installed)
        assert hashlib.sha256(database.read_bytes()).hexdigest() == original
        subprocess.run([installed / "uninstall.exe", "/S"], check=True, timeout=120)
        # NSIS normally copies and restarts its uninstaller from a temporary directory.
        remaining = [
            installed / name for name in ("Garden.exe", "engine/garden-engine.exe", "uninstall.exe")
        ]
        deadline = time.monotonic() + 120
        while any(file.exists() for file in remaining) and time.monotonic() < deadline:
            time.sleep(0.25)
        assert not any(file.exists() for file in remaining)
        assert hashlib.sha256(database.read_bytes()).hexdigest() == original
        print("Reinstall and uninstall preserved the selected SQLite database", flush=True)
        write_json(
            ROOT / ".verification/network/windows-journey.json",
            evidence | {"package": report, "reinstall": True, "uninstall": True, "head": "0022"},
        )


if __name__ == "__main__":
    main()
