"""
Stage navigation minimap tab
Pastes downscaled live frames at the current stage position (dead reckoning)
Click on the map to move the stage there
"""

from uscope.gui.widgets import ArgusTab
from uscope.microscope import MicroscopeStop, StopEvent
from uscope.minimap import MapCoords, MinimapStack, nice_mm_per_pix, DEFAULT_MAX_BYTES
from uscope.minimap import explore_points, selection_to_centers, xy2p_roi, xy3p_roi
from uscope.minimap import PositionTimeline, PushbroomRow, fit_latency, fuse_positions, frame_shifts, pushbroom_gray, pushbroom_resolution, pushbroom_rows, pushbroom_time
from uscope.threads import ShutdownPhase
from uscope.scan_runner import ScanRunnerListener

from PyQt5.QtGui import *
from PyQt5.QtCore import *
from PyQt5.QtWidgets import *

import math
import threading
import time
import traceback

import numpy as np

# Scene coordinates are stage um so that layers of any resolution line up
SCENE_MM_PER_UNIT = 0.001

# Map pixels across a field of view when resolution is "Auto"
AUTO_FOV_PIX = 128
# (label, mm per map pixel)
RESOLUTIONS = [
    ("Auto (per objective)", None),
    ("1 um/pix", 0.001),
    ("2 um/pix", 0.002),
    ("5 um/pix", 0.005),
    ("10 um/pix", 0.010),
    ("20 um/pix", 0.020),
    ("50 um/pix", 0.050),
    ("100 um/pix", 0.100),
]
# Re-capture an already painted position this often to pick up changes
# (ex: lighting, sample moved by hand)
# Focus and imager property changes re-capture as soon as they settle
REFRESH_PERIOD = 1.0
# Minimum time stopped before capturing (kinematics tsettle_motion if larger)
TSETTLE_MIN = 0.1
# Moving layer z offset: larger than the z spread of all resolutions
MOVING_Z = 100.0
# Mouse movement in view pixels below which a press / release is a click
CLICK_SLOP = 4
# (label, mode, help)
CLICK_MODES = [
    ("Go", "go", "Click to move there. Drag to pan, wheel to zoom"),
    ("Explore: tiles", "explore",
     "Drag to select an area to quickly image, stopping for each frame. "
     "Middle drag to pan, wheel to zoom"),
    ("Explore: pushbroom", "pushbroom",
     "Drag to select an area to image while sweeping across it "
     "(about 2.5x faster than tiles, a little blur). "
     "Middle drag to pan, wheel to zoom"),
    ("XY2P", "xy2p",
     "Drag to set the XY2P scan area. Middle drag to pan, wheel to zoom"),
    ("XY3P", "xy3p",
     "Drag to set the XY3P scan area. Middle drag to pan, wheel to zoom"),
]
# Only needs to cover dead reckoning / backlash error at map resolution
EXPLORE_OVERLAP = 0.05
# (label, sweep speed in field of view widths per second, None => axis max)
# Blur in map pixels is about the same at any objective for a given speed
PUSHBROOM_SPEEDS = [
    ("1 FoV/s", 1.0),
    ("2 FoV/s", 2.0),
    ("4 FoV/s", 4.0),
    ("Max", None),
]
PUSHBROOM_SPEED_DEFAULT = "2 FoV/s"
# Vibration from the move to the start of a row
PUSHBROOM_TSETTLE = 0.2
# Camera resolution switch (lip-vm2: 0.3 - 0.5 s measured)
PUSHBROOM_TCAMERA = 0.5
# Use a row's latency fit if frames dead reckon within this many fields of view
PUSHBROOM_FIT_MAX_ERR = 0.05
# Correlate / fit latency rounds per row
PUSHBROOM_FIT_PASSES = 2
# Narrower frames can't be correlated reliably: place by stage status
PUSHBROOM_FIT_MIN_PIX = 32
# Frame shifts further than this (fraction of width) from the stage's are
# image correlation failures
PUSHBROOM_MAX_RESIDUAL = 0.1


class MinimapView(QGraphicsView):
    # Scene coordinates
    clicked = pyqtSignal(float, float)
    # Scene coordinates, select mode only
    selected = pyqtSignal(QRectF)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setScene(QGraphicsScene(self))
        self.setBackgroundBrush(QBrush(QColor(40, 40, 40)))
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        self.press_pos = None
        # Left drag selects a region instead of panning
        self.select_mode = False
        self.sel_start = None
        # Middle drag pans in any mode
        self.pan_pos = None

        pen = QPen(QColor(0, 255, 255))
        pen.setCosmetic(True)
        pen.setWidth(2)
        self.roi_item = self.scene().addPolygon(QPolygonF(), pen)
        self.roi_item.setZValue(999)
        self.roi_item.setVisible(False)
        pen = QPen(QColor(255, 255, 255))
        pen.setCosmetic(True)
        pen.setStyle(Qt.DashLine)
        self.sel_item = self.scene().addRect(QRectF(), pen,
                                             QBrush(QColor(255, 255, 255, 40)))
        self.sel_item.setZValue(1001)
        self.sel_item.setVisible(False)
        # (mm_per_pix, tu, tv) => QGraphicsPixmapItem
        self.tile_items = {}

        pen = QPen(QColor(255, 255, 0))
        pen.setCosmetic(True)
        pen.setWidth(2)
        self.fov_item = self.scene().addRect(QRectF(), pen)
        self.fov_item.setZValue(1000)
        self.fov_item.setVisible(False)
        pen = QPen(QColor(255, 255, 0))
        pen.setCosmetic(True)
        self.cross_items = [
            self.scene().addLine(QLineF(), pen),
            self.scene().addLine(QLineF(), pen)
        ]
        for item in self.cross_items:
            item.setZValue(1000)
            item.setVisible(False)

    def update_tiles(self, minimap, dirty):
        scale = minimap.mm_per_pix / SCENE_MM_PER_UNIT
        for key, tile in dirty.items():
            item_key = (minimap.mm_per_pix, minimap.moving) + key
            item = self.tile_items.get(item_key)
            if tile is None:
                if item is not None:
                    self.scene().removeItem(item)
                    del self.tile_items[item_key]
                continue
            h, w = tile.rgba.shape[0:2]
            # copy(): QImage doesn't own the buffer
            qim = QImage(tile.rgba.data, w, h, 4 * w,
                         QImage.Format_RGBA8888).copy()
            pixmap = QPixmap.fromImage(qim)
            if item is None:
                item = self.scene().addPixmap(pixmap)
                # Pixelated is more honest about the resolution
                item.setTransformationMode(Qt.FastTransformation)
                u, v = minimap.tile_origin(key)
                item.setPos(u * scale, v * scale)
                item.setScale(scale)
                # Higher resolution (higher magnification) on top
                # Still frames above all moving frames
                z = -math.log10(minimap.mm_per_pix)
                if minimap.moving:
                    z -= MOVING_Z
                item.setZValue(z)
                self.tile_items[item_key] = item
            else:
                item.setPixmap(pixmap)

    def set_fov(self, rect):
        """rect: (u0, v0, w, h) or None"""
        if rect is None:
            self.fov_item.setVisible(False)
            for item in self.cross_items:
                item.setVisible(False)
            return
        u0, v0, w, h = rect
        self.fov_item.setRect(QRectF(u0, v0, w, h))
        self.fov_item.setVisible(True)
        cu = u0 + w / 2
        cv = v0 + h / 2
        d = min(w, h) / 8
        self.cross_items[0].setLine(QLineF(cu - d, cv, cu + d, cv))
        self.cross_items[1].setLine(QLineF(cu, cv - d, cu, cv + d))
        for item in self.cross_items:
            item.setVisible(True)

    def fit(self, rect):
        """rect: QRectF in scene coordinates"""
        if rect is None or rect.isEmpty():
            return
        self.setSceneRect(
            rect.adjusted(-rect.width(), -rect.height(), rect.width(),
                          rect.height()))
        self.fitInView(rect, Qt.KeepAspectRatio)

    def ensure_scene_rect(self, rect):
        # Grow the scrollable area as the map grows so panning isn't clamped
        cur = self.sceneRect()
        want = rect.adjusted(-rect.width(), -rect.height(), rect.width(),
                             rect.height())
        if not cur.contains(want):
            self.setSceneRect(cur.united(want))

    def center_on_rect(self, rect):
        self.ensure_scene_rect(rect)
        self.centerOn(rect.center())

    def wheelEvent(self, event):
        factor = 1.25 if event.angleDelta().y() > 0 else 1 / 1.25
        self.scale(factor, factor)

    def set_roi(self, points):
        """points: scene (u, v) polygon or None"""
        if points is None:
            self.roi_item.setVisible(False)
            return
        self.roi_item.setPolygon(QPolygonF([QPointF(u, v) for u, v in points]))
        self.roi_item.setVisible(True)

    def set_select_mode(self, select):
        self.select_mode = select
        self.sel_start = None
        self.sel_item.setVisible(False)
        self.setDragMode(
            QGraphicsView.NoDrag if select else QGraphicsView.ScrollHandDrag)

    def mousePressEvent(self, event):
        if event.button() == Qt.MiddleButton:
            self.pan_pos = event.pos()
            return
        if self.select_mode and event.button() == Qt.LeftButton:
            self.press_pos = event.pos()
            self.sel_start = self.mapToScene(event.pos())
            self.sel_item.setRect(QRectF(self.sel_start, self.sel_start))
            self.sel_item.setVisible(True)
            return
        if event.button() == Qt.LeftButton:
            self.press_pos = event.pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.pan_pos is not None:
            delta = event.pos() - self.pan_pos
            self.pan_pos = event.pos()
            hbar = self.horizontalScrollBar()
            vbar = self.verticalScrollBar()
            hbar.setValue(hbar.value() - delta.x())
            vbar.setValue(vbar.value() - delta.y())
            return
        if self.sel_start is not None:
            self.sel_item.setRect(
                QRectF(self.sel_start,
                       self.mapToScene(event.pos())).normalized())
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MiddleButton:
            self.pan_pos = None
            return
        if self.sel_start is not None and event.button() == Qt.LeftButton:
            rect = QRectF(self.sel_start,
                          self.mapToScene(event.pos())).normalized()
            delta = event.pos() - self.press_pos
            self.sel_start = None
            self.press_pos = None
            self.sel_item.setVisible(False)
            if delta.manhattanLength() > CLICK_SLOP:
                self.selected.emit(rect)
            return
        super().mouseReleaseEvent(event)
        if event.button() != Qt.LeftButton or self.press_pos is None:
            return
        delta = event.pos() - self.press_pos
        self.press_pos = None
        if delta.manhattanLength() > CLICK_SLOP:
            return
        p = self.mapToScene(event.pos())
        self.clicked.emit(p.x(), p.y())


class MinimapScanListener(QObject, ScanRunnerListener):
    """
    Forwards images the scan took to the GUI thread
    The scan owns the camera so the minimap can't grab its own frames
    """
    scanImage = pyqtSignal(dict)

    def __init__(self, ac):
        super().__init__()
        self.ac = ac

    def scan_progress(self, state):
        # Scan thread: keep it cheap, downscaling happens elsewhere
        if state.get("type") != "image":
            return
        capim = state.get("captured_image")
        if capim is None or capim.image is None:
            return
        # Planner just finished this tile and hasn't moved on yet
        pos = self.ac.motion_thread.get_pos_cache()
        if not pos or "x" not in pos or "y" not in pos:
            return
        self.scanImage.emit({"image": capim.image, "pos": dict(pos)})


class MinimapTab(ArgusTab):
    # dict from capture thread
    frameReady = pyqtSignal(dict)
    # dict from explore task
    exploreFrame = pyqtSignal(dict)
    # status string from explore task
    exploreDone = pyqtSignal(str)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ac.register_busy_source(
            lambda: "Wait for minimap explore to complete before CNC'ing"
            if self.exploring() else None)
        self.stack = None
        # Latest scan image waiting for the capture thread
        self.scan_pending = None
        self.scan_listener = MinimapScanListener(self.ac)
        self.scan_listener.scanImage.connect(self.scan_image)
        self.ac.scan_runner.add_listener(self.scan_listener)
        # Stage mm <=> scene
        self.coords = None
        # Bumped when the map is reset so in flight captures are dropped
        self.generation = 0
        self.capture_thread = None
        # Last pos seen and when it last changed
        self.last_pos = None
        self.last_z = None
        self.tpos_changed = 0.0
        # Capture failed: don't retry until then
        self.tbackoff = 0.0
        # (xy, z, mm_per_pix) / when we last successfully pasted
        self.pasted_pos = None
        self.tpasted = 0.0
        self.last_fov = None
        self.last_mm_per_pix = None
        self.fit_pending = False
        self.frameReady.connect(self.frame_ready)
        # StopEvent while an explore is running
        self.explore_se = None
        self.exploreFrame.connect(self.explore_frame)
        self.exploreDone.connect(self.explore_done)
        # Planner ROI last drawn: (mode, corners, fov_wh)
        self.last_roi = None

        layout = QVBoxLayout()

        hl = QHBoxLayout()
        self.enable_cb = QCheckBox("Enable")
        self.enable_cb.setToolTip(
            "Paste live frames at the current stage position. Uses memory while enabled"
        )
        self.enable_cb.stateChanged.connect(self.enable_changed)
        hl.addWidget(self.enable_cb)
        self.follow_cb = QCheckBox("Follow")
        self.follow_cb.setToolTip("Keep the current position in view")
        self.follow_cb.setChecked(True)
        hl.addWidget(self.follow_cb)
        hl.addWidget(QLabel("Resolution"))
        self.resolution_cb = QComboBox()
        for label, _mm_per_pix in RESOLUTIONS:
            self.resolution_cb.addItem(label)
        self.resolution_cb.currentIndexChanged.connect(self.resolution_changed)
        hl.addWidget(self.resolution_cb)
        hl.addWidget(QLabel("Click"))
        self.mode_cb = QComboBox()
        for label, _mode, _help in CLICK_MODES:
            self.mode_cb.addItem(label)
        self.mode_cb.setToolTip(
            "Go: move there\n"
            "Explore tiles: quickly image a dragged area, stopping for each frame\n"
            "Explore pushbroom: same, but image while sweeping rows (faster)\n"
            "XY2P / XY3P: set the panorama scan area by dragging")
        self.mode_cb.currentIndexChanged.connect(self.mode_changed)
        hl.addWidget(self.mode_cb)
        self.speed_label = QLabel("Speed")
        hl.addWidget(self.speed_label)
        self.speed_cb = QComboBox()
        for label, _fovs in PUSHBROOM_SPEEDS:
            self.speed_cb.addItem(label)
        self.speed_cb.setCurrentText(PUSHBROOM_SPEED_DEFAULT)
        self.speed_cb.setToolTip(
            "Pushbroom sweep speed in fields of view per second\n"
            "Max: as fast as the X axis goes\n"
            "Faster blurs more")
        hl.addWidget(self.speed_cb)
        hl.addStretch()
        layout.addLayout(hl)

        hl = QHBoxLayout()
        self.fit_pb = QPushButton("Fit")
        self.fit_pb.setToolTip("Zoom to show the whole map")
        self.fit_pb.clicked.connect(self.fit)
        hl.addWidget(self.fit_pb)
        self.zoom_fov_pb = QPushButton("Zoom FoV")
        self.zoom_fov_pb.setToolTip("Zoom to the current field of view")
        self.zoom_fov_pb.clicked.connect(self.zoom_fov)
        hl.addWidget(self.zoom_fov_pb)
        self.clear_pb = QPushButton("Clear")
        self.clear_pb.clicked.connect(self.clear)
        hl.addWidget(self.clear_pb)
        self.stop_pb = QPushButton("Stop explore")
        self.stop_pb.clicked.connect(self.explore_stop)
        self.stop_pb.setEnabled(False)
        hl.addWidget(self.stop_pb)
        hl.addStretch()
        layout.addLayout(hl)

        self.view = MinimapView()
        self.view.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.view.clicked.connect(self.map_clicked)
        self.view.selected.connect(self.map_selected)
        layout.addWidget(self.view)

        self.status_label = QLabel("")
        layout.addWidget(self.status_label)
        self.help_label = QLabel("")
        layout.addWidget(self.help_label)

        self.setLayout(layout)
        self.mode_changed()
        self.update_status()

    def _cache_save(self, cachej):
        cachej["minimap"] = {
            "enable": self.enable_cb.isChecked(),
            "click_mode": self.click_mode(),
            "pushbroom_speed": self.speed_cb.currentText(),
        }

    def _cache_load(self, cachej):
        j = cachej.get("minimap", {})
        self.enable_cb.setChecked(j.get("enable", True))
        modes = [mode for _label, mode, _help in CLICK_MODES]
        mode = j.get("click_mode", "go")
        if mode in modes:
            self.mode_cb.setCurrentIndex(modes.index(mode))
        speeds = [label for label, _fovs in PUSHBROOM_SPEEDS]
        speed = j.get("pushbroom_speed")
        if speed in speeds:
            self.speed_cb.setCurrentText(speed)

    def click_mode(self):
        return CLICK_MODES[self.mode_cb.currentIndex()][1]

    def mode_changed(self):
        self.help_label.setText(CLICK_MODES[self.mode_cb.currentIndex()][2])
        self.view.set_select_mode(self.click_mode() != "go")
        pushbroom = self.click_mode() == "pushbroom"
        self.speed_label.setVisible(pushbroom)
        self.speed_cb.setVisible(pushbroom)
        self.last_roi = None
        self.update_roi()

    def exploring(self):
        return self.explore_se is not None

    def enabled(self):
        return self.stack is not None

    def enable_changed(self):
        if self.enable_cb.isChecked():
            self.reset_map()
        else:
            self.free_map()

    def resolution_changed(self):
        # Existing layers stay: new frames go to a layer at the new resolution
        self.pasted_pos = None
        self.update_status()

    def fov_wh(self, image_wh=None):
        """Field of view (mm) for an image of the given size"""
        x_view = self.ac.objective_config()["x_view"]
        if image_wh is None:
            image_wh = self.ac.usc.imager.cropped_wh()
        return x_view, x_view * image_wh[1] / image_wh[0]

    def mm_per_pix(self):
        """Resolution of the layer frames are currently pasted into"""
        mm_per_pix = RESOLUTIONS[self.resolution_cb.currentIndex()][1]
        if mm_per_pix is None:
            # Per objective
            mm_per_pix = nice_mm_per_pix(self.fov_wh()[0], AUTO_FOV_PIX)
        return mm_per_pix

    def reset_map(self):
        self.free_map()
        origin = self.ac.usc.motion.origin()
        self.stack = MinimapStack(origin=origin, max_bytes=DEFAULT_MAX_BYTES)
        self.coords = MapCoords(SCENE_MM_PER_UNIT, origin=origin)
        self.fit_pending = True
        self.update_status()

    def update_view_tiles(self):
        for layer in self.stack.layers.values():
            self.view.update_tiles(layer, layer.pop_dirty())

    def free_map(self):
        self.explore_stop()
        self.last_roi = None
        self.view.set_roi(None)
        self.generation += 1
        self.pasted_pos = None
        if self.stack is not None:
            self.stack.clear()
            self.update_view_tiles()
        self.stack = None
        self.last_fov = None
        self.view.set_fov(None)
        self.update_status()

    def clear(self):
        if not self.enabled():
            return
        self.generation += 1
        self.pasted_pos = None
        self.stack.clear()
        self.update_view_tiles()
        self.update_status()

    def update_status(self):
        if self.stack is None:
            self.status_label.setText("Disabled")
            return
        try:
            res = "%0.1f um/pix" % (self.mm_per_pix() * 1000, )
        except Exception:
            res = "? um/pix"
        # Resolutions in use (each has a still + moving layer)
        layers = len(
            set(l.mm_per_pix for l in self.stack.layers.values() if l.tiles))
        self.status_label.setText(
            "%s, %u layers, %u tiles, %0.1f / %0.0f MB" %
            (res, layers, self.stack.num_tiles(),
             self.stack.memory_bytes() / 1e6, DEFAULT_MAX_BYTES / 1e6))

    def scene_bounds(self):
        """Painted area as a scene QRectF, or None"""
        bounds = self.stack.bounds_mm()
        if bounds is None:
            return None
        ua, va = self.coords.stage_to_map(bounds[0], bounds[1])
        ub, vb = self.coords.stage_to_map(bounds[2], bounds[3])
        return QRectF(QPointF(min(ua, ub), min(va, vb)),
                      QPointF(max(ua, ub), max(va, vb)))

    def fit(self):
        if not self.enabled():
            return
        rect = self.scene_bounds()
        if rect is None:
            self.zoom_fov()
            return
        if self.last_fov:
            rect = rect.united(QRectF(*self.last_fov))
        self.view.fit(rect)

    def zoom_fov(self):
        if not self.last_fov:
            return
        u0, v0, w, h = self.last_fov
        # Some context around it
        self.view.fit(QRectF(u0 - w, v0 - h, 3 * w, 3 * h))

    def map_clicked(self, u, v):
        if not self.enabled():
            return
        if self.ac.is_planner_running():
            self.ac.log("Minimap: can't move while scan is running")
            return
        if not self.ac.is_idle():
            return
        if self.click_mode() != "go":
            return
        # Don't move off into the unknown: stay near what we've seen
        bounds = self.scene_bounds()
        if bounds is None or self.last_fov is None:
            return
        _fu0, _fv0, fw, fh = self.last_fov
        if not bounds.adjusted(-fw, -fh, fw, fh).contains(QPointF(u, v)):
            self.ac.log("Minimap: click is too far outside of mapped area")
            return
        x, y = self.coords.map_to_stage(u, v)
        pos = {"x": x, "y": y}
        self.ac.log("Minimap: move to %s" %
                    self.ac.usc.motion.format_positions(pos))
        # backlash compensation is applied by the motion HAL
        self.ac.motion_thread.move_absolute(pos)

    def map_selected(self, rect):
        if not self.enabled():
            return
        xa, ya = self.coords.map_to_stage(rect.left(), rect.top())
        xb, yb = self.coords.map_to_stage(rect.right(), rect.bottom())
        x0, x1 = min(xa, xb), max(xa, xb)
        y0, y1 = min(ya, yb), max(ya, yb)
        mode = self.click_mode()
        if mode == "explore":
            self.explore_selected(x0, y0, x1, y1)
        elif mode == "pushbroom":
            self.pushbroom_selected(x0, y0, x1, y1)
        elif mode in ("xy2p", "xy3p"):
            self.planner_selected(mode, x0, y0, x1, y1)

    def planner_selected(self, mode, x0, y0, x1, y1):
        fov_w, fov_h = self.fov_wh()
        cx0, cy0, cx1, cy1 = selection_to_centers(x0, y0, x1, y1, fov_w, fov_h)
        panorama = self.ac.scan.planner
        if panorama is None:
            self.ac.log("Minimap: no scan planner (Panorama) loaded")
            return
        if mode == "xy2p":
            panorama.set_xy2p_corners({
                "ll": {
                    "x": cx0,
                    "y": cy0
                },
                "ur": {
                    "x": cx1,
                    "y": cy1
                },
            })
        else:
            corners = {
                "ll": {
                    "x": cx0,
                    "y": cy0
                },
                "ul": {
                    "x": cx0,
                    "y": cy1
                },
                "lr": {
                    "x": cx1,
                    "y": cy0
                },
            }
            pos = self.ac.motion_thread.get_pos_cache() or {}
            if "z" in pos:
                for corner in corners.values():
                    corner["z"] = pos["z"]
            panorama.set_xy3p_corners(corners)
        self.ac.log("Minimap: %s scan area set to %0.3f x %0.3f mm" %
                    (mode.upper(), x1 - x0, y1 - y0))
        self.last_roi = None
        self.update_roi()

    def update_roi(self):
        """Show the scan area of the planner the click mode edits"""
        mode = self.click_mode()
        if not self.enabled() or mode not in ("xy2p", "xy3p"):
            self.view.set_roi(None)
            return
        panorama = self.ac.scan.planner
        if panorama is None:
            return
        widget = {
            "xy2p": panorama.planner_widget_xy2p,
            "xy3p": panorama.planner_widget_xy3p,
        }[mode]
        try:
            corners = widget.peek_corners()
            fov_wh = self.fov_wh()
        except Exception:
            return
        key = (mode, corners, fov_wh)
        if key == self.last_roi:
            return
        self.last_roi = key
        if corners is None:
            self.view.set_roi(None)
            return
        if mode == "xy2p":
            points = xy2p_roi(corners["ll"], corners["ur"], *fov_wh)
        else:
            points = xy3p_roi(corners["ll"], corners["ul"], corners["lr"],
                              *fov_wh)
        self.view.set_roi([self.coords.stage_to_map(x, y) for x, y in points])

    def clamp_soft_limits(self, points):
        try:
            limits = self.ac.motion_thread.motion.get_soft_limits()
        except Exception:
            return points
        mins = limits.get("mins", {})
        maxs = limits.get("maxs", {})
        ret = []
        for x, y in points:
            if "x" in mins:
                x = max(x, mins["x"])
            if "x" in maxs:
                x = min(x, maxs["x"])
            if "y" in mins:
                y = max(y, mins["y"])
            if "y" in maxs:
                y = min(y, maxs["y"])
            ret.append((x, y))
        return ret

    def explore_can_start(self):
        if self.exploring():
            self.ac.log("Minimap: explore already running")
            return False
        if self.ac.is_planner_running():
            self.ac.log("Minimap: can't explore while scan is running")
            return False
        if not self.ac.is_idle():
            return False
        return self.ac.imager is not None

    def explore_still_ok(self):
        """State may have changed while a confirmation dialog was up"""
        return not (self.exploring() or self.ac.is_planner_running()
                    or not self.ac.is_idle() or not self.enabled())

    def explore_start(self, run, args, what):
        self.explore_se = StopEvent(self.ac.microscope)
        self.stop_pb.setEnabled(True)
        self.mode_cb.setEnabled(False)
        self.speed_cb.setEnabled(False)
        self.ac.joystick_disable()
        self.ac.log("Minimap: %s" % (what, ))
        se = self.explore_se
        self.ac.task_thread.offload(lambda ac: run(ac, se, args))

    def explore_selected(self, x0, y0, x1, y1):
        if not self.explore_can_start():
            return
        fov_w, fov_h = self.fov_wh()
        planner_j = self.ac.usc.usj.get("planner", {})
        serpentine = planner_j.get("xy-serpentine")
        points = explore_points(
            x0,
            y0,
            x1,
            y1,
            fov_w,
            fov_h,
            EXPLORE_OVERLAP,
            reverse_x=planner_j.get("xy-pattern") == "x+:x-",
            serpentine=True if serpentine is None else serpentine)
        points = self.clamp_soft_limits(points)
        cols = len(set(x for x, _y in points))
        rows = len(set(y for _x, y in points))
        # Planner adds the objective's settle time on top of the system's
        tsettle_extra = self.ac.objective_config().get("tsettle_motion", 0.0)
        tsettle = self.ac.kinematics.tsettle_motion + tsettle_extra
        ret = QMessageBox.question(
            self, "Explore?",
            "Explore %0.2f x %0.2f mm?\n\n%u images (%u cols x %u rows)\n"
            "At least %0.0f seconds" %
            (x1 - x0, y1 - y0, len(points), cols, rows, len(points) * tsettle),
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if ret != QMessageBox.Yes:
            return
        if not self.explore_still_ok():
            return
        mm_per_pix = self.mm_per_pix()
        args = {
            "points": points,
            "generation": self.generation,
            "mm_per_pix": mm_per_pix,
            "downscaler": self.stack.layer(mm_per_pix),
            "x_view": self.ac.objective_config()["x_view"],
            "tsettle_extra": tsettle_extra,
        }
        self.explore_start(self.explore_run, args,
                           "exploring %u positions" % len(points))

    def pushbroom_velocity(self, fov_w):
        """Sweep velocity (mm / sec)"""
        motion = self.ac.motion_thread.motion
        # GRBL convention: mm / min
        vmax = motion.get_max_velocities()["x"] / 60.0
        fovs = PUSHBROOM_SPEEDS[self.speed_cb.currentIndex()][1]
        if fovs is None:
            return vmax
        return min(fovs * fov_w, vmax)

    def pushbroom_camera_wh(self, mm_per_pix):
        """Resolution pushbroom would switch the camera to, or None"""
        selector = self.ac.resolution_selector()
        if selector is None or not selector.can_select():
            return None
        min_w = int(
            math.ceil(self.ac.objective_config()["x_view"] / mm_per_pix))
        return pushbroom_resolution([(r["width"], r["height"])
                                     for r in selector.resolutions],
                                    tuple(selector.selected_wh()),
                                    self.ac.usc.imager.cropped_wh()[0], min_w)

    def pushbroom_estimate(self, rows, velocity, camera):
        """
        Seconds: moves as the motion controller and backlash compensation
        will run them, still frames, camera resolution switch
        """
        motion = self.ac.motion_thread.motion
        pos = self.ac.motion_thread.get_pos_cache()
        if not pos or "x" not in pos or "y" not in pos:
            pos = {"x": rows[0]["start"], "y": rows[0]["y"]}
        # Still frames at each end of a row (at the starting latency guess)
        still = PUSHBROOM_TSETTLE + self.ac.usc.imager.frame_latency()
        t = pushbroom_time(rows, pos, velocity, motion.estimate_move_time,
                           2 * still)
        if camera is not None:
            t += 2 * PUSHBROOM_TCAMERA
        return t

    def pushbroom_selected(self, x0, y0, x1, y1):
        if not self.explore_can_start():
            return
        fov_w, fov_h = self.fov_wh()
        velocity = self.pushbroom_velocity(fov_w)
        # Sweep the way moves take up backlash so frames line up with still frames
        # Compensated moves the other way overshoot at full speed
        direction = self.ac.motion_thread.motion.backlash_compensation().get(
            "x") or -1
        rows = pushbroom_rows(x0, y0, x1, y1, fov_w, fov_h, EXPLORE_OVERLAP,
                              direction)
        for row in rows:
            (row["start"], row["y"]), (row["end"],
                                       _y) = self.clamp_soft_limits([
                                           (row["start"], row["y"]),
                                           (row["end"], row["y"])
                                       ])
        t = self.pushbroom_estimate(
            rows, velocity, self.pushbroom_camera_wh(self.mm_per_pix()))
        ret = QMessageBox.question(
            self, "Pushbroom?",
            "Pushbroom %0.2f x %0.2f mm?\n\n%u rows at %0.1f mm/s\n"
            "About %0.0f seconds" % (x1 - x0, y1 - y0, len(rows), velocity, t),
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if ret != QMessageBox.Yes:
            return
        if not self.explore_still_ok():
            return
        mm_per_pix = self.mm_per_pix()
        args = {
            "rows": rows,
            "direction": direction,
            "velocity": velocity,
            "generation": self.generation,
            "mm_per_pix": mm_per_pix,
            "downscaler": self.stack.layer(mm_per_pix),
            "x_view": self.ac.objective_config()["x_view"],
            "latency": self.ac.usc.imager.frame_latency(),
        }
        self.explore_start(
            self.pushbroom_run, args,
            "pushbroom %u rows at %0.2f mm/s" % (len(rows), velocity))

    def pushbroom_grab(self, ac, args, frames):
        capim = ac.imager.get(recover_errors=False, timeout=5.0)
        # Mock imagers don't timestamp frames
        t = capim.t_arrival or time.time()
        w, h = capim.image.size
        fov_w = args["x_view"]
        frames.append((t, args["downscaler"].downscale(capim.image, fov_w,
                                                       fov_w * h / w)))

    def pushbroom_still(self, ac, args, frames, latency):
        """
        Grab until a frame exposed after the stage stopped arrives
        latency: best estimate so far (fit to the last row)
        """
        t_still = time.time() + PUSHBROOM_TSETTLE + max(latency, 0.0)
        while True:
            self.pushbroom_grab(ac, args, frames)
            if frames[-1][0] >= t_still:
                return

    def pushbroom_move(self, ac, row):
        """Start moving to the start of a row. Return a function to wait for it"""
        done = threading.Event()
        result = []
        ac.motion_thread.move_absolute(
            {
                "x": row["start"],
                "y": row["y"]
            },
            callback=lambda _command, _args, ret: result.append(ret),
            done=done)

        def wait():
            done.wait()
            if result and isinstance(result[0], BaseException):
                raise result[0]

        return wait

    def pushbroom_sweep(self, ac, se, row, args, latency):
        """
        Sweep one row, return [(arrival time, map resolution frame), ...]
        The first and last frames are still at the row's start / end
        """
        frames = []
        self.pushbroom_still(ac, args, frames, latency)
        # Frames from before were exposed while moving to the row
        del frames[:-1]
        done = threading.Event()
        result = []
        ac.motion_thread.move_absolute(
            {"x": row["end"]},
            velocity=args["velocity"],
            callback=lambda _command, _args, ret: result.append(ret),
            done=done)
        while not done.is_set():
            self.pushbroom_grab(ac, args, frames)
        if isinstance(result[0], BaseException):
            raise result[0]
        se.poll()
        self.pushbroom_still(ac, args, frames, latency)
        return frames

    def pushbroom_place(self, frames, timeline, row, args, latency):
        """
        Stage x of each frame (None if unknown)
        Return (xs, latency, latency fit (latency, error mm) or None,
        frame shifts dropped as aliased or None if frames weren't correlated)
        """
        mm_per_pix = args["mm_per_pix"]
        times = [t for t, _small in frames]

        def from_timeline(latency):
            ret = []
            for t in times:
                xy = timeline.at(t - latency)
                ret.append(None if xy is None else xy[0])
            return ret

        width = frames[0][1].shape[1]
        if width < PUSHBROOM_FIT_MIN_PIX:
            return from_timeline(latency), latency, None, None
        grays = [pushbroom_gray(small) for _t, small in frames]
        # Steady speed shifts don't depend on latency but speeding up / slowing
        # down do: refine the guess so they don't alias
        for _i in range(PUSHBROOM_FIT_PASSES):
            xs = []
            for x in from_timeline(latency):
                if x is None:
                    x = xs[-1] if xs else row["start"]
                xs.append(x)
            expected = [-(b - a) / mm_per_pix for a, b in zip(xs, xs[1:])]
            shifts = frame_shifts(grays,
                                  expected,
                                  max_residual=PUSHBROOM_MAX_RESIDUAL * width)
            fit = fit_latency(times, shifts, timeline, mm_per_pix,
                              row["start"], row["end"])
            if fit is None or fit[1] > PUSHBROOM_FIT_MAX_ERR * args["x_view"]:
                fit = None
                break
            latency = fit[0]
        xs, dropped = fuse_positions(from_timeline(latency), shifts,
                                     mm_per_pix, row["start"], row["end"])
        return xs, latency, fit, dropped

    def pushbroom_pastes(self, frames, xs, row, args):
        """[(strip, x, y), ...] to paste for a swept row"""
        mm_per_pix = args["mm_per_pix"]
        placed = [(x, small) for x, (_t, small) in zip(xs, frames)
                  if x is not None]
        if not placed:
            return []
        width = placed[0][1].shape[1]
        strips = PushbroomRow(row["start"], row["end"], args["direction"])
        ret = []
        y = row["y"]
        for i, col0, col1 in strips.strips([x for x, _small in placed], width,
                                           mm_per_pix):
            x, small = placed[i]
            # Strip center relative to the frame center
            x += ((col0 + col1) / 2 - width / 2) * mm_per_pix
            ret.append((np.ascontiguousarray(small[:, col0:col1]), x, y))
        return ret

    def pushbroom_run(self, ac, se, args):
        """Task thread: sweep each row grabbing frames as fast as they come"""
        rows = args["rows"]
        status = "done"
        timeline = PositionTimeline()

        def motion_status(motion_status):
            pos = motion_status.get("pos", {})
            if "x" in pos and "y" in pos:
                timeline.add(time.time(), pos)

        motion = ac.motion_thread.motion
        motion.register_status_cb(motion_status)
        latency = args["latency"]
        restore_wh = None
        try:
            with se:
                restore_wh = self.pushbroom_camera(ac, args)
                wait_move = self.pushbroom_move(ac, rows[0])
                for i, row in enumerate(rows):
                    wait_move()
                    se.poll()
                    frames = self.pushbroom_sweep(ac, se, row, args, latency)
                    # Still at the end of the row until the next move
                    timeline.hold(time.time())
                    # Place this row's frames while moving to the next
                    if i + 1 < len(rows):
                        wait_move = self.pushbroom_move(ac, rows[i + 1])
                    xs, latency, fit, dropped = self.pushbroom_place(
                        frames, timeline, row, args, latency)
                    self.exploreFrame.emit({
                        "pastes":
                        self.pushbroom_pastes(frames, xs, row, args),
                        "label":
                        "Pushbroom row",
                        "i":
                        i,
                        "n":
                        len(rows),
                        "generation":
                        args["generation"],
                        "mm_per_pix":
                        args["mm_per_pix"],
                        "x_view":
                        args["x_view"],
                        "log":
                        "Minimap: pushbroom row %u / %u: %u frames (%s), latency %0.3f s (%s)"
                        %
                        (i + 1, len(rows), len(frames), "stage status only"
                         if dropped is None else "%u image shifts dropped" %
                         (dropped, ), latency, "fit error %0.1f um" %
                         (fit[1] * 1000, ) if fit else "not fit, using last"),
                    })
        except MicroscopeStop:
            status = "stopped"
        except Exception as e:
            traceback.print_exc()
            status = "failed: %s" % (e, )
        finally:
            motion.unregister_status_cb(motion_status)
            if restore_wh is not None:
                try:
                    ac.set_camera_resolution(restore_wh[0], persist=False)
                except Exception as e:
                    ac.microscope.log(
                        "Minimap: failed to restore camera resolution: %s" %
                        (e, ))
        try:
            self.exploreDone.emit(status)
        except RuntimeError:
            # GUI already torn down
            pass

    def pushbroom_camera(self, ac, args):
        """
        Temporarily switch to the lowest camera resolution that still fills
        map frames: higher frame rate => smaller steps between frames
        Return (resolution to restore, ) or None if not switched
        """
        selector = ac.resolution_selector()
        if selector is None or not selector.can_select():
            return None
        current = tuple(selector.selected_wh())
        min_w = int(math.ceil(args["x_view"] / args["mm_per_pix"]))
        wh = pushbroom_resolution([(r["width"], r["height"])
                                   for r in selector.resolutions], current,
                                  ac.usc.imager.cropped_wh()[0], min_w)
        if wh is None:
            return None
        restore = selector.override
        try:
            ac.set_camera_resolution(wh, persist=False)
        except Exception as e:
            ac.microscope.log(
                "Minimap: pushbroom keeping camera at %ux%u: %s" %
                (current[0], current[1], e))
            return None
        ac.microscope.log("Minimap: pushbroom camera %ux%u (was %ux%u)" %
                          (wh[0], wh[1], current[0], current[1]))
        return (restore, )

    def explore_run(self, ac, se, args):
        """Task thread: visit each position and grab a single frame"""
        points = args["points"]
        status = "done"
        try:
            with se:
                for i, (x, y) in enumerate(points):
                    se.poll()
                    # Same path as the planner: motion HAL backlash compensates
                    ac.motion_thread.move_absolute({
                        "x": x,
                        "y": y
                    },
                                                   block=True)
                    se.poll()
                    ac.kinematics.wait_motion()
                    if args["tsettle_extra"] > 0:
                        time.sleep(args["tsettle_extra"])
                    ac.kinematics.wait_imaging_ok()
                    capim = ac.imager.get(recover_errors=False, timeout=5.0)
                    w, h = capim.image.size
                    fov_w = args["x_view"]
                    small = args["downscaler"].downscale(
                        capim.image, fov_w, fov_w * h / w)
                    self.exploreFrame.emit({
                        "small": small,
                        "xy": (x, y),
                        "i": i,
                        "n": len(points),
                        "generation": args["generation"],
                        "mm_per_pix": args["mm_per_pix"],
                        "x_view": args["x_view"],
                    })
        except MicroscopeStop:
            status = "stopped"
        except Exception as e:
            traceback.print_exc()
            status = "failed: %s" % (e, )
        try:
            self.exploreDone.emit(status)
        except RuntimeError:
            # GUI already torn down
            pass

    def same_objective(self, x_view):
        """
        Frames for x_view still match the current objective
        x_view is recalculated when the camera resolution changes (ex: pushbroom
        temporarily lowers it): rounding differs
        """
        return math.isclose(self.ac.objective_config()["x_view"],
                            x_view,
                            rel_tol=1e-3)

    def explore_frame(self, j):
        self.status_label.setText(
            "%s %u / %u" % (j.get("label", "Explore"), j["i"] + 1, j["n"]))
        if "log" in j:
            self.ac.log(j["log"])
        if j["generation"] != self.generation or not self.enabled():
            return
        if not self.same_objective(j["x_view"]):
            return
        layer = self.stack.layer(j["mm_per_pix"])
        if "pastes" in j:
            for small, x, y in j["pastes"]:
                self.stack.paste(layer, small, x, y)
        else:
            self.stack.paste(layer, j["small"], *j["xy"])
        self.update_view_tiles()
        bounds = self.scene_bounds()
        if bounds:
            self.view.ensure_scene_rect(bounds)

    def explore_done(self, status):
        self.explore_se = None
        self.stop_pb.setEnabled(False)
        self.mode_cb.setEnabled(True)
        self.speed_cb.setEnabled(True)
        self.ac.joystick_enable()
        self.ac.log("Minimap: explore %s" % (status, ))
        self.update_status()

    def explore_stop(self):
        if self.explore_se is not None:
            self.explore_se.event.set()

    def tsettle(self):
        kinematics = self.ac.microscope.kinematics
        tsettle = getattr(kinematics, "tsettle_motion", None) or 0.0
        return max(TSETTLE_MIN, tsettle)

    def needs_capture(self, xy, z, mm_per_pix, now):
        if (xy, z, mm_per_pix) != self.pasted_pos:
            return True
        if now - self.tpasted >= REFRESH_PERIOD:
            return True
        # ex: exposure changed since the frame on the map
        return self.ac.imager.since_properties_change() < now - self.tpasted

    def _poll_misc(self):
        if not self.enabled():
            return
        pos = self.ac.motion_thread.get_pos_cache()
        if not pos or "x" not in pos or "y" not in pos:
            return
        try:
            fov_wh = self.fov_wh()
            mm_per_pix = self.mm_per_pix()
        except Exception:
            return
        if mm_per_pix != self.last_mm_per_pix:
            # ex: objective changed
            self.last_mm_per_pix = mm_per_pix
            self.update_status()
        self.last_fov = self.coords.fov_map_rect(pos["x"], pos["y"], *fov_wh)
        self.view.set_fov(self.last_fov)
        self.update_roi()
        xy = (pos["x"], pos["y"])
        if self.fit_pending:
            self.fit_pending = False
            self.zoom_fov()
        # Only when moving so the user can still pan away
        elif self.follow_cb.isChecked() and xy != self.last_pos:
            rect = QRectF(*self.last_fov)
            visible = self.view.mapToScene(
                self.view.viewport().rect()).boundingRect()
            if not visible.contains(rect):
                self.view.center_on_rect(rect)

        now = time.time()
        z = pos.get("z")
        if xy != self.last_pos or z != self.last_z:
            self.last_pos = xy
            self.last_z = z
            self.tpos_changed = now
        if self.capture_thread is not None:
            return
        # Explore owns the camera and pastes its own frames
        if self.exploring():
            return
        if now < self.tbackoff:
            return
        if self.ac.imager is None:
            return
        # Moving frames go to a layer shown under the still frames
        settled = self.ac.motion_thread.idle.is_set(
        ) and now - self.tpos_changed >= self.tsettle()
        if settled and not self.needs_capture(xy, z, mm_per_pix, now):
            return
        # Don't compete with scans / snapshots for the camera
        if self.ac.is_planner_running():
            return
        if self.ac.is_taking_snapshot():
            return
        if self.ac.image_processing_thread.autofocus_running:
            return
        self.start_capture(xy, z, mm_per_pix, settled)

    def start_capture(self,
                      xy,
                      z,
                      mm_per_pix,
                      settled,
                      image=None,
                      check_pos=True):
        """
        image: already captured (ex: by a scan) instead of grabbing one
        check_pos: demote a settled frame to moving if the stage moved during capture
        """
        args = {
            "xy": xy,
            "z": z,
            "settled": settled,
            "check_pos": check_pos,
            "image": image,
            "generation": self.generation,
            "mm_per_pix": mm_per_pix,
            # Downscaling only depends on resolution: either layer will do
            "downscaler": self.stack.layer(mm_per_pix),
            "x_view": self.ac.objective_config()["x_view"],
        }
        self.capture_thread = threading.Thread(target=self.capture_run,
                                               args=(args, ),
                                               name="minimap-capture",
                                               daemon=True)
        self.capture_thread.start()

    def scan_image(self, j):
        if not self.enabled():
            return
        self.scan_pending = j
        self.start_scan_pending()

    def start_scan_pending(self):
        if self.scan_pending is None or self.capture_thread is not None:
            return
        j = self.scan_pending
        self.scan_pending = None
        try:
            mm_per_pix = self.mm_per_pix()
        except Exception:
            return
        pos = j["pos"]
        # Scan already waited for the stage to settle
        # It may have moved on by the time this is pasted
        self.start_capture((pos["x"], pos["y"]),
                           pos.get("z"),
                           mm_per_pix,
                           settled=True,
                           image=j["image"],
                           check_pos=False)

    def capture_run(self, args):
        """Capture thread: grab a frame and shrink it to map resolution"""
        try:
            image = args.pop("image")
            if image is None:
                capim = self.ac.imager.get(recover_errors=False, timeout=5.0)
                image = capim.image
            w, h = image.size
            fov_w = args["x_view"]
            fov_h = fov_w * h / w
            args["small"] = args["downscaler"].downscale(image, fov_w, fov_h)
        except Exception as e:
            print("minimap: capture failed")
            traceback.print_exc()
            args["exception"] = e
        try:
            self.frameReady.emit(args)
        except RuntimeError:
            # GUI already torn down
            pass

    def frame_ready(self, args):
        self.capture_thread = None
        try:
            self._frame_ready(args)
        finally:
            self.start_scan_pending()

    def _frame_ready(self, args):
        if "exception" in args:
            # Don't hammer a broken camera
            self.tbackoff = time.time() + 5.0
            return
        if args["generation"] != self.generation or not self.enabled():
            return
        pos = self.ac.motion_thread.get_pos_cache()
        if not pos:
            return
        settled = args["settled"]
        # Stage moved during capture: frame may be blurred / misplaced
        if settled and args["check_pos"] and (
            (pos["x"], pos["y"]) != args["xy"] or pos.get("z") != args["z"]):
            settled = False
        # Objective changed during capture: frame may not match x_view
        if not self.same_objective(args["x_view"]):
            return
        layer = self.stack.layer(args["mm_per_pix"], moving=not settled)
        self.stack.paste(layer, args["small"], *args["xy"])
        # Eviction can hit any layer
        self.update_view_tiles()
        bounds = self.scene_bounds()
        if bounds:
            self.view.ensure_scene_rect(bounds)
        if settled:
            self.pasted_pos = (args["xy"], args["z"], layer.mm_per_pix)
            self.tpasted = time.time()
        self.update_status()

    def _shutdown_request(self, phase):
        if phase == ShutdownPhase.FINAL:
            self.generation += 1
            self.explore_stop()

    def _shutdown_join(self):
        thread = self.capture_thread
        if thread is not None:
            thread.join(timeout=2.0)
