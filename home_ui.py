"""Home: every project at a glance, and what's running right now.

The app marks a service's state with a small lamp everywhere else (sidebar, dashboards).
Home is the whole board: one panel per project with a lamp for each of its services, so the
state of everything reads in one look. Below it, the services that are up, with the one
action you'd want from here (stop it, or open it).

Imported lazily by ui_manager, which it builds on."""

import tkinter as tk
from tkinter import ttk

import update
import ui_manager as U

TEXT = "#e8e6e3"
PANEL_BG = "#232427"
PANEL_HOVER = "#282a2e"
PANEL_LINE = "#2e3034"


class HomePage:
    def __init__(self, ui, page):
        self.ui = ui
        self.sm = ui.service_manager
        self.px = ui._px
        self.struct_key = None    # what the panels were last built from
        self.running_key = None   # what the running list was last built from
        self.panels = {}          # app id -> {"summary": label, "lamps": {name: frame}}
        self.running_rows = {}    # name -> {"lamp", "detail"}
        self._build(page)

    # ------------------------------------------------------------- layout

    def _build(self, page):
        px = self.px
        scroll = self.ui._make_scroll_area(page)
        self.scroll = scroll
        box = tk.Frame(scroll, bg=U.PAGE_BG)
        box.pack(fill="both", expand=True, padx=px(28), pady=px(22))

        head = tk.Frame(box, bg=U.PAGE_BG)
        head.pack(fill="x")
        titles = tk.Frame(head, bg=U.PAGE_BG)
        titles.pack(side="left")
        tk.Label(titles, text="Home", bg=U.PAGE_BG, fg="#ffffff",
                 font=(U.DISPLAY_FONT, 20)).pack(anchor="w")
        self.summary = tk.Label(titles, text="", bg=U.PAGE_BG, fg=U.MUTED, font=(U.UI_FONT, 10))
        self.summary.pack(anchor="w", pady=(px(2), 0))
        ttk.Button(head, text="Add project", compound="left", image=self.ui._icon("plus", 14),
                   command=self.ui.add_app_dialog).pack(side="right", anchor="s")
        tk.Frame(box, height=px(2), bg=U.APP_ACCENT).pack(fill="x", pady=(px(12), px(18)))

        self.board = tk.Frame(box, bg=U.PAGE_BG)
        self.board.pack(fill="x")
        self.board.columnconfigure(0, weight=1, uniform="panel")
        self.board.columnconfigure(1, weight=1, uniform="panel")

        running_head = tk.Frame(box, bg=U.PAGE_BG)
        running_head.pack(fill="x", pady=(px(22), px(8)))
        tk.Label(running_head, image=self.ui._icon("activity", 15, U.MUTED),
                 bg=U.PAGE_BG).pack(side="left", padx=(0, px(8)))
        tk.Label(running_head, text="Running now", bg=U.PAGE_BG, fg=TEXT,
                 font=(U.UI_STRONG_FONT, 11)).pack(side="left")
        self.running_box = tk.Frame(box, bg=PANEL_LINE)
        self.running_box.pack(fill="x")

        foot = tk.Frame(box, bg=U.PAGE_BG)
        foot.pack(fill="x", pady=(px(18), 0))
        self.vault_link = self._link(foot, "vault", "", self.ui.show_vault)
        self.vault_link.pack(side="left")
        tk.Label(foot, text=f"Version {update.CURRENT_VERSION}", bg=U.PAGE_BG, fg=U.FAINT,
                 font=(U.SMALL_FONT, 9)).pack(side="right")

    def _link(self, parent, icon, text, command):
        """A quiet icon-and-text link."""
        px = self.px
        box = tk.Frame(parent, bg=U.PAGE_BG, cursor="hand2", takefocus=True,
                       highlightthickness=1, highlightbackground=U.PAGE_BG,
                       highlightcolor=U.APP_ACCENT)
        image = tk.Label(box, image=self.ui._icon(icon, 14, U.MUTED), bg=U.PAGE_BG)
        image.pack(side="left", padx=(0, px(6)))
        label = tk.Label(box, text=text, bg=U.PAGE_BG, fg=U.MUTED, font=(U.UI_FONT, 10))
        label.pack(side="left")
        box.text = label
        for w in (box, image, label):
            w.bind("<Button-1>", lambda e: command())
            w.bind("<Enter>", lambda e: label.configure(fg="#ffffff"))
            w.bind("<Leave>", lambda e: label.configure(fg=U.MUTED))
        box.bind("<Return>", lambda e: command())
        return box

    # ------------------------------------------------------------- refresh

    def _board_services(self, app_id):
        """The services a project's lamps stand for: everything with a run state."""
        sm = self.sm
        return [n for n in sm.services_for_app(app_id)
                if not sm.is_logview(n) and not sm.is_task(n)]

    def refresh(self):
        """Bring the page up to date. Cheap when nothing changed: widgets are rebuilt only
        when the projects or the set of running services do."""
        sm, ui = self.sm, self.ui
        key = tuple((a["id"], a.get("name"), a.get("color"), bool(a.get("temporary")),
                     tuple(self._board_services(a["id"]))) for a in sm.apps)
        rebuilt = key != self.struct_key
        if rebuilt:
            self.struct_key = key
            self._build_panels()

        for app_id, panel in self.panels.items():
            running, total, crashed = ui.running_counts(app_id)
            if not total:
                text, color = "No services yet", U.FAINT
            else:
                text = f"{running} of {total} running"
                color = U.MUTED
                if crashed:
                    text, color = text + f", {crashed} crashed", U.FAULT_COLOR
            U.set_if_changed(panel["summary"], text=text, fg=color)
            for name, lamp in panel["lamps"].items():
                U.set_if_changed(lamp, bg=ui._lamp_for(name) or U.LAMP_OFF)

        running, total, crashed = ui.running_counts()
        count = len(sm.apps)
        text = (f"{running} of {total} services running across {count} "
                f"project{'s' if count != 1 else ''}")
        if crashed:
            text += f", {crashed} crashed"
        U.set_if_changed(self.summary, text=text)

        up = [n for n in sm.services if not sm.is_logview(n)
              and (ui._is_running(n) or ui._busy(n))]
        if tuple(up) != self.running_key:
            self.running_key = tuple(up)
            self._build_running(up)
            rebuilt = True
        for name, row in self.running_rows.items():
            label, color = ui._state(name)
            U.set_if_changed(row["lamp"], bg=ui._lamp_for(name) or U.LAMP_OFF)
            U.set_if_changed(row["state"], text=label, fg=color or U.MUTED)
            U.set_if_changed(row["detail"], text=ui._detail(name))

        secrets = len(sm.vault.entries)
        U.set_if_changed(self.vault_link.text, text=(
            f"{secrets} secret{'s' if secrets != 1 else ''} in the vault" if secrets
            else "The vault is empty"))
        if rebuilt:
            ui._bind_wheel_recursive(self.scroll)

    def update_lamps(self, names):
        """Just the lamps of these services (the breathing of ones in progress)."""
        for name in names:
            color = self.ui._lamp_for(name) or U.LAMP_OFF
            for panel in self.panels.values():
                lamp = panel["lamps"].get(name)
                if lamp is not None:
                    U.set_if_changed(lamp, bg=color)
            row = self.running_rows.get(name)
            if row is not None:
                U.set_if_changed(row["lamp"], bg=color)

    # ------------------------------------------------------------- the board

    def _build_panels(self):
        for child in self.board.winfo_children():
            child.destroy()
        self.panels = {}
        px = self.px
        for i, app in enumerate(self.sm.apps):
            self._panel(app).grid(row=i // 2, column=i % 2, sticky="nsew",
                                  padx=(0, px(8)) if i % 2 == 0 else (px(8), 0),
                                  pady=(0, px(16)))

    def _panel(self, app):
        px, ui = self.px, self.ui
        app_id = app["id"]
        outer = tk.Frame(self.board, bg=PANEL_LINE)
        inner = tk.Frame(outer, bg=PANEL_BG, cursor="hand2")
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        tk.Frame(inner, bg=app.get("color", "#4c9aff"), width=px(3)).pack(side="left", fill="y")
        body = tk.Frame(inner, bg=PANEL_BG)
        body.pack(side="left", fill="both", expand=True, padx=px(16), pady=px(14))

        top = tk.Frame(body, bg=PANEL_BG)
        top.pack(fill="x")
        name = app.get("name", app_id) + ("  (temporary)" if app.get("temporary") else "")
        title = tk.Label(top, text=name, bg=PANEL_BG, fg="#ffffff", font=(U.DISPLAY_FONT, 13),
                         anchor="w")
        title.pack(side="left")
        summary = tk.Label(body, text="", bg=PANEL_BG, fg=U.MUTED, font=(U.UI_FONT, 10),
                           anchor="w")
        summary.pack(fill="x", pady=(px(1), px(12)))

        # The lamp strip: one per service, in sidebar order.
        strip = tk.Frame(body, bg=PANEL_BG)
        strip.pack(fill="x")
        lamps = {}
        for service in self._board_services(app_id):
            lamp = tk.Frame(strip, bg=U.LAMP_OFF, width=px(5), height=px(22), cursor="hand2")
            lamp.pack(side="left", padx=(0, px(5)))
            lamp.bind("<Enter>", lambda e, n=service: ui._show_tooltip(
                e, f"{n}: {ui._state(n)[0].lower()}"))
            lamp.bind("<Leave>", lambda e: ui._hide_tooltip())
            lamp.bind("<Button-1>", lambda e, n=service: self.open_service(n, app_id))
            lamps[service] = lamp
        if not lamps:
            tk.Label(strip, text="Open it to add its first service.", bg=PANEL_BG, fg=U.FAINT,
                     font=(U.UI_FONT, 9)).pack(side="left")

        actions = tk.Frame(body, bg=PANEL_BG)
        actions.pack(fill="x", pady=(px(14), 0))
        if lamps:
            ttk.Button(actions, text="Start all", style="Small.TButton", compound="left",
                       image=ui._icon("play", 12, TEXT),
                       command=lambda: ui.start_all(app_id)).pack(side="left", padx=(0, px(6)))
            ttk.Button(actions, text="Stop all", style="Small.TButton", compound="left",
                       image=ui._icon("square", 11, TEXT),
                       command=lambda: ui.stop_all(app_id)).pack(side="left")
        open_label = tk.Label(actions, text="Open dashboard", bg=PANEL_BG, fg=U.MUTED,
                              font=(U.UI_FONT, 9), cursor="hand2")
        open_label.pack(side="right")

        surfaces = [inner, body, top, title, summary, strip, actions, open_label]

        def hover(on):
            for w in surfaces:
                w.configure(bg=PANEL_HOVER if on else PANEL_BG)
            open_label.configure(fg="#ffffff" if on else U.MUTED)
        for w in surfaces:
            w.bind("<Button-1>", lambda e: ui.switch_app(app_id))
            w.bind("<Enter>", lambda e: hover(True))
            w.bind("<Leave>", lambda e: hover(False))
        self.panels[app_id] = {"summary": summary, "lamps": lamps}
        return outer

    def open_service(self, name, app_id=None):
        ui = self.ui
        ui._hide_tooltip()
        owners = self.sm.apps_of(name)
        if app_id not in owners:
            app_id = owners[0] if owners else None
        if app_id:
            ui.switch_app(app_id)
            ui.show_page(name)

    # ------------------------------------------------------------- running now

    def _build_running(self, names):
        px, ui, sm = self.px, self.ui, self.sm
        for child in self.running_box.winfo_children():
            child.destroy()
        self.running_rows = {}
        if not names:
            tk.Label(self.running_box, bg=PANEL_BG, fg=U.MUTED, font=(U.UI_FONT, 10),
                     anchor="w", padx=px(16), pady=px(14), justify="left",
                     text="Nothing is running. Start a project above, or open one to start "
                          "a single service.").pack(fill="x", padx=1, pady=1)
            return
        for i, name in enumerate(names):
            row = tk.Frame(self.running_box, bg=PANEL_BG, padx=px(14), pady=px(8))
            row.pack(fill="x", padx=1, pady=(1 if i == 0 else 0, 1))
            row.columnconfigure(1, minsize=px(220))
            row.columnconfigure(2, minsize=px(170))
            row.columnconfigure(3, minsize=px(110))
            row.columnconfigure(4, weight=1)

            lamp = tk.Frame(row, bg=U.LAMP_OFF, width=px(3), height=px(16))
            lamp.grid(row=0, column=0, padx=(0, px(12)))
            title = tk.Label(row, text=name, bg=PANEL_BG, fg=TEXT, font=(U.UI_STRONG_FONT, 10),
                             anchor="w", cursor="hand2")
            title.grid(row=0, column=1, sticky="w")
            title.bind("<Button-1>", lambda e, n=name: self.open_service(n))
            title.bind("<Enter>", lambda e, t=title: t.configure(fg="#ffffff"))
            title.bind("<Leave>", lambda e, t=title: t.configure(fg=TEXT))

            owners = [sm.app_by_id[a].get("name", a) for a in sm.apps_of(name)]
            tk.Label(row, text=" and ".join(owners), bg=PANEL_BG, fg=U.MUTED,
                     font=(U.UI_FONT, 9), anchor="w").grid(row=0, column=2, sticky="w")
            state = tk.Label(row, text="", bg=PANEL_BG, fg=U.MUTED, font=(U.UI_STRONG_FONT, 9),
                             anchor="w")
            state.grid(row=0, column=3, sticky="w")
            detail = tk.Label(row, text="", bg=PANEL_BG, fg=U.FAINT, font=(U.MONO_FONT, 9),
                              anchor="w")
            detail.grid(row=0, column=4, sticky="w")
            port = sm.services[name].get("port")
            if port:
                tk.Label(row, text=f"port {port}", bg=PANEL_BG, fg=U.FAINT,
                         font=(U.MONO_FONT, 9)).grid(row=0, column=5, padx=(0, px(14)))
            if sm.is_task(name):
                stop = lambda n=name: sm.stop_task(n, ui.append_output)
            else:
                stop = lambda n=name: ui._do_stop(n)
            ttk.Button(row, text="Cancel" if sm.is_task(name) else "Stop", style="Small.TButton",
                       width=7, command=stop).grid(row=0, column=6)
            self.running_rows[name] = {"lamp": lamp, "state": state, "detail": detail}
