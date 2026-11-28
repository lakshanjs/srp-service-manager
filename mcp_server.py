"""MCP server that gives Claude Code the Service Manager's controls.

Register once, for every project, from Settings -> Claude Code in the app, or by hand:

    claude mcp add --scope user oncodes-service-manager -- python D:\\path\\to\\mcp_server.py

The packaged .exe serves the same thing with `--mcp` (see main.py), so it needs no Python.

It speaks MCP over stdio (newline-delimited JSON-RPC) and forwards each tool call to the
running app's control API through smctl. Standard library only, so it runs on any Python
without installing the `mcp` package."""

import os
import sys
import json

import smctl

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "oncodes-service-manager", "version": "1.0.0"}

INSTRUCTIONS = (
    "The user's dev servers (Django runserver, Centrifugo, Celery, PHP, Redis/Memurai, MySQL, "
    "Apache, ...) for SRP and NEO are run by OnCodes Dev Service Manager, which the user "
    "watches while you work. Use these tools to check, start, stop or restart them and to "
    "read their logs. Never start those servers yourself in a shell: that creates a second "
    "copy that fights the managed one for its port. If the app isn't running, tell the user "
    "and ask them to open it. To see what an action caused, pass `wait` (seconds), or note "
    "`cursor_before` and read the service's logs with `since` set to it. You can also add, "
    "edit and remove services and projects: read one with get_service_config or "
    "get_project_config first. Removing asks the user to confirm in the app's window and "
    "waits for the answer. For something you only need for now (trying a server, a scratch "
    "project) pass `temporary: true`: it isn't saved, is gone when the app closes, and "
    "removing it doesn't ask. Temporary entries you make are removed when this session ends "
    "(or pass lifetime \"app\" to keep them until the app closes, `ttl` for a deadline). "
    "Prefer `ready: true` over a fixed `wait` when starting things: it returns as soon as the "
    "service is up (its ready_pattern / port, or simply running) or has crashed. For a one-off "
    "command in a project's environment (manage.py check, npm install, pip list) use "
    "run_command rather than a shell of your own. search_logs finds errors across all "
    "services; port_status says who holds a port. "
    "Secrets (API keys, usernames and passwords, SSH keys) live in the app's vault: "
    "vault_list shows what's there without values. To give a service a secret, put "
    "${vault:NAME} (or ${vault:NAME.username}, ${vault_file:NAME} for a key file) in its "
    "command, dir or env; the app fills it in at launch and masks it in logs. Prefer that "
    "to reading values: only vault_get a value when you truly need it yourself, and never "
    "write secret values into files, commands, service definitions or chat.")

_SERVICE = {"type": "string",
            "description": "Service name; case-insensitive, or any unique part of it."}
_WAIT = {"type": "number", "minimum": 0, "maximum": 60,
         "description": "Seconds to wait before replying, so the reply carries the output "
                        "the action produced (e.g. 5 for a Django restart). Default 0."}
_APP = {"type": "string", "description": "Project id or name, e.g. SRP or NEO."}
_SINCE = {"type": "integer", "minimum": 0,
          "description": "Only lines after this cursor (from an earlier reply). Default 0."}
_TAIL = {"type": "integer", "minimum": 0,
         "description": "At most this many of the newest lines (0 = all kept). Default 200."}


_DEFINITION_HELP = (
    "A service definition, as in services.json. `app`: project id or list of ids (more than "
    "one makes it shared). `type`: process (default), task, cron, winservice or logview. "
    "process/task: `command` (list of arguments, or one line), `dir`. task: `section`, "
    "`interactive`. cron: `url`, `interval` (seconds). winservice: `service_name`. "
    "logview: `log_file`. process/winservice: optional `log_file`, `redis` {host, port}. "
    "process/cron/winservice: `include_in_start_all` (bool, or per project), `autostart`. "
    "${tokens} like ${python}, ${project_dir} or a path root are expanded at run time. "
    "`temporary`: true makes it disposable (see the tool's `lifetime`; a service in a temporary "
    "project is always temporary). process/task: `env` {NAME: value or null to unset}. "
    "process/winservice: `port` (warned about when taken, used by `ready`), `ready_pattern` "
    "(regex its output prints once up, e.g. \"Quit the server with\"), `ready_timeout` "
    "(seconds). process/task/cron/winservice: `depends_on` [service names] are started "
    "first and waited for (Start All, Restart All, autostart and a single start).")

_PROJECT_HELP = (
    "A project definition, as in services.json's `apps`. `id`: lower-case letters, digits, "
    "- or _ (fixed once created; services refer to it). `name`. Optional: `short` (2-3 "
    "character rail monogram, default from the id), `color` (#rrggbb, default picked), "
    "`build` {path, label, command} for a front-end build page, `temporary` (true: not saved, "
    "gone when the app closes). Every other string field is a ${token} its services can use, "
    "e.g. `python` or `project_dir`; values may use the path roots, e.g. ${oncodes}.")
_TEMPORARY = {"type": "boolean",
              "description": "Keep it only until the app closes: not written to services.json, "
                             "and removing it doesn't ask the user. Overrides the definition's "
                             "own `temporary`."}
_TIMEOUT = {"type": "number", "minimum": 10, "maximum": 300,
            "description": "Seconds to wait for the user's answer in the window (default 120)."}
_READY = {"description": "Wait until it's up instead of a fixed time: true uses the service's "
                         "`ready_pattern` / `port` (else: running, for a task: finished); or "
                         "{pattern, port, timeout} to say what to wait for. Returns early on a "
                         "crash. The reply says ready or not, and why.",
          "anyOf": [{"type": "boolean"},
                    {"type": "object", "properties": {
                        "pattern": {"type": "string", "description": "Regex for its output."},
                        "port": {"type": "integer", "description": "TCP port to listen on."},
                        "timeout": {"type": "number", "minimum": 1, "maximum": 600,
                                    "description": "Seconds (default 60)."}},
                     "additionalProperties": False}]}
_LIFETIME = {"type": "string", "enum": ["session", "app"],
             "description": "For temporary entries: \"session\" (default) removes it when this "
                            "Claude Code session ends; \"app\" keeps it until the app closes."}
_TTL = {"type": "number", "minimum": 0,
        "description": "For temporary entries: remove it after this many seconds (0 clears "
                       "a deadline)."}


def _schema(props, required=()):
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": False}


TOOLS = [
    {"name": "service_status",
     "description": "List every project and service with its type, owning projects and "
                    "whether it's running (pid, Windows-service state, task exit code). "
                    "Also returns the current log cursor.",
     "inputSchema": _schema({"app": _APP}),
     "annotations": {"readOnlyHint": True}},
    {"name": "service_logs",
     "description": "Recent output of one service or task — the same lines the user sees "
                    "on its page (the app keeps the last 2000). Use `since` to get only "
                    "new lines.",
     "inputSchema": _schema({"service": _SERVICE, "since": _SINCE, "tail": _TAIL}, ["service"]),
     "annotations": {"readOnlyHint": True}},
    {"name": "app_activity",
     "description": "A project's dashboard activity log (Start All / Stop All progress, "
                    "notices). Defaults to the project shown in the window.",
     "inputSchema": _schema({"app": _APP, "since": _SINCE, "tail": _TAIL}),
     "annotations": {"readOnlyHint": True}},
    {"name": "start_service",
     "description": "Start a service, exactly like its Start button (what it depends_on is "
                    "started first). Windows services (Memurai, MySQL, Apache) show the user "
                    "a UAC prompt.",
     "inputSchema": _schema({"service": _SERVICE, "wait": _WAIT, "ready": _READY}, ["service"])},
    {"name": "stop_service",
     "description": "Stop a service, exactly like its Stop button (unconditional, even if "
                    "shared with another project).",
     "inputSchema": _schema({"service": _SERVICE, "wait": _WAIT}, ["service"]),
     "annotations": {"destructiveHint": True}},
    {"name": "restart_service",
     "description": "Restart a service, e.g. after changing settings or code the server "
                    "doesn't auto-reload. Pass `ready` (or `wait`) to get its startup output back.",
     "inputSchema": _schema({"service": _SERVICE, "wait": _WAIT, "ready": _READY}, ["service"])},
    {"name": "run_task",
     "description": "Run a one-shot task (migrate, makemigrations, collectstatic, ...) as "
                    "configured in the app. Its output streams into its log; pass "
                    "`ready: true` to wait until it finishes and get the exit code.",
     "inputSchema": _schema({"service": _SERVICE, "wait": _WAIT, "ready": _READY}, ["service"])},
    {"name": "task_input",
     "description": "Send a line of input to a running task that is waiting for it "
                    "(e.g. a createsuperuser or makemigrations prompt).",
     "inputSchema": _schema({"service": _SERVICE, "text": {"type": "string"}, "wait": _WAIT},
                            ["service", "text"])},
    {"name": "stop_task",
     "description": "Kill a running one-shot task.",
     "inputSchema": _schema({"service": _SERVICE}, ["service"]),
     "annotations": {"destructiveHint": True}},
    {"name": "start_all",
     "description": "A project's Start All: starts the services ticked for it, dependencies "
                    "first. `ready: true` waits until each is up and says which weren't.",
     "inputSchema": _schema({"app": _APP, "wait": _WAIT, "ready": {"type": "boolean"},
                             "timeout": {"type": "number", "minimum": 1, "maximum": 200,
                                         "description": "Per-service readiness timeout."}},
                            ["app"])},
    {"name": "stop_all",
     "description": "A project's Stop All. Shared services another project still uses are "
                    "left running.",
     "inputSchema": _schema({"app": _APP, "wait": _WAIT}, ["app"]),
     "annotations": {"destructiveHint": True}},
    {"name": "get_service_config",
     "description": "A service's definition as stored (with ${tokens}), the same values "
                    "expanded, the project ids, and which fields each type uses. Read this "
                    "before update_service.",
     "inputSchema": _schema({"service": _SERVICE}, ["service"]),
     "annotations": {"readOnlyHint": True}},
    {"name": "add_service",
     "description": "Add a service. It appears in the sidebar and dashboard right away. It "
                    "isn't started unless `start` is true (a task is run). Pass `temporary` "
                    "to spin one up just for now. " + _DEFINITION_HELP,
     "inputSchema": _schema({"name": {"type": "string", "description": "The new service's name."},
                             "definition": {"type": "object", "description": _DEFINITION_HELP},
                             "temporary": _TEMPORARY, "lifetime": _LIFETIME, "ttl": _TTL,
                             "start": {"type": "boolean",
                                       "description": "Start it (or run the task) once added."},
                             "wait": _WAIT, "ready": _READY},
                            ["name", "definition"])},
    {"name": "update_service",
     "description": "Change a service: `changes` is merged into its definition (a null "
                    "value deletes that key), `rename` renames it. A running service keeps "
                    "running the old definition until restarted; renaming stops it.",
     "inputSchema": _schema({"service": _SERVICE,
                             "changes": {"type": "object", "description": _DEFINITION_HELP},
                             "rename": {"type": "string"},
                             "lifetime": _LIFETIME, "ttl": _TTL}, ["service"])},
    {"name": "remove_service",
     "description": "Remove a service from the configuration. The user is asked to confirm "
                    "in the app's window and this waits for their answer (up to `timeout` "
                    "seconds, default 120); nothing is removed without a yes. A temporary "
                    "service is removed without asking. A running service is stopped first; "
                    "a Windows service itself is left installed.",
     "inputSchema": _schema({"service": _SERVICE, "timeout": _TIMEOUT}, ["service"]),
     "annotations": {"destructiveHint": True}},
    {"name": "get_project_config",
     "description": "A project's definition as stored, its ${tokens} expanded, its services, "
                    "the machine's path roots and the reserved field names. Read this before "
                    "update_project.",
     "inputSchema": _schema({"app": _APP}, ["app"]),
     "annotations": {"readOnlyHint": True}},
    {"name": "add_project",
     "description": "Add a project: a new tile on the app's rail with its own dashboard, "
                    "which services can then be added to (add_service with its id as `app`). "
                    "Pass `temporary` for a scratch project. " + _PROJECT_HELP,
     "inputSchema": _schema({"definition": {"type": "object", "description": _PROJECT_HELP},
                             "temporary": _TEMPORARY, "lifetime": _LIFETIME, "ttl": _TTL},
                            ["definition"])},
    {"name": "update_project",
     "description": "Change a project: `changes` is merged into its definition (a null value "
                    "deletes that key, e.g. a token or `build`). The id can't change. "
                    "`temporary`: false keeps a temporary project (its services stay "
                    "temporary until updated too). " + _PROJECT_HELP,
     "inputSchema": _schema({"app": _APP,
                             "changes": {"type": "object", "description": _PROJECT_HELP},
                             "lifetime": _LIFETIME, "ttl": _TTL},
                            ["app"])},
    {"name": "remove_project",
     "description": "Remove a project. A temporary one is removed straight away together with "
                    "its services (stopped first). A saved one has to have no services left "
                    "(remove or move them first), can't be the last project, and the user is "
                    "asked to confirm in the window; this waits for the answer.",
     "inputSchema": _schema({"app": _APP, "timeout": _TIMEOUT}, ["app"]),
     "annotations": {"destructiveHint": True}},
    {"name": "restart_all",
     "description": "A project's Restart All (the services ticked for Start All). "
                    "`ready: true` waits until each is up.",
     "inputSchema": _schema({"app": _APP, "wait": _WAIT, "ready": {"type": "boolean"},
                             "timeout": {"type": "number", "minimum": 1, "maximum": 200}},
                            ["app"])},
    {"name": "wait_for_service",
     "description": "Wait until an already started service is ready: its output matches "
                    "`pattern`, or something listens on `port` (defaults: the service's "
                    "ready_pattern / port). Pass `since` (a cursor_before) to also match "
                    "output from before this call.",
     "inputSchema": _schema({"service": _SERVICE,
                             "pattern": {"type": "string"}, "port": {"type": "integer"},
                             "timeout": {"type": "number", "minimum": 1, "maximum": 600},
                             "since": _SINCE}, ["service"]),
     "annotations": {"readOnlyHint": True}},
    {"name": "run_command",
     "description": "Run a one-off command in a project's environment and get its output and "
                    "exit code back: manage.py shell -c, check, npm install, pip list... "
                    "${tokens} like ${python} work; the directory defaults to the project's "
                    "${project_dir}. It runs as a temporary task the user can watch, removed "
                    "once it finishes (unless `keep`). Use this instead of your own shell for "
                    "anything that belongs to the dev stack. Not for long-running servers: "
                    "add_service those.",
     "inputSchema": _schema({
         "app": _APP,
         "command": {"anyOf": [{"type": "array", "items": {"type": "string"}},
                               {"type": "string"}],
                     "description": "Arguments, e.g. [\"${python}\", \"manage.py\", \"check\"], "
                                    "or one line split on spaces."},
         "dir": {"type": "string", "description": "Working directory (tokens allowed)."},
         "env": {"type": "object", "description": "Extra environment variables."},
         "timeout": {"type": "number", "minimum": 1, "maximum": 600,
                     "description": "Seconds to wait for it to finish (default 120). If it "
                                    "takes longer it keeps running as a temporary task."},
         "keep": {"type": "boolean", "description": "Leave the task in the sidebar afterwards."},
         "interactive": {"type": "boolean",
                         "description": "Give it stdin, for task_input answers."},
         "name": {"type": "string", "description": "Name for the task (default from the command)."},
         "show": {"type": "boolean", "description": "Bring its page up in the window."},
         "tail": _TAIL}, ["app", "command"])},
    {"name": "search_logs",
     "description": "Search the output the app has kept (the last 2000 lines per service) "
                    "for a regex, across every service or the ones named: e.g. "
                    "\"Traceback|ERROR|Exception\" after a restart (pass its cursor_before as "
                    "`since`). Case-insensitive unless `case_sensitive`.",
     "inputSchema": _schema({
         "pattern": {"type": "string"},
         "services": {"type": "array", "items": {"type": "string"},
                      "description": "Limit to these services (default: all)."},
         "since": _SINCE,
         "limit": {"type": "integer", "minimum": 1, "maximum": 1000,
                   "description": "At most this many matches, newest kept (default 100)."},
         "context": {"type": "integer", "minimum": 0, "maximum": 10,
                     "description": "Lines of context either side."},
         "include_activity": {"type": "boolean",
                              "description": "Also search the projects' activity logs."},
         "case_sensitive": {"type": "boolean"}}, ["pattern"]),
     "annotations": {"readOnlyHint": True}},
    {"name": "clone_service",
     "description": "Copy a service under a new name with `changes` merged in (a null value "
                    "deletes a key), e.g. a second Django on another port, or another Celery "
                    "worker. Pass `temporary` for a throwaway copy, `start`/`ready` to run it.",
     "inputSchema": _schema({"service": _SERVICE,
                             "name": {"type": "string", "description": "The copy's name."},
                             "changes": {"type": "object", "description": _DEFINITION_HELP},
                             "temporary": _TEMPORARY, "lifetime": _LIFETIME, "ttl": _TTL,
                             "start": {"type": "boolean"}, "wait": _WAIT, "ready": _READY},
                            ["service", "name"])},
    {"name": "vault_list",
     "description": "The secrets in the app's vault that Claude may know about: name, "
                    "project (or general), type, which fields are set, non-secret fields "
                    "(username, URL, host), how Claude may use it (use / ask / read), and the "
                    "services using it. Never values. A service resolves ${vault:NAME} in "
                    "its own project first, then general.",
     "inputSchema": _schema({"app": {"type": "string",
                                     "description": "Only general secrets and this project's."}}),
     "annotations": {"readOnlyHint": True}},
    {"name": "vault_get",
     "description": "Read a secret's value(s). Depends on the secret's setting: \"read\" "
                    "answers at once; \"ask\" asks the user to allow it in the app's window "
                    "and waits (up to `timeout`); \"use\" is refused (use the ${vault:NAME} "
                    "token instead). Don't repeat values back in chat unless asked.",
     "inputSchema": _schema({"name": {"type": "string"},
                             "app": {"type": "string",
                                     "description": "Project to look in first (then general)."},
                             "field": {"type": "string",
                                       "description": "One field, e.g. password, username, "
                                                      "private_key. Default: all."},
                             "timeout": _TIMEOUT}, ["name"])},
    {"name": "vault_set",
     "description": "Save a secret. A new one is added straight away; changing an existing "
                    "one asks the user in the window first. Types and fields: api_key "
                    "{value}; login {username, password, url}; ssh_key {private_key, "
                    "public_key, passphrase, host}; note {value}. On a change `fields` is "
                    "merged (null clears a field).",
     "inputSchema": _schema({
         "name": {"type": "string", "description": "Letters, digits, - and _."},
         "fields": {"type": "object"},
         "type": {"type": "string", "enum": ["api_key", "login", "ssh_key", "note"],
                  "description": "Default api_key for a new secret."},
         "app": {"type": "string",
                 "description": "Project it belongs to; omit (or \"general\") for every project."},
         "note": {"type": "string", "description": "What it's for."},
         "access": {"type": "string", "enum": ["hidden", "use", "ask", "read"],
                    "description": "How far Claude may go with it (default ask)."},
         "rename": {"type": "string"},
         "timeout": _TIMEOUT}, ["name"])},
    {"name": "vault_delete",
     "description": "Delete a secret. The user confirms in the window; services using it "
                    "won't start without it.",
     "inputSchema": _schema({"name": {"type": "string"}, "app": {"type": "string"},
                             "timeout": _TIMEOUT}, ["name"]),
     "annotations": {"destructiveHint": True}},
    {"name": "port_status",
     "description": "Who is listening on each port: the given ones, or every service's "
                    "configured `port`. Says which service (if any) owns the listener, and "
                    "flags a port held by something this app didn't start.",
     "inputSchema": _schema({"ports": {"type": "array", "items": {"type": "integer"}}}),
     "annotations": {"readOnlyHint": True}},
]


def _lines(lines):
    return "\n".join(line["text"] for line in lines) or "(no output)"


def _state(s):
    return s.get("state") or ("running" if s["running"] else "stopped")


def _format_status(r):
    out = ["Projects: " + ", ".join(
        f"{a['id']} ({a['name']}{', temporary' if a.get('temporary') else ''})"
        for a in r.get("apps", [])), ""]
    for s in r["services"]:
        bits = [_state(s), s["type"], "/".join(s["apps"])]
        if s.get("pid"):
            bits.append(f"pid {s['pid']}")
        if "exit_code" in s:
            bits.append(f"exit code {s['exit_code']}")
        if s["shared"]:
            bits.append("shared")
        if s.get("temporary"):
            bits.append(f"temporary ({s.get('lifetime', 'app')}"
                        + (f", {s['expires_in_s']}s left" if "expires_in_s" in s else "") + ")")
        if s.get("port"):
            bits.append(f"port {s['port']}")
        if s.get("depends_on"):
            bits.append("needs " + " + ".join(s["depends_on"]))
        out.append(f"- {s['name']}: {', '.join(bits)}")
    return "\n".join(out) + f"\n\ncursor: {r['cursor']}"


def _format_action(r):
    head = (f"{r['action']} '{r['status']['name']}' → now {_state(r['status'])}"
            if "status" in r else f"{r['action']} {r['app']} done")
    parts = [head]
    if r.get("note"):
        parts.append(r["note"])
    ready = r.get("ready")
    if isinstance(ready, dict) and "reason" in ready:
        parts.append(_format_ready(ready))
    elif isinstance(ready, dict):
        parts.append("Readiness:\n" + "\n".join(f"- {n}: {_format_ready(x)}"
                                                 for n, x in ready.items()))
    if "services" in r:
        parts.append("\n".join(f"- {s['name']}: {_state(s)}" for s in r["services"]))
    lines = r.get("output") if "output" in r else r.get("activity")
    parts.append("Output since the action:\n" + _lines(lines or []))
    parts.append(f"cursor_before: {r['cursor_before']}")
    return "\n\n".join(parts)


def _format_ready(r):
    return (("READY" if r["ready"] else "NOT READY") + f": {r['reason']}"
            + (f" ({r['seconds']}s)" if "seconds" in r else ""))


def _lifetime_args(args):
    """What tells the app whose temporary entries these are: this process, which Claude
    Code ends when the session does."""
    out = {"owner_pid": os.getpid(), "requester": "Claude Code session"}
    for key in ("lifetime", "ttl"):
        if args.get(key) is not None:
            out[key] = args[key]
    return out


def _format_log(r, label):
    return f"[{label}]\n{_lines(r['lines'])}\n\ncursor: {r['cursor']}"


def call_tool(name, args):
    wait = args.get("wait", 0)
    if name == "service_status":
        return _format_status(smctl.status(args.get("app")))
    if name == "service_logs":
        r = smctl.logs(args["service"], args.get("since", 0), args.get("tail", 200))
        return _format_log(r, r["service"])
    if name == "app_activity":
        r = smctl.activity(args.get("app"), args.get("since", 0), args.get("tail", 200))
        return _format_log(r, f"activity: {r['app']}")
    if name in ("start_service", "stop_service", "restart_service"):
        return _format_action(smctl.service_action(name.split("_")[0], args["service"], wait,
                                                   args.get("ready")))
    if name in ("run_task", "stop_task"):
        return _format_action(smctl.service_action(name, args["service"], wait,
                                                   args.get("ready")))
    if name == "wait_for_service":
        r = smctl.wait_for(args["service"], args.get("pattern"), args.get("port"),
                           args.get("timeout", 60), args.get("since"))
        return (f"{r['service']}: {_format_ready(r['ready'])} (now {_state(r['status'])})\n\n"
                f"Output:\n{_lines(r['output'])}\n\ncursor_before: {r['cursor_before']}")
    if name == "run_command":
        r = smctl.run_command(args["app"], args["command"], args.get("dir"), args.get("env"),
                              args.get("timeout", 120), args.get("keep", False),
                              args.get("name"), args.get("tail", 400),
                              interactive=args.get("interactive"), show=args.get("show"),
                              **_lifetime_args(args))
        head = (f"'{r['task']}' finished with exit code {r['exit_code']}." if r["finished"]
                else r["note"])
        return f"{head}\n\n{_lines(r['output'])}\n\ncursor_before: {r['cursor_before']}"
    if name == "search_logs":
        r = smctl.search_logs(args["pattern"], args.get("services"), args.get("since", 0),
                              args.get("limit", 100), args.get("context", 0),
                              args.get("include_activity", False),
                              args.get("case_sensitive", False))
        out = []
        for m in r["matches"]:
            out.extend(f"  [{m['log']}] {line}" for line in m.get("before", []))
            out.append(f"> [{m['log']}] #{m['seq']} {m['text']}")
            out.extend(f"  [{m['log']}] {line}" for line in m.get("after", []))
        shown = len(r["matches"])
        summary = (f"{shown} match(es)" if shown == r["total"]
                   else f"newest {shown} of {r['total']} matches")
        return ("\n".join(out) or "(no matches)") + f"\n\n{summary}; cursor: {r['cursor']}"
    if name == "vault_list":
        r = smctl.vault_list(args.get("app"))
        if not r["entries"]:
            text = "The vault has nothing Claude can see"
            text += f" for {args['app']}." if args.get("app") else "."
        else:
            lines = []
            for e in r["entries"]:
                where = "general" if e["scope"] == "general" else e["scope"]
                extra = ", ".join(f"{k} {v}" for k, v in e["public_fields"].items())
                bits = [e["type_label"], where, f"Claude: {e['access']}"]
                if extra:
                    bits.append(extra)
                if e["used_by"]:
                    bits.append("used by " + ", ".join(e["used_by"]))
                lines.append(f"- {e['name']} ({'; '.join(bits)}) {e['token']}"
                             + (f"\n  {e['note']}" if e["note"] else ""))
            text = "\n".join(lines)
        if r.get("error"):
            text += f"\n\nNote: {r['error']}"
        return text
    if name == "vault_get":
        r = smctl.vault_get(args["name"], args.get("app"), args.get("field"),
                            requester="Claude Code", timeout=args.get("timeout", 120))
        if not r.get("ok"):
            return f"Not read: {r.get('reason')}"
        return (f"{r['name']} ({r['type']}, {r['scope']}):\n"
                + "\n".join(f"{k}: {v}" for k, v in r["values"].items()))
    if name == "vault_set":
        r = smctl.vault_set(args["name"], args.get("fields"), args.get("type"), args.get("app"),
                            args.get("note"), args.get("access"), args.get("rename"),
                            requester="Claude Code", timeout=args.get("timeout", 120))
        if not r.get("ok"):
            return f"Not changed: {r.get('reason')}"
        verb = "Added" if r.get("added") else "Updated"
        return (f"{verb} {r['name']} ({r['type_label']}, {r['scope']}). Use it as {r['token']}"
                f" (Claude access: {r['access']}).")
    if name == "vault_delete":
        r = smctl.vault_delete(args["name"], args.get("app"), requester="Claude Code",
                               timeout=args.get("timeout", 120))
        return f"Deleted {r['name']}." if r.get("deleted") else f"Not deleted: {r.get('reason')}"
    if name == "port_status":
        r = smctl.ports(args.get("ports"))
        lines = []
        for p in r["ports"]:
            who = ", ".join(f"{h['image']} pid {h['pid']}"
                            + (f" = '{h['service']}'" if h["service"] else " (not started here)")
                            for h in p["holders"]) or "free"
            svc = f" [{', '.join(p['services'])}]" if p["services"] else ""
            lines.append(f"- {p['port']}{svc}: {who}"
                         + (f"  ⚠ {p['conflict']}" if p.get("conflict") else ""))
        return "\n".join(lines) or "No services have a `port` configured; pass `ports`."
    if name == "clone_service":
        r = smctl.clone_service(args["service"], args["name"], args.get("changes"),
                                args.get("temporary"), args.get("start", False), wait,
                                args.get("ready"), **_lifetime_args(args))
        temp = " temporary" if r["definition"].get("temporary") else ""
        text = (f"Cloned '{r['cloned_from']}' as{temp} '{r['service']}' "
                f"(now {_state(r['status'])}).")
        if r.get("note"):
            text += " " + r["note"]
        text += "\n\n" + json.dumps(r["definition"], indent=2, ensure_ascii=False)
        if r.get("started"):
            text += "\n\n" + _format_action(r["started"])
        return text
    if name == "task_input":
        r = smctl.task_input(args["service"], args["text"], wait)
        return "Sent.\n\n" + _lines(r["output"]) + f"\n\ncursor_before: {r['cursor_before']}"
    if name in ("start_all", "stop_all", "restart_all"):
        return _format_action(smctl.app_action(name, args["app"], wait, args.get("ready", False),
                                               args.get("timeout")))
    if name == "get_service_config":
        return json.dumps(smctl.service_config(args["service"]), indent=2, ensure_ascii=False)
    if name in ("add_service", "update_service"):
        r = (smctl.add_service(args["name"], args["definition"], args.get("temporary"),
                               args.get("start", False), wait, args.get("ready"),
                               **_lifetime_args(args))
             if name == "add_service"
             else smctl.update_service(args["service"], args.get("changes") or {},
                                       args.get("rename"), **_lifetime_args(args)))
        verb = "Added" if name == "add_service" else "Updated"
        temp = " temporary" if r["definition"].get("temporary") else ""
        head = f"{verb}{temp} '{r['service']}' (now {_state(r['status'])})."
        if r.get("note"):
            head += " " + r["note"]
        text = head + "\n\n" + json.dumps(r["definition"], indent=2, ensure_ascii=False)
        if r.get("started"):
            text += "\n\n" + _format_action(r["started"])
        return text
    if name == "remove_service":
        r = smctl.remove_service(args["service"], requester="Claude Code",
                                 timeout=args.get("timeout", 120))
        return (f"Removed '{r['service']}'." if r.get("removed")
                else f"Not removed: {r.get('reason')}")
    if name == "get_project_config":
        return json.dumps(smctl.project_config(args["app"]), indent=2, ensure_ascii=False)
    if name in ("add_project", "update_project"):
        r = (smctl.add_project(args["definition"], args.get("temporary"), **_lifetime_args(args))
             if name == "add_project"
             else smctl.update_project(args["app"], args.get("changes") or {},
                                       **_lifetime_args(args)))
        verb = "Added" if name == "add_project" else "Updated"
        temp = " temporary" if r["definition"].get("temporary") else ""
        head = f"{verb}{temp} project '{r['app']}'."
        services = r["project"]["services"]
        head += f" Services: {', '.join(services)}." if services else " No services yet."
        if r.get("note"):
            head += " " + r["note"]
        return head + "\n\n" + json.dumps(r["definition"], indent=2, ensure_ascii=False)
    if name == "remove_project":
        r = smctl.remove_project(args["app"], requester="Claude Code",
                                 timeout=args.get("timeout", 120))
        if not r.get("removed"):
            return f"Not removed: {r.get('reason')}"
        text = f"Removed project '{r['app']}'."
        if r.get("services_removed"):
            text += f" Removed its services: {', '.join(r['services_removed'])}."
        if r.get("services_kept"):
            text += (f" Still in other projects: {', '.join(r['services_kept'])}.")
        return text
    raise KeyError(name)


# --------------------------------------------------------------- JSON-RPC

def _send(message):
    # Claude Code can hang up before reading a reply (e.g. a startup probe that timed out). On
    # Windows the write then fails with EINVAL rather than EPIPE, and the windowed exe would
    # show that as an "Unhandled exception" popup, so just leave quietly instead.
    try:
        sys.stdout.buffer.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
    except (OSError, ValueError):
        _release()
        os._exit(0)


def _release():
    """Remove the temporary services and projects this session made. The app also notices
    on its own once this process is gone; this just makes it immediate."""
    try:
        smctl.release(os.getpid())
    except Exception:
        pass


def _handle(message):
    method, mid = message.get("method"), message.get("id")
    params = message.get("params") or {}

    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        try:
            text, error = call_tool(name, params.get("arguments") or {}), False
        except smctl.NotRunning as e:
            text, error = str(e), True
        except smctl.ApiError as e:
            extra = {k: v for k, v in e.body.items() if k != "error"}
            text = str(e) + (f"\n{json.dumps(extra, ensure_ascii=False)}" if extra else "")
            error = True
        except KeyError as e:
            text, error = f"Unknown tool or missing argument: {e}", True
        return {"content": [{"type": "text", "text": text}], "isError": error}
    if mid is None:
        return None  # a notification (e.g. notifications/initialized) — no reply
    raise LookupError(method)


def main():
    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        try:
            message = json.loads(raw.decode("utf-8"))
        except ValueError:
            _send({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "Parse error"}})
            continue
        mid = message.get("id")
        try:
            result = _handle(message)
        except LookupError:
            if mid is not None:
                _send({"jsonrpc": "2.0", "id": mid,
                       "error": {"code": -32601, "message": f"Unknown method {message.get('method')}"}})
            continue
        except Exception as e:
            if mid is not None:
                _send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}})
            continue
        if mid is not None and result is not None:
            _send({"jsonrpc": "2.0", "id": mid, "result": result})
    _release()  # stdin closed: Claude Code ended the session


if __name__ == "__main__":
    main()
