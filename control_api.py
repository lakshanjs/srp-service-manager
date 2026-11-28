"""Local control API: lets other tools (Claude Code, smctl, scripts) drive the running app.

A small HTTP server on 127.0.0.1 that does exactly what the UI's buttons do — start, stop,
restart, Start All, run a task, read logs — so an assistant works against the same processes
and the same log lines the user is watching, instead of spawning its own copies.

Every request needs the bearer token written to `%APPDATA%\\OnCodes\\control.json` along
with the port. Only processes running as this user can read that file, which is what keeps
other local software (and any web page doing a localhost fetch) out.

Actions are run on the Tk main thread via root.after(): Tkinter isn't thread-safe, and going
through the UI's own handlers means the window reflects what was done, as if clicked."""

import os
import re
import json
import time
import queue
import socket
import secrets
import threading
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import config_manager as config
import readiness
import winapi
import vault as vaultlib

CONTROL_FILE_NAME = "control.json"
DEFAULT_PORT = 47615
UI_CALL_TIMEOUT = 15   # seconds to wait for the main thread to run an action
MAX_WAIT = 60          # cap on the `wait` a caller can ask for after an action
CONFIRM_TIMEOUT = 120  # how long a removal waits for the user to answer in the window
MAX_CONFIRM_TIMEOUT = 300
COMMAND_TIMEOUT = 120  # run_command: how long to wait for the command to finish
MAX_COMMAND_TIMEOUT = 600


def control_file_path():
    return os.path.join(config.config_dir(), CONTROL_FILE_NAME)


class ExclusiveHTTPServer(ThreadingHTTPServer):
    """An HTTP server that owns its port outright.

    http.server sets SO_REUSEADDR, which on Windows lets a *second* process bind a port
    that is already in use. Then a second instance of the app shares the port with the
    first and requests land on either one, and any local program could bind it the same
    way and read the bearer token off incoming requests. SO_EXCLUSIVEADDRUSE refuses both:
    the bind fails, and start() moves on to a free port."""
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class LogBuffer:
    """The last N lines of every log the UI shows, numbered so a reader can ask for only what
    arrived after a point (e.g. "everything since I hit restart").

    Sequence numbers are global across all logs, so one cursor taken before an action
    covers whichever services it touches. Written from output threads; guarded by a lock."""

    def __init__(self, max_lines=2000):
        self.max_lines = max_lines
        self.lock = threading.Lock()
        self.seq = 0
        self.logs = {}   # log key -> deque of (seq, timestamp, text)

    def append(self, key, text):
        with self.lock:
            log = self.logs.get(key)
            if log is None:
                log = self.logs[key] = deque(maxlen=self.max_lines)
            stamp = time.time()
            # One entry per line, so `tail` counts lines the way a reader expects.
            for line in str(text).splitlines() or [""]:
                self.seq += 1
                log.append((self.seq, stamp, line))

    def cursor(self):
        with self.lock:
            return self.seq

    def read(self, key, since=0, tail=200):
        with self.lock:
            lines = [entry for entry in self.logs.get(key, ()) if entry[0] > since]
            seq = self.seq
        if tail:
            lines = lines[-tail:]
        return {"lines": [{"seq": s, "time": round(t, 3), "text": x} for s, t, x in lines],
                "cursor": seq}

    def clear(self, key):
        with self.lock:
            self.logs.pop(key, None)

    def keys(self):
        with self.lock:
            return list(self.logs)

    def search(self, regex, keys=None, since=0, limit=100, context=0):
        """Lines matching `regex` in the given logs (all when None), oldest first, at most
        `limit` (the newest are kept). Each match carries `context` lines either side."""
        with self.lock:
            snapshot = {k: list(v) for k, v in self.logs.items() if keys is None or k in keys}
            seq = self.seq
        matches = []
        for key, entries in snapshot.items():
            for i, (s, t, text) in enumerate(entries):
                if s <= since or not regex.search(text):
                    continue
                match = {"log": key, "seq": s, "time": round(t, 3), "text": text}
                if context:
                    match["before"] = [e[2] for e in entries[max(0, i - context):i]]
                    match["after"] = [e[2] for e in entries[i + 1:i + 1 + context]]
                matches.append(match)
        matches.sort(key=lambda m: m["seq"])
        total = len(matches)
        return {"matches": matches[-limit:] if limit else matches, "total": total,
                "cursor": seq}


class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


class ControlServer:
    def __init__(self, root, service_manager, ui):
        self.root = root
        self.sm = service_manager
        self.ui = ui
        self.token = secrets.token_urlsafe(32)
        self.httpd = None

    # --------------------------------------------------------------- lifecycle

    def start(self, port=DEFAULT_PORT):
        """Bind and serve in the background. Falls back to any free port if the configured
        one is taken (e.g. a second instance); clients read the real one from control.json."""
        handler = self._make_handler()
        for candidate in (port, 0):
            try:
                self.httpd = ExclusiveHTTPServer(("127.0.0.1", candidate), handler)
                break
            except OSError:
                continue
        if self.httpd is None:
            return None
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self._write_control_file()
        return self.httpd.server_address[1]

    def _write_control_file(self):
        info = {"port": self.httpd.server_address[1], "token": self.token, "pid": os.getpid()}
        with open(control_file_path(), "w", encoding="utf-8") as file:
            json.dump(info, file, indent=2)

    def stop(self):
        if self.httpd is None:
            return
        self.httpd.shutdown()
        # Only remove the file if it's still ours; a newer instance may have replaced it.
        try:
            with open(control_file_path(), encoding="utf-8") as file:
                if json.load(file).get("pid") == os.getpid():
                    os.remove(control_file_path())
        except (OSError, ValueError):
            pass

    # ----------------------------------------------------------------- helpers

    def on_ui(self, fn):
        """Run fn on the Tk main thread and return its result (or raise its exception)."""
        result = queue.Queue(maxsize=1)

        def run():
            try:
                result.put((True, fn()))
            except Exception as e:  # handed back to the request thread
                result.put((False, e))

        self.root.after(0, run)
        try:
            ok, value = result.get(timeout=UI_CALL_TIMEOUT)
        except queue.Empty:
            raise ApiError(504, "The app's main thread didn't respond (is a dialog open?).")
        if not ok:
            raise value
        return value

    def resolve_service(self, name):
        """Exact name, else case-insensitive, else a unique substring — so "neo django" or
        "centrifugo" work without the exact casing, but an ambiguous guess is refused."""
        if not name:
            raise ApiError(400, "Missing 'service'.")
        names = list(self.sm.services)
        if name in names:
            return name
        low = name.lower()
        exact = [n for n in names if n.lower() == low]
        if len(exact) == 1:
            return exact[0]
        partial = [n for n in names if low in n.lower()]
        if len(partial) == 1:
            return partial[0]
        if partial:
            raise ApiError(409, f"'{name}' matches several services.", candidates=partial)
        raise ApiError(404, f"No service named '{name}'.", services=names)

    def resolve_app(self, app_id):
        if not app_id:
            raise ApiError(400, "Missing 'app'.")
        for app in self.sm.apps:
            if app_id.lower() in (app["id"].lower(), str(app.get("name", "")).lower()):
                return app["id"]
        raise ApiError(404, f"No app '{app_id}'.", apps=[a["id"] for a in self.sm.apps])

    def service_kind(self, name):
        info = self.sm.services[name]
        if info.get("type"):
            return info["type"]
        return "cron" if "url" in info else "process"

    def service_status(self, name):
        sm = self.sm
        kind = self.service_kind(name)
        status = {"name": name, "type": kind, "apps": sm.apps_of(name),
                  "shared": sm.is_shared(name), "running": sm.is_running(name)}
        if sm.is_temporary(name):
            status["temporary"] = True
        if name in sm.starting:
            status["state"] = "starting"
        if name in sm.waiting_for_deps:
            status["state"] = "waiting for dependencies"
        if sm.services[name].get("port"):
            status["port"] = sm.services[name]["port"]
        if sm.services[name].get("depends_on"):
            status["depends_on"] = list(sm.services[name]["depends_on"])
        if kind == "winservice":
            status["state"] = sm.winservice_status.get(name, "unknown")
            status["service_name"] = sm.services[name].get("service_name")
        proc = sm.processes.get(name) if kind == "process" else None
        if hasattr(proc, "pid") and status["running"]:
            status["pid"] = proc.pid
        if kind == "process" and not status["running"] and sm.exit_codes.get(name) is not None:
            status["exit_code"] = sm.exit_codes[name]  # exited on its own, i.e. crashed
            status["state"] = "crashed" if sm.exit_codes[name] else "exited"
        if hasattr(proc, "pid") and status["running"] and sm.started_at.get(name):
            status["uptime_s"] = int(time.time() - sm.started_at[name])
        info = sm.services[name]
        if info.get("temporary"):
            owner = info.get("owner") if isinstance(info.get("owner"), dict) else None
            status["lifetime"] = "session" if owner else "app"
            if info.get("expires_at"):
                status["expires_in_s"] = max(0, int(info["expires_at"] - time.time()))
        if kind == "task" and not status["running"] and name in sm.task_exit_codes:
            status["exit_code"] = sm.task_exit_codes[name]
        if kind == "task":
            status["interactive"] = bool(sm.services[name].get("interactive", False))
        return status

    # ----------------------------------------------------------------- routes

    def handle(self, method, path, query, body):
        route = (method, path.rstrip("/") or "/")
        routes = {
            ("GET", "/api/health"): self.get_health,
            ("GET", "/api/status"): self.get_status,
            ("GET", "/api/logs"): self.get_logs,
            ("GET", "/api/activity"): self.get_activity,
            ("POST", "/api/start"): lambda q, b: self.service_action("start", b),
            ("POST", "/api/stop"): lambda q, b: self.service_action("stop", b),
            ("POST", "/api/restart"): lambda q, b: self.service_action("restart", b),
            ("POST", "/api/run_task"): lambda q, b: self.service_action("run_task", b),
            ("POST", "/api/stop_task"): lambda q, b: self.service_action("stop_task", b),
            ("POST", "/api/task_input"): self.task_input,
            ("POST", "/api/start_all"): lambda q, b: self.app_action("start_all", b),
            ("POST", "/api/stop_all"): lambda q, b: self.app_action("stop_all", b),
            ("POST", "/api/restart_all"): lambda q, b: self.app_action("restart_all", b),
            ("GET", "/api/service_config"): self.get_service_config,
            ("POST", "/api/add_service"): self.add_service,
            ("POST", "/api/update_service"): self.update_service,
            ("POST", "/api/remove_service"): self.remove_service,
            ("GET", "/api/project_config"): self.get_project_config,
            ("POST", "/api/add_project"): self.add_project,
            ("POST", "/api/update_project"): self.update_project,
            ("POST", "/api/remove_project"): self.remove_project,
            ("POST", "/api/wait_for"): self.wait_for,
            ("POST", "/api/run_command"): self.run_command,
            ("GET", "/api/search_logs"): self.search_logs,
            ("POST", "/api/clone_service"): self.clone_service,
            ("GET", "/api/ports"): self.get_ports,
            ("POST", "/api/release"): self.release,
            ("GET", "/api/vault"): self.vault_list,
            ("POST", "/api/vault_get"): self.vault_get,
            ("POST", "/api/vault_set"): self.vault_set,
            ("POST", "/api/vault_delete"): self.vault_delete,
        }
        fn = routes.get(route)
        if fn is None:
            raise ApiError(404, f"No route {method} {path}.")
        return fn(query, body)

    def get_health(self, query, body):
        return {"ok": True, "pid": os.getpid(), "cursor": self.ui.log_buffer.cursor()}

    def get_status(self, query, body):
        def collect():
            app = query.get("app")
            names = self.sm.services_for_app(self.resolve_app(app)) if app else list(self.sm.services)
            return {"apps": [{"id": a["id"], "name": a.get("name", a["id"]),
                              "temporary": bool(a.get("temporary")),
                              "services": self.sm.services_for_app(a["id"])}
                             for a in self.sm.apps],
                    "services": [self.service_status(n) for n in names],
                    "cursor": self.ui.log_buffer.cursor()}
        return self.on_ui(collect)

    def get_logs(self, query, body):
        wanted = query.get("service")
        if wanted and wanted not in self.sm.services and wanted in self.ui.log_buffer.keys():
            name = wanted  # removed since, but its output is still in the buffer
        else:
            name = self.resolve_service(wanted)
        since, tail = int(query.get("since", 0)), int(query.get("tail", 200))
        return {"service": name, **self.ui.log_buffer.read(name, since, tail)}

    def get_activity(self, query, body):
        app_id = self.resolve_app(query.get("app") or self.ui.current_app)
        since, tail = int(query.get("since", 0)), int(query.get("tail", 200))
        return {"app": app_id, **self.ui.log_buffer.read(f"activity:{app_id}", since, tail)}

    def _wait_then_report(self, body, cursor, report):
        """Optionally hold the response for up to `wait` seconds so the caller gets the
        first output an action produced (e.g. a traceback, or "Listening on :8000")."""
        wait = min(float(body.get("wait") or 0), MAX_WAIT)
        if wait > 0:
            time.sleep(wait)
        return report()

    def service_action(self, action, body):
        name = self.resolve_service(body.get("service"))
        kind = self.service_kind(name)
        if action in ("run_task", "stop_task") and kind != "task":
            raise ApiError(400, f"'{name}' is a {kind}, not a task; use start/stop/restart.")
        if action in ("start", "stop", "restart") and kind in ("task", "logview"):
            hint = "use run_task" if kind == "task" else "a log view has nothing to run"
            raise ApiError(400, f"'{name}' is a {kind} ({hint}).")

        # A child process launches on a background thread after a stray-process scan; a
        # stop arriving in that gap would find nothing to stop and the start would win.
        if action in ("stop", "restart"):
            self._await_start(name)
        # The UI disables Restart on a stopped service; asked to restart one, just start it.
        if action == "restart" and not self.on_ui(lambda: self.sm.is_running(name)):
            action = "start"

        spec, before = self._ready_spec(name, body)
        cursor = self.ui.log_buffer.cursor()
        handlers = {
            "start": self.ui._do_start,
            "stop": self.ui._do_stop,
            "restart": self.ui._do_restart,
            "run_task": self.ui._do_run_task,
            "stop_task": lambda n: self.sm.stop_task(n, self.ui.append_output),
        }
        self.on_ui(lambda: handlers[action](name))

        def report():
            ready = None
            if spec is not None and action != "stop" and action != "stop_task":
                ready = readiness.wait(self.sm, self.ui.log_buffer, name, cursor, spec, before)
            if body.get("wait") or ready:
                self._await_start(name)  # a caller who waited wants the launch, not "starting"
            status = self.on_ui(lambda: self.service_status(name))
            out = {"ok": True, "action": action, "status": status, "cursor_before": cursor}
            if ready is not None:
                out["ready"] = ready
            if kind == "winservice" and action != "stop":
                out["note"] = "Windows services need the user to accept a UAC prompt."
            out["output"] = self.ui.log_buffer.read(name, since=cursor, tail=200)["lines"]
            return out
        if spec is not None:
            return report()  # waited for readiness instead of a fixed time
        return self._wait_then_report(body, cursor, report)

    def _ready_spec(self, name, body):
        """(spec, port holders before) for a request's `ready`, or (None, None) without one."""
        ready = body.get("ready")
        if not ready:
            return None, None
        try:
            spec = readiness.spec_for(self.sm, name, ready)
        except ValueError as e:
            raise ApiError(400, str(e))
        return spec, readiness.holders_before(spec)

    def wait_for(self, query, body):
        """Wait for a service that's already starting (or running) to be ready: its output
        after `since` matches, or a new process listens on the port."""
        name = self.resolve_service(body.get("service"))
        spec, before = self._ready_spec(name, {"ready": {
            k: body.get(k) for k in ("pattern", "port", "timeout")}})
        since = body.get("since")
        cursor = int(since) if since is not None else self.ui.log_buffer.cursor()
        # Whoever listens on the port counts here: the start already happened, and a
        # service that's already up should answer at once.
        ready = readiness.wait(self.sm, self.ui.log_buffer, name, cursor, spec, set())
        return {"ok": True, "service": name, "ready": ready, "cursor_before": cursor,
                "status": self.on_ui(lambda: self.service_status(name)),
                "output": self.ui.log_buffer.read(name, since=cursor, tail=200)["lines"]}

    def _await_start(self, name, timeout=30):
        deadline = time.time() + timeout
        while name in self.sm.starting and time.time() < deadline:
            time.sleep(0.1)

    # ------------------------------------------------------- editing services

    def get_service_config(self, query, body):
        name = self.resolve_service(query.get("service"))

        def collect():
            sm = self.sm
            info = sm.services[name]
            resolved = {key: sm.resolve(name, key) for key in ("command", "dir", "log_file")
                        if key in info}
            return {"service": name, "type": config.service_kind(info),
                    "definition": json.loads(json.dumps(info)), "resolved": resolved,
                    "apps": [a["id"] for a in sm.apps],
                    "fields": {k: sorted(v) for k, v in config.KIND_FIELDS.items()}}
        return self.on_ui(collect)

    def _check_secrets(self, info, before=None):
        """A definition sent through the API may only use secrets that exist and aren't
        hidden from Claude. Tokens it already had are left alone (the user put them there)."""
        refs = set(vaultlib.Vault.refs(info)) - set(vaultlib.Vault.refs(before or {}))
        apps = self._app_refs(info)
        scope = apps[0] if apps else None
        for _kind, name, field in sorted(refs):
            entry = self.sm.vault.find(name, scope)
            if entry is None or entry.get("access") == "hidden":
                where = f"project '{scope}' or the general secrets" if scope else "the general secrets"
                raise ApiError(400, f"No secret called '{name}' in {where}. vault_list shows "
                                    "what's there; the user can add it on the Vault page.")
            try:
                self.sm.vault.lookup(name, field or None, scope)
            except vaultlib.VaultError as e:
                raise ApiError(400, str(e))

    def _commit(self, old_name, new_name, info):
        """Validate, then save through the editor's own path (rebuilds the page and nav)."""
        self.on_ui(lambda: self._check_secrets(
            info, self.sm.services.get(old_name) if old_name else None))

        def run():
            sm = self.sm
            try:
                name, clean = config.validate_service(new_name, info, sm.services,
                                                      sm.app_id_list, old_name,
                                                      sm.temporary_app_ids())
            except ValueError as e:
                raise ApiError(400, str(e))
            was_running = old_name is not None and sm.is_running(old_name)
            self.ui.commit_service(old_name, name, clean)
            out = {"ok": True, "service": name, "definition": clean,
                   "status": self.service_status(name)}
            if was_running and old_name != name and not sm.is_winservice(name):
                out["note"] = "Renaming stopped it; start it again under the new name."
            elif was_running and not sm.is_winservice(name):
                out["note"] = "It's still running the old definition; restart it to apply."
            return out
        return self.on_ui(run)

    def _lifetime(self, definition, body, app_ids=()):
        """Apply a request's `temporary` / `lifetime` / `ttl` / `owner_pid` to a definition.

        A temporary entry made by a session (owner_pid, i.e. Claude Code's MCP server) goes
        when that session ends, unless lifetime is "app" (until the app closes). `ttl`
        removes it after that many seconds either way."""
        definition = dict(definition)
        if body.get("temporary") is not None:
            definition["temporary"] = bool(body["temporary"])
        # Anything in a temporary project is temporary, so it gets the same lifetime.
        if any(self.sm.app_is_temporary(a) for a in app_ids):
            definition.setdefault("temporary", True)
        lifetime = body.get("lifetime")
        if lifetime not in (None, "session", "app"):
            raise ApiError(400, "'lifetime' is \"session\" (until this Claude Code session ends) "
                                "or \"app\" (until the app closes).")
        if not definition.get("temporary"):
            if body.get("ttl") or lifetime:
                raise ApiError(400, "'ttl' and 'lifetime' are for temporary entries; "
                                    "pass temporary: true.")
            return definition
        owner_pid = body.get("owner_pid")
        if lifetime == "app":
            definition.pop("owner", None)
        elif owner_pid and (lifetime == "session" or "owner" not in definition):
            definition["owner"] = {"pid": int(owner_pid),
                                   "name": str(body.get("requester") or "session")}
        ttl = body.get("ttl")
        if ttl is not None:
            try:
                ttl = float(ttl)
            except (TypeError, ValueError):
                raise ApiError(400, "'ttl' must be a number of seconds.")
            if ttl <= 0:
                definition.pop("expires_at", None)
            else:
                definition["expires_at"] = round(time.time() + ttl)
        return definition

    @staticmethod
    def _app_refs(definition):
        apps = definition.get("app")
        return [apps] if isinstance(apps, str) else list(apps or [])

    def add_service(self, query, body):
        definition = body.get("definition")
        if not isinstance(definition, dict):
            raise ApiError(400, "Missing 'definition' (an object, as in services.json).")
        definition = self.on_ui(lambda: self._lifetime(definition, body,
                                                       self._app_refs(definition)))
        out = self._commit(None, str(body.get("name") or ""), definition)
        if body.get("start"):
            name, kind = out["service"], self.service_kind(out["service"])
            if kind == "logview":
                out["note"] = "A log view has nothing to start; it tails its file already."
            else:
                action = "run_task" if kind == "task" else "start"
                out["started"] = self.service_action(action, {
                    "service": name, "wait": body.get("wait"), "ready": body.get("ready")})
                out["status"] = out["started"]["status"]
        return out

    def clone_service(self, query, body):
        """Copy a service under a new name, with `changes` merged in (null deletes a key).
        A clone of a temporary service is temporary too, unless told otherwise."""
        source = self.resolve_service(body.get("service"))
        new_name = str(body.get("name") or "").strip()
        changes = body.get("changes") or {}
        if not isinstance(changes, dict):
            raise ApiError(400, "'changes' must be an object.")
        info = json.loads(json.dumps(self.sm.services[source]))
        for key in config.TEMP_META_KEYS:
            info.pop(key, None)
        for key, value in changes.items():
            if value is None:
                info.pop(key, None)
            else:
                info[key] = value
        info = self.on_ui(lambda: self._lifetime(info, body, self._app_refs(info)))
        out = self._commit(None, new_name, info)
        out["cloned_from"] = source
        if body.get("start"):
            kind = self.service_kind(out["service"])
            if kind not in ("logview",):
                out["started"] = self.service_action(
                    "run_task" if kind == "task" else "start",
                    {"service": out["service"], "wait": body.get("wait"),
                     "ready": body.get("ready")})
                out["status"] = out["started"]["status"]
        return out

    def update_service(self, query, body):
        """Merge `changes` into the current definition; a null value deletes that key.
        `rename` gives the service a new name."""
        name = self.resolve_service(body.get("service"))
        changes = body.get("changes") or {}
        if not isinstance(changes, dict):
            raise ApiError(400, "'changes' must be an object.")
        if not changes and not body.get("rename"):
            raise ApiError(400, "Nothing to change: pass 'changes' and/or 'rename'.")
        info = json.loads(json.dumps(self.sm.services[name]))
        for key, value in changes.items():
            if value is None:
                info.pop(key, None)
            else:
                info[key] = value
        if any(body.get(k) is not None for k in ("ttl", "lifetime")) or "temporary" in changes:
            info = self.on_ui(lambda: self._lifetime(info, body, self._app_refs(info)))
        return self._commit(name, str(body.get("rename") or name), info)

    def remove_service(self, query, body):
        """Ask the user in the window, and only remove on a yes. Holds the request open
        until they answer, or `timeout` seconds pass (which withdraws the question).
        A temporary service is removed straight away: it was spun up to be thrown away."""
        name = self.resolve_service(body.get("service"))
        if self.on_ui(lambda: self.sm.is_temporary(name)):
            self.on_ui(lambda: self.ui.remove_service_now(name))
            return {"ok": True, "removed": True, "service": name, "temporary": True}

        def remove():
            if name in self.sm.services:
                self.ui.remove_service_now(name)
        verdict = self._confirm(
            body, lambda requester, on_answer: self.ui.ask_to_remove(name, requester, on_answer),
            remove)
        return {**verdict, "service": name}

    def _confirm(self, body, ask, on_yes):
        """Put a yes/no to the user in the window and wait for it; run on_yes (on the Tk
        thread) only on a yes. Returns {"ok", "removed", ["reason"]}."""
        requester = str(body.get("requester") or "A script using the control API")
        timeout = min(float(body.get("timeout") or CONFIRM_TIMEOUT), MAX_CONFIRM_TIMEOUT)
        answered = threading.Event()
        result = {}

        def on_answer(yes):  # runs on the Tk thread, from the dialog
            try:
                if yes:
                    on_yes()
            finally:
                result["removed"] = bool(yes)
                answered.set()

        dialog = self.on_ui(lambda: ask(requester, on_answer))
        if not answered.wait(timeout):
            self.on_ui(dialog.close)
            answered.wait(5)
            return {"ok": False, "removed": False,
                    "reason": f"No answer in the window within {int(timeout)}s; nothing removed."}
        if not result.get("removed"):
            return {"ok": False, "removed": False, "reason": "The user chose to keep it."}
        return {"ok": True, "removed": True}

    # ------------------------------------------------------- editing projects

    def project_info(self, app_id):
        sm = self.sm
        app = sm.app_by_id[app_id]
        return {"id": app_id, "name": app.get("name", app_id),
                "temporary": bool(app.get("temporary")),
                "services": sm.services_for_app(app_id)}

    def get_project_config(self, query, body):
        app_id = self.resolve_app(query.get("app"))

        def collect():
            sm = self.sm
            app = sm.app_by_id[app_id]
            scope = sm.app_scope(app_id)
            tokens = {k: config.expand_tokens(v, scope) for k, v in app.items()
                      if k not in config.APP_RESERVED_KEYS and isinstance(v, str)}
            resolved = {"tokens": tokens}
            if isinstance(app.get("build"), dict) and app["build"].get("path"):
                resolved["build_path"] = config.expand_tokens(app["build"]["path"], scope)
            return {**self.project_info(app_id),
                    "definition": json.loads(json.dumps(app)), "resolved": resolved,
                    "path_roots": dict(sm.paths),
                    "reserved_keys": sorted(config.APP_RESERVED_KEYS),
                    "projects": [a["id"] for a in sm.apps]}
        return self.on_ui(collect)

    def add_project(self, query, body):
        definition = body.get("definition")
        if not isinstance(definition, dict):
            raise ApiError(400, "Missing 'definition' (an object, as in services.json's apps).")
        definition = self.on_ui(lambda: self._lifetime(definition, body))

        def run():
            sm = self.sm
            try:
                clean = config.validate_app(definition, sm.app_by_id,
                                            used_colors=[a.get("color") for a in sm.apps])
            except ValueError as e:
                raise ApiError(400, str(e))
            self.ui.commit_app(None, clean)
            return {"ok": True, "app": clean["id"], "definition": clean,
                    "project": self.project_info(clean["id"])}
        return self.on_ui(run)

    def update_project(self, query, body):
        """Merge `changes` into a project's definition; a null value deletes that key.
        The id can't change."""
        app_id = self.resolve_app(body.get("app"))
        changes = body.get("changes") or {}
        if not isinstance(changes, dict) or (not changes and body.get("ttl") is None
                                             and body.get("lifetime") is None):
            raise ApiError(400, "Pass 'changes': an object merged into the definition.")

        def run():
            sm = self.sm
            info = json.loads(json.dumps(sm.app_by_id[app_id]))
            for key, value in changes.items():
                if value is None:
                    info.pop(key, None)
                else:
                    info[key] = value
            if any(body.get(k) is not None for k in ("ttl", "lifetime")) or "temporary" in changes:
                info = self._lifetime(info, body)
            try:
                clean = config.validate_app(info, sm.app_by_id, app_id)
            except ValueError as e:
                raise ApiError(400, str(e))

            out = {"ok": True, "app": app_id, "definition": clean}
            was_temporary = sm.app_is_temporary(app_id)
            if clean.get("temporary") and not was_temporary:
                if sm.permanent_app_ids() == [app_id]:
                    raise ApiError(409, "It's the only permanent project; there has to be one.")
                permanent = [n for n in sm.services_using_app(app_id) if not sm.is_temporary(n)]
                if permanent:
                    raise ApiError(409, "Services that are saved belong to this project, so it "
                                        "can't become temporary. Make them temporary, or move "
                                        "them, first.", services=permanent)
            elif was_temporary and not clean.get("temporary"):
                temporary = [n for n in sm.services_using_app(app_id) if sm.is_temporary(n)]
                if temporary:
                    out["note"] = ("The project is saved now; its services are still "
                                   "temporary. Update each with temporary: false to keep it.")
            self.ui.commit_app(app_id, clean)
            out["project"] = self.project_info(app_id)
            return out
        return self.on_ui(run)

    def remove_project(self, query, body):
        """A temporary project goes straight away, with its services. A saved one has to be
        empty (as in the window), and the user is asked to confirm."""
        app_id = self.resolve_app(body.get("app"))

        def temporary():
            if not self.sm.app_is_temporary(app_id):
                return None
            removed, kept = self.ui.remove_temporary_app(app_id)
            return {"ok": True, "removed": True, "app": app_id, "temporary": True,
                    "services_removed": removed, "services_kept": kept}
        out = self.on_ui(temporary)
        if out:
            return out

        problem = self.on_ui(lambda: self.ui.app_removal_problem(app_id))
        if problem:
            raise ApiError(409, problem,
                           services=self.on_ui(lambda: self.sm.services_using_app(app_id)))

        def remove():
            # Re-checked: something may have been added while the question was open.
            if app_id in self.sm.app_by_id and not self.ui.app_removal_problem(app_id):
                self.ui.remove_app_now(app_id)
        verdict = self._confirm(
            body, lambda requester, on_answer: self.ui.ask_to_remove_app(app_id, requester,
                                                                         on_answer),
            remove)
        return {**verdict, "app": app_id}

    # -------------------------------------------------------- one-off commands

    def run_command(self, query, body):
        """Run a command once in a project's environment, as a temporary task, and return
        its output and exit code. The task is removed when it finishes, unless `keep`."""
        app_id = self.resolve_app(body.get("app"))
        command = body.get("command")
        if isinstance(command, str):
            command = command.split()
        if not isinstance(command, list) or not command:
            raise ApiError(400, "Missing 'command' (a list of arguments, or one line).")
        timeout = min(float(body.get("timeout") or COMMAND_TIMEOUT), MAX_COMMAND_TIMEOUT)
        keep = bool(body.get("keep"))

        def create():
            sm = self.sm
            app = sm.app_by_id[app_id]
            directory = body.get("dir")
            if directory is None:
                directory = "${project_dir}" if isinstance(app.get("project_dir"), str) else ""
            base = str(body.get("name") or f"cmd: {' '.join(map(str, command))}")[:60].strip()
            name, n = base, 2
            while name in sm.services:
                name, n = f"{base} ({n})", n + 1
            info = {"app": app_id, "type": "task", "section": "Commands", "dir": directory,
                    "command": [str(c) for c in command], "temporary": True}
            if body.get("env"):
                info["env"] = body["env"]
            self._check_secrets(info)
            if body.get("interactive"):
                info["interactive"] = True
            info = self._lifetime(info, {**body, "temporary": True, "ttl": None,
                                         "lifetime": body.get("lifetime")})
            try:
                name, clean = config.validate_service(name, info, sm.services, sm.app_id_list,
                                                      None, sm.temporary_app_ids())
            except ValueError as e:
                raise ApiError(400, str(e))
            self.ui.commit_service(None, name, clean, show=bool(body.get("show")))
            return name
        name = self.on_ui(create)

        finished = threading.Event()
        cursor = self.ui.log_buffer.cursor()

        def on_done(code):
            finished.set()
            if not keep:
                # Removed on the Tk thread once it's done; its output stays readable.
                self.root.after(0, lambda: name in self.sm.services
                                and self.sm.is_temporary(name)
                                and self.ui.remove_service_now(name))
        self.on_ui(lambda: self.sm.run_task(name, self.ui.append_output, on_done=on_done))
        finished.wait(timeout)
        code = self.sm.task_exit_codes.get(name) if finished.is_set() else None
        out = {"ok": True, "task": name, "finished": finished.is_set(), "exit_code": code,
               "cursor_before": cursor, "kept": keep or not finished.is_set(),
               "output": self.ui.log_buffer.read(name, since=cursor, tail=int(
                   body.get("tail") or 400))["lines"]}
        if not finished.is_set():
            out["note"] = (f"Still running after {int(timeout)}s. It stays as the temporary "
                           f"task '{name}' (removed when it finishes): read service_logs, "
                           "send task_input, or stop_task it.")
        return out

    # ------------------------------------------------------------- log search

    def search_logs(self, query, body):
        pattern = query.get("pattern")
        if not pattern:
            raise ApiError(400, "Missing 'pattern' (a regular expression).")
        flags = 0 if str(query.get("case_sensitive", "")).lower() in ("1", "true") else re.I
        try:
            regex = re.compile(pattern, flags)
        except re.error as e:
            raise ApiError(400, f"Bad pattern: {e}")
        keys = None
        if query.get("services"):
            keys = set()
            for wanted in str(query["services"]).split(","):
                wanted = wanted.strip()
                if not wanted:
                    continue
                keys.add(wanted if wanted in self.ui.log_buffer.keys()
                         and wanted not in self.sm.services else self.resolve_service(wanted))
        elif str(query.get("include_activity", "")).lower() not in ("1", "true"):
            keys = {k for k in self.ui.log_buffer.keys() if not k.startswith("activity:")}
        return self.ui.log_buffer.search(regex, keys, int(query.get("since", 0)),
                                         int(query.get("limit", 100)),
                                         min(int(query.get("context", 0)), 10))

    # ------------------------------------------------------------------ ports

    def get_ports(self, query, body):
        """Who holds each port: the ports asked for, or every service's `port`."""
        def collect():
            sm = self.sm
            wanted = {}
            if query.get("ports"):
                for part in str(query["ports"]).split(","):
                    if part.strip():
                        wanted[int(part)] = [n for n, i in sm.services.items()
                                             if i.get("port") == int(part)]
            else:
                for n, i in sm.services.items():
                    if i.get("port"):
                        wanted.setdefault(int(i["port"]), []).append(n)
            return wanted
        wanted = self.on_ui(collect)
        tree = winapi.process_tree()
        ports = []
        for port, services in sorted(wanted.items()):
            holders = self.sm.port_holders(port, tree)
            entry = {"port": port, "services": services, "free": not holders,
                     "holders": holders}
            if holders and services and not any(h["service"] in services for h in holders):
                entry["conflict"] = (f"held by {self.sm.describe_holders(holders)}, not by "
                                     f"{' / '.join(services)}")
            ports.append(entry)
        return {"ports": ports}

    # ------------------------------------------------------- session cleanup

    def release(self, query, body):
        """Remove every temporary entry the given process owns (a session ending)."""
        pid = body.get("owner_pid")
        if not isinstance(pid, int):
            raise ApiError(400, "Missing 'owner_pid'.")
        return {"ok": True, **self.on_ui(lambda: self.ui.reap_temporary(owner_pid=pid))}

    # ------------------------------------------------------------------ vault

    def _used_by(self):
        return self.sm.secret_users()

    def _vault_entry(self, body, for_change=False):
        """The entry a request names, as Claude may see it: hidden ones don't exist."""
        name = str(body.get("name") or "").strip()
        if not name:
            raise ApiError(400, "Missing 'name'.")
        app = body.get("app")
        scope = self.resolve_app(app) if app and app != vaultlib.GENERAL else None
        entry = self.sm.vault.find(name, scope, exact_scope=for_change)
        if entry is None or entry.get("access") == "hidden":
            return None, scope
        return entry, scope

    def vault_list(self, query, body):
        app = query.get("app")
        scope = self.resolve_app(app) if app and app != vaultlib.GENERAL else None

        def collect():
            used = self._used_by()
            vault = self.sm.vault
            entries = vault.visible_to_claude(scope)
            return {"entries": [vault.describe(e, used.get(e["id"], ())) for e in entries],
                    "projects": [a["id"] for a in self.sm.apps],
                    "types": {k: [f[0] for f in t["fields"]] for k, t in vaultlib.TYPES.items()},
                    "error": vault.load_error}
        return self.on_ui(collect)

    def vault_get(self, query, body):
        """A secret's value. "read": straight back. "ask": the user allows it in the window
        first. "use": refused (use the token). Hidden: as if it didn't exist."""
        entry, scope = self.on_ui(lambda: self._vault_entry(body))
        if entry is None:
            raise ApiError(404, f"No secret called '{body.get('name')}' for "
                                f"{scope or 'general'}.")
        field = body.get("field")
        kind = vaultlib.TYPES[entry["type"]]
        if field and field not in entry["fields"]:
            raise ApiError(404, f"'{entry['name']}' has no {field}. It has: "
                                f"{', '.join(entry['fields'])}.")
        access = entry.get("access", vaultlib.DEFAULT_ACCESS)
        if access == "use":
            raise ApiError(403, f"'{entry['name']}' is use-only: put {vaultlib.Vault.token_for(entry)} "
                                "in a service's command, directory or env, and the app fills it in "
                                "when the service starts. The user can change this on the Vault page.")

        def answer():
            values = ({field: entry["fields"][field]} if field else dict(entry["fields"]))
            return {"ok": True, "name": entry["name"], "scope": entry["scope"],
                    "type": entry["type"], "values": values}
        if access == "read":
            return answer()

        what = f"its {field.replace('_', ' ')}" if field else "it"
        requester = str(body.get("requester") or "A script")
        verdict = self._confirm(
            body, lambda req, on_answer: self.ui.ask_user(
                "Allow reading a secret",
                f"{req} wants to read '{entry['name']}' ({kind['label']}).",
                f"Allowing shows {what} to {req} this once. To stop being asked, set the "
                "secret to \"Claude can read\" on the Vault page.",
                confirm="Allow", cancel="Deny", on_answer=on_answer),
            lambda: None)
        if not verdict.get("removed"):
            reason = verdict.get("reason", "").replace("nothing removed", "not read")
            reason = reason.replace("The user chose to keep it.", "The user denied it.")
            return {"ok": False, "name": entry["name"], "reason": reason or "Denied."}
        return answer()

    def vault_set(self, query, body):
        """Add a secret, or change one (asks the user first). `fields` is merged into an
        existing one; a null value clears that field."""
        entry, scope = self.on_ui(lambda: self._vault_entry(body, for_change=True))
        vault = self.sm.vault
        fields = body.get("fields") or {}
        if not isinstance(fields, dict):
            raise ApiError(400, "'fields' must be an object, e.g. {\"value\": \"...\"}.")

        if entry is None:
            proposed = {"name": body.get("name"), "scope": scope or vaultlib.GENERAL,
                        "type": body.get("type") or "api_key", "fields": fields,
                        "note": body.get("note"), "access": body.get("access")}

            def add():
                try:
                    stored = vault.put(proposed, app_ids=self.sm.app_id_list)
                except vaultlib.VaultError as e:
                    raise ApiError(400, str(e))
                self.ui.home_log(f"{body.get('requester') or 'A script'} added the secret "
                                 f"'{stored['name']}' to the vault.")
                return {"ok": True, "added": True, **vault.describe(stored)}
            return self.on_ui(add)

        merged = dict(entry["fields"])
        for key, value in fields.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        proposed = {"name": body.get("rename") or entry["name"], "scope": entry["scope"],
                    "type": body.get("type") or entry["type"], "fields": merged,
                    "note": entry.get("note") if body.get("note") is None else body["note"],
                    "access": body.get("access") or entry.get("access")}
        try:
            vault.validate(proposed, entry["id"], self.sm.app_id_list)
        except vaultlib.VaultError as e:
            raise ApiError(400, str(e))
        changes = [k.replace("_", " ") for k in fields] + [
            k for k in ("type", "note", "access", "rename") if body.get(k) is not None]
        requester = str(body.get("requester") or "A script")
        result = {}

        def apply():
            result["entry"] = vault.put(proposed, entry["id"], self.sm.app_id_list)
        verdict = self._confirm(
            body, lambda req, on_answer: self.ui.ask_user(
                "Change a secret", f"{req} wants to change '{entry['name']}'.",
                f"It would change: {', '.join(changes) or 'nothing'}.",
                confirm="Change", cancel="Keep", on_answer=on_answer), apply)
        if not verdict.get("removed"):
            return {"ok": False, "changed": False, "name": entry["name"],
                    "reason": verdict.get("reason", "").replace("nothing removed", "nothing changed")}
        return {"ok": True, "changed": True, **vault.describe(result["entry"])}

    def vault_delete(self, query, body):
        entry, scope = self.on_ui(lambda: self._vault_entry(body, for_change=True))
        if entry is None:
            raise ApiError(404, f"No secret called '{body.get('name')}' for {scope or 'general'}.")
        users = self.on_ui(lambda: self._used_by().get(entry["id"], []))
        detail = (f"These services use it and won't start without it: {', '.join(users)}."
                  if users else "No service uses it.")
        verdict = self._confirm(
            body, lambda req, on_answer: self.ui.ask_user(
                "Delete a secret", f"{req} wants to delete '{entry['name']}' from the vault.",
                detail, confirm="Delete", cancel="Keep", on_answer=on_answer),
            lambda: self.sm.vault.delete(entry["id"]))
        return {**verdict, "name": entry["name"], "deleted": verdict.get("removed", False)}

    def task_input(self, query, body):
        name = self.resolve_service(body.get("service"))
        if "text" not in body:
            raise ApiError(400, "Missing 'text'.")
        cursor = self.ui.log_buffer.cursor()
        self.on_ui(lambda: self.sm.send_task_input(name, str(body["text"]), self.ui.append_output))
        return self._wait_then_report(body, cursor, lambda: {
            "ok": True, "cursor_before": cursor,
            "output": self.ui.log_buffer.read(name, since=cursor)["lines"]})

    def app_action(self, action, body):
        app_id = self.resolve_app(body.get("app"))
        cursor = self.ui.log_buffer.cursor()
        ready = bool(body.get("ready")) and action != "stop_all"
        timeout = min(float(body.get("timeout") or readiness.DEFAULT_TIMEOUT) * 3,
                      readiness.MAX_TIMEOUT)
        if ready:
            befores = self.on_ui(lambda: {n: self._holders(n)
                                          for n in self.sm.services_for_app(app_id)})
            chain = self.on_ui(lambda: getattr(self.ui, action)(app_id, check_all=True))
        else:
            chain = self.on_ui(lambda: getattr(self.ui, action)(app_id))

        def report():
            out = {"ok": True, "action": action, "app": app_id, "cursor_before": cursor}
            if ready:
                out["ready"] = self._chain_readiness(chain, app_id, cursor, befores, timeout)
            out["activity"] = self.ui.log_buffer.read(f"activity:{app_id}", since=cursor)["lines"]
            out["services"] = self.on_ui(lambda: [self.service_status(n)
                                                  for n in self.sm.services_for_app(app_id)])
            return out
        if ready:
            return report()
        return self._wait_then_report(body, cursor, report)

    def _holders(self, name):
        try:
            return readiness.holders_before(readiness.spec_for(self.sm, name))
        except ValueError:
            return set()

    def _chain_readiness(self, chain, app_id, cursor, befores, timeout):
        """Per service: whether it came up. A dependency chain checks as it goes; a plain
        Start All (no dependencies) is checked here, one after another."""
        if chain is not None:
            chain.done.wait(timeout)
            return {n: (r.get("ready") or {"ready": r["action"] == "already running",
                                           "reason": r.get("reason") or r["action"]})
                    for n, r in chain.results.items()}
        results = {}
        for n in self.on_ui(lambda: [n for n in self.sm.services_for_app(app_id)
                                     if self.sm.includes_in_start_all(n, app_id)
                                     and self.service_kind(n) not in ("task", "logview")]):
            try:
                spec = readiness.spec_for(self.sm, n)
            except ValueError:
                spec = readiness.spec_for(self.sm, n, {"pattern": "", "port": None})
            results[n] = readiness.wait(self.sm, self.ui.log_buffer, n, cursor, spec,
                                        befores.get(n, set()))
        return results

    # ------------------------------------------------------------- HTTP glue

    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass  # no console in the frozen app; stderr writes would fail

            def _reply(self, status, payload):
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _dispatch(self, method):
                try:
                    if not secrets.compare_digest(self.headers.get("Authorization", ""),
                                                  f"Bearer {server.token}"):
                        raise ApiError(401, "Bad or missing token (see control.json).")
                    url = urlparse(self.path)
                    query = {k: v[-1] for k, v in parse_qs(url.query).items()}
                    body = {}
                    if method == "POST":
                        length = int(self.headers.get("Content-Length") or 0)
                        raw = self.rfile.read(length) if length else b""
                        body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                        if not isinstance(body, dict):
                            raise ApiError(400, "Body must be a JSON object.")
                    self._reply(200, server.handle(method, url.path, query, body))
                except ApiError as e:
                    self._reply(e.status, e.body)
                except (ValueError, KeyError) as e:
                    self._reply(400, {"error": f"Bad request: {e}"})
                except Exception as e:
                    self._reply(500, {"error": f"{type(e).__name__}: {e}"})

            def do_GET(self):
                self._dispatch("GET")

            def do_POST(self):
                self._dispatch("POST")

        return Handler
