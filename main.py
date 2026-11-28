import sys

# `--mcp`: be Claude Code's MCP server (stdio) instead of opening the window, so the packaged
# .exe can be registered with Claude Code without a Python install. Checked before the GUI
# imports, which a server Claude starts for every session has no use for.
if __name__ == "__main__" and "--mcp" in sys.argv[1:]:
    import mcp_server
    mcp_server.main()
    sys.exit(0)

import ctypes
import threading
import tkinter as tk
import sv_ttk
from service import ServiceManager
from tray_manager import TrayManager, APP_NAME
from ui_manager import UIManager, apply_dark_titlebar
from update import check_for_updates
from control_api import ControlServer
import claude_setup
import config_manager
from splash import Splash


def enable_hidpi():
    """Opt into high-DPI rendering *before* the Tk root is created.

    Without this, Windows draws the window at 96 DPI and bitmap-stretches it up on displays
    scaled above 100% (125%, 150%, ...), which makes all text look blurry. Declaring the
    process DPI-aware lets Tk render natively at the real DPI. Returns the display scale
    factor (1.0 at 100%, 1.25 at 125%, ...) so the caller can size the window to match."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # PROCESS_SYSTEM_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # older fallback
        except Exception:
            return 1.0
    try:
        return ctypes.windll.user32.GetDpiForSystem() / 96.0
    except Exception:
        return 1.0


def set_taskbar_identity(app_id="OnCodes.DevServiceManager"):
    """Give the process its own taskbar identity.

    Without an explicit AppUserModelID, Windows groups a Tk app under the interpreter that
    launched it and shows *python.exe*'s icon on the taskbar, no matter what iconbitmap()
    sets. Frozen builds get their identity from the .exe, so this only matters when running
    from source — it's harmless either way."""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


if __name__ == "__main__":
    # Detect this display's scaling (dynamically — works on any machine/monitor, not a
    # hard-coded value) and render crisply instead of letting Windows blur-stretch us.
    scale = enable_hidpi()
    set_taskbar_identity()  # must happen before the first window is created

    root = tk.Tk()
    # Draw point-sized fonts at the correct physical size for this DPI.
    root.tk.call("tk", "scaling", scale * 96 / 72.0)

    # The window is built hidden, behind a splash that lights a lamp per step. Not when
    # starting straight to the tray, where nothing should appear at all.
    to_tray = config_manager.load_settings().get("start_minimized", False)
    splash = None
    if not to_tray:
        root.withdraw()
        splash = Splash(root, scale, steps=3)
        splash.step("Reading your projects")

    # Service manager first: it loads the config the window size comes from.
    service_manager = ServiceManager()
    window_cfg = service_manager.settings.get("window", {})

    root.title(APP_NAME)
    root.geometry(f"{int(window_cfg.get('width', 1120) * scale)}x{int(window_cfg.get('height', 680) * scale)}")
    root.minsize(int(880 * scale), int(560 * scale))

    # Apply the modern Sun Valley dark theme
    sv_ttk.set_theme("dark")
    root.configure(background="#1c1c1c")
    # sv_ttk recolours through a <<ThemeChanged>> handler that calls tk_setPalette, which
    # stamps an explicit foreground onto every label that exists at the time, silently
    # overriding each label style's colour (every muted label rendered white). ttk fires
    # that event again whenever a style is configured, i.e. after the UI is built. So let
    # run once now, before any widget exists, then drop it: the palette is set, and
    # nothing switches themes afterwards.
    root.tk.call("configure_colors")
    root.unbind_class(root.winfo_class(), "<<ThemeChanged>>")

    if splash:
        splash.step("Building the window")
    ui_manager = UIManager(root, service_manager, ui_scale=scale)
    tray_manager = TrayManager(root, service_manager, ui_manager)

    # Build the app rail + sidebar + content layout
    ui_manager.build()

    # Set up the tray functionality
    tray_manager.setup_tray()

    # Let Claude Code (via mcp_server.py) and smctl.py drive this instance instead of
    # starting their own copies of the servers.
    if splash:
        splash.step("Connecting Claude Code")
    api_cfg = service_manager.settings.get("control_api", {})
    if api_cfg.get("enabled", True):
        control = ControlServer(root, service_manager, ui_manager)
        port = control.start(int(api_cfg.get("port", 47615)))
        tray_manager.control_server = control
        ui_manager.home_log(f"Control API listening on 127.0.0.1:{port}." if port
                            else "Control API could not start (no free port).")

    # Darken the title bar once the window exists
    apply_dark_titlebar(root)
    if splash:
        def reveal():
            root.deiconify()
            apply_dark_titlebar(root)
            root.lift()
            root.focus_force()
        splash.finish(reveal)

    # Check for updates on startup (runs in the background; alerts on the main thread).
    # A failed check reports to the activity log rather than interrupting launch with a
    # dialog about GitHub being unreachable.
    if service_manager.settings.get("check_updates", True):
        check_for_updates(root, service_manager.settings, log=ui_manager.home_log,
                          on_update=ui_manager.show_update_dialog)

    # Keep the MCP server copy Claude Code runs in step with this build (only used when the
    # .exe is set to run as administrator; see claude_setup). A 38 MB copy, so off-thread.
    def refresh_mcp_copy():
        problem = claude_setup.refresh_mcp_copy(only_if_present=True)
        if problem:
            ui_manager.home_log(f"Claude Code: {problem}")
    threading.Thread(target=refresh_mcp_copy, daemon=True).start()

    # Straight to the tray, if that's what the settings page says. Deferred so the window
    # is fully mapped first — withdrawing a half-built window leaves it un-restorable.
    if service_manager.settings.get("start_minimized", False):
        root.after(300, tray_manager.minimize_to_tray)

    root.mainloop()
