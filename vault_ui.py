"""The Vault page and the secret editor.

Imported lazily by ui_manager (which it builds on), once that module is loaded."""

import tkinter as tk
from tkinter import ttk, messagebox, filedialog

from PIL import Image, ImageDraw, ImageTk

import icons
import vault as vaultlib
import ui_manager as U

VAULT_PAGE = "@vault"

# The vault's own accent: steel blue. Amber already means "starting", green "running".
ACCENT = "#8fb0d6"
TEXT = "#e8e6e3"
ROW_BG = "#232427"
ROW_LINE = "#2e3034"
TILE_BG = "#2f3238"
CHIP_ON_BG = "#273140"
CHIP_LINE = "#3a3d43"
MASK = "•" * 12
REVEAL_MS = 20000        # a revealed value hides itself again after this long
CLIPBOARD_CLEAR_MS = 30000

ACCESS_COLORS = {"hidden": U.FAINT, "use": ACCENT, "ask": ACCENT, "read": TEXT}


def tile_photo(name, size, fg, tile, base, radius=0.28):
    """An icon centred on a rounded tile, on the given background."""
    ss = icons.SUPERSAMPLE
    big = size * ss
    img = Image.new("RGB", (big, big), base)
    ImageDraw.Draw(img).rounded_rectangle([0, 0, big - 1, big - 1], radius=int(big * radius),
                                          fill=tile)
    img = img.resize((size, size), Image.LANCZOS).convert("RGBA")
    glyph = icons.render(name, max(8, int(size * 0.56)), fg)
    offset = (size - glyph.width) // 2
    img.alpha_composite(glyph, (offset, offset))
    return ImageTk.PhotoImage(img.convert("RGB"))


def dot_photo(size, color, base):
    ss = icons.SUPERSAMPLE
    img = Image.new("RGB", (size * ss, size * ss), base)
    ImageDraw.Draw(img).ellipse([0, 0, size * ss - 1, size * ss - 1], fill=color)
    return ImageTk.PhotoImage(img.resize((size, size), Image.LANCZOS))


class VaultPage:
    def __init__(self, ui, page):
        self.ui = ui
        self.sm = ui.service_manager
        self.vault = self.sm.vault
        self.px = ui._px
        self.scope_filter = "all"
        self.revealed = set()       # entry ids showing their value
        self.images = []            # PhotoImages must outlive the widgets using them
        self.chip_images = []
        self._status_job = None
        self._build(page)
        self.vault.listeners.append(lambda: self.ui.root.after(0, self.refresh))

    # ------------------------------------------------------------- layout

    def _build(self, page):
        px = self.px
        scroll = self.ui._make_scroll_area(page)
        self.scroll = scroll
        box = tk.Frame(scroll, bg=U.PAGE_BG)
        box.pack(fill="both", expand=True, padx=px(24), pady=px(24))
        self.box = box

        head = tk.Frame(box, bg=U.PAGE_BG)
        head.pack(fill="x")
        tk.Label(head, text="Vault", bg=U.PAGE_BG, fg="#ffffff",
                 font=(U.DISPLAY_FONT, 20)).pack(side="left")

        add = ttk.Button(head, text="Add secret", style="Accent.TButton",
                         command=lambda: SecretDialog(self.ui, self))
        add.pack(side="right")

        search = tk.Frame(head, bg=ROW_BG, highlightthickness=1,
                          highlightbackground=CHIP_LINE, highlightcolor=ACCENT)
        search.pack(side="right", padx=(0, px(10)))
        self.search_icon = icons.photo("search", px(14), U.MUTED, ROW_BG)
        tk.Label(search, image=self.search_icon, bg=ROW_BG).pack(side="left", padx=(px(8), 0))
        self.query = tk.StringVar()
        entry = tk.Entry(search, textvariable=self.query, bg=ROW_BG, fg=TEXT, width=24,
                         insertbackground=TEXT, relief="flat", font=(U.UI_FONT, 10),
                         highlightthickness=0, borderwidth=0)
        entry.pack(side="left", padx=px(8), pady=px(6))
        placeholder = tk.Label(search, text="Search secrets", bg=ROW_BG, fg=U.FAINT,
                               font=(U.UI_FONT, 10), cursor="xterm")
        placeholder.place(in_=entry, x=0, rely=0.5, anchor="w")
        placeholder.bind("<Button-1>", lambda e: entry.focus_set())
        search.bind("<Button-1>", lambda e: entry.focus_set())

        def on_query(*_):
            if self.query.get():
                placeholder.place_forget()
            else:
                placeholder.place(in_=entry, x=0, rely=0.5, anchor="w")
            self.refresh()
        self.query.trace_add("write", on_query)
        entry.bind("<Escape>", lambda e: self.query.set(""))
        self.search_entry = entry

        tk.Label(box, text="Keys, logins and SSH keys your services need. They're encrypted with "
                           "your Windows account, and services get them at launch through "
                           "${vault:name}, so the values never land in services.json.",
                 bg=U.PAGE_BG, fg=U.MUTED, font=(U.UI_FONT, 10), justify="left", anchor="w",
                 wraplength=px(720)).pack(fill="x", pady=(px(4), px(14)))
        tk.Frame(box, height=px(2), bg=ACCENT).pack(fill="x", pady=(0, px(16)))

        self.notice = tk.Label(box, bg="#3a2a22", fg="#f0c8b8", font=(U.UI_FONT, 10),
                               justify="left", anchor="w", padx=px(12), pady=px(8),
                               wraplength=px(720))
        self.chips = tk.Frame(box, bg=U.PAGE_BG)
        self.chips.pack(fill="x", pady=(0, px(18)))
        self.listing = tk.Frame(box, bg=U.PAGE_BG)
        self.listing.pack(fill="x")
        self.status = tk.Label(box, text="", bg=U.PAGE_BG, fg=U.MUTED, font=(U.SMALL_FONT, 9),
                               anchor="w")
        self.status.pack(fill="x", pady=(px(12), 0))
        self.refresh()

    def refresh(self):
        """Redraw the chips and the list from the vault (after any change)."""
        if not self.box.winfo_exists():
            return
        if self.vault.load_error:
            self.notice.configure(text=self.vault.load_error)
            self.notice.pack(fill="x", pady=(0, self.px(14)), before=self.chips)
        else:
            self.notice.pack_forget()
        self._fill_chips()
        self._fill_listing()
        self.ui._bind_wheel_recursive(self.scroll)

    # ------------------------------------------------------------- chips

    def _scopes(self):
        """[(scope id, label, colour)] for General and every project, in rail order."""
        out = [(vaultlib.GENERAL, "General", ACCENT)]
        out += [(a["id"], a.get("name", a["id"]), a.get("color", ACCENT)) for a in self.sm.apps]
        known = {s for s, _l, _c in out}
        for entry in self.vault.entries:  # secrets left by a project removed by hand
            if entry["scope"] not in known:
                known.add(entry["scope"])
                out.append((entry["scope"], f"{entry['scope']} (removed project)", U.FAINT))
        return out

    def _fill_chips(self):
        for child in self.chips.winfo_children():
            child.destroy()
        self.chip_images = []
        counts = {}
        for e in self.vault.entries:
            counts[e["scope"]] = counts.get(e["scope"], 0) + 1
        chips = [("all", "All", None, len(self.vault.entries))]
        chips += [(s, label, color, counts.get(s, 0)) for s, label, color in self._scopes()]
        for scope, label, color, count in chips:
            self._chip(scope, label, color, count)

    def _chip(self, scope, label, color, count):
        px = self.px
        on = scope == self.scope_filter
        bg = CHIP_ON_BG if on else U.PAGE_BG
        chip = tk.Frame(self.chips, bg=bg, highlightthickness=1, cursor="hand2",
                        highlightbackground=ACCENT if on else CHIP_LINE, takefocus=True,
                        highlightcolor=ACCENT)
        chip.pack(side="left", padx=(0, px(8)))
        parts = []
        if scope == vaultlib.GENERAL:
            img = icons.photo("globe", px(13), ACCENT if on else U.MUTED, bg)
        elif color:
            img = dot_photo(px(8), color, bg)
        else:
            img = None
        if img is not None:
            self.chip_images.append(img)
            parts.append(tk.Label(chip, image=img, bg=bg))
        parts.append(tk.Label(chip, text=label, bg=bg, fg=TEXT if on else U.MUTED,
                              font=(U.UI_FONT, 10)))
        parts.append(tk.Label(chip, text=str(count), bg=bg, fg=U.FAINT, font=(U.SMALL_FONT, 9)))
        for i, part in enumerate(parts):
            part.pack(side="left", padx=(px(10) if i == 0 else px(6),
                                         px(10) if i == len(parts) - 1 else 0), pady=px(5))
        pick = lambda e=None, s=scope: self._pick_scope(s)
        for w in [chip] + parts:
            w.bind("<Button-1>", pick)
        chip.bind("<Return>", pick)
        chip.bind("<space>", pick)

    def _pick_scope(self, scope):
        self.scope_filter = scope
        self.refresh()

    # ------------------------------------------------------------- listing

    def _matches(self, entry, query):
        if not query:
            return True
        kind = vaultlib.TYPES[entry["type"]]
        public = [entry["fields"].get(k, "") for k, _l, secret, _m in kind["fields"] if not secret]
        hay = " ".join([entry["name"], entry.get("note", ""), kind["label"]] + public).lower()
        return all(word in hay for word in query.lower().split())

    def _fill_listing(self):
        px = self.px
        for child in self.listing.winfo_children():
            child.destroy()
        self.images = []
        query = self.query.get().strip()
        used = self.sm.secret_users()

        if not self.vault.entries:
            self._empty()
            return

        shown = 0
        for scope, label, color in self._scopes():
            if self.scope_filter not in ("all", scope):
                continue
            entries = [e for e in self.vault.entries
                       if e["scope"] == scope and self._matches(e, query)]
            entries.sort(key=lambda e: e["name"].lower())
            if not entries and (query or self.scope_filter == "all"):
                continue
            self._group_heading(scope, label, color, len(entries))
            panel = tk.Frame(self.listing, bg=ROW_LINE)
            panel.pack(fill="x", pady=(0, px(22)))
            if not entries:
                where = "everywhere" if scope == vaultlib.GENERAL else f"in {label}"
                tk.Label(panel, text=f"No secrets just for this scope yet. Add one to use it {where}.",
                         bg=ROW_BG, fg=U.MUTED, font=(U.UI_FONT, 10), anchor="w",
                         padx=px(16), pady=px(14)).pack(fill="x", padx=1, pady=1)
                continue
            for i, entry in enumerate(entries):
                self._row(panel, entry, used.get(entry["id"], []), first=i == 0)
                shown += 1
        if query and not shown:
            tk.Label(self.listing, text=f"No secrets match “{query}”.", bg=U.PAGE_BG,
                     fg=U.MUTED, font=(U.UI_FONT, 10), anchor="w").pack(fill="x")

    def _empty(self):
        px = self.px
        box = tk.Frame(self.listing, bg=U.PAGE_BG)
        box.pack(fill="x", pady=(px(24), 0))
        img = icons.photo("vault", px(44), U.FAINT, U.PAGE_BG)
        self.images.append(img)
        tk.Label(box, image=img, bg=U.PAGE_BG).pack(anchor="w")
        tk.Label(box, text="Nothing in the vault yet", bg=U.PAGE_BG, fg=TEXT,
                 font=(U.UI_STRONG_FONT, 12)).pack(anchor="w", pady=(px(12), px(4)))
        tk.Label(box, text="Add an API key, a username and password, or an SSH key. Then put "
                           "${vault:name} in a service's command, directory or environment, "
                           "and the app fills it in when the service starts.",
                 bg=U.PAGE_BG, fg=U.MUTED, font=(U.UI_FONT, 10), justify="left",
                 wraplength=px(520)).pack(anchor="w")
        ttk.Button(box, text="Add secret", style="Accent.TButton",
                   command=lambda: SecretDialog(self.ui, self)).pack(anchor="w", pady=(px(14), 0))

    def _group_heading(self, scope, label, color, count):
        px = self.px
        row = tk.Frame(self.listing, bg=U.PAGE_BG)
        row.pack(fill="x", pady=(0, px(8)))
        if scope == vaultlib.GENERAL:
            img = icons.photo("globe", px(15), ACCENT, U.PAGE_BG)
        else:
            img = icons.photo("folder", px(15), color, U.PAGE_BG)
        self.images.append(img)
        tk.Label(row, image=img, bg=U.PAGE_BG).pack(side="left", padx=(0, px(8)))
        tk.Label(row, text=label, bg=U.PAGE_BG, fg=TEXT,
                 font=(U.UI_STRONG_FONT, 11)).pack(side="left")
        caption = ("used by every project" if scope == vaultlib.GENERAL
                   else "checked before the general secrets")
        tk.Label(row, text=f"{count} secret{'s' if count != 1 else ''}, {caption}",
                 bg=U.PAGE_BG, fg=U.FAINT, font=(U.SMALL_FONT, 9)).pack(side="left",
                                                                         padx=(px(10), 0))

    def _row(self, panel, entry, users, first):
        px = self.px
        kind = vaultlib.TYPES[entry["type"]]
        row = tk.Frame(panel, bg=ROW_BG, padx=px(14), pady=px(12))
        row.pack(fill="x", padx=1, pady=(1 if first else 0, 1))
        row.columnconfigure(1, weight=1)
        # Fixed widths: rows are separate frames, so only fixed columns line up across them.
        row.columnconfigure(2, minsize=px(270))
        row.columnconfigure(3, minsize=px(128))

        tile = tile_photo(kind["icon"], px(34), ACCENT, TILE_BG, ROW_BG)
        self.images.append(tile)
        tk.Label(row, image=tile, bg=ROW_BG).grid(row=0, column=0, rowspan=2, sticky="n",
                                                   padx=(0, px(12)))

        # Name, and what it is
        name_box = tk.Frame(row, bg=ROW_BG)
        name_box.grid(row=0, column=1, sticky="w")
        tk.Label(name_box, text=entry["name"], bg=ROW_BG, fg=TEXT,
                 font=(U.UI_STRONG_FONT, 10)).pack(anchor="w")
        detail = kind["label"]
        username = entry["fields"].get("username")
        host = entry["fields"].get("host") or entry["fields"].get("url")
        if username:
            detail += f" for {username}"
        if host:
            detail += f" at {host}"
        tk.Label(name_box, text=detail, bg=ROW_BG, fg=U.FAINT,
                 font=(U.SMALL_FONT, 9)).pack(anchor="w")
        if entry.get("note"):
            tk.Label(name_box, text=entry["note"], bg=ROW_BG, fg=U.MUTED, font=(U.UI_FONT, 9),
                     justify="left", wraplength=px(300)).pack(anchor="w", pady=(px(3), 0))

        # The value (masked) and the token to use it by
        value_box = tk.Frame(row, bg=ROW_BG)
        value_box.grid(row=0, column=2, sticky="w", padx=(px(12), px(12)))
        shown = entry["id"] in self.revealed
        value = entry["fields"].get(kind["primary"], "")
        if shown:
            first_line = value.strip().splitlines()[0] if value.strip() else ""
            more = len(value.strip().splitlines()) > 1
            text = first_line[:30] + ("…" if len(first_line) > 30 or more else "")
        else:
            text = MASK
        tk.Label(value_box, text=text, bg=ROW_BG, fg=TEXT if shown else U.MUTED,
                 font=(U.MONO_FONT, 10)).pack(anchor="w")
        token = vaultlib.Vault.token_for(entry)
        shown_token = token if len(token) <= 34 else token[:32] + "…}"
        token_label = tk.Label(value_box, text=shown_token, bg=ROW_BG, fg=U.FAINT, cursor="hand2",
                               font=(U.MONO_FONT, 9))
        token_label.pack(anchor="w", pady=(px(2), 0))
        token_label.bind("<Enter>", lambda e: (token_label.configure(fg=ACCENT),
                                               self.ui._show_tooltip(e, "Copy the token")))
        token_label.bind("<Leave>", lambda e: (token_label.configure(fg=U.FAINT),
                                               self.ui._hide_tooltip()))
        token_label.bind("<Button-1>", lambda e: self._copy(token, f"Copied {token}.",
                                                            clear=False))

        # Who else may see it: the one thing this page wants you to notice
        self._access_badge(row, entry).grid(row=0, column=3, sticky="w", padx=(0, px(14)))

        actions = tk.Frame(row, bg=ROW_BG)
        actions.grid(row=0, column=4, sticky="e")
        self._icon_button(actions, "eye-off" if shown else "eye",
                          "Hide" if shown else "Show for 20 seconds",
                          lambda: self._toggle_reveal(entry))
        self._icon_button(actions, "copy", f"Copy the {self._primary_label(entry).lower()}",
                          lambda: self._copy_value(entry))
        self._icon_button(actions, "pencil", "Edit", lambda: SecretDialog(self.ui, self, entry))
        self._icon_button(actions, "trash-2", "Delete", lambda: self._delete(entry),
                          hover=U.FAULT_COLOR)

        if users:
            names = users[0] if len(users) == 1 else ", ".join(users[:-1]) + " and " + users[-1]
            tk.Label(row, text=f"Used by {names}", bg=ROW_BG, fg=U.FAINT,
                     font=(U.SMALL_FONT, 9), anchor="w", justify="left",
                     wraplength=px(620)).grid(row=1, column=1, columnspan=4, sticky="w",
                                              pady=(px(6), 0))

    def _access_badge(self, parent, entry):
        px = self.px
        access = entry.get("access", vaultlib.DEFAULT_ACCESS)
        info = vaultlib.ACCESS[access]
        color = ACCESS_COLORS[access]
        badge = tk.Frame(parent, bg=ROW_BG, cursor="hand2", takefocus=True,
                         highlightthickness=1, highlightbackground=ROW_BG,
                         highlightcolor=ACCENT)
        bot = icons.photo("bot", px(14), color, ROW_BG)
        mark = icons.photo(info["icon"], px(14), color, ROW_BG)
        self.images.extend([bot, mark])
        parts = [tk.Label(badge, image=bot, bg=ROW_BG),
                 tk.Label(badge, image=mark, bg=ROW_BG),
                 tk.Label(badge, text=info["short"], bg=ROW_BG, fg=color, font=(U.UI_FONT, 9))]
        for i, part in enumerate(parts):
            part.pack(side="left", padx=(0 if i == 0 else px(4), 0), pady=px(3))
        open_menu = lambda e=None: self._access_menu(badge, entry)
        for w in [badge] + parts:
            w.bind("<Button-1>", open_menu)
            w.bind("<Enter>", lambda e: self.ui._show_tooltip(
                e, f"Claude Code: {info['label'].lower()}. Click to change."))
            w.bind("<Leave>", lambda e: self.ui._hide_tooltip())
        badge.bind("<Return>", open_menu)
        badge.bind("<space>", open_menu)
        return badge

    def _access_menu(self, widget, entry):
        self.ui._hide_tooltip()
        menu = tk.Menu(widget, tearoff=False, bg="#2b2d31", fg=TEXT, activebackground=CHIP_ON_BG,
                       activeforeground="#ffffff", font=(U.UI_FONT, 10), borderwidth=0)
        current = tk.StringVar(value=entry.get("access", vaultlib.DEFAULT_ACCESS))
        menu._var = current  # keep the variable alive while the menu is up
        for key, info in vaultlib.ACCESS.items():
            menu.add_radiobutton(label=info["label"], value=key, variable=current,
                                 command=lambda k=key: self._set_access(entry, k))
        menu.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())

    def _set_access(self, entry, access):
        self.vault.set_access(entry["id"], access)
        self._say(f"Claude Code access for {entry['name']}: "
                  f"{vaultlib.ACCESS[access]['label'].lower()}.")

    def _icon_button(self, parent, name, tip, command, hover=TEXT):
        px = self.px
        normal = icons.photo(name, px(16), U.MUTED, ROW_BG)
        hot = icons.photo(name, px(16), hover, ROW_BG)
        self.images.extend([normal, hot])
        button = tk.Label(parent, image=normal, bg=ROW_BG, cursor="hand2", takefocus=True,
                          padx=px(6), pady=px(6), highlightthickness=1,
                          highlightbackground=ROW_BG, highlightcolor=ACCENT)
        button.pack(side="left")
        button.bind("<Enter>", lambda e: (button.configure(image=hot),
                                          self.ui._show_tooltip(e, tip)))
        button.bind("<Leave>", lambda e: (button.configure(image=normal), self.ui._hide_tooltip()))
        button.bind("<Button-1>", lambda e: command())
        button.bind("<Return>", lambda e: command())
        button.bind("<space>", lambda e: command())
        return button

    # ------------------------------------------------------------- actions

    @staticmethod
    def _primary_label(entry):
        kind = vaultlib.TYPES[entry["type"]]
        return next(label for key, label, *_ in kind["fields"] if key == kind["primary"])

    def _toggle_reveal(self, entry):
        if entry["id"] in self.revealed:
            self.revealed.discard(entry["id"])
        else:
            self.revealed.add(entry["id"])
            self.ui.root.after(REVEAL_MS, lambda: self._auto_hide(entry["id"]))
        self.refresh()

    def _auto_hide(self, entry_id):
        if entry_id in self.revealed:
            self.revealed.discard(entry_id)
            self.refresh()

    def _copy_value(self, entry):
        kind = vaultlib.TYPES[entry["type"]]
        value = entry["fields"].get(kind["primary"], "")
        self._copy(value, f"Copied the {self._primary_label(entry).lower()} of {entry['name']}. "
                          "The clipboard clears in 30 seconds.")

    def _copy(self, text, message, clear=True):
        root = self.ui.root
        root.clipboard_clear()
        root.clipboard_append(text)
        self._say(message)
        if clear:
            def wipe():
                try:
                    if root.clipboard_get() == text:
                        root.clipboard_clear()
                        root.clipboard_append("")
                        self._say("Cleared the clipboard.")
                except tk.TclError:
                    pass
            root.after(CLIPBOARD_CLEAR_MS, wipe)

    def _say(self, message):
        self.status.configure(text=message)
        if self._status_job:
            self.ui.root.after_cancel(self._status_job)
        self._status_job = self.ui.root.after(8000, lambda: self.status.configure(text=""))

    def _delete(self, entry):
        users = self.sm.secret_users().get(entry["id"], [])
        detail = (f"\n\n{', '.join(users)} use{'s' if len(users) == 1 else ''} it and won't "
                  "start without it." if users else "")
        if messagebox.askyesno("Delete secret", f"Delete '{entry['name']}' from the vault?"
                               f"{detail}\n\nThis can't be undone.", parent=self.ui.root):
            self.revealed.discard(entry["id"])
            self.vault.delete(entry["id"])
            self._say(f"Deleted {entry['name']}.")


class SecretDialog(U.ModalDialog):
    """Add or edit a secret: its type, name, scope, values and how far Claude may go."""

    def __init__(self, ui, page, entry=None):
        super().__init__(ui, "Edit secret" if entry else "Add secret")
        self.page = page
        self.vault = ui.service_manager.vault
        self.entry = entry
        self.images = []
        default_scope = (page.scope_filter if page.scope_filter not in ("all",) else
                         vaultlib.GENERAL)
        self.kind = tk.StringVar(value=entry["type"] if entry else "api_key")
        self.name = tk.StringVar(value=entry["name"] if entry else "")
        self.note = tk.StringVar(value=entry.get("note", "") if entry else "")
        self.access = tk.StringVar(value=entry.get("access", vaultlib.DEFAULT_ACCESS)
                                   if entry else vaultlib.DEFAULT_ACCESS)
        self.values = dict(entry["fields"]) if entry else {}
        self.scope_ids = [vaultlib.GENERAL] + [a["id"] for a in ui.service_manager.apps]
        labels = ["General (every project)"] + [a.get("name", a["id"])
                                                for a in ui.service_manager.apps]
        current = entry["scope"] if entry else default_scope
        if current not in self.scope_ids:
            self.scope_ids.append(current)
            labels.append(f"{current} (removed project)")
        self.scope_labels = labels
        self.scope = tk.StringVar(value=labels[self.scope_ids.index(current)])
        self.field_widgets = {}
        self._build()
        self.present()

    def _build(self):
        p = self._p
        body = ttk.Frame(self, padding=(p(22), p(18)))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, minsize=p(118))
        body.columnconfigure(1, weight=1)
        r = 0

        ttk.Label(body, text="Type", style="Section.TLabel").grid(row=r, column=0, sticky="nw",
                                                                  padx=(0, p(14)), pady=p(4))
        types = ttk.Frame(body)
        types.grid(row=r, column=1, sticky="w")
        self.type_tiles = {}
        for key, info in vaultlib.TYPES.items():
            self.type_tiles[key] = self._type_tile(types, key, info)
        r += 1

        ttk.Label(body, text="Name", style="Section.TLabel").grid(row=r, column=0, sticky="w",
                                                                  padx=(0, p(14)), pady=(p(14), p(2)))
        ttk.Entry(body, textvariable=self.name, width=44).grid(row=r, column=1, sticky="ew",
                                                               pady=(p(14), p(2)))
        r += 1
        self.token_hint = ttk.Label(body, text="", style="FaintMono.TLabel")
        self.token_hint.grid(row=r, column=1, sticky="w")
        self.name.trace_add("write", lambda *_: self._update_hint())
        self._update_hint()
        r += 1

        ttk.Label(body, text="For", style="Section.TLabel").grid(row=r, column=0, sticky="w",
                                                                 padx=(0, p(14)), pady=(p(10), p(2)))
        ttk.Combobox(body, textvariable=self.scope, values=self.scope_labels, state="readonly",
                     width=42).grid(row=r, column=1, sticky="w", pady=(p(10), p(2)))
        r += 1
        ttk.Label(body, text="A project's own secrets win over general ones with the same name.",
                  style="Faint.TLabel").grid(row=r, column=1, sticky="w")
        r += 1

        self.fields_box = ttk.Frame(body)
        self.fields_box.grid(row=r, column=0, columnspan=2, sticky="ew", pady=(p(14), 0))
        self.fields_box.columnconfigure(0, minsize=p(118))
        self.fields_box.columnconfigure(1, weight=1)
        r += 1

        ttk.Label(body, text="Note", style="Subtitle.TLabel").grid(row=r, column=0, sticky="w",
                                                                  padx=(0, p(14)), pady=(p(10), 0))
        ttk.Entry(body, textvariable=self.note, width=44).grid(row=r, column=1, sticky="ew",
                                                               pady=(p(10), 0))
        r += 1

        ttk.Separator(body).grid(row=r, column=0, columnspan=2, sticky="ew", pady=p(16))
        r += 1
        ttk.Label(body, text="Claude Code", style="Section.TLabel").grid(row=r, column=0,
                                                                         sticky="nw", padx=(0, p(14)))
        access_box = ttk.Frame(body)
        access_box.grid(row=r, column=1, sticky="w")
        for key, info in vaultlib.ACCESS.items():
            line = ttk.Frame(access_box)
            line.pack(anchor="w", pady=(0, p(6)))
            ttk.Radiobutton(line, text=info["label"], value=key,
                            variable=self.access).pack(anchor="w")
            ttk.Label(line, text=info["help"], style="Faint.TLabel", wraplength=p(380),
                      justify="left").pack(anchor="w", padx=(p(28), 0))
        r += 1

        buttons = ttk.Frame(body)
        buttons.grid(row=r, column=0, columnspan=2, sticky="e", pady=(p(14), 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right",
                                                                      padx=(p(8), 0))
        ttk.Button(buttons, text="Save secret" if not self.entry else "Save changes",
                   style="Accent.TButton", command=self._save).pack(side="right")
        self.bind("<Control-Return>", lambda e: self._save())

        self._select_type(self.kind.get(), initial=True)

    # ------------------------------------------------------------- type tiles

    def _type_tile(self, parent, key, info):
        p = self._p
        tile = tk.Frame(parent, bg=ROW_BG, cursor="hand2", highlightthickness=1,
                        highlightbackground=CHIP_LINE, takefocus=True, highlightcolor=ACCENT)
        tile.pack(side="left", padx=(0, p(8)))
        icon = tk.Label(tile, bg=ROW_BG)
        icon.pack(padx=p(16), pady=(p(10), p(4)))
        label = tk.Label(tile, text=info["label"], bg=ROW_BG, fg=U.MUTED, font=(U.UI_FONT, 9))
        label.pack(padx=p(10), pady=(0, p(8)))
        pick = lambda e=None, k=key: self._select_type(k)
        for w in (tile, icon, label):
            w.bind("<Button-1>", pick)
        tile.bind("<Return>", pick)
        tile.bind("<space>", pick)
        return {"frame": tile, "icon": icon, "label": label, "name": info["icon"]}

    def _select_type(self, key, initial=False):
        if not initial:
            self._collect_values()
        self.kind.set(key)
        p = self._p
        self.images = [i for i in self.images if getattr(i, "_keep", False)]
        for k, t in self.type_tiles.items():
            on = k == key
            bg = CHIP_ON_BG if on else ROW_BG
            img = icons.photo(t["name"], p(20), ACCENT if on else U.MUTED, bg)
            self.images.append(img)
            for w in (t["frame"], t["icon"], t["label"]):
                w.configure(bg=bg)
            t["frame"].configure(highlightbackground=ACCENT if on else CHIP_LINE)
            t["icon"].configure(image=img)
            t["label"].configure(fg=TEXT if on else U.MUTED)
        self._build_fields()

    def _update_hint(self):
        name = self.name.get().strip() or "name"
        self.token_hint.configure(text=f"Services use it as ${{vault:{name}}}")

    # ------------------------------------------------------------- fields

    def _build_fields(self):
        p = self._p
        for child in self.fields_box.winfo_children():
            child.destroy()
        self.field_widgets = {}
        kind = vaultlib.TYPES[self.kind.get()]
        for i, (key, label, secret, multiline) in enumerate(kind["fields"]):
            optional = key != kind["primary"]
            # The one field it can't do without is in bold; the rest are optional.
            ttk.Label(self.fields_box, text=label,
                      style="Section.TLabel" if not optional else "Subtitle.TLabel").grid(
                row=i * 2, column=0, sticky="nw", padx=(0, p(14)), pady=(p(8), 0))
            cell = ttk.Frame(self.fields_box)
            cell.grid(row=i * 2, column=1, sticky="ew", pady=(p(8), 0))
            cell.columnconfigure(0, weight=1)
            value = self.values.get(key, "")
            if multiline:
                text = tk.Text(cell, height=5 if secret else 3, width=52, wrap="char",
                               bg=U.LOG_BG, fg=U.LOG_FG, insertbackground=U.LOG_INSERT,
                               relief="flat", font=(U.MONO_FONT, 9), padx=p(8), pady=p(6),
                               highlightthickness=1, highlightbackground=CHIP_LINE,
                               highlightcolor=ACCENT)
                text.insert("1.0", value)
                text.grid(row=0, column=0, sticky="ew")
                self.field_widgets[key] = ("text", text)
                if self.kind.get() == "ssh_key":
                    ttk.Button(cell, text="Load from file", style="Small.TButton",
                               command=lambda t=text: self._load_file(t)).grid(
                        row=1, column=0, sticky="w", pady=(p(4), 0))
            else:
                var = tk.StringVar(value=value)
                entry = ttk.Entry(cell, textvariable=var, width=46, show="•" if secret else "")
                entry.grid(row=0, column=0, sticky="ew")
                self.field_widgets[key] = ("var", var)
                if secret:
                    self._reveal_toggle(cell, entry).grid(row=0, column=1, padx=(p(6), 0))

    def _reveal_toggle(self, parent, entry):
        p = self._p
        hidden = icons.photo("eye", p(16), U.MUTED, U.PAGE_BG)
        shown = icons.photo("eye-off", p(16), TEXT, U.PAGE_BG)
        for img in (hidden, shown):
            img._keep = True
        self.images.extend([hidden, shown])
        button = tk.Label(parent, image=hidden, bg=U.PAGE_BG, cursor="hand2", padx=p(4),
                          pady=p(4), takefocus=True)

        def toggle(_e=None):
            showing = entry.cget("show") == ""
            entry.configure(show="•" if showing else "")
            button.configure(image=hidden if showing else shown)
        button.bind("<Button-1>", toggle)
        button.bind("<Return>", toggle)
        return button

    def _load_file(self, text):
        path = filedialog.askopenfilename(parent=self, title="Choose a key file")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as file:
                content = file.read()
        except (OSError, UnicodeDecodeError) as e:
            messagebox.showerror("Load key", f"Couldn't read {path}:\n{e}", parent=self)
            return
        text.delete("1.0", "end")
        text.insert("1.0", content.strip() + "\n")

    def _collect_values(self):
        for key, (kind, widget) in self.field_widgets.items():
            self.values[key] = (widget.get("1.0", "end-1c") if kind == "text"
                                else widget.get())

    # ------------------------------------------------------------- saving

    def _save(self):
        self._collect_values()
        kind = vaultlib.TYPES[self.kind.get()]
        keys = {f[0] for f in kind["fields"]}
        entry = {"name": self.name.get(), "type": self.kind.get(),
                 "scope": self.scope_ids[self.scope_labels.index(self.scope.get())],
                 "fields": {k: v for k, v in self.values.items() if k in keys and v.strip()},
                 "note": self.note.get(), "access": self.access.get()}
        sm = self.ui.service_manager
        try:
            stored = self.vault.put(entry, self.entry["id"] if self.entry else None,
                                    sm.app_id_list)
        except vaultlib.VaultError as e:
            messagebox.showerror("Secret", str(e), parent=self)
            return
        self.destroy()
        self.page._say(f"Saved {stored['name']}. Use it as {vaultlib.Vault.token_for(stored)}.")
