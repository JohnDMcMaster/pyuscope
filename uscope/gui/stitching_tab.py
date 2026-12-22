"""
Stitching tab: local (Fiji, xystitch) stitches: running, queued and recently
finished ones (see uscope/local_stitch.py)
Jobs on a stitch server are in the xystitch tab, CloudStitch uploads are
emailed when done
"""

from uscope import local_stitch
from uscope.gui.widgets import ArgusTab

from PyQt5.QtCore import *
from PyQt5.QtGui import *
from PyQt5.QtWidgets import *

import os
import time


def format_started(started):
    if started is None:
        return ""
    t = time.localtime(started)
    today = time.localtime()[:3] == t[:3]
    return time.strftime("%H:%M:%S" if today else "%Y-%m-%d %H:%M", t)


class LocalStitchTab(ArgusTab):
    COLUMNS = ("Scan", "Kind", "State", "Started", "Elapsed", "Result")
    STATES = {
        "running": "Running",
        "queued": "Queued",
        "done": "Done",
        "failed": "Failed",
    }
    # Seconds, while the tab is shown
    POLL = 1.0
    LOG_TAIL = 64 * 1024

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.jobs = []
        self.last_refresh = 0
        # Shown log: file name, (size, mtime)
        self.log_fn = None
        self.log_stat = None

    def _initUI(self):
        layout = QVBoxLayout()

        self.summary_label = QLabel("")
        layout.addWidget(self.summary_label)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        layout.addWidget(self.table, 2)

        row = QHBoxLayout()
        self.job_buttons = {}
        for label, slot, tip in (
            ("Show log", self.show_log_clicked, "Stitch log, below"),
            ("Open scan", self.open_scan_clicked, "Open the scan directory"),
            ("Open result", self.open_result_clicked,
             "Open the stitched image / directory"),
            ("Remove from queue", self.remove_clicked,
             "Don't run a queued stitch. The scan isn't changed"),
        ):
            pb = QPushButton(label)
            pb.setToolTip(tip)
            pb.clicked.connect(slot)
            row.addWidget(pb)
            self.job_buttons[label] = pb
        row.addStretch()
        layout.addLayout(row)

        self.log_te = QPlainTextEdit()
        self.log_te.setReadOnly(True)
        self.log_te.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.log_te.setPlaceholderText("Select a stitch and Show log")
        layout.addWidget(self.log_te, 1)

        self.setLayout(layout)
        self.selection_changed()

    def _post_ui_init(self):
        self.ac.localStitchChanged.connect(self.status_changed)
        self.refresh()

    def status_changed(self, _text):
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def _poll_misc(self):
        if (self.isVisible()
                and time.monotonic() - self.last_refresh >= self.POLL):
            self.refresh()

    def refresh(self):
        thread = self.ac.local_stitch_thread
        if thread is None:
            return
        self.last_refresh = time.monotonic()
        self.set_jobs(thread.jobs())
        if self.log_fn:
            self.update_log()

    def row_text(self, job):
        elapsed = job.get("elapsed")
        if job["state"] == "failed":
            # Can be a multi line exception
            result = " ".join((job.get("error") or "see log").split())
        else:
            result = job.get("output") or ""
            if result.startswith(job["scan_dir"] + os.sep):
                result = os.path.relpath(result, job["scan_dir"])
        return (job["name"], local_stitch.KINDS[job["kind"]],
                self.STATES[job["state"]], format_started(job.get("started")),
                "" if elapsed is None else
                local_stitch.format_elapsed(elapsed), result)

    def set_jobs(self, jobs):
        selected = self.selected_job()
        moved = [job["fn"] for job in jobs] != [job["fn"] for job in self.jobs]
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
            self.table.clearSelection()
            for row, job in enumerate(jobs):
                if selected and job["fn"] == selected["fn"]:
                    self.table.selectRow(row)
        running = sum(1 for job in jobs if job["state"] == "running")
        queued = sum(1 for job in jobs if job["state"] == "queued")
        self.summary_label.setText("Local stitches: %u running, %u queued" %
                                   (running, queued))
        self.selection_changed()

    def selected_job(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows or rows[0].row() >= len(self.jobs):
            return None
        return self.jobs[rows[0].row()]

    def job_log_fn(self, job):
        return os.path.join(job["scan_dir"], local_stitch.LOG_FN)

    def selection_changed(self):
        job = self.selected_job()
        output = job.get("output") if job else None
        enabled = {
            "Show log": job is not None
            and os.path.exists(self.job_log_fn(job)),
            "Open scan": job is not None and os.path.isdir(job["scan_dir"]),
            "Open result": bool(output) and os.path.exists(output),
            "Remove from queue": job is not None and job["state"] == "queued",
        }
        for label, pb in self.job_buttons.items():
            pb.setEnabled(enabled[label])

    def show_log_clicked(self):
        job = self.selected_job()
        if job:
            self.log_fn = self.job_log_fn(job)
            self.log_stat = None
            self.update_log()

    def update_log(self):
        """Follows the log of a running stitch"""
        try:
            stat = os.stat(self.log_fn)
            key = (stat.st_size, stat.st_mtime)
            if key == self.log_stat:
                return
            with open(self.log_fn, "rb") as f:
                f.seek(max(0, stat.st_size - self.LOG_TAIL))
                text = f.read().decode("utf-8", errors="replace")
        except OSError as e:
            key = None
            text = str(e)
        self.log_stat = key
        self.log_te.setPlainText(text)
        self.log_te.moveCursor(QTextCursor.End)
        self.log_te.moveCursor(QTextCursor.StartOfLine)

    def open_scan_clicked(self):
        job = self.selected_job()
        if job:
            QDesktopServices.openUrl(QUrl.fromLocalFile(job["scan_dir"]))

    def open_result_clicked(self):
        job = self.selected_job()
        if job and job.get("output"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(job["output"]))

    def remove_clicked(self):
        job = self.selected_job()
        if not job:
            return
        if not self.ac.local_stitch_thread.cancel(job["fn"]):
            self.ac.log("Local stitch: %s already started" %
                        local_stitch.describe(job))
        self.refresh()
