"""
xystitch tab: jobs on the xystitch stitch server (see uscope/xystitch.py)
Only loaded if a server is configured

Talks to the server from its own thread so a slow or unreachable server
can't stall the GUI. Results of jobs sent from here (scan post-processing
with xystitch "Remote") are downloaded into their scan directory when done
"""

from uscope.gui.widgets import ArgusTab
from uscope.threads import CommandThreadBase, ShutdownPhase, SimpleThread
from uscope import stitch
from uscope import xystitch

from PyQt5.QtCore import *
from PyQt5.QtGui import *
from PyQt5.QtWidgets import *

import os
import time


class XystitchSignals(QObject):
    log_msg = pyqtSignal(str)
    # {"jobs": [job + "local_dir"], "server": , "whoami": , "error": str}
    jobsChanged = pyqtSignal(object)
    # job id, text
    jobLog = pyqtSignal(str, str)


class XystitchWorker(CommandThreadBase, SimpleThread):
    """
    Plain (daemon) thread: a request in flight at shutdown doesn't hold
    up Argus
    """
    # Seconds between refreshes
    POLL_ACTIVE = 5.0
    POLL_IDLE = 30.0

    def __init__(self, microscope, signals):
        SimpleThread.__init__(self)
        CommandThreadBase.__init__(self, microscope)
        self.signals = signals
        self.client = None
        self.last_refresh = None
        self.active = False
        self.auto_download = True
        # Don't retry a failing download every poll
        self.download_tried = set()
        self.command_map = {
            "refresh": self._cmd_refresh,
            "cancel": self._cmd_cancel,
            "retry": self._cmd_retry,
            "delete": self._cmd_delete,
            "download": self._cmd_download,
            "log": self._cmd_log,
        }

    def log(self, msg=""):
        self.signals.log_msg.emit(msg)

    def get_client(self):
        if self.client is None:
            self.client = xystitch.get_client(timeout=30.0)
        return self.client

    def loop_poll(self):
        period = self.POLL_ACTIVE if self.active else self.POLL_IDLE
        if self.last_refresh is None or time.time(
        ) - self.last_refresh >= period:
            self._cmd_refresh()

    def refresh(self):
        self.command("refresh")

    def _cmd_refresh(self):
        self.last_refresh = time.time()
        ret = {
            "url": None,
            "jobs": [],
            "server": None,
            "whoami": None,
            "error": None
        }
        try:
            client = self.get_client()
            ret["url"] = client.url
            ret["whoami"] = client.whoami()
            ret["server"] = client.server()
            jobs = client.jobs()
        except Exception as e:
            ret["error"] = str(e)
            self.signals.jobsChanged.emit(ret)
            return
        registry = xystitch.registry_read()
        for job in jobs:
            entry = registry.get(job["id"])
            if entry and entry.get("url") == client.url:
                job["local_dir"] = entry["dir"]
                self.update_receipt(job)
        ret["jobs"] = jobs
        self.active = any(job["state"] not in xystitch.FINAL_STATES
                          for job in jobs)
        self.signals.jobsChanged.emit(ret)
        if self.auto_download:
            self.download_finished(jobs)

    def update_receipt(self, job):
        """
        The scan directory also tells what became of the job. Finished ones
        are updated when downloaded
        """
        directory = job["local_dir"]
        receipt = xystitch.receipt_read(directory)
        if (receipt.get("job") != job["id"] or job["state"] == "uploading"
                or receipt.get("state") == job["state"]
                or receipt.get("results")):
            return
        try:
            xystitch.receipt_update(directory,
                                    state=job["state"],
                                    error=job.get("error"),
                                    reasons=job.get("reasons"),
                                    time_end=job.get("finished"))
        except OSError as e:
            self.log(f"xystitch: job {job['id']}: {e}")

    def download_finished(self, jobs):
        for job in jobs:
            directory = job.get("local_dir")
            if (job["state"] not in ("done", "rejected") or not directory
                    or job["id"] in self.download_tried
                    or not os.path.isdir(directory)
                    # Ex: a local stitch writing to the same place
                    or stitch.active(directory)):
                continue
            receipt = xystitch.receipt_read(directory)
            # Sent again since: that job's results are the ones wanted
            if receipt.get("job") != job["id"] or receipt.get("results"):
                continue
            self.download_tried.add(job["id"])
            self._cmd_download(job["id"], directory)

    def _cmd_cancel(self, job_id):
        job = self.get_client().cancel(job_id)
        self.log(f"xystitch: job {job_id}: {xystitch.describe(job)}")
        self._cmd_refresh()

    def _cmd_retry(self, job_id):
        job = self.get_client().submit(job_id)
        self.download_tried.discard(job_id)
        self.log(f"xystitch: job {job_id}: {xystitch.describe(job)}")
        self._cmd_refresh()

    def _cmd_delete(self, job_id):
        self.get_client().delete(job_id)
        self.log(f"xystitch: deleted job {job_id}")
        self._cmd_refresh()

    def _cmd_download(self, job_id, directory):
        client = self.get_client()
        try:
            job = client.job(job_id)
            xystitch.download_remote(client, job, directory, log=self.log)
        except Exception as e:
            self.log(f"xystitch: job {job_id}: download failed: {e}")

    def _cmd_log(self, job_id):
        client = self.get_client()
        parts = []
        offset = 0
        while True:
            text, next_offset = client.log(job_id, offset)
            parts.append(text)
            if next_offset == offset:
                break
            offset = next_offset
        self.signals.jobLog.emit(job_id, "".join(parts))


class XystitchTab(ArgusTab):
    COLUMNS = ("Name", "State", "Created", "Owner", "Scan directory")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.jobs = []
        self.log_job = None
        self.signals = XystitchSignals()
        self.signals.log_msg.connect(self.ac.log)
        self.signals.jobsChanged.connect(self.jobs_changed)
        self.signals.jobLog.connect(self.job_log)
        self.worker = XystitchWorker(self.ac.microscope, self.signals)

    def _initUI(self):
        layout = QVBoxLayout()

        row = QHBoxLayout()
        self.server_label = QLabel("Server: connecting...")
        self.server_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(self.server_label)
        row.addStretch()
        self.auto_download_cb = QCheckBox("Download results when done")
        self.auto_download_cb.setToolTip(
            "Into the scan directory (xystitch/) of jobs sent by this microscope"
        )
        self.auto_download_cb.setChecked(True)
        self.auto_download_cb.stateChanged.connect(self.auto_download_changed)
        row.addWidget(self.auto_download_cb)
        pb = QPushButton("Refresh")
        pb.clicked.connect(self.worker.refresh)
        row.addWidget(pb)
        layout.addLayout(row)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        layout.addWidget(self.table)

        row = QHBoxLayout()
        self.job_buttons = {}
        for label, slot, tip in (
            ("Show log", self.show_log_clicked, "Stitch log"),
            ("Download", self.download_clicked,
             "Fetch the results into the scan directory"),
            ("Open results", self.open_clicked,
             "Open the downloaded results"),
            ("Cancel", self.cancel_clicked, "Stop a queued or running job"),
            ("Retry", self.retry_clicked,
             "Stitch a rejected, failed or cancelled job again"),
            ("Delete", self.delete_clicked, "Remove the job from the server"),
        ):
            pb = QPushButton(label)
            pb.setToolTip(tip)
            pb.clicked.connect(slot)
            row.addWidget(pb)
            self.job_buttons[label] = pb
        row.addStretch()
        pb = QPushButton("Stitch directory...")
        pb.setToolTip(
            "Post-process a scan directory and stitch it on the server")
        pb.clicked.connect(self.stitch_dir_clicked)
        row.addWidget(pb)
        layout.addLayout(row)

        self.log_te = QPlainTextEdit()
        self.log_te.setReadOnly(True)
        self.log_te.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.log_te.setPlaceholderText("Select a job and Show log")
        layout.addWidget(self.log_te)

        self.setLayout(layout)
        self.selection_changed()

    def _post_ui_init(self):
        self.worker.start()

    def _shutdown_request(self, phase):
        if phase == ShutdownPhase.FINAL:
            self.worker.shutdown_request(phase)

    def _shutdown_join(self):
        if self.worker.is_alive():
            self.worker.shutdown_join(timeout=1.0)

    def _cache_save(self, cachej):
        cachej["xystitch"] = {
            "auto_download": self.auto_download_cb.isChecked(),
        }

    def _cache_load(self, cachej):
        self.auto_download_cb.setChecked(
            cachej.get("xystitch", {}).get("auto_download", True))

    def auto_download_changed(self, _state):
        self.worker.auto_download = self.auto_download_cb.isChecked()

    def jobs_changed(self, j):
        if j["error"]:
            self.server_label.setText(f"Server: ERROR: {j['error']}")
            return
        server = j["server"]
        whoami = j["whoami"]
        self.server_label.setText(
            "Server: %s as %s%s: %u running, %u queued" %
            (j["url"], whoami["name"],
             " (admin)" if whoami.get("admin") else "", server["running"],
             server["queued"]))

        selected = self.selected_job()
        selected_id = selected["id"] if selected else None
        self.jobs = sorted(j["jobs"],
                           key=lambda job: job.get("created") or "",
                           reverse=True)
        self.table.setRowCount(len(self.jobs))
        for row, job in enumerate(self.jobs):
            directory = job.get("local_dir") or ""
            state = xystitch.describe(job)
            if directory and xystitch.results_downloaded(
                    directory, job["id"]):
                state += " (downloaded)"
            for col, text in enumerate(
                (job["name"], state, (job.get("created") or "").replace(
                    "T", " ").split("+")[0], job.get("owner") or "",
                 directory)):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(row, col, item)
        if selected_id is not None:
            for row, job in enumerate(self.jobs):
                if job["id"] == selected_id:
                    self.table.selectRow(row)
                    break
        self.selection_changed()

    def selected_job(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows or rows[0].row() >= len(self.jobs):
            return None
        return self.jobs[rows[0].row()]

    def selection_changed(self):
        job = self.selected_job()
        state = job["state"] if job else None
        directory = job.get("local_dir") if job else None
        enabled = {
            "Show log": job is not None,
            "Download": state in ("done", "rejected"),
            "Open results": bool(directory) and os.path.isdir(
                os.path.join(directory, xystitch.OUT_DIR)),
            "Cancel": state in ("queued", "running"),
            "Retry": state in ("rejected", "failed", "cancelled"),
            "Delete": job is not None and state != "running",
        }
        for label, pb in self.job_buttons.items():
            pb.setEnabled(enabled[label])

    def show_log_clicked(self):
        job = self.selected_job()
        if job:
            self.log_job = job["id"]
            self.log_te.setPlainText(f"Fetching log of {job['name']}...")
            self.worker.command("log", job["id"])

    def job_log(self, job_id, text):
        if job_id != self.log_job:
            return
        self.log_te.setPlainText(text or "(empty)")
        self.log_te.moveCursor(QTextCursor.End)

    def download_clicked(self):
        job = self.selected_job()
        if not job:
            return
        directory = job.get("local_dir")
        if not directory or not os.path.isdir(directory):
            directory = QFileDialog.getExistingDirectory(
                None, "Scan directory to put xystitch/ results in",
                self.ac.microscope.bc.get_scan_dir(), QFileDialog.ShowDirsOnly)
            if not directory:
                return
        self.worker.command("download", job["id"], directory)

    def open_clicked(self):
        job = self.selected_job()
        if job and job.get("local_dir"):
            QDesktopServices.openUrl(
                QUrl.fromLocalFile(
                    os.path.join(job["local_dir"], xystitch.OUT_DIR)))

    def cancel_clicked(self):
        job = self.selected_job()
        if job:
            self.worker.command("cancel", job["id"])

    def retry_clicked(self):
        job = self.selected_job()
        if job:
            self.worker.command("retry", job["id"])

    def delete_clicked(self):
        job = self.selected_job()
        if not job:
            return
        ret = QMessageBox.question(
            self, "Delete job?",
            f"Delete job {job['name']} and its results from the server?",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if ret == QMessageBox.Yes:
            self.worker.command("delete", job["id"])

    def stitch_dir_clicked(self):
        if self.ac.scan.post_process_ippj is None:
            self.ac.log("xystitch: no scan post-processing options loaded")
            return
        directory = QFileDialog.getExistingDirectory(
            None, "Scan directory to stitch",
            self.ac.microscope.bc.get_scan_dir(), QFileDialog.ShowDirsOnly)
        if not directory:
            return
        # Same processing as a scan, but only this stitch
        ippj = dict(self.ac.scan.post_process_ippj())
        ippj.update(xystitch="remote", cloud_stitch=False, fiji_stitch=False)
        self.ac.stitch_add(directory, ippj)
        # Shows up once it is processed and uploading
        self.worker.active = True
