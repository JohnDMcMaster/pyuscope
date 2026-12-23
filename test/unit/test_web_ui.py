#!/usr/bin/env -S uv run
"""
Browser UI tests (uscope/web/static/)

Static checks (modules resolve, node --check if node is installed) and, if
Chrome / Chromium is installed, the real page in headless Chrome driven over
the DevTools protocol against a uvicorn server on the mock microscope:
no console errors, motion (step / hold to jog / keys / go to / click to
center / stop), objective, snapshot, imager properties, phone layout

Run with:
    ./test/unit/test_web_ui.py
or
    ./test/run_unit.py test_web_ui
"""

import os
import shutil
import tempfile

# Keep test data out of the working tree
# Must be set before uscope.config is imported
_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-test-web-ui-")
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ.setdefault("PYUSCOPE_MOCK_LATENCY", "0")

import json
import re
import socket
import subprocess
import threading
import time
import unittest
import urllib.request

import uvicorn
from fastapi.testclient import TestClient
from websockets.sync.client import connect as ws_connect

import uscope.config
from uscope.session import HeadlessSession
from uscope.web.server import STATIC_DIR, make_app

CHROME_NAMES = ("google-chrome", "chromium", "chromium-browser",
                "google-chrome-stable")


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def find_chrome():
    for name in CHROME_NAMES:
        path = shutil.which(name)
        if path:
            return path
    return None


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def js_imports(path):
    with open(path) as f:
        return re.findall(r'^import .* from "\./([^"]+)";', f.read(), re.M)


class TestStatic(unittest.TestCase):
    """
    No browser needed
    """

    def test_imports_resolve(self):
        for fn in os.listdir(STATIC_DIR):
            if fn.endswith(".js"):
                for imp in js_imports(os.path.join(STATIC_DIR, fn)):
                    self.assertTrue(
                        os.path.exists(os.path.join(STATIC_DIR, imp)),
                        f"{fn} imports missing {imp}")

    def test_no_external_urls(self):
        # Must work offline on a lab network: no CDN
        for fn in os.listdir(STATIC_DIR):
            with open(os.path.join(STATIC_DIR, fn)) as f:
                self.assertNotRegex(f.read(), r"(src|href)=\"(https?:)?//", fn)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_node_syntax(self):
        for fn in os.listdir(STATIC_DIR):
            if fn.endswith(".js"):
                # --input-type=module: check as an ES module
                with open(os.path.join(STATIC_DIR, fn)) as f:
                    p = subprocess.run(
                        ["node", "--input-type=module", "--check"],
                        stdin=f,
                        capture_output=True,
                        text=True)
                self.assertEqual(p.returncode, 0, f"{fn}: {p.stderr}")

    def test_served(self):
        session = HeadlessSession(microscope_name="mock-grbl",
                                  imager="mock",
                                  argus_state=False)
        try:
            with TestClient(make_app(session)) as client:
                r = client.get("/")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers["cache-control"], "no-cache")
                refs = re.findall(r'(?:src|href)="(static/[^"]+)"', r.text)
                self.assertIn("static/app.js", refs)
                for ref in refs:
                    self.assertEqual(
                        client.get("/" + ref).status_code, 200, ref)
                for fn in os.listdir(STATIC_DIR):
                    r = client.get("/static/" + fn)
                    self.assertEqual(r.status_code, 200, fn)
                    self.assertEqual(r.headers["cache-control"], "no-cache")
                state = client.get("/api/v1/state").json()
                self.assertEqual(state["limits"]["origin"], "ll")
        finally:
            session.shutdown()


class Cdp:
    """
    Minimal Chrome DevTools protocol client for one page
    """

    def __init__(self, ws_url):
        self.ws = ws_connect(ws_url, max_size=None, open_timeout=10)
        self.next_id = 0
        self.errors = []

    def close(self):
        self.ws.close()

    def event(self, msg):
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "Runtime.consoleAPICalled" and params["type"] in (
                "error", "assert"):
            self.errors.append("console: " + " ".join(
                str(a.get("value", a.get("description")))
                for a in params["args"]))
        elif method == "Runtime.exceptionThrown":
            details = params["exceptionDetails"]
            self.errors.append("exception: " + details.get(
                "exception", {}).get("description", details.get("text")))
        elif method == "Log.entryAdded" and params["entry"]["level"] == "error":
            entry = params["entry"]
            self.errors.append(f"log: {entry['text']} {entry.get('url', '')}")

    def call(self, method, timeout=10.0, **params):
        self.next_id += 1
        mid = self.next_id
        self.ws.send(
            json.dumps({
                "id": mid,
                "method": method,
                "params": params
            }))
        deadline = time.time() + timeout
        while True:
            msg = json.loads(
                self.ws.recv(timeout=max(0.01, deadline - time.time())))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self.event(msg)

    def poll_events(self):
        while True:
            try:
                msg = json.loads(self.ws.recv(timeout=0.01))
            except TimeoutError:
                return
            self.event(msg)

    def eval(self, expr):
        ret = self.call("Runtime.evaluate",
                        expression=expr,
                        awaitPromise=True,
                        returnByValue=True)
        if "exceptionDetails" in ret:
            raise RuntimeError(f"{expr}: {ret['exceptionDetails']}")
        return ret["result"].get("value")

    def wait(self, expr, timeout=10.0, what=None):
        deadline = time.time() + timeout
        while time.time() < deadline:
            ret = self.eval(expr)
            if ret:
                return ret
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for {what or expr}")

    def center(self, selector):
        r = self.eval(f"""(() => {{
            const el = document.querySelector({json.dumps(selector)});
            el.scrollIntoView({{block: "center"}});
            const r = el.getBoundingClientRect();
            return [r.left + r.width / 2, r.top + r.height / 2];
        }})()""")
        return r

    def mouse(self, kind, x, y, click_count=1):
        self.call("Input.dispatchMouseEvent",
                  type=kind,
                  x=x,
                  y=y,
                  button="left",
                  buttons=1 if kind == "mousePressed" else 0,
                  clickCount=click_count)

    def click(self, selector):
        x, y = self.center(selector)
        self.mouse("mousePressed", x, y)
        self.mouse("mouseReleased", x, y)

    def key(self, kind, key, code, vk, modifiers=0):
        self.call("Input.dispatchKeyEvent",
                  type=kind,
                  key=key,
                  code=code,
                  windowsVirtualKeyCode=vk,
                  modifiers=modifiers)


class BrowserTestCase(unittest.TestCase):
    imager = "mock"
    chrome = find_chrome()

    @classmethod
    def setUpClass(cls):
        if not cls.chrome:
            raise unittest.SkipTest("Chrome / Chromium not installed")
        # Cached per microscope name: don't inherit another class' imager
        uscope.config.usc = None
        cls.session = HeadlessSession(microscope_name="mock-grbl",
                                      imager=cls.imager,
                                      argus_state=False)
        cls.app = make_app(cls.session)
        cls.port = free_port()
        cls.server = uvicorn.Server(
            uvicorn.Config(cls.app,
                           host="127.0.0.1",
                           port=cls.port,
                           log_level="warning",
                           timeout_graceful_shutdown=2))
        cls.server_thread = threading.Thread(target=cls.server.run,
                                             daemon=True)
        cls.server_thread.start()
        deadline = time.time() + 10
        while not cls.server.started:
            assert time.time() < deadline, "server didn't start"
            time.sleep(0.05)

        cls.chrome_dir = tempfile.mkdtemp(dir=_TMP_ROOT)
        cls.chrome_proc = subprocess.Popen([
            cls.chrome, "--headless=new", "--remote-debugging-port=0",
            "--user-data-dir=" + cls.chrome_dir, "--no-first-run",
            "--no-default-browser-check", "--disable-gpu",
            # Page loads hang on a locked desktop keyring otherwise (ex: over ssh)
            "--password-store=basic",
            "--disable-extensions", "--window-size=1280,800", "about:blank"
        ],
                                           stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
        # tearDownClass doesn't run if the rest of the setup fails
        cls.addClassCleanup(cls.stop_chrome)
        port_file = os.path.join(cls.chrome_dir, "DevToolsActivePort")
        deadline = time.time() + 20
        while True:
            if os.path.exists(port_file):
                with open(port_file) as f:
                    lines = f.read().split()
                if lines:
                    break
            assert time.time() < deadline, "Chrome didn't start"
            time.sleep(0.1)
        devtools_port = int(lines[0])
        with urllib.request.urlopen(
                f"http://127.0.0.1:{devtools_port}/json/list") as f:
            targets = json.load(f)
        page = [t for t in targets if t["type"] == "page"][0]
        cls.cdp = Cdp(page["webSocketDebuggerUrl"])
        cls.cdp.call("Runtime.enable")
        cls.cdp.call("Log.enable")
        cls.load()

    @classmethod
    def load(cls):
        cls.cdp.call("Page.navigate", url=f"http://127.0.0.1:{cls.port}/")
        cls.cdp.wait(
            "!!(window.pyuscope && pyuscope.state"
            " && document.getElementById('conn').dataset.state === 'connected')",
            what="page connected")

    @classmethod
    def stop_chrome(cls):
        cls.chrome_proc.terminate()
        try:
            cls.chrome_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.chrome_proc.kill()
            cls.chrome_proc.wait()

    @classmethod
    def tearDownClass(cls):
        cls.cdp.close()
        cls.stop_chrome()
        cls.server.should_exit = True
        cls.server_thread.join(timeout=10)
        cls.session.shutdown()

    def setUp(self):
        self.cdp.poll_events()
        self.cdp.errors = []
        # Errors the test provokes on purpose, ex: HTTP 400s
        self.allowed_errors = []
        # Previous test's error toast / stop
        self.cdp.eval("document.getElementById('toast').hidden = true")
        self.wait_idle()

    def tearDown(self):
        self.cdp.poll_events()
        errors = [
            e for e in self.cdp.errors if not any(
                re.search(allowed, e) for allowed in self.allowed_errors)
        ]
        self.assertEqual(errors, [])

    def wait_idle(self):
        self.session.motion_thread.wait_idle()
        self.session.motion_thread.update_pos_cache()
        self.session.motion_thread.wait_idle()

    def pos(self):
        return self.cdp.eval("pyuscope.state.position")

    def wait_pos(self, expected, timeout=10.0):
        """
        Wait until the page shows expected {axis: value}
        GRBL reports 3 decimals
        """
        cond = " && ".join(
            f"Math.abs(pyuscope.state.position.{axis} - {val}) < 2e-3"
            for axis, val in expected.items())
        self.cdp.wait(cond, timeout=timeout, what=f"position {expected}")

    def set_pos(self, pos):
        self.session.motion_thread.move_absolute(pos, block=True)
        self.wait_idle()
        self.wait_pos(pos)


class TestBrowser(BrowserTestCase):

    def test_load(self):
        cdp = self.cdp
        self.assertEqual(
            cdp.eval("[...document.querySelectorAll('#readout span')]"
                     ".map((s) => s.dataset.axis)"), ["x", "y", "z"])
        self.assertEqual(
            cdp.eval("[...document.getElementById('objective').options]"
                     ".map((o) => o.value)"), ["5X", "10X", "20X"])
        self.assertEqual(
            cdp.eval("[...document.getElementById('snapshot-format').options]"
                     ".map((o) => o.value)"), ["jpg", "tif"])
        self.assertIn("mock-grbl", cdp.eval("document.title"))
        # Mock imager: no properties
        self.assertFalse(
            cdp.eval("document.getElementById('props-none').hidden"))
        # Fallback video stream: 2 fps
        cdp.wait(
            "pyuscope.video && pyuscope.video.state === 'live'"
            " && document.getElementById('video').naturalWidth > 0",
            what="video live")
        self.assertEqual(
            cdp.eval(
                "getComputedStyle(document.getElementById('video-overlay')).display"
            ), "none")
        # Desktop: side panel next to the video, nothing sticks out of it
        self.assertEqual(
            cdp.eval(
                "getComputedStyle(document.getElementById('main')).display"),
            "grid")
        wide = cdp.eval("""(() => {
            const side = document.getElementById('side');
            const right = side.getBoundingClientRect().right;
            return [...side.querySelectorAll('*')].filter((el) => el.offsetParent
                && el.getBoundingClientRect().right > right + 0.5)
                .map((el) => el.tagName + '#' + el.id + '.' + el.className);
        })()""")
        self.assertEqual(wide, [])

    def test_step(self):
        self.set_pos({"x": 10.0, "y": 10.0, "z": 0.0})
        # 1/2 view (default) of 0.8 x 0.75 mm
        self.assertEqual(
            self.cdp.eval("document.getElementById('xy-step-mm').textContent"),
            "400 µm x 375 µm")
        self.cdp.click('button.dir[data-axis="y"][data-dir="1"]')
        self.wait_pos({"x": 10.0, "y": 10.375})
        self.cdp.click('button.dir[data-axis="x"][data-dir="-1"]')
        self.wait_pos({"x": 9.6, "y": 10.375})
        self.cdp.click(
            'button.dir[data-axis="z"][data-dir="1"][data-z="coarse"]')
        self.wait_pos({"z": 0.05})
        self.cdp.click(
            'button.dir[data-axis="z"][data-dir="-1"][data-z="fine"]')
        self.wait_pos({"z": 0.045})

    def test_hold_jog(self):
        self.set_pos({"x": 10.0, "y": 10.0})
        cdp = self.cdp
        x, y = cdp.center('button.dir[data-axis="x"][data-dir="1"]')
        cdp.mouse("mousePressed", x, y)
        time.sleep(1.5)
        # Keepalives sent while held: still jogging past the dead man timeout
        self.assertTrue(self.app.state.web.jogger.is_jogging())
        self.assertTrue(
            cdp.eval("document.querySelector('button.dir[data-axis=\"x\"]"
                     "[data-dir=\"1\"]').classList.contains('active')"))
        cdp.mouse("mouseReleased", x, y)
        cdp.wait("!pyuscope.state.status.motion.active", what="jog stopped")
        self.wait_idle()
        moved = self.session.motion_thread.get_pos_cache()["x"]
        self.assertGreater(moved, 10.0 + 0.4)
        time.sleep(0.5)
        self.wait_idle()
        self.assertAlmostEqual(self.session.motion_thread.get_pos_cache()["x"],
                               moved,
                               places=3)
        self.assertEqual(self.session.motion_thread.get_pos_cache()["y"], 10.0)

    def test_keyboard(self):
        self.set_pos({"x": 10.0, "y": 10.0, "z": 0.0})
        cdp = self.cdp
        # Not while typing in a field
        cdp.eval("document.activeElement && document.activeElement.blur()")
        cdp.key("rawKeyDown", "ArrowRight", "ArrowRight", 39)
        cdp.key("keyUp", "ArrowRight", "ArrowRight", 39)
        self.wait_pos({"x": 10.4, "y": 10.0})
        cdp.key("rawKeyDown", "ArrowDown", "ArrowDown", 40)
        cdp.key("keyUp", "ArrowDown", "ArrowDown", 40)
        self.wait_pos({"x": 10.4, "y": 9.625})
        cdp.key("rawKeyDown", "PageUp", "PageUp", 33)
        cdp.key("keyUp", "PageUp", "PageUp", 33)
        self.wait_pos({"z": 0.005})
        # Shift: coarse
        cdp.key("rawKeyDown", "PageDown", "PageDown", 34, modifiers=8)
        cdp.key("keyUp", "PageDown", "PageDown", 34, modifiers=8)
        self.wait_pos({"z": -0.045})

    def test_goto(self):
        self.set_pos({"x": 10.0, "y": 10.0, "z": 0.0})
        cdp = self.cdp
        cdp.click("#goto-here")
        self.assertEqual(
            cdp.eval("document.querySelector('#goto [name=x]').value"),
            "10.000")
        cdp.eval("document.querySelector('#goto [name=x]').value = '12.5';"
                 "document.querySelector('#goto [name=y]').value = '7.25';"
                 "document.querySelector('#goto [name=z]').value = ''")
        cdp.click('#goto button[type="submit"]')
        self.wait_pos({"x": 12.5, "y": 7.25, "z": 0.0})

    def test_soft_limit(self):
        cdp = self.cdp
        self.allowed_errors.append(r"status of 400 .*/api/v1/motion/move")
        cdp.eval("document.querySelector('#goto [name=x]').value = '1000'")
        cdp.click('#goto button[type="submit"]')
        cdp.wait("!document.getElementById('toast').hidden",
                 what="error toast")
        self.assertIn("Go to:",
                      cdp.eval("document.getElementById('toast').textContent"))
        self.assertTrue(cdp.eval("!!document.querySelector('#log .error')"))
        cdp.eval("document.querySelector('#goto [name=x]').value = '10'")

    def test_click_to_center(self):
        self.set_pos({"x": 10.0, "y": 10.0})
        cdp = self.cdp
        cdp.wait("document.getElementById('video').naturalWidth > 0",
                 what="video frame")
        # 3/4 across, 1/4 down the drawn image (object-fit: contain)
        x, y = cdp.eval("""(() => {
            const img = document.getElementById('video');
            const r = img.getBoundingClientRect();
            const s = Math.min(r.width / img.naturalWidth, r.height / img.naturalHeight);
            const dw = img.naturalWidth * s, dh = img.naturalHeight * s;
            return [r.left + (r.width - dw) / 2 + 0.75 * dw,
                    r.top + (r.height - dh) / 2 + 0.25 * dh];
        })()""")
        aspect = cdp.eval("document.getElementById('video').naturalHeight"
                          " / document.getElementById('video').naturalWidth")
        cdp.mouse("mousePressed", x, y, 1)
        cdp.mouse("mouseReleased", x, y, 1)
        cdp.mouse("mousePressed", x, y, 2)
        cdp.mouse("mouseReleased", x, y, 2)
        # ll origin: right = +x, up = +y. x_view 0.8 mm
        self.wait_pos({
            "x": 10.0 + 0.25 * 0.8,
            "y": 10.0 + 0.25 * 0.8 * aspect
        })

    def test_stop(self):
        self.cdp.click("#stop")
        self.cdp.wait(
            "document.getElementById('log').textContent"
            ".includes('Web: stop requested')",
            what="stop logged")
        self.wait_idle()
        # Can move again after a stop
        self.set_pos({"x": 10.0, "y": 10.0})

    def test_objective(self):
        cdp = self.cdp
        cdp.eval("{ const o = document.getElementById('objective');"
                 "o.value = '10X'; o.dispatchEvent(new Event('change')) }")
        cdp.wait("pyuscope.state.objective.name === '10X'", what="objective")
        self.assertEqual(self.session.get_active_objective(), "10X")
        cdp.wait(
            "document.getElementById('xy-step-mm').textContent"
            " !== '400 µm x 375 µm'",
            what="step follows objective")
        cdp.eval("{ const o = document.getElementById('objective');"
                 "o.value = '5X'; o.dispatchEvent(new Event('change')) }")
        cdp.wait("pyuscope.state.objective.name === '5X'", what="objective")

    def test_snapshot(self):
        cdp = self.cdp
        before = cdp.eval("document.querySelectorAll('#snapshots a').length")
        cdp.eval("document.getElementById('snapshot-name').value = 'uitest'")
        cdp.click("#snapshot-take")
        cdp.wait(
            f"document.querySelectorAll('#snapshots a').length > {before}",
            what="thumbnail")
        href = cdp.eval("document.querySelector('#snapshots a').href")
        self.assertIn("uitest", href)
        self.assertIn("api/v1/snapshots/", href)
        cdp.wait(
            "document.querySelector('#snapshots img').complete"
            " && document.querySelector('#snapshots img').naturalWidth > 0",
            what="thumbnail loaded")
        with urllib.request.urlopen(href) as f:
            self.assertEqual(f.status, 200)
            self.assertGreater(len(f.read()), 0)
        self.assertEqual(
            cdp.eval("document.getElementById('snapshot-take').textContent"),
            "Capture")

    def test_reconnect(self):
        # Page reload: fresh hello, still no errors
        self.load()
        self.assertEqual(
            self.cdp.eval("document.querySelectorAll('#readout span').length"),
            3)

    def test_phone_layout(self):
        cdp = self.cdp
        cdp.call("Emulation.setDeviceMetricsOverride",
                 width=390,
                 height=844,
                 deviceScaleFactor=2,
                 mobile=True)
        try:
            cdp.wait(
                "getComputedStyle(document.getElementById('main')).display"
                " === 'block'",
                what="stacked layout")
            # STOP stays on screen when scrolled down to the snapshots
            cdp.eval(
                "document.getElementById('panel-snapshot').scrollIntoView()")
            time.sleep(0.2)
            r = cdp.eval(
                "(() => { const r = document.getElementById('stop')"
                ".getBoundingClientRect(); return [r.top, r.bottom, window.scrollY]; })()"
            )
            self.assertGreater(r[2], 0)
            self.assertGreaterEqual(r[0], 0)
            self.assertLessEqual(r[1], 844)
            # Nothing wider than the screen
            self.assertLessEqual(
                cdp.eval("document.documentElement.scrollWidth"), 390)
        finally:
            cdp.call("Emulation.clearDeviceMetricsOverride")
            cdp.eval("window.scrollTo(0, 0)")


class TestBrowserGst(BrowserTestCase):
    """
    gst-videotestsrc pipeline: has imager properties
    """
    imager = None

    def prop_values(self):
        return self.session.imager_properties.get_disp_properties_ts()

    def test_properties(self):
        cdp = self.cdp
        # Exposure, auto exposure first, the rest under "More"
        self.assertEqual(
            cdp.eval("[...document.querySelectorAll('#props-main label')]"
                     ".map((l) => l.htmlFor)"),
            ["prop-exposure", "prop-auto_exposure"])
        more = cdp.eval("[...document.querySelectorAll('#props-more label')]"
                        ".map((l) => l.htmlFor)")
        self.assertIn("prop-pattern", more)
        self.assertTrue(
            cdp.eval("document.getElementById('props-none').hidden"))

        # Number box => server
        cdp.eval("{ const n = document.getElementById('prop-exposure-value');"
                 "n.value = '2500'; n.dispatchEvent(new Event('change')) }")
        deadline = time.time() + 5
        while self.prop_values()["exposure"] != 2500:
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        # Log scale slider follows
        self.assertGreater(
            cdp.eval("+document.getElementById('prop-exposure').value"), 500)

        # Server side change => control
        self.session.imager_properties.set_disp_properties({"pattern": 3})
        cdp.wait("document.getElementById('prop-pattern-value').value === '3'",
                 what="pattern pushed")

        # Auto exposure disables exposure
        cdp.click("#prop-auto_exposure")
        cdp.wait("document.getElementById('prop-exposure').disabled",
                 what="exposure disabled")
        self.assertTrue(self.prop_values()["auto_exposure"])
        cdp.click("#prop-auto_exposure")
        cdp.wait("!document.getElementById('prop-exposure').disabled",
                 what="exposure enabled")
        self.assertFalse(self.prop_values()["auto_exposure"])

    def test_bad_value(self):
        cdp = self.cdp
        self.allowed_errors.append(
            r"status of 400 .*/api/v1/imager/properties")
        # Server rejects: error shown, control back to the real value
        set_max = (
            "{ pyuscope.state.imager.schema.find((p) => p.name === 'pattern').max = %d;"
            "document.getElementById('prop-pattern-value').max = %d; }")
        cdp.eval(set_max % (99, 99))
        try:
            cdp.eval(
                "{ const n = document.getElementById('prop-pattern-value');"
                "n.value = '99'; n.dispatchEvent(new Event('change')) }")
            cdp.wait("!document.getElementById('toast').hidden",
                     what="error toast")
            self.assertIn(
                "pattern",
                cdp.eval("document.getElementById('toast').textContent"))
            cdp.wait(
                "document.getElementById('prop-pattern-value').value === '%d'"
                % self.prop_values()["pattern"],
                what="value restored")
        finally:
            cdp.eval(set_max % (25, 25))

    def test_video(self):
        self.cdp.wait(
            "pyuscope.video.state === 'live'"
            " && pyuscope.video.info && pyuscope.video.frames > 3",
            what="gst video")
        self.assertTrue(
            self.cdp.eval(
                "document.getElementById('video-info').textContent.includes(' of ')"
            ))


if __name__ == "__main__":
    unittest.main()
