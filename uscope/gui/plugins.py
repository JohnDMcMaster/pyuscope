"""
GUI plugins: Argus tabs (or Advanced options pages) in their own package

Unlike a script (uscope/scripting.py: Qt free, own thread, generic UI) a GUI
plugin is an ArgusTab subclass (uscope/gui/widgets.py) living in the GUI
thread with full Qt access. It may run a ScriptJob in the background
(see uscope/gui_plugins/calibrate/tab.py) but is not a script

A plugin package is a directory with an __init__.py exposing GUI_PLUGINS,
a list of GuiPlugin descriptors:

    from uscope.gui.plugins import GuiPlugin

    GUI_PLUGINS = [
        GuiPlugin("My tab", tab=".tab:MyTab", expert_only=True),
    ]

tab: the ArgusTab class, or where to import it from: "package.module:Class"
or ".module:Class" relative to the plugin package (imported lazily so a
broken plugin doesn't take Argus down)
Built in tabs are BUILTIN_TABS, built in plugin packages BUILTIN_PACKAGES.
External ones are found in <script dir>/gui_plugins/<package>/ for each
script dir (bc script_dirs, same as the Scripting tab and instruments). A
plugin that fails to import logs a warning and is skipped. See
examples/gui_plugins/probe_station for a complete external package

Groups: main tabs with the same group= are sub-tabs of one top level tab
labeled with the group name. GROUPS has the built in ones, any other name
makes a new group where its first tab would be. A group is hidden while all
of its tabs are. A grouped tab can have several pages, each with a label in
the group's tab bar next to the other tabs: see ArgusTab.group_pages()

Layouts: which main tabs exist and in what order (LAYOUTS, plus LAYOUTS
dicts in plugin packages). A layout lists the tabs, not their groups: a group
is where its first listed tab is. Selected by argus --layout, else microscope
config apps.argus.layout, else "full" (every tab). A layout may also be a
list of tab names. Tabs not in the layout aren't created, so a tab must
not assume any other tab exists: use the services below, mw.get_tab()
returns None for tabs not loaded

Host surface a plugin may use (the ArgusTab gets ac, its parent is the
MainWindow mw = ac.mw):
    ac.log(msg)                     Log (GUI thread only; use
                                    ac.microscope.log from other threads)
    ac.microscope                   Microscope: cal_store, objective_state,
                                    usc (config), imager, kinematics
    ac.motion_thread                Stage moves: move_absolute(pos),
                                    get_pos_cache(), stop()
    ac.motion.check_valid_position(pos)
    ac.is_idle()                    Nothing busy (logs why not). Add to it
                                    with ac.register_busy_source(busy)
    ac.is_taking_snapshot()
    ac.takeSnapshot / ac.snapshotCaptured
                                    Request / result of a snapshot (taken by
                                    the shell owned mw.snapshot_widget, which
                                    a tab may place in its layout)
    ac.scan                         ScanService (uscope/gui/scan_service.py):
                                    run(hconfigs), is_running(),
                                    runningChanged, listener signals,
                                    planner (Panorama tab or None)
    ac.stitch_add(dir, ippj)        Queue post-processing of a scan dir
    ac.register_capture_modifier(name, getter)
                                    HDR / stacking / stabilization settings
                                    applied to snapshots
    ac.register_status_source(name, status_ts)
                                    Extra system status (web server, scripts)
    ac.set_crop_enabled(bool), ac.set_camera_resolution(wh),
    ac.resolution_selector()        Camera geometry (thread safe)
    ac.objectiveChanged(dict), ac.imageGeometryChanged(),
    ac.captureFormatChanged(str)    Signals to refresh on
    ac.microscope.cal_store.subscribe(cb)  cb(store, keys) from any thread
    mw.show_tab(name), mw.get_tab(name)    Other tabs by aname (None if not
                                    loaded). show_tab enables expert view
                                    for an expert only tab
    ScriptJob (uscope/scripting.py) with QtScriptHost (uscope/gui/scripting.py)
                                    Background job with the thread safe
                                    hardware API, callbacks as Qt signals
AWidget lifecycle hooks: _initUI(), _post_ui_init() (threads running,
microscope configured), _shutdown_request(phase), _shutdown_join(),
_cache_save(j) / _cache_load(j) (argus.j5 GUI state), _cache_sn_save /
_cache_sn_load (per microscope serial), _poll_misc() (200 ms),
_update_pconfig(pconfig) (scan settings)
ArgusTab hooks: create_menus(mw) (add to mw.fileMenu / videoMenu /
motionMenu), set_expert_view(expert), group_pages() and the rest of the
page interface (see Groups)
This is a documented facade, not a sandbox
"""

import importlib
import importlib.util
import os
import sys
import traceback

# Placement
MAIN = "main"
OPTIONS = "options"


class GuiPlugin:
    """
    Describes one tab. Resolve the class with load(), create the tab with
    create()
    """
    # Display order of the built in tabs / options pages, within the group
    # for grouped tabs. Instrument tabs are inserted before the Advanced group
    ORDER_MAIN = 10
    ORDER_SNAPSHOTS = 20
    ORDER_MEASURE = 30
    ORDER_MINIMAP = 40
    ORDER_PANORAMA = 50
    ORDER_STITCHING = 55
    ORDER_IMAGER = 60
    ORDER_XYSTITCH = 65
    ORDER_GRBL = 70
    ORDER_OBJECTIVE_EVAL = 80
    ORDER_DEFAULT = 85
    ORDER_BATCH = 90
    ORDER_SCRIPTING = 100
    ORDER_CALIBRATE = 105
    ORDER_CLOUD_STITCH = 110
    ORDER_ADVANCED = 120
    # Advanced options pages (after General)
    ORDER_OBJECTIVES = 10
    ORDER_OPTICS = 20
    ORDER_CALIBRATION_STORE = 30
    ORDER_INSTRUMENTS = 40

    def __init__(self,
                 name,
                 tab,
                 title=None,
                 expert_only=False,
                 placement=MAIN,
                 order=ORDER_DEFAULT,
                 required=False,
                 present=None,
                 group=None):
        """
        name: aname, unique. Used by mw.get_tab() / show_tab()
        tab: ArgusTab subclass or import string (see module doc)
        title: tab label, default name
        expert_only: shown with File => Expert view
        placement: MAIN tab or OPTIONS (File => Advanced options page)
        order: main tab position hint, lower first
        required: a load failure is fatal (built in tabs Argus depends on)
        present: optional callable (or import string like tab) returning
            whether the hardware (or service) the tab needs is there. Checked once at
            startup before the tab is imported; the tab is skipped if false
            or if the check raises
        group: main tab only: make it a sub-tab of this top level tab (see
            GROUPS), default a top level tab of its own
        """
        assert placement in (MAIN, OPTIONS), placement
        assert group is None or placement == MAIN, group
        self.name = name
        self.tab = tab
        self.title = title or name
        self.expert_only = bool(expert_only)
        self.placement = placement
        self.order = order
        self.required = required
        self.present = present
        self.group = group
        # Set by the loader: package name for relative imports / log context
        self.package = None
        self.source = "built in"
        self.cls = None

    def __repr__(self):
        return "GuiPlugin(%r, %s)" % (self.name, self.source)

    def _resolve(self, what, ref):
        if not isinstance(ref, str):
            return ref
        modname, _sep, attr = ref.partition(":")
        if not attr:
            raise ValueError("%s must be 'module:name': %r" % (what, ref))
        if modname.startswith("."):
            if not self.package:
                raise ValueError("relative %s import outside a package" %
                                 (what, ))
            module = importlib.import_module(modname, package=self.package)
        else:
            module = importlib.import_module(modname)
        return getattr(module, attr)

    def load(self):
        """Resolve the tab class. Raises on failure"""
        if self.cls is None:
            self.cls = self._resolve("tab", self.tab)
        return self.cls

    def is_present(self):
        """Hardware check (see present). Raises if the check fails"""
        if self.present is None:
            return True
        return bool(self._resolve("present", self.present)())

    def create(self, ac, parent):
        return self.load()(ac=ac, aname=self.name, parent=parent)


GROUP_PANORAMA = "Panorama"
GROUP_ADVANCED = "Advanced"
# Group name => order of its top level tab
GROUPS = {
    GROUP_PANORAMA: GuiPlugin.ORDER_PANORAMA,
    GROUP_ADVANCED: GuiPlugin.ORDER_ADVANCED,
}

# Built in tabs described the same way, so the expert view set and display
# order come from one list
BUILTIN_TABS = [
    GuiPlugin("Main",
              tab="uscope.gui.imaging:MainTab",
              order=GuiPlugin.ORDER_MAIN,
              required=True),
    GuiPlugin("Snapshots",
              tab="uscope.gui.snapshot_viewer:SnapshotViewerTab",
              order=GuiPlugin.ORDER_SNAPSHOTS,
              required=True),
    GuiPlugin("Measure",
              tab="uscope.gui.widgets:MeasureTab",
              order=GuiPlugin.ORDER_MEASURE,
              required=True),
    GuiPlugin("Minimap",
              tab="uscope.gui.minimap:MinimapTab",
              order=GuiPlugin.ORDER_MINIMAP,
              required=True),
    GuiPlugin("Panorama",
              tab="uscope.gui.imaging:PanoramaTab",
              group=GROUP_PANORAMA,
              order=GuiPlugin.ORDER_PANORAMA,
              required=True),
    GuiPlugin("Stitching",
              tab="uscope.gui.stitching_tab:LocalStitchTab",
              group=GROUP_PANORAMA,
              order=GuiPlugin.ORDER_STITCHING),
    GuiPlugin("Imager",
              tab="uscope.gui.imaging:ImagerTab",
              order=GuiPlugin.ORDER_IMAGER,
              required=True),
    # Only with a stitch server configured
    GuiPlugin("xystitch",
              tab="uscope.gui.xystitch_tab:XystitchTab",
              group=GROUP_PANORAMA,
              order=GuiPlugin.ORDER_XYSTITCH,
              present="uscope.xystitch:remote_configured"),
    GuiPlugin("GRBL",
              tab="uscope.gui.machine:MachineTab",
              group=GROUP_ADVANCED,
              expert_only=True,
              order=GuiPlugin.ORDER_GRBL,
              required=True),
    GuiPlugin("Batch",
              tab="uscope.gui.widgets:BatchImageTab",
              group=GROUP_PANORAMA,
              expert_only=True,
              order=GuiPlugin.ORDER_BATCH,
              required=True),
    GuiPlugin("Scripting",
              tab="uscope.gui.scripting:ScriptingTab",
              group=GROUP_ADVANCED,
              expert_only=True,
              order=GuiPlugin.ORDER_SCRIPTING,
              required=True),
    GuiPlugin("CloudStitch",
              tab="uscope.gui.widgets:StitchingTab",
              group=GROUP_PANORAMA,
              expert_only=True,
              order=GuiPlugin.ORDER_CLOUD_STITCH,
              required=True),
    GuiPlugin("objectives",
              tab="uscope.gui.objectives:ObjectivesTab",
              title="Objectives",
              placement=OPTIONS,
              order=GuiPlugin.ORDER_OBJECTIVES,
              required=True),
    GuiPlugin("optics",
              tab="uscope.gui.cal_store:OpticsTab",
              title="Optics",
              placement=OPTIONS,
              order=GuiPlugin.ORDER_OPTICS,
              required=True),
    GuiPlugin("calibration",
              tab="uscope.gui.cal_store:CalibrationTab",
              title="Calibration",
              placement=OPTIONS,
              order=GuiPlugin.ORDER_CALIBRATION_STORE,
              required=True),
    GuiPlugin("instruments",
              tab="uscope.gui.instruments:InstrumentsTab",
              title="Instruments",
              placement=OPTIONS,
              order=GuiPlugin.ORDER_INSTRUMENTS,
              required=True),
]

BUILTIN_PACKAGES = (
    "uscope.gui_plugins.calibrate",
    "uscope.gui_plugins.objective_eval",
    "uscope.gui_plugins.ring_light",
)

# <script dir>/gui_plugins/<package>/__init__.py
EXTERNAL_DIR = "gui_plugins"

# Layout name => main tab names in display order (None: every tab)
# Tabs not listed aren't created. Advanced options pages and instrument tabs
# are always present. Packages may add their own (LAYOUTS in __init__.py)
LAYOUTS = {
    "full": None,
    # Imaging without stage automation (no Panorama / Minimap / Batch)
    "camera": [
        "Main",
        "Snapshots",
        "Measure",
        "Imager",
        "Calibrate",
        "Scripting",
    ],
}
DEFAULT_LAYOUT = "full"


def _package_plugins(module, source, log, layouts=None):
    if layouts is not None:
        for name, tabs in (getattr(module, "LAYOUTS", None) or {}).items():
            if name in layouts:
                log("WARNING: GUI plugin %s: layout %s already defined, "
                    "skipping" % (source, name))
                continue
            layouts[name] = tabs
    plugins = getattr(module, "GUI_PLUGINS", None)
    if plugins is None:
        log("WARNING: GUI plugin %s: no GUI_PLUGINS list, skipping" %
            (source, ))
        return []
    ret = []
    for plugin in plugins:
        if not isinstance(plugin, GuiPlugin):
            log("WARNING: GUI plugin %s: GUI_PLUGINS entry %r isn't a "
                "GuiPlugin, skipping" % (source, plugin))
            continue
        plugin.package = module.__name__
        plugin.source = source
        ret.append(plugin)
    return ret


def _import_external(directory, modname):
    """
    Import directory as package modname (unique: load_plugin_module() reuses
    one name for scripts, which would clash)
    """
    init = os.path.join(directory, "__init__.py")
    spec = importlib.util.spec_from_file_location(
        modname, init, submodule_search_locations=[directory])
    module = importlib.util.module_from_spec(spec)
    sys.modules[modname] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(modname, None)
        raise
    return module


def discover(script_dirs, log=print, layouts=None):
    """
    Descriptors of the external plugin packages in script_dirs
    ({source name: directory}), not yet loaded
    layouts: dict to add the packages' LAYOUTS to
    """
    ret = []
    for source, directory in (script_dirs or {}).items():
        root = os.path.join(directory, EXTERNAL_DIR)
        if not os.path.isdir(root):
            continue
        for basename in sorted(os.listdir(root)):
            pkgdir = os.path.join(root, basename)
            if basename.startswith("_") or not os.path.isfile(
                    os.path.join(pkgdir, "__init__.py")):
                continue
            where = "%s:%s/%s" % (source, EXTERNAL_DIR, basename)
            safe = "".join(c if c.isalnum() else "_"
                           for c in "%s_%s" % (source, basename))
            try:
                module = _import_external(pkgdir,
                                          "pyuscope_gui_plugin_" + safe)
            except Exception as e:
                log("WARNING: GUI plugin %s: failed to import: %s" %
                    (where, e))
                traceback.print_exc()
                continue
            ret += _package_plugins(module, where, log, layouts)
    return ret


def resolve_layout(layout, layouts):
    """
    layout: None (default), a layout name or a list of tab names
    Returns a list of main tab names, or None for every tab
    """
    if layout is None:
        layout = DEFAULT_LAYOUT
    if isinstance(layout, str):
        if layout not in layouts:
            raise ValueError("Unknown GUI layout %r (known: %s)" %
                             (layout, ", ".join(sorted(layouts))))
        layout = layouts[layout]
    if layout is None:
        return None
    if not isinstance(layout, (list, tuple)) or not all(
            isinstance(name, str) for name in layout):
        raise ValueError("GUI layout must be a list of tab names: %r" %
                         (layout, ))
    return list(layout)


def main_tab_key(plugins, tab_names=None):
    """
    Sort key for main tabs: display order with the tabs of a group together
    tab_names: layout order, None for GuiPlugin.order
    """
    if tab_names is None:
        position = lambda p: p.order
        groups = dict(GROUPS)
    else:
        position = lambda p: tab_names.index(p.name)
        groups = {}
    for plugin in sorted(plugins, key=position):
        if plugin.group:
            groups.setdefault(plugin.group, position(plugin))

    def key(plugin):
        if plugin.group:
            return groups[plugin.group], plugin.group, position(plugin)
        return position(plugin), "", 0

    return key


def load_plugins(script_dirs=None, log=print, layout=None):
    """
    Loaded descriptors (cls resolved): main tabs in display order, then
    Advanced options pages
    Sources: built in tabs, built in plugin packages, then external packages
    from script_dirs
    layout: see resolve_layout(). Main tabs it doesn't list aren't loaded
    A plugin that fails to load is logged and skipped unless required
    Duplicate names / titles are skipped
    """
    layouts = dict(LAYOUTS)
    plugins = list(BUILTIN_TABS)
    for modname in BUILTIN_PACKAGES:
        try:
            module = importlib.import_module(modname)
        except Exception as e:
            log("WARNING: GUI plugin %s: failed to import: %s" % (modname, e))
            traceback.print_exc()
            continue
        plugins += _package_plugins(module, modname, log, layouts)
    plugins += discover(script_dirs, log=log, layouts=layouts)

    tab_names = resolve_layout(layout, layouts)
    if tab_names is not None:
        known = {p.name for p in plugins if p.placement == MAIN}
        for name in tab_names:
            if name not in known:
                log("WARNING: GUI layout: no tab named %s" % (name, ))
        plugins = [
            p for p in plugins
            if p.placement != MAIN or p.name in tab_names
        ]

    ret = []
    names = set()
    titles = set()
    for plugin in plugins:
        try:
            if not plugin.is_present():
                log("GUI plugin %s (%s): hardware / configuration not detected, skipping" %
                    (plugin.name, plugin.source))
                continue
        except Exception as e:
            log("WARNING: GUI plugin %s (%s): hardware check failed: %s" %
                (plugin.name, plugin.source, e))
            continue
        try:
            plugin.load()
        except Exception as e:
            if plugin.required:
                raise
            log("WARNING: GUI plugin %s (%s): failed to load: %s" %
                (plugin.name, plugin.source, e))
            traceback.print_exc()
            continue
        if plugin.name in names or plugin.title in titles:
            log("WARNING: GUI plugin %s (%s): name or title already used, "
                "skipping" % (plugin.name, plugin.source))
            continue
        names.add(plugin.name)
        titles.add(plugin.title)
        ret.append(plugin)

    main = [p for p in ret if p.placement == MAIN]
    # Stable: listing order within the same order value
    main.sort(key=main_tab_key(main, tab_names))
    options = sorted([p for p in ret if p.placement == OPTIONS],
                     key=lambda p: p.order)
    return main + options
