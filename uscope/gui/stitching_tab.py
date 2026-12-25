"""
Stitching tab: recent scans that were marked for stitching and the state of
each stitch engine, from the scan directories (see uscope/stitch.py)
Launches stitches, also of scans taken earlier. Jobs on a stitch server are
in the xystitch tab
"""

from uscope import stitch
from uscope import stitch_queue
from uscope.gui.widgets import ArgusTab
from uscope.threads import ShutdownPhase, SimpleThread

from PyQt5.QtCore import *
from PyQt5.QtGui import *
from PyQt5.QtWidgets import *

import os
import threading
import time
import traceback


class StitchListSignals(QObject):
    # Rows, see StitchLister.rows()
    changed = pyqtSignal(object)


class StitchLister(SimpleThread):
    """Reads the scan directories, can take a while"""
    # Seconds, while the tab is shown
    POLL = 5.0

    def __init__(self, ac, signals):
        super().__init__()
        self.ac = ac
        self.signals = signals
        self.lister = stitch.ScanLister(ac.bc.get_scan_dir())
        # Scans launched from elsewhere than the scan data directory
        self.extra = []
        self.stopping = False
        self.shown = False
        self.wake = threading.Event()

    def shutdown_request(self, phase):
        if phase == ShutdownPhase.FINAL:
            self.stopping = True
            self.wake.set()

    def add_scan(self, scan_dir):
        if scan_dir not in self.extra:
            self.extra.append(scan_dir)

    def rows(self):
        """
        Running, queued (next first), pending, then the others by scan
        (latest first): stitch.make_status() dicts with
        "scan_dir", "name", "aborted", "engine"
        """
        for _fn, job in stitch_queue.queue_jobs(
                self.ac.local_stitch_thread.queue_dir):
            self.add_scan(job["scan_dir"])
        rows = []
        for scan in self.lister.scans(extra=list(self.extra)):
            for name, status in scan["engines"].items():
                rows.append(
                    dict(status,
                         scan_dir=scan["scan_dir"],
                         name=scan["name"],
                         aborted=scan["aborted"],
                         engine=name))
        order = ("running", "queued", "pending")

        def key(row):
            if row["state"] not in order:
                return (len(order), "")
            # Queue file names sort by time
            return (order.index(row["state"]), row.get("job") or "")

        return sorted(rows, key=key)

    def run(self):
        while not self.stopping:
            self.wake.wait(self.POLL if self.shown else None)
            self.wake.clear()
            if self.stopping:
                return
            try:
                self.signals.changed.emit(self.rows())
            except Exception:
                traceback.print_exc()


class LocalStitchTab(ArgusTab):
    COLUMNS = ("Scan", "Engine", "State", "Elapsed")
    STATES = {
        "requested": "Not stitched",
        "pending": "Processing",
        "queued": "Queued",
        "running": "Running",
        "submitted": "Submitted",
        "done": "Done",
        "failed": "Failed",
        "skipped": "Skipped",
        "removed": "Removed",
    }
    # Seconds, while the tab is shown: elapsed time, log
    POLL = 1.0
    LOG_TAIL = 64 * 1024

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.jobs = []
        self.last_refresh = 0
        # Follow this job even if rows reorder or the engine starts later.
        self.log_job = None
        self.log_stat = None
        self.signals = StitchListSignals()
        self.signals.changed.connect(self.set_jobs)
        self.lister = StitchLister(self.ac, self.signals)

    def _initUI(self):
        self.splitter = QSplitter(Qt.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(8)
        self.splitter.setStyleSheet("""
            QSplitter::handle:vertical { background: palette(mid); }
            QSplitter::handle:vertical:hover { background: palette(highlight); }
        """)
        scans = QWidget()
        layout = QVBoxLayout(scans)
        layout.setContentsMargins(0, 0, 0, 0)

        self.summary_label = QLabel("")
        layout.addWidget(self.summary_label)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        # Two line states (aborted scans)
        self.table.verticalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        layout.addWidget(self.table, 1)

        row = QHBoxLayout()
        self.job_buttons = {}
        for label, slot, tip in (
            ("Show log", self.show_log_clicked,
             "Follow the latest 64 KiB of stitch output below. Scroll up to pause."),
            ("Open full log", self.open_log_clicked,
             "Open the complete stitch log in the default text viewer"),
            ("Open scan", self.open_scan_clicked, "Open the scan directory"),
            ("Open result", self.open_result_clicked,
             "Open the stitched image / directory"),
            ("Remove from queue", self.remove_clicked,
             "Don't run queued stitches. The scans aren't changed"),
        ):
            pb = QPushButton(label)
            pb.setToolTip(tip)
            pb.clicked.connect(slot)
            row.addWidget(pb)
            self.job_buttons[label] = pb
        row.addStretch()
        layout.addLayout(row)

        row = QHBoxLayout()
        row.addWidget(QLabel("Stitch with"))
        self.engine_cb = QComboBox()
        self.engine_cb.addItem("Engine listed", None)
        for engine in stitch.ENGINES.values():
            self.engine_cb.addItem(engine.title, engine.name)
        self.engine_cb.setToolTip(
            "Engine listed: what the scan was marked for")
        row.addWidget(self.engine_cb)
        self.stitch_pb = QPushButton("Stitch selected")
        self.stitch_pb.setToolTip(
            "Stitch the selected scans, also again. Replaces previous output")
        self.stitch_pb.clicked.connect(self.stitch_clicked)
        row.addWidget(self.stitch_pb)
        self.stitch_scan_pb = QPushButton("Stitch scan...")
        self.stitch_scan_pb.setToolTip("Pick any scan directory")
        self.stitch_scan_pb.clicked.connect(self.stitch_scan_clicked)
        row.addWidget(self.stitch_scan_pb)
        row.addStretch()
        layout.addLayout(row)

        self.log_te = QPlainTextEdit()
        self.log_te.setReadOnly(True)
        self.log_te.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.log_te.setPlaceholderText("Select a stitch and Show log")
        self.splitter.addWidget(scans)
        self.splitter.addWidget(self.log_te)
        self.splitter.handle(1).setToolTip("Drag to resize the stitch log")
        self.splitter.setSizes([700, 300])

        outer = QVBoxLayout(self)
        outer.addWidget(self.splitter)
        self.selection_changed()

    def update_engines(self):
        """Gray out what can't be used here, the tooltip says why"""
        for info in stitch.engine_info():
            i = self.engine_cb.findData(info["name"])
            why = info["unavailable"]
            self.engine_cb.model().item(i).setEnabled(not why)
            self.engine_cb.setItemData(i, why, Qt.ToolTipRole)

    def _post_ui_init(self):
        self.ac.localStitchChanged.connect(self.status_changed)
        self.lister.start()

    def _shutdown_request(self, phase):
        self.lister.shutdown_request(phase)

    def _shutdown_join(self):
        if self.lister.is_alive():
            self.lister.shutdown_join(timeout=1.0)

    def status_changed(self, _text):
        if self.isVisible():
            self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.lister.shown = True
        self.update_engines()
        self.refresh()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.lister.shown = False

    def _poll_misc(self):
        if (self.isVisible()
                and time.monotonic() - self.last_refresh >= self.POLL):
            self.last_refresh = time.monotonic()
            if any(job["state"] == "running" for job in self.jobs):
                self.set_jobs(self.jobs)
            if self.log_job:
                self.update_log()

    def refresh(self):
        """set_jobs() is called once the scans were read"""
        self.lister.wake.set()

    def row_text(self, job):
        elapsed = job.get("elapsed")
        if job["state"] == "running" and job.get("started"):
            elapsed = max(0, time.time() - job["started"])
        state = self.STATES[job["state"]]
        if job.get("aborted"):
            state += "\nAborted scan"
        title = ("Processing" if job["engine"] == "processing" else
                 stitch.ENGINES[job["engine"]].title)
        return (job["name"], title, state,
                "" if elapsed is None else
                stitch_queue.format_elapsed(elapsed))

    @staticmethod
    def job_key(job):
        return job["scan_dir"], job["engine"]

    def set_jobs(self, jobs):
        """jobs: StitchLister.rows()"""
        selected = {self.job_key(job) for job in self.selected_jobs()}
        moved = [self.job_key(job)
                 for job in jobs] != [self.job_key(job) for job in self.jobs]
        self.jobs = jobs
        self.table.setRowCount(len(jobs))
        for row, job in enumerate(jobs):
            for col, text in enumerate(self.row_text(job)):
                item = self.table.item(row, col)
                if item is None:
                    item = QTableWidgetItem()
                    self.table.setItem(row, col, item)
                if item.text() != text:
                    item.setText(text)
                    item.setToolTip(text)
            self.table.item(row, 0).setToolTip(job["scan_dir"])
        if moved:
            selection = QItemSelection()
            for row, job in enumerate(jobs):
                if self.job_key(job) in selected:
                    index = self.table.model().index(row, 0)
                    selection.select(index, index)
            self.table.selectionModel().select(
                selection, QItemSelectionModel.ClearAndSelect
                | QItemSelectionModel.Rows)
        running = sum(1 for job in jobs if job["state"] == "running")
        queued = sum(1 for job in jobs if job["state"] == "queued")
        self.summary_label.setText("Local stitches: %u running, %u queued" %
                                   (running, queued))
        self.selection_changed()

    def selected_jobs(self, *states):
        """states: only jobs in one of these"""
        rows = sorted(index.row()
                      for index in self.table.selectionModel().selectedRows())
        return [
            self.jobs[row] for row in rows if row < len(self.jobs) and (
                not states or self.jobs[row]["state"] in states)
        ]

    def selected_job(self):
        """None unless exactly one is selected"""
        jobs = self.selected_jobs()
        return jobs[0] if len(jobs) == 1 else None

    def job_log_fn(self, job):
        return stitch.find_log(job["scan_dir"], job["engine"])

    def selection_changed(self):
        job = self.selected_job()
        output = job.get("output") if job else None
        has_log = job is not None and self.job_log_fn(job) is not None
        enabled = {
            "Show log": has_log,
            "Open full log": has_log,
            "Open scan": job is not None and os.path.isdir(job["scan_dir"]),
            "Open result": bool(output) and os.path.exists(output),
            "Remove from queue": bool(self.selected_jobs("queued")),
        }
        for label, pb in self.job_buttons.items():
            pb.setEnabled(enabled[label])
        self.stitch_pb.setEnabled(any(j["engine"] != "processing"
                                      for j in self.selected_jobs()))

    def show_log_clicked(self):
        job = self.selected_job()
        if job:
            self.log_job = job
            self.log_stat = None
            self.update_log()

    def open_log_clicked(self):
        job = self.selected_job()
        fn = self.job_log_fn(job) if job else None
        if fn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.abspath(fn)))

    def update_log(self):
        """Follow the job's latest output unless the user scrolled back."""
        scroll = self.log_te.verticalScrollBar()
        if self.log_stat and scroll.value() < scroll.maximum():
            return
        fn = self.job_log_fn(self.log_job)
        if not fn:
            return
        try:
            stat = os.stat(fn)
            key = (fn, stat.st_size, stat.st_mtime_ns)
            if key == self.log_stat:
                return
            with open(fn, "rb") as f:
                f.seek(max(0, stat.st_size - self.LOG_TAIL))
                text = f.read(self.LOG_TAIL).decode("utf-8", errors="replace")
        except OSError as e:
            key = None
            text = str(e)
        self.log_stat = key
        self.log_te.setToolTip(fn)
        self.log_te.setPlainText(text)
        self.log_te.moveCursor(QTextCursor.End)
        self.log_te.moveCursor(QTextCursor.StartOfLine)
        scroll.setValue(scroll.maximum())

    def open_scan_clicked(self):
        job = self.selected_job()
        if job:
            QDesktopServices.openUrl(QUrl.fromLocalFile(job["scan_dir"]))

    def open_result_clicked(self):
        job = self.selected_job()
        if job and job.get("output"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(job["output"]))

    def stitch_clicked(self):
        scans = {}
        for job in self.selected_jobs():
            if job["engine"] == "processing":
                continue
            names = scans.setdefault(job["scan_dir"], [])
            name = self.engine_cb.currentData() or job["engine"]
            if name not in names:
                names.append(name)
        self.stitch_scans(scans)

    def stitch_scan_clicked(self):
        scan_dir = QFileDialog.getExistingDirectory(
            None, "Scan directory to stitch", self.ac.bc.get_scan_dir(),
            QFileDialog.ShowDirsOnly)
        if not scan_dir:
            return
        name = self.engine_cb.currentData()
        names = [name] if name else stitch.marked_engines(scan_dir)
        if not names:
            titles = [engine.title for engine in stitch.ENGINES.values()]
            title, ok = QInputDialog.getItem(
                self, "Stitch scan",
                "%s wasn't marked for stitching. Stitch with" %
                stitch.scan_name(scan_dir), titles, 0, False)
            if not ok:
                return
            names = [list(stitch.ENGINES)[titles.index(title)]]
        self.stitch_scans({scan_dir: names})

    def stitch_scans(self, scans):
        """scans: {scan directory: [engine name]}"""
        outputs = []
        for scan_dir, names in scans.items():
            outputs += stitch.outputs(scan_dir, names)
        if outputs:
            ret = QMessageBox.question(
                self, "Stitch again?",
                "This replaces the previous result:\n\n%s" %
                "\n".join(outputs), QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel)
            if ret != QMessageBox.Yes:
                return
        lines = []
        for scan_dir, names in scans.items():
            self.lister.add_scan(scan_dir)
            for name, why in self.ac.stitch_scan(scan_dir, names):
                lines.append("%s: %s" % (stitch.describe(scan_dir, name), why))
        self.refresh()
        if lines:
            QMessageBox.warning(self, "Not stitched", "\n".join(lines))

    def remove_clicked(self):
        for job in self.selected_jobs("queued"):
            if not (job.get("job")
                    and self.ac.local_stitch_thread.cancel(job["job"])):
                self.ac.log("Local stitch: %s already started" %
                            stitch.describe(job["scan_dir"], job["engine"]))
        self.refresh()
