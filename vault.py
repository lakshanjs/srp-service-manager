"""The vault: API keys, logins, SSH keys and notes that services use without the values
ever being written into services.json.

Stored in %APPDATA%\\OnCodes\\vault.dat, encrypted with Windows DPAPI under the current
user's account: no master password to forget, and the file is useless to anyone else or on
another machine (which also means it doesn't travel with the config: re-enter secrets on a
new PC).

A secret belongs to one project, or to none ("general"). Services refer to secrets by
token, resolved at launch only, never for display:

    ${vault:NAME}            the main value (an API key, a login's password, a private key)
    ${vault:NAME.FIELD}      another field, e.g. ${vault:staging-db.username}
    ${vault_file:NAME}       a path to a file holding the value (for `ssh -i`), deleted when
                             the app exits

A service looks in its own project first, then in the general secrets.

Each secret also says how far Claude Code (through the MCP server) may go with it:
hidden (not even listed), use (listed, usable as a token, value never shown), ask (the user
confirms each read in the window), read (Claude may read it). Whatever the setting, secret
values are masked in every log the app shows or hands out."""

import ctypes
import json
import os
import re
import secrets
import threading
import time
from ctypes import wintypes

VAULT_FILE = "vault.dat"
ENTROPY = b"OnCodes Dev Service Manager vault v1"
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TOKEN = re.compile(r"\$\{(vault|vault_file):([A-Za-z0-9_-]+)(?:\.([A-Za-z_]+))?\}")
MIN_MASK_LENGTH = 6  # shorter values would mask ordinary words in the logs

GENERAL = "general"

# The kinds of secret, their fields in display order, and which one a bare token means.
# (field, label, secret?, multiline?)
TYPES = {
    "api_key": {"label": "API key", "icon": "key-round", "primary": "value",
                "fields": [("value", "Key", True, False)]},
    "login": {"label": "Username & password", "icon": "user-round", "primary": "password",
              "fields": [("username", "Username", False, False),
                         ("password", "Password", True, False),
                         ("url", "URL", False, False)]},
    "ssh_key": {"label": "SSH key", "icon": "square-terminal", "primary": "private_key",
                "fields": [("private_key", "Private key", True, True),
                           ("public_key", "Public key", False, True),
                           ("passphrase", "Passphrase", True, False),
                           ("host", "Host", False, False)]},
    "note": {"label": "Secure note", "icon": "sticky-note", "primary": "value",
             "fields": [("value", "Note", True, True)]},
}

# How far Claude Code may go with a secret, least to most.
ACCESS = {
    "hidden": {"label": "Hidden from Claude", "short": "Hidden", "icon": "eye-off",
               "help": "Claude can't see it exists or use it. Your own services still can."},
    "use": {"label": "Use only", "short": "Use only", "icon": "plug",
            "help": "Claude sees its name and can put ${vault:name} in services, "
                    "but never sees the value."},
    "ask": {"label": "Ask before reading", "short": "Ask first", "icon": "shield-question-mark",
            "help": "As Use only, and Claude can ask to read the value. "
                    "You allow or deny each time in this window."},
    "read": {"label": "Claude can read", "short": "Can read", "icon": "scan-eye",
             "help": "Claude can read the value whenever it needs it."},
}
DEFAULT_ACCESS = "ask"


class VaultError(Exception):
    pass


def _a(label):
    return ("an " if label[0].lower() in "aeiou" else "a ") + label


# ------------------------------------------------------------------- DPAPI

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.LocalFree.argtypes = [ctypes.c_void_p]
CRYPTPROTECT_UI_FORBIDDEN = 0x1


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(fn, data):
    blob_in, keep_in = _blob(data)
    entropy, keep_e = _blob(ENTROPY)
    out = _Blob()
    args = (ctypes.byref(blob_in), None, ctypes.byref(entropy), None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if fn == "protect":
        ok = _crypt32.CryptProtectData(*args)
    else:
        ok = _crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, ctypes.byref(entropy),
                                         None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise VaultError(f"Windows couldn't {fn} the vault (error {ctypes.get_last_error()}).")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        _kernel32.LocalFree(out.pbData)


# ------------------------------------------------------------------- vault

class Vault:
    def __init__(self, directory):
        self.path = os.path.join(directory, VAULT_FILE)
        self.files_dir = os.path.join(
            os.environ.get("LOCALAPPDATA") or directory, "OnCodes", "vault-files")
        self.lock = threading.RLock()
        self.entries = []
        self.load_error = None
        self._files = {}
        self._mask = None
        self.listeners = []  # called with no arguments after every change
        self.load()
        self._clear_stale_files()

    def _clear_stale_files(self):
        """Key files left by a run that didn't exit cleanly (killed, or a crash)."""
        try:
            names = os.listdir(self.files_dir)
        except OSError:
            return
        for name in names:
            try:
                os.remove(os.path.join(self.files_dir, name))
            except OSError:
                pass

    # ------------------------------------------------------------ storage

    def load(self):
        with self.lock:
            try:
                with open(self.path, "rb") as file:
                    raw = file.read()
            except FileNotFoundError:
                self.entries = []
                return
            try:
                data = json.loads(_dpapi("unprotect", raw).decode("utf-8"))
                self.entries = list(data.get("entries", []))
            except (VaultError, ValueError) as e:
                # Never overwrite a vault we couldn't read (another Windows user's, or one
                # copied from another PC): keep it aside and start empty.
                self.load_error = (f"The vault file couldn't be decrypted ({e}). It was moved "
                                   f"to {os.path.basename(self.path)}.unreadable.")
                try:
                    os.replace(self.path, self.path + ".unreadable")
                except OSError:
                    pass
                self.entries = []
            self._mask = None

    def save(self):
        with self.lock:
            payload = json.dumps({"version": 1, "entries": self.entries}).encode("utf-8")
            data = _dpapi("protect", payload)
            tmp = self.path + ".tmp"
            with open(tmp, "wb") as file:
                file.write(data)
            os.replace(tmp, self.path)
            self._mask = None
        for listener in list(self.listeners):
            try:
                listener()
            except Exception:
                pass

    # ------------------------------------------------------------ lookups

    def find(self, name, scope=None, exact_scope=False):
        """The entry called `name`: in `scope` (a project id) first, then general.
        With exact_scope, only in that scope."""
        with self.lock:
            scopes = [scope or GENERAL] if exact_scope else [scope, GENERAL]
            for s in scopes:
                if s is None:
                    continue
                for entry in self.entries:
                    if entry["name"] == name and entry["scope"] == s:
                        return entry
        return None

    def get(self, entry_id):
        with self.lock:
            return next((e for e in self.entries if e["id"] == entry_id), None)

    def visible_to_claude(self, scope=None):
        """Entries Claude may know about: general ones plus `scope`'s (all scopes if None)."""
        with self.lock:
            return [e for e in self.entries if e.get("access", DEFAULT_ACCESS) != "hidden"
                    and (scope is None or e["scope"] in (scope, GENERAL))]

    # ------------------------------------------------------------ editing

    def validate(self, entry, original_id=None, app_ids=()):
        """A cleaned copy of an entry; raises VaultError saying what to fix."""
        name = str(entry.get("name") or "").strip()
        if not NAME_PATTERN.match(name):
            raise VaultError("Name it with letters, digits, - or _ (no spaces or dots), "
                             "up to 64 characters.")
        scope = entry.get("scope") or GENERAL
        if scope != GENERAL and scope not in app_ids:
            raise VaultError(f"No project '{scope}'. Use one of: general, {', '.join(app_ids)}.")
        kind = entry.get("type")
        if kind not in TYPES:
            raise VaultError(f"Type must be one of: {', '.join(TYPES)}.")
        access = entry.get("access") or DEFAULT_ACCESS
        if access not in ACCESS:
            raise VaultError(f"Claude access must be one of: {', '.join(ACCESS)}.")
        clash = self.find(name, scope, exact_scope=True)
        if clash and clash["id"] != original_id:
            where = "general secrets" if scope == GENERAL else f"project '{scope}'"
            raise VaultError(f"There's already a secret called '{name}' in {where}.")

        fields_in = entry.get("fields") or {}
        if not isinstance(fields_in, dict):
            raise VaultError("'fields' must be an object.")
        fields = {}
        for key, label, _secret, multiline in TYPES[kind]["fields"]:
            value = fields_in.get(key)
            if value is None or value == "":
                continue
            if not isinstance(value, str):
                raise VaultError(f"{label} must be text.")
            fields[key] = value if multiline else value.strip()
        unknown = set(fields_in) - {f[0] for f in TYPES[kind]["fields"]}
        if unknown:
            raise VaultError(f"{_a(TYPES[kind]['label']).capitalize()} has no field(s) {', '.join(sorted(unknown))}. "
                             f"Fields: {', '.join(f[0] for f in TYPES[kind]['fields'])}.")
        primary = TYPES[kind]["primary"]
        if not fields.get(primary):
            label = next(f[1] for f in TYPES[kind]["fields"] if f[0] == primary)
            raise VaultError(f"Enter the {label.lower()}.")
        return {"name": name, "scope": scope, "type": kind, "access": access,
                "fields": fields, "note": str(entry.get("note") or "").strip()}

    def put(self, entry, original_id=None, app_ids=()):
        """Add (original_id None) or replace an entry. Returns the stored entry."""
        with self.lock:
            clean = self.validate(entry, original_id, app_ids)
            now = int(time.time())
            if original_id:
                stored = self.get(original_id)
                if stored is None:
                    raise VaultError("That secret no longer exists.")
                stored.update(clean, updated=now)
            else:
                stored = {"id": secrets.token_hex(8), **clean, "created": now, "updated": now}
                self.entries.append(stored)
            self.save()
            self._drop_files(stored["id"])
            return stored

    def set_access(self, entry_id, access):
        with self.lock:
            entry = self.get(entry_id)
            if entry is None or access not in ACCESS:
                return
            entry["access"] = access
            entry["updated"] = int(time.time())
            self.save()

    def delete(self, entry_id):
        with self.lock:
            self.entries = [e for e in self.entries if e["id"] != entry_id]
            self.save()
            self._drop_files(entry_id)

    def drop_scope(self, scope):
        """A project was removed: its secrets go with it."""
        with self.lock:
            gone = [e for e in self.entries if e["scope"] == scope]
            if gone:
                self.entries = [e for e in self.entries if e["scope"] != scope]
                self.save()
                for e in gone:
                    self._drop_files(e["id"])
            return [e["name"] for e in gone]

    # ------------------------------------------------------------ tokens

    @staticmethod
    def refs(value):
        """[(kind, name, field)] for every vault token in a string, list or dict."""
        found = []
        if isinstance(value, str):
            found.extend(TOKEN.findall(value))
        elif isinstance(value, (list, tuple)):
            for v in value:
                found.extend(Vault.refs(v))
        elif isinstance(value, dict):
            for v in value.values():
                found.extend(Vault.refs(v))
        return found

    def lookup(self, name, field, scope):
        """(entry, value) for a token, or raise VaultError naming what's missing."""
        entry = self.find(name, scope)
        if entry is None:
            where = f"project '{scope}' or the general secrets" if scope else "the general secrets"
            raise VaultError(f"No secret called '{name}' in {where}.")
        key = field or TYPES[entry["type"]]["primary"]
        if key not in {f[0] for f in TYPES[entry["type"]]["fields"]}:
            raise VaultError(f"'{name}' is {_a(TYPES[entry['type']]['label'])}; it has no "
                             f"'{key}'. Fields: "
                             f"{', '.join(f[0] for f in TYPES[entry['type']]['fields'])}.")
        value = entry["fields"].get(key)
        if value is None:
            raise VaultError(f"'{name}' has no {key} filled in.")
        return entry, value

    def inject(self, value, scope):
        """Replace vault tokens with their values (in a string or list), for launching a
        process. Raises VaultError if one can't be resolved."""
        if isinstance(value, list):
            return [self.inject(v, scope) for v in value]
        if not isinstance(value, str) or "${vault" not in value:
            return value

        def swap(match):
            kind, name, field = match.groups()
            entry, secret = self.lookup(name, field, scope)
            if kind == "vault_file":
                return self._file_for(entry, field or TYPES[entry["type"]]["primary"], secret)
            return secret
        with self.lock:
            return TOKEN.sub(swap, value)

    def _file_for(self, entry, field, value):
        key = (entry["id"], field, entry.get("updated"))
        path = self._files.get(key)
        if path and os.path.exists(path):
            return path
        os.makedirs(self.files_dir, exist_ok=True)
        path = os.path.join(self.files_dir, f"{entry['name']}-{field}-{secrets.token_hex(4)}")
        # Keys must end in a newline or OpenSSH refuses them.
        text = value if value.endswith("\n") else value + "\n"
        with open(path, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
        self._files[key] = path
        return path

    def _drop_files(self, entry_id):
        for key in [k for k in self._files if k[0] == entry_id]:
            try:
                os.remove(self._files.pop(key))
            except OSError:
                pass

    def cleanup_files(self):
        """Delete every file ${vault_file:...} wrote (on exit)."""
        with self.lock:
            for path in self._files.values():
                try:
                    os.remove(path)
                except OSError:
                    pass
            self._files.clear()

    # ------------------------------------------------------------ masking

    def mask(self, text):
        """`text` with every secret value replaced by [vault:name]."""
        if not text:
            return text
        pattern = self._mask_pattern()
        if pattern is None:
            return text
        return pattern[0].sub(lambda m: f"[vault:{pattern[1].get(m.group(), '?')}]", text)

    def _mask_pattern(self):
        with self.lock:
            if self._mask is not None:
                return self._mask or None
            names = {}
            for entry in self.entries:
                for key, _label, secret, multiline in TYPES[entry["type"]]["fields"]:
                    value = entry["fields"].get(key)
                    if not secret or not value:
                        continue
                    pieces = [value.strip()]
                    if multiline:
                        pieces += [line.strip() for line in value.splitlines()]
                    for piece in pieces:
                        if len(piece) >= MIN_MASK_LENGTH and "\n" not in piece:
                            names.setdefault(piece, entry["name"])
            if not names:
                self._mask = ()
                return None
            alternation = "|".join(re.escape(v) for v in sorted(names, key=len, reverse=True))
            self._mask = (re.compile(alternation), names)
            return self._mask

    # ------------------------------------------------------------ describing

    @staticmethod
    def token_for(entry):
        return "${vault:%s}" % entry["name"]

    def describe(self, entry, used_by=()):
        """An entry without its secret values (what the MCP server lists)."""
        kind = TYPES[entry["type"]]
        public = {k: entry["fields"][k] for k, _l, secret, _m in kind["fields"]
                  if not secret and entry["fields"].get(k)}
        return {"name": entry["name"], "scope": entry["scope"], "type": entry["type"],
                "type_label": kind["label"], "access": entry.get("access", DEFAULT_ACCESS),
                "note": entry.get("note", ""), "token": self.token_for(entry),
                "fields": [k for k, *_ in kind["fields"] if entry["fields"].get(k)],
                "public_fields": public, "used_by": list(used_by),
                "updated": entry.get("updated")}
