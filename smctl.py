"""smctl — drive a running OnCodes Dev Service Manager from the command line.

    python smctl.py status [--app NEO]
    python smctl.py logs "Neo Django" [--since N] [--tail 200] [--follow]
    python smctl.py restart "Neo Django" [--wait 5]
    python smctl.py start|stop NAME
    python smctl.py run-task migrate [--wait 10]
    python smctl.py input createsuperuser "admin"
    python smctl.py start-all|stop-all|restart-all APP
    python smctl.py activity [--app NEO]
    python smctl.py config NAME
    python smctl.py add NAME '{"app": "neo", "command": ["php", "artisan", "queue:work"]}'
                     [--temporary] [--start [--wait 5]]
    python smctl.py update NAME '{"autostart": true, "log_file": null}' [--rename NEW]
    python smctl.py remove NAME            (asks in the app's window first, unless temporary)
    python smctl.py project-config neo
    python smctl.py add-project '{"id": "demo", "name": "Demo", "project_dir": "D:\\demo"}' [--temporary]
    python smctl.py update-project demo '{"color": "#a371f7"}'
    python smctl.py remove-project demo    (asks first, unless temporary)
    python smctl.py restart "Neo Django" --ready          (wait until it's actually up)
    python smctl.py wait "Neo Django" --pattern "Quit the server" --timeout 60
    python smctl.py run neo ${python} manage.py check     (one-off command, output back)
    python smctl.py search "Traceback|ERROR" [--services a,b] [--context 3]
    python smctl.py clone "Django Dev Server" "Django 8001" '{"command": [...]}' --temporary
    python smctl.py ports [8000,5173]
    python smctl.py vault [--app neo]                      (names only, never values)
    python smctl.py vault-get OPENAI_API_KEY [--app neo] [--field value]
    python smctl.py vault-set OPENAI_API_KEY '{"value": "sk-..."}' [--type api_key] [--app neo]
    python smctl.py vault-delete OPENAI_API_KEY [--app neo]

A temporary service or project lives only until the app closes: it isn't written to
services.json, and removing it doesn't ask.

Service names match case-insensitively, or by a unique part ("centrifugo"). Standard library
only, so any Python on the machine can run it — it doesn't need the app's virtualenv.

Also the client library mcp_server.py is built on."""

import os
import sys
import json
import time
import argparse
import urllib.request
import urllib.error
from urllib.parse import urlencode


class NotRunning(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(body.get("error", f"HTTP {status}"))
        self.status = status
        self.body = body


def control_file_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "OnCodes", "control.json")


def _control_info():
    try:
        with open(control_file_path(), encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        raise NotRunning("OnCodes Dev Service Manager isn't running (no control.json). "
                         "Ask the user to open it; don't start the servers yourself.")


def call(method, path, params=None, body=None, timeout=90):
    """One request to the app's control API; returns the decoded JSON."""
    info = _control_info()
    url = f"http://127.0.0.1:{info['port']}{path}"
    if params:
        url += "?" + urlencode({k: v for k, v in params.items() if v is not None})
    data = json.dumps(body or {}).encode("utf-8") if method == "POST" else None
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {info['token']}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except ValueError:
            payload = {"error": f"HTTP {e.code}"}
        raise ApiError(e.code, payload)
    except (urllib.error.URLError, ConnectionError) as e:
        raise NotRunning(f"OnCodes Dev Service Manager isn't answering on port {info['port']} "
                         f"({e}). It's probably closed — ask the user to open it.")


# ----------------------------------------------------------------- API wrappers

def status(app=None):
    return call("GET", "/api/status", {"app": app})


def logs(service, since=0, tail=200):
    return call("GET", "/api/logs", {"service": service, "since": since, "tail": tail})


def activity(app=None, since=0, tail=200):
    return call("GET", "/api/activity", {"app": app, "since": since, "tail": tail})


def _ready_timeout(ready, default=60):
    if isinstance(ready, dict) and ready.get("timeout"):
        return float(ready["timeout"])
    return default


def service_action(action, service, wait=0, ready=None):
    return call("POST", f"/api/{action}", timeout=_ready_timeout(ready) + 30 if ready else 90,
                body={"service": service, "wait": wait, "ready": ready})


def task_input(service, text, wait=0):
    return call("POST", "/api/task_input", body={"service": service, "text": text, "wait": wait})


def app_action(action, app, wait=0, ready=False, timeout=None):
    return call("POST", f"/api/{action}",
                timeout=(timeout or 60) * 3 + 30 if ready else 90,
                body={"app": app, "wait": wait, "ready": ready, "timeout": timeout})


def service_config(service):
    return call("GET", "/api/service_config", {"service": service})


def add_service(name, definition, temporary=None, start=False, wait=0, ready=None, **lifetime):
    return call("POST", "/api/add_service",
                timeout=_ready_timeout(ready) + 30 if ready else 90,
                body={"name": name, "definition": definition, "temporary": temporary,
                      "start": start, "wait": wait, "ready": ready, **lifetime})


def clone_service(service, name, changes=None, temporary=None, start=False, wait=0,
                  ready=None, **lifetime):
    return call("POST", "/api/clone_service",
                timeout=_ready_timeout(ready) + 30 if ready else 90,
                body={"service": service, "name": name, "changes": changes or {},
                      "temporary": temporary, "start": start, "wait": wait, "ready": ready,
                      **lifetime})


def wait_for(service, pattern=None, port=None, timeout=60, since=None):
    return call("POST", "/api/wait_for", timeout=float(timeout or 60) + 30,
                body={"service": service, "pattern": pattern, "port": port,
                      "timeout": timeout, "since": since})


def run_command(app, command, dir=None, env=None, timeout=120, keep=False, name=None,
                tail=400, **lifetime):
    return call("POST", "/api/run_command", timeout=float(timeout or 120) + 30,
                body={"app": app, "command": command, "dir": dir, "env": env,
                      "timeout": timeout, "keep": keep, "name": name, "tail": tail,
                      **lifetime})


def search_logs(pattern, services=None, since=0, limit=100, context=0,
                include_activity=False, case_sensitive=False):
    if isinstance(services, (list, tuple)):
        services = ",".join(services)
    return call("GET", "/api/search_logs", {
        "pattern": pattern, "services": services, "since": since, "limit": limit,
        "context": context, "include_activity": "1" if include_activity else None,
        "case_sensitive": "1" if case_sensitive else None})


def ports(ports=None):
    if isinstance(ports, (list, tuple)):
        ports = ",".join(str(p) for p in ports)
    return call("GET", "/api/ports", {"ports": ports})


def vault_list(app=None):
    return call("GET", "/api/vault", {"app": app})


def vault_get(name, app=None, field=None, requester="smctl", timeout=120):
    return call("POST", "/api/vault_get", timeout=timeout + 15,
                body={"name": name, "app": app, "field": field, "requester": requester,
                      "timeout": timeout})


def vault_set(name, fields=None, type=None, app=None, note=None, access=None, rename=None,
              requester="smctl", timeout=120):
    return call("POST", "/api/vault_set", timeout=timeout + 15,
                body={"name": name, "fields": fields or {}, "type": type, "app": app,
                      "note": note, "access": access, "rename": rename,
                      "requester": requester, "timeout": timeout})


def vault_delete(name, app=None, requester="smctl", timeout=120):
    return call("POST", "/api/vault_delete", timeout=timeout + 15,
                body={"name": name, "app": app, "requester": requester, "timeout": timeout})


def release(owner_pid):
    return call("POST", "/api/release", timeout=15, body={"owner_pid": owner_pid})


def update_service(service, changes, rename=None, **lifetime):
    return call("POST", "/api/update_service",
                body={"service": service, "changes": changes, "rename": rename, **lifetime})


def remove_service(service, requester="smctl", timeout=120):
    # Held open until the user answers the confirmation in the window.
    return call("POST", "/api/remove_service", timeout=timeout + 15,
                body={"service": service, "requester": requester, "timeout": timeout})


def project_config(app):
    return call("GET", "/api/project_config", {"app": app})


def add_project(definition, temporary=None, **lifetime):
    return call("POST", "/api/add_project",
                body={"definition": definition, "temporary": temporary, **lifetime})


def update_project(app, changes, **lifetime):
    return call("POST", "/api/update_project", body={"app": app, "changes": changes, **lifetime})


def remove_project(app, requester="smctl", timeout=120):
    return call("POST", "/api/remove_project", timeout=timeout + 15,
                body={"app": app, "requester": requester, "timeout": timeout})


# ----------------------------------------------------------------------- CLI

def _print_lines(lines):
    for line in lines:
        print(line["text"])


def _print_status(result):
    rows = result["services"]
    width = max((len(r["name"]) for r in rows), default=4)
    for r in rows:
        state = r.get("state") or ("running" if r["running"] else "stopped")
        extra = []
        if r.get("pid"):
            extra.append(f"pid {r['pid']}")
        if "exit_code" in r:
            extra.append(f"exit {r['exit_code']}")
        if r["shared"]:
            extra.append("shared")
        print(f"{r['name']:<{width}}  {state:<9} {r['type']:<10} "
              f"{','.join(r['apps']):<9} {' '.join(extra)}")
    print(f"\ncursor: {result['cursor']}")


def _print_action(result):
    if "status" in result:
        s = result["status"]
        print(f"{result['action']} {s['name']}: {s.get('state') or ('running' if s['running'] else 'stopped')}")
    if result.get("note"):
        print(result["note"])
    if result.get("ready"):
        r = result["ready"]
        print(("ready: " if r["ready"] else "NOT ready: ") + r["reason"])
    _print_lines(result.get("output") or result.get("activity") or [])
    print(f"\ncursor before action: {result['cursor_before']} (logs NAME --since {result['cursor_before']})")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="smctl", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print the raw JSON response")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status")
    p.add_argument("--app")

    p = sub.add_parser("logs")
    p.add_argument("service")
    p.add_argument("--since", type=int, default=0)
    p.add_argument("--tail", type=int, default=200)
    p.add_argument("--follow", "-f", action="store_true")

    p = sub.add_parser("activity")
    p.add_argument("--app")
    p.add_argument("--since", type=int, default=0)
    p.add_argument("--tail", type=int, default=200)

    for name in ("start", "stop", "restart", "run-task", "stop-task"):
        p = sub.add_parser(name)
        p.add_argument("service")
        p.add_argument("--wait", type=float, default=0,
                       help="seconds to wait and then show the output it produced")
        p.add_argument("--ready", action="store_true",
                       help="wait until it's up (its ready_pattern / port, or running)")
        p.add_argument("--pattern", help="with --ready: output to wait for (regex)")
        p.add_argument("--port", type=int, help="with --ready: port to wait for")
        p.add_argument("--timeout", type=float, help="with --ready: give up after this long")

    p = sub.add_parser("wait")
    p.add_argument("service")
    p.add_argument("--pattern")
    p.add_argument("--port", type=int)
    p.add_argument("--timeout", type=float, default=60)
    p.add_argument("--since", type=int)

    p = sub.add_parser("run", help="run a one-off command in a project's environment")
    p.add_argument("app")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.add_argument("--dir")
    p.add_argument("--timeout", type=float, default=120)
    p.add_argument("--keep", action="store_true")

    p = sub.add_parser("search")
    p.add_argument("pattern")
    p.add_argument("--services")
    p.add_argument("--since", type=int, default=0)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--context", type=int, default=0)

    p = sub.add_parser("clone")
    p.add_argument("service")
    p.add_argument("name")
    p.add_argument("changes", nargs="?", default="{}")
    p.add_argument("--temporary", action="store_true")
    p.add_argument("--start", action="store_true")

    p = sub.add_parser("ports")
    p.add_argument("ports", nargs="?")

    p = sub.add_parser("vault")
    p.add_argument("--app")
    p = sub.add_parser("vault-get")
    p.add_argument("name")
    p.add_argument("--app")
    p.add_argument("--field")
    p = sub.add_parser("vault-set")
    p.add_argument("name")
    p.add_argument("fields", nargs="?", default="{}", help='JSON, e.g. {"value": "..."}')
    p.add_argument("--type", choices=["api_key", "login", "ssh_key", "note"])
    p.add_argument("--app")
    p.add_argument("--note")
    p.add_argument("--access", choices=["hidden", "use", "ask", "read"])
    p = sub.add_parser("vault-delete")
    p.add_argument("name")
    p.add_argument("--app")

    p = sub.add_parser("input")
    p.add_argument("service")
    p.add_argument("text")
    p.add_argument("--wait", type=float, default=1)

    for name in ("start-all", "stop-all", "restart-all"):
        p = sub.add_parser(name)
        p.add_argument("app")
        p.add_argument("--wait", type=float, default=0)

    p = sub.add_parser("config")
    p.add_argument("service")
    p = sub.add_parser("add")
    p.add_argument("name")
    p.add_argument("definition", help="JSON object, as in services.json")
    p.add_argument("--temporary", action="store_true",
                   help="keep it only until the app closes (not saved)")
    p.add_argument("--start", action="store_true", help="start it (or run the task) too")
    p.add_argument("--wait", type=float, default=0)
    p = sub.add_parser("update")
    p.add_argument("service")
    p.add_argument("changes", nargs="?", default="{}",
                   help="JSON object merged into the definition; null deletes a key")
    p.add_argument("--rename")
    p = sub.add_parser("remove")
    p.add_argument("service")
    p.add_argument("--timeout", type=float, default=120,
                   help="seconds to wait for the answer in the window")

    p = sub.add_parser("project-config")
    p.add_argument("app")
    p = sub.add_parser("add-project")
    p.add_argument("definition", help='JSON object, as in services.json\'s "apps"')
    p.add_argument("--temporary", action="store_true",
                   help="keep it only until the app closes (not saved)")
    p = sub.add_parser("update-project")
    p.add_argument("app")
    p.add_argument("changes", help="JSON object merged into the definition; null deletes a key")
    p = sub.add_parser("remove-project")
    p.add_argument("app")
    p.add_argument("--timeout", type=float, default=120,
                   help="seconds to wait for the answer in the window")

    args = parser.parse_args(argv)
    # Service output is often non-ASCII (box drawing, emoji); don't die on a cp1252 console.
    # Piped (e.g. into Claude Code's shell) the reader expects UTF-8, not the ANSI codepage.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            if stream.isatty():
                stream.reconfigure(errors="replace")
            else:
                stream.reconfigure(encoding="utf-8")

    try:
        if args.cmd == "status":
            result = status(args.app)
            show = _print_status
        elif args.cmd in ("logs", "activity"):
            fetch = (lambda since: logs(args.service, since, args.tail)) if args.cmd == "logs" \
                else (lambda since: activity(args.app, since, args.tail))
            result = fetch(args.since)
            if args.json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
                return 0
            _print_lines(result["lines"])
            if args.cmd == "logs" and args.follow:
                cursor = result["cursor"]
                while True:
                    time.sleep(1)
                    result = fetch(cursor)
                    _print_lines(result["lines"])
                    sys.stdout.flush()
                    cursor = result["cursor"]
            print(f"\ncursor: {result['cursor']}")
            return 0
        elif args.cmd in ("config", "add", "update", "remove", "project-config",
                          "add-project", "update-project", "remove-project"):
            if args.cmd == "config":
                result = service_config(args.service)
            elif args.cmd == "add":
                result = add_service(args.name, json.loads(args.definition),
                                     args.temporary or None, args.start, args.wait)
            elif args.cmd == "update":
                result = update_service(args.service, json.loads(args.changes), args.rename)
            elif args.cmd == "remove":
                result = remove_service(args.service, timeout=args.timeout)
            elif args.cmd == "project-config":
                result = project_config(args.app)
            elif args.cmd == "add-project":
                result = add_project(json.loads(args.definition), args.temporary or None)
            elif args.cmd == "update-project":
                result = update_project(args.app, json.loads(args.changes))
            else:
                result = remove_project(args.app, timeout=args.timeout)
            # These answer with a definition or a verdict; JSON is the readable form.
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result.get("ok", True) else 1
        elif args.cmd in ("vault", "vault-get", "vault-set", "vault-delete"):
            if args.cmd == "vault":
                result = vault_list(args.app)
            elif args.cmd == "vault-get":
                result = vault_get(args.name, args.app, args.field)
            elif args.cmd == "vault-set":
                result = vault_set(args.name, json.loads(args.fields), args.type, args.app,
                                   args.note, args.access)
            else:
                result = vault_delete(args.name, args.app)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result.get("ok", True) else 1
        elif args.cmd in ("wait", "run", "search", "clone", "ports"):
            if args.cmd == "wait":
                result = wait_for(args.service, args.pattern, args.port, args.timeout, args.since)
            elif args.cmd == "run":
                command = args.command[1:] if args.command[:1] == ["--"] else args.command
                result = run_command(args.app, command, args.dir, timeout=args.timeout,
                                     keep=args.keep)
                if not args.json:
                    _print_lines(result["output"])
                    print(f"\nexit code: {result['exit_code']}" if result["finished"]
                          else f"\n{result['note']}")
                    return 0 if result.get("exit_code") == 0 else 1
            elif args.cmd == "search":
                result = search_logs(args.pattern, args.services, args.since, args.limit,
                                     args.context)
                if not args.json:
                    for m in result["matches"]:
                        for line in m.get("before", []):
                            print(f"  [{m['log']}]   {line}")
                        print(f"> [{m['log']}] {m['text']}")
                        for line in m.get("after", []):
                            print(f"  [{m['log']}]   {line}")
                    print(f"\n{len(result['matches'])} of {result['total']} match(es); "
                          f"cursor: {result['cursor']}")
                    return 0
            elif args.cmd == "clone":
                result = clone_service(args.service, args.name, json.loads(args.changes),
                                       args.temporary or None, args.start)
            else:
                result = ports(args.ports)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        elif args.cmd == "input":
            result = task_input(args.service, args.text, args.wait)
            show = lambda r: _print_lines(r["output"])
        elif args.cmd.endswith("-all"):
            result = app_action(args.cmd.replace("-", "_"), args.app, args.wait)
            show = _print_action
        else:
            ready = None
            if args.ready:
                ready = {k: v for k, v in (("pattern", args.pattern), ("port", args.port),
                                           ("timeout", args.timeout)) if v is not None} or True
            result = service_action(args.cmd.replace("-", "_"), args.service, args.wait, ready)
            show = _print_action
    except NotRunning as e:
        print(e, file=sys.stderr)
        return 3
    except ApiError as e:
        print(f"error: {e}", file=sys.stderr)
        extra = {k: v for k, v in e.body.items() if k != "error"}
        if extra:
            print(json.dumps(extra, indent=2, ensure_ascii=False), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        show(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
