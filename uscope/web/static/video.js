// Live video from /api/v1/video (see uscope/web/video.py) into an <img>
//
// const video = new VideoStream(img, {width: 1024, fps: 10, quality: 70});
// video.onstate = (state) => ...;  // "connecting", "live", "reconnecting", "stopped"
// video.oninfo = (info) => ...;    // {source_width, source_height, width, height}
// video.start();
// video.configure({width: 640});
//
// Reconnects by itself (server restart, camera restart, network drop)
// except after a policy close (1008: bad token / options): stops
// Disconnects while the page is hidden (saves bandwidth on phones)

const PING_PERIOD = 5000;
// Nothing received (not even a pong) for this long: connection is dead
const DEAD_TIMEOUT = 15000;
const RETRY_MIN = 500;
const RETRY_MAX = 5000;
// Server closes: retrying won't help
const CLOSE_POLICY = 1008;

export function wsUrl(path, params = {}) {
    // Relative + ws / wss by scheme: works behind a reverse proxy
    const url = new URL(path, document.baseURI);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    for (const [k, v] of Object.entries(params)) {
        url.searchParams.set(k, v);
    }
    return url;
}

export class VideoStream {
    constructor(img, options = {}) {
        this.img = img;
        this.options = {...options};
        this.onstate = null;
        this.oninfo = null;
        this.onconfig = null;
        this.info = null;
        this.state = "stopped";
        this.ws = null;
        this.running = false;
        this.retryDelay = RETRY_MIN;
        this.retryTimer = null;
        this.pingTimer = null;
        this.lastRx = 0;
        // configure() while connecting: sent once open (the URL had the old options)
        this.configDirty = false;
        // Latest frame wins here too: don't queue up blobs while the img decodes
        this.decoding = false;
        this.pending = null;
        this.url = null;
        this.frames = 0;
        this.img.addEventListener("load", () => this.frameShown());
        this.img.addEventListener("error", () => this.frameShown());
        document.addEventListener("visibilitychange", () => this.visibilityChanged());
    }

    start() {
        if (this.running) {
            return;
        }
        this.running = true;
        this.connect();
    }

    stop() {
        this.running = false;
        this.disconnect();
        // The img keeps showing the decoded frame
        if (this.url && !this.decoding) {
            URL.revokeObjectURL(this.url);
            this.url = null;
        }
        this.setState("stopped");
    }

    // {width, height, quality, fps}: kept for reconnects
    configure(options) {
        Object.assign(this.options, options);
        if (!this.ws) {
            // Next connect() puts them in the URL
            return;
        }
        if (this.ws.readyState === WebSocket.OPEN) {
            this.ws.send(JSON.stringify({type: "config", ...options}));
        } else {
            this.configDirty = true;
        }
    }

    setState(state) {
        if (state === this.state) {
            return;
        }
        this.state = state;
        if (this.onstate) {
            this.onstate(state);
        }
    }

    connect() {
        clearTimeout(this.retryTimer);
        this.retryTimer = null;
        if (!this.running || document.hidden) {
            return;
        }
        this.setState(this.frames ? "reconnecting" : "connecting");
        const ws = new WebSocket(wsUrl("api/v1/video", this.options));
        ws.binaryType = "blob";
        this.ws = ws;
        this.configDirty = false;
        this.lastRx = Date.now();
        ws.onopen = () => {
            if (ws !== this.ws || !this.configDirty) {
                return;
            }
            this.configDirty = false;
            ws.send(JSON.stringify({type: "config", ...this.options}));
        };
        ws.onmessage = (ev) => {
            if (ws !== this.ws) {
                return;
            }
            this.lastRx = Date.now();
            if (typeof ev.data === "string") {
                let msg;
                try {
                    msg = JSON.parse(ev.data);
                } catch (e) {
                    console.warn("video: bad message", e);
                    return;
                }
                if (msg && typeof msg === "object") {
                    this.message(msg);
                }
            } else {
                this.retryDelay = RETRY_MIN;
                this.setState("live");
                this.frame(ev.data);
            }
        };
        ws.onclose = (ev) => {
            if (ws !== this.ws) {
                return;
            }
            this.disconnect();
            if (ev.code === CLOSE_POLICY) {
                console.warn("video: refused by the server, not retrying", ev.reason);
                this.stop();
                return;
            }
            this.scheduleReconnect();
        };
        this.pingTimer = setInterval(() => this.ping(), PING_PERIOD);
    }

    disconnect() {
        clearTimeout(this.retryTimer);
        this.retryTimer = null;
        clearInterval(this.pingTimer);
        this.pingTimer = null;
        this.configDirty = false;
        // From the old connection (may have another geometry)
        this.pending = null;
        if (this.ws) {
            const ws = this.ws;
            this.ws = null;
            ws.close();
        }
    }

    scheduleReconnect() {
        if (!this.running) {
            return;
        }
        this.setState("reconnecting");
        this.retryTimer = setTimeout(() => this.connect(), this.retryDelay);
        this.retryDelay = Math.min(RETRY_MAX, this.retryDelay * 2);
    }

    ping() {
        if (!this.ws) {
            return;
        }
        if (Date.now() - this.lastRx > DEAD_TIMEOUT) {
            this.disconnect();
            this.scheduleReconnect();
            return;
        }
        if (this.ws.readyState === WebSocket.OPEN) {
            this.ws.send(JSON.stringify({type: "ping"}));
        }
    }

    message(msg) {
        if (msg.type === "info") {
            this.info = msg;
            if (this.oninfo) {
                this.oninfo(msg);
            }
        } else if (msg.type === "config") {
            if (this.onconfig) {
                this.onconfig(msg.options);
            }
        } else if (msg.type === "error") {
            console.warn("video:", msg.detail);
        }
    }

    frame(blob) {
        this.frames += 1;
        if (this.decoding) {
            this.pending = blob;
            return;
        }
        this.show(blob);
    }

    show(blob) {
        this.decoding = true;
        if (this.url) {
            URL.revokeObjectURL(this.url);
        }
        this.url = URL.createObjectURL(blob);
        this.img.src = this.url;
    }

    frameShown() {
        this.decoding = false;
        if (!this.running && this.url) {
            // Stopped while decoding: release the last frame
            URL.revokeObjectURL(this.url);
            this.url = null;
        }
        if (this.pending) {
            const blob = this.pending;
            this.pending = null;
            this.show(blob);
        }
    }

    visibilityChanged() {
        if (!this.running) {
            return;
        }
        if (document.hidden) {
            this.disconnect();
            this.setState("reconnecting");
        } else if (!this.ws) {
            this.retryDelay = RETRY_MIN;
            this.connect();
        }
    }
}
