"""The splash shown while the window is being built.

It reports real progress, in the app's own vocabulary: one lamp per start-up step, amber
while that step runs and green once it's done. The steps run on the main thread (Tk has to
be built there), so the splash is repainted between them rather than animated by a timer."""

import time
import tkinter as tk

import update

BG = "#1b1b1c"
LINE = "#2e3034"
LAMP_OFF = "#44474d"
LAMP_BUSY = "#e0a43a"
LAMP_DONE = "#46c37b"
TITLE_FONT = ("Segoe UI Variable Display Semib", 15)
TEXT_FONT = ("Segoe UI Variable Text", 10)
SMALL_FONT = ("Segoe UI Variable Small", 9)
MIN_VISIBLE = 0.7  # seconds: long enough to read, never a flash


class Splash:
    def __init__(self, root, scale, steps):
        """`steps` is how many times step() will be called."""
        self.root = root
        self.started = time.time()
        self.done_steps = -1
        px = lambda n: int(round(n * scale))

        win = tk.Toplevel(root)
        self.win = win
        win.overrideredirect(True)
        win.configure(bg=LINE)
        win.attributes("-topmost", True)
        width, height = px(400), px(170)
        x = (win.winfo_screenwidth() - width) // 2
        y = (win.winfo_screenheight() - height) // 2 - px(40)
        win.geometry(f"{width}x{height}+{x}+{y}")

        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True, padx=1, pady=1)
        inner = tk.Frame(body, bg=BG)
        inner.pack(fill="both", expand=True, padx=px(28), pady=px(24))

        strip = tk.Frame(inner, bg=BG)
        strip.pack(anchor="w")
        self.lamps = []
        for _ in range(steps):
            lamp = tk.Frame(strip, bg=LAMP_OFF, width=px(5), height=px(22))
            lamp.pack(side="left", padx=(0, px(5)))
            self.lamps.append(lamp)

        tk.Label(inner, text="OnCodes Dev Service Manager", bg=BG, fg="#ffffff",
                 font=TITLE_FONT).pack(anchor="w", pady=(px(16), 0))
        self.status = tk.Label(inner, text="", bg=BG, fg="#8e9299", font=TEXT_FONT)
        self.status.pack(anchor="w", pady=(px(2), 0))
        tk.Label(inner, text=f"Version {update.CURRENT_VERSION}", bg=BG, fg="#6b6f76",
                 font=SMALL_FONT).pack(anchor="e", side="bottom")
        win.update()

    def step(self, text):
        """The previous step is done; `text` is what's happening now."""
        self.done_steps += 1
        for i, lamp in enumerate(self.lamps):
            lamp.configure(bg=LAMP_DONE if i < self.done_steps else
                           LAMP_BUSY if i == self.done_steps else LAMP_OFF)
        self.status.configure(text=text)
        self.win.update()

    def finish(self, then):
        """Everything is up: light the last lamp, then hand over to the window."""
        for lamp in self.lamps:
            lamp.configure(bg=LAMP_DONE)
        self.status.configure(text="Ready")
        self.win.update()
        wait = max(0.15, MIN_VISIBLE - (time.time() - self.started))

        def close():
            self.win.destroy()
            then()
        self.root.after(int(wait * 1000), close)
