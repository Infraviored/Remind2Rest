"""Reminders set off from outside (e.g. Home Assistant on a CO2 reading): a small HTTP listener in
the daemon. Off by default; config["triggers"] switches it on.

    POST http://<this computer>:<port>/trigger/<token>/<reminder>/due    show the reminder
    POST http://<this computer>:<port>/trigger/<token>/<reminder>/done   it was taken care of

The token is the only protection, so the URL is never logged. The scheduler decides what happens
with a signal (src/scheduler.py); this module only listens."""
import hmac
import json
import logging
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# min_repeat_min: a "due" within this many minutes after the same reminder is ignored.
# spacing_min: a "due" waits until this many minutes after the last reminder window of any type.
DEFAULTS = {"enabled": False, "port": 8737, "token": "", "min_repeat_min": 30, "spacing_min": 10}
ACTIONS = ("due", "done")
MAX_CLIENTS = 16


def normalize(conf):
    """config["triggers"] with every key present and of its type, in place; returns a new dict if
    conf is no dict."""
    if not isinstance(conf, dict):
        conf = {}
    conf["enabled"] = bool(conf.get("enabled", DEFAULTS["enabled"]))
    conf["token"] = str(conf.get("token") or "")
    for key, low, high in (("port", 1024, 65535), ("min_repeat_min", 0, 1440), ("spacing_min", 0, 1440)):
        try:
            value = int(conf.get(key, DEFAULTS[key]))
        except (TypeError, ValueError):
            value = DEFAULTS[key]
        conf[key] = value if low <= value <= high else DEFAULTS[key]
    return conf


def ensure_token(conf):
    """Give an enabled config its secret; True if one was made (the caller saves the config)."""
    if not conf.get("enabled") or conf.get("token"):
        return False
    conf["token"] = secrets.token_urlsafe(24)
    return True


def lan_address():
    """This computer's address in the local network, or None. Connecting a UDP socket only picks
    the outgoing interface; nothing is sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            return sock.getsockname()[0]
    except OSError:
        return None


def trigger_url(conf):
    """The base URL to call, or None while triggers are off or there is no network."""
    if not conf or not conf.get("enabled") or not conf.get("token"):
        return None
    address = lan_address()
    return f"http://{address}:{conf['port']}/trigger/{conf['token']}" if address else None


class _Handler(BaseHTTPRequestHandler):
    timeout = 5  # s; a client that stalls does not keep its thread

    def handle(self):
        timer = threading.Timer(self.timeout, self._abort)
        timer.daemon = True
        timer.start()
        try:
            super().handle()
        except OSError:
            pass
        finally:
            timer.cancel()

    def _abort(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def do_POST(self):
        try:
            length = min(max(int(self.headers.get("Content-Length") or 0), 0), 4096)
            self.rfile.read(length)  # not used; read so the connection closes cleanly
        except (ValueError, OSError):
            pass
        parts = self.path.split("?")[0].strip("/").split("/")
        if (len(parts) != 4 or parts[0] != "trigger"
                or not hmac.compare_digest(parts[1].encode(), self.server.token.encode())
                or parts[2] not in self.server.reminders or parts[3] not in ACTIONS):
            self._reply(404, {"result": "unknown"})
            return
        try:
            result, reason = self.server.on_trigger(parts[2], parts[3])
        except Exception as e:
            logging.error(f"Trigger {parts[2]}/{parts[3]} failed: {e}")
            self._reply(500, {"result": "error"})
            return
        self._reply(200, {"result": result, "reason": reason})

    def _reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass  # the request line holds the token


class _HTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer capped at MAX_CLIENTS concurrent requests."""
    daemon_threads = True

    def __init__(self, *args, max_clients=None, **kwargs):
        self._slots = threading.Semaphore(MAX_CLIENTS if max_clients is None else max_clients)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class TriggerServer:
    """Runs the listener while config["triggers"] is enabled; on_trigger(reminder, action) returns
    (result, reason)."""

    def __init__(self, on_trigger, reminders, host=""):
        self._on_trigger = on_trigger
        self._reminders = reminders
        self._host = host
        self._server = None
        self._running = None  # (port, token) the server was started with

    def configure(self, conf):
        """Start, restart or stop to match conf; True if something changed."""
        wanted = (conf["port"], conf["token"]) if conf and conf.get("enabled") and conf.get("token") else None
        if wanted == self._running:
            return False
        was_running = self._running is not None
        self.stop()
        if wanted is None:
            return True
        try:
            server = _HTTPServer((self._host, wanted[0]), _Handler)
        except OSError as e:
            logging.error(f"Triggers: cannot listen on port {wanted[0]}: {e}")
            return was_running
        server.token = wanted[1]
        server.on_trigger = self._on_trigger
        server.reminders = self._reminders
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self._server, self._running = server, wanted
        logging.info(f"Triggers: listening on port {server.server_address[1]}")
        return True

    @property
    def port(self):
        return self._server.server_address[1] if self._server else None

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        self._server = self._running = None
