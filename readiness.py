"""Waiting for a service to come up, rather than for a fixed number of seconds.

A service is ready when a line of its new output matches a pattern (e.g. Django's
"Quit the server with"), or when a process other than whatever held the port before starts
listening on it. Waiting stops early when it can't succeed any more: a process that exits,
or a task that finishes.

Runs on a background thread (an HTTP request or a dependency chain); it only reads the
ServiceManager and the log buffer, never touches Tk."""

import re
import time

import winapi

DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 600
POLL = 0.25
# With nothing to look for, a process that stays up this long counts as started.
SETTLE_SECONDS = 1.5


def spec_for(sm, name, ready=True):
    """The readiness check for a service: `ready` is True (use the definition's
    `ready_pattern` / `port`), or {pattern, port, timeout} to override them."""
    info = sm.services.get(name, {})
    spec = {"pattern": info.get("ready_pattern"), "port": info.get("port"),
            "timeout": info.get("ready_timeout") or DEFAULT_TIMEOUT}
    if isinstance(ready, dict):
        for key in ("pattern", "port", "timeout"):
            if ready.get(key) is not None:
                spec[key] = ready[key]
    try:
        spec["timeout"] = max(1.0, min(float(spec["timeout"]), MAX_TIMEOUT))
    except (TypeError, ValueError):
        raise ValueError("'timeout' must be a number of seconds.")
    if spec["pattern"]:
        try:
            spec["regex"] = re.compile(spec["pattern"], re.IGNORECASE)
        except re.error as e:
            raise ValueError(f"Bad pattern {spec['pattern']!r}: {e}")
    if spec["port"] is not None:
        try:
            spec["port"] = int(spec["port"])
        except (TypeError, ValueError):
            raise ValueError("'port' must be a whole number.")
    return spec


def holders_before(spec):
    """Who listens on the spec's port now, so a port that was already taken (by an old copy,
    or something else entirely) doesn't count as this start succeeding."""
    return set(winapi.port_listeners(spec["port"])) if spec.get("port") else set()


def wait(sm, log_buffer, name, cursor, spec, before=frozenset(), cancelled=None):
    """Block until `name` is ready, can't become ready, or the timeout passes.

    Returns {"ready": bool, "reason": str, "seconds": float, ["exit_code"]}. `cursor` is
    the log position from before the action, so only output it produced is matched."""
    started = time.time()
    deadline = started + spec["timeout"]
    regex, port = spec.get("regex"), spec.get("port")
    kind = sm.services.get(name, {}).get("type") or ("cron" if "url" in sm.services.get(name, {})
                                                    else "process")
    seen = cursor
    up_since = None

    def result(ready, reason, **extra):
        return {"ready": ready, "reason": reason,
                "seconds": round(time.time() - started, 1), **extra}

    while True:
        if cancelled is not None and cancelled():
            return result(False, "cancelled")
        if name not in sm.services:
            return result(False, "the service was removed")

        if regex:
            lines = log_buffer.read(name, since=seen, tail=0)["lines"]
            for line in lines:
                seen = max(seen, line["seq"])
                if regex.search(line["text"]):
                    return result(True, f"output matched {spec['pattern']!r}: {line['text'].strip()}")

        if port:
            fresh = [pid for pid in winapi.port_listeners(port) if pid not in before]
            if fresh:
                return result(True, f"port {port} is listening (pid {fresh[0]})")

        waiting = name in sm.starting or name in getattr(sm, "waiting_for_deps", ())
        running = sm.is_running(name)
        if kind == "task":
            if not running and not waiting and name in sm.task_exit_codes:
                code = sm.task_exit_codes[name]
                if regex or port:
                    return result(False, f"the task finished (exit code {code}) first",
                                  exit_code=code)
                return result(code == 0, f"the task finished with exit code {code}",
                              exit_code=code)
        elif kind == "process":
            if not running and not waiting:
                code = sm.exit_codes.get(name)
                if code is not None:
                    return result(False, f"the process exited with code {code}", exit_code=code)
                # Start marks it as starting before returning, so not running and not starting
                # means the launch itself failed (e.g. the executable wasn't found).
                if up_since is not None or time.time() - started > 1:
                    return result(False, "the process isn't running (it failed to launch)")
            if running and not regex and not port:
                up_since = up_since or time.time()
                if time.time() - up_since >= SETTLE_SECONDS:
                    return result(True, "the process is running")
        else:  # cron, winservice
            if running and not regex and not port:
                return result(True, "it's running")

        if time.time() >= deadline:
            looked = " or ".join(x for x in (
                f"output matching {spec['pattern']!r}" if regex else "",
                f"port {port}" if port else "") if x) or "it to start"
            return result(False, f"timed out after {int(spec['timeout'])}s waiting for {looked}")
        time.sleep(POLL)
