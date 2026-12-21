"""
Web server: FastAPI app on a session (see uscope/session.py HeadlessSession)

/                browser UI (uscope/web/static/)
/api/v1/...      REST API + /api/v1/events websocket (see api.py)
/api/v1/video    video websocket (see video.py)
/docs            OpenAPI docs
/get /set /run   legacy API (see legacy.py)
"""

from uscope.operations import for_session
from uscope.web import api
from uscope.web import legacy
from uscope.web import video
from uscope.web.auth import TokenAuthMiddleware
from uscope.web.die_setup import DieSetupTracker
from uscope.web.events import EventHub, Jogger
from uscope.web.scan import ScanTracker

from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import os
import re

DEFAULT_PORT = 8080
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
# Fits in a cookie / URL without escaping
TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-.~]+$")


class UIStaticFiles(StaticFiles):
    """
    Browsers revalidate (cheap: ETag) so they never run a stale UI after an update
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def check_token(token):
    if not token or not TOKEN_RE.match(token):
        raise ValueError("token: use letters, digits and - _ . ~ only")


def make_app(session, token=None, api_only=False):
    """
    token: required from clients if set (see auth.py)
    api_only: no browser UI
    """
    operations = for_session(session)
    scans = ScanTracker(session)
    scan_source = api.scan_source(scans)
    die_setup = DieSetupTracker(session, operations=operations)
    hub = EventHub(session, scans=scans, die_setup=die_setup,
                   operations=operations)

    def jog_stopped(owner, reason):
        owner.put({"type": "jog", "state": "stopped", "reason": reason})

    jogger = Jogger(session, on_stop=jog_stopped, operations=operations)
    videos = video.VideoManager(session)

    @asynccontextmanager
    async def lifespan(_app):
        operations.add_source(scan_source)
        session.microscope.stop_register(jogger, jogger.cancel)
        hub.start()
        jogger.start()
        try:
            yield
        finally:
            jogger.stop()
            session.microscope.stop_unregister(jogger)
            hub.stop()
            die_setup.close()
            videos.close()
            scans.close()
            operations.remove_source(scan_source)

    app = FastAPI(title="pyuscope", lifespan=lifespan)
    app.state.web = api.WebContext(session=session,
                                   hub=hub,
                                   jogger=jogger,
                                   scans=scans,
                                   video=videos,
                                   operations=operations,
                                   die_setup=die_setup)
    app.include_router(api.router, prefix="/api/v1")
    app.include_router(video.router, prefix="/api/v1")
    app.include_router(legacy.router)
    if not api_only:

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(os.path.join(STATIC_DIR, "index.html"),
                                headers={"Cache-Control": "no-cache"})

        app.mount("/static",
                  UIStaticFiles(directory=STATIC_DIR),
                  name="static")
    if token:
        check_token(token)
        app.add_middleware(TokenAuthMiddleware, token=token)
    return app


def serve(session,
          host="127.0.0.1",
          port=DEFAULT_PORT,
          token=None,
          api_only=False,
          log_level="warning"):
    """
    Run until Ctrl+C (blocks)
    Returns False if the server couldn't start (ex: port in use)
    """
    import uvicorn

    app = make_app(session, token=token, api_only=api_only)
    config = uvicorn.Config(app,
                            host=host,
                            port=port,
                            log_level=log_level,
                            timeout_graceful_shutdown=2)
    server = uvicorn.Server(config)
    server.run()
    return server.started
