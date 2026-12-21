# Before anything imports numpy + GStreamer: matplotlib's ft2font aborts /
# segfaults if its bundled libfreetype loads after the system one they pull in
import matplotlib.ft2font  # noqa: F401
