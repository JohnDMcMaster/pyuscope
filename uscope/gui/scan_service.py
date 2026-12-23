from uscope.scan_runner import ScanRunnerListener, complete_hconfigs
from uscope.operations import OperationBusy

from PyQt5.QtCore import QObject, pyqtSignal


class QScanRunnerListener(QObject, ScanRunnerListener):
    """
    Delivers scan runner events to the GUI thread
    """
    scanStarted = pyqtSignal(dict)
    scanProgress = pyqtSignal(dict)
    scanDone = pyqtSignal(dict, dict)
    queueDone = pyqtSignal(list)

    def scan_started(self, hconfig):
        self.scanStarted.emit(hconfig)

    def scan_progress(self, state):
        self.scanProgress.emit(state)

    def scan_done(self, hconfig, result):
        self.scanDone.emit(hconfig, result)

    def queue_done(self, results):
        self.queueDone.emit(results)


class ScanService(QObject):
    """
    ac.scan: runs scan queues for any tab or script, independent of which
    tabs are loaded. GUI thread only
    Tabs follow runningChanged / listener signals for their own UI
    """
    # True when a queue starts, False when it finishes
    runningChanged = pyqtSignal(bool)

    def __init__(self, ac):
        super().__init__()
        self.ac = ac
        # Settings supplied by whichever tab owns them
        # () => bool: stop the queue at the first failed scan (Batch)
        self.abort_on_failure = lambda: False
        # () => bool: post-process (stitch) completed scans (scan options)
        self.post_process_enabled = lambda: False
        # () => pconfig["ipp"] for a manual stitch, None if no scan options
        self.post_process_ippj = None
        # [() => list of str]: "Start scan?" confirmation lines (ex: stacking)
        self.settings_summaries = []
        # Where scans are set up (Panorama tab), None if not loaded:
        # active_planner_widget(), set_xy2p_corners(), set_xy3p_corners(),
        # planner_widget_xy2p / planner_widget_xy3p
        self.planner = None
        self.listener = QScanRunnerListener()
        self.listener.scanProgress.connect(self._scan_progress)
        self.listener.scanDone.connect(self._scan_done)
        self.listener.queueDone.connect(self._queue_done)
        self.ac.scan_runner.add_listener(self.listener)

    def is_running(self):
        return self.ac.scan_runner.is_running()

    def pause(self):
        self.ac.scan_runner.pause()

    def unpause(self):
        self.ac.scan_runner.unpause()

    def is_paused(self):
        return self.ac.scan_runner.is_paused()

    def run(self, hconfigs, parent=None):
        """
        hconfig["pconfig"]: planner config
        hconfig["callback_done"]: callback
        hconfig["out_dir_config"]: out_dir_config
        Every callback_done gets exactly one result, including refusal ("busy")
        """
        hconfigs = list(hconfigs)
        if not hconfigs:
            return
        idle = self.ac.is_idle() if parent is None else self.ac.is_idle(parent=parent)
        if not idle:
            complete_hconfigs(hconfigs, {"result": "busy"})
            return

        # Reserve through startup. Once run() returns the runner's busy
        # source covers the queue, including its cleanup.
        reservation = None
        operations = getattr(self.ac, "operations", None)
        if operations is not None:
            try:
                reservation = operations.reserve("scan", "A scan is starting",
                                                 parent=parent)
            except OperationBusy as e:
                complete_hconfigs(hconfigs, {"result": "busy", "reason": str(e)})
                return
        # scan_runner.run() completes the requests itself if it raises
        submitted = False
        try:
            self.runningChanged.emit(True)
            self.ac.control_scroll.enable_user_controls(False)
            abort_on_failure = self.abort_on_failure()
            submitted = True
            self.ac.scan_runner.run(hconfigs,
                                    dry=False,
                                    abort_on_failure=abort_on_failure)
        except BaseException as e:
            if not submitted:
                complete_hconfigs(hconfigs, {
                    "result": "init_failure",
                    "exception": e
                })
            self._queue_done([])
            raise
        finally:
            if reservation is not None:
                reservation.release()

    def _scan_progress(self, state):
        if state["type"] == "image":
            self.ac.log('Captured: %s' % (state["image_filename_rel"], ))
            progress = self.ac.scan_runner.progress_ts()
            if progress:
                self.ac.log('%s' % (progress["eta_message"], ))

    def _scan_done(self, hconfig, result):
        if result["result"] != "ok" or hconfig["dry"]:
            return
        if self.post_process_enabled():
            # Only as the scan itself asks for, not because of the Panorama
            # tab: scans from elsewhere (scripts) don't
            ippj = hconfig["pconfig"].get("ipp")
            if ippj:
                self.ac.stitch_add(hconfig["out_dir"], ippj)

    def _queue_done(self, _results):
        self.runningChanged.emit(False)
        self.ac.control_scroll.enable_user_controls(True)
