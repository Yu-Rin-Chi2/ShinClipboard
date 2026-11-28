"""The thumbnail that appears after a screenshot: click it to edit the shot.

Most shots are only pasted somewhere, so a capture no longer opens the editor by
itself. The picture is already on the clipboard when this shows; the card just
offers the editor for a few seconds and then goes away on its own.
"""

from __future__ import annotations

import tkinter as tk
from typing import Callable

from PIL import Image, ImageTk

from .platform_support import IS_MAC, UI_FONT_FAMILY

TOAST_MS = 6000  # how long the card stays when nobody points at it
THUMB_SIZE = (240, 150)
EDGE_MARGIN = 16
# Room for the Windows taskbar along the bottom of the primary screen. Tk
# answers in the same (possibly DPI-virtualised) units as the screen size.
TASKBAR_ROOM = 56


class CaptureToast:
    def __init__(
        self,
        root: tk.Misc,
        image: Image.Image,
        colors: dict[str, str],
        on_edit: Callable[[], None],
        on_close: Callable[["CaptureToast"], None] = lambda _toast: None,
        top_inset: int = 0,
    ):
        self.on_edit = on_edit
        self.on_close = on_close
        self._job: str | None = None
        self.closed = False

        window = tk.Toplevel(root)
        self.window = window
        window.withdraw()
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        border = colors["border"]
        window.configure(background=border)
        card = tk.Frame(window, background=colors["background"], cursor="hand2")
        card.pack(padx=1, pady=1)

        thumb = image.copy()
        thumb.thumbnail(THUMB_SIZE, Image.Resampling.LANCZOS)
        self._photo = ImageTk.PhotoImage(thumb, master=window)
        picture = tk.Label(card, image=self._photo, background=colors["background"], borderwidth=0)
        picture.pack(padx=10, pady=(10, 6))
        row = tk.Frame(card, background=colors["background"])
        row.pack(fill="x", padx=10, pady=(0, 10))
        title = tk.Label(
            row, text="クリップボードへコピーしました", background=colors["background"],
            foreground=colors["foreground"], font=(UI_FONT_FAMILY, 10, "bold"), anchor="w",
        )
        title.pack(side="top", fill="x")
        hint = tk.Label(
            row, text="クリックで編集", background=colors["background"],
            foreground=colors["accent"], font=(UI_FONT_FAMILY, 9), anchor="w",
        )
        hint.pack(side="left")
        close = tk.Label(
            row, text="✕", background=colors["background"], foreground=colors["muted"],
            font=(UI_FONT_FAMILY, 10), cursor="hand2", padx=4,
        )
        close.pack(side="right")
        close.bind("<Button-1>", lambda _event: self.close() or "break")
        for widget in (card, picture, row, title, hint):
            widget.bind("<Button-1>", lambda _event: self._edit())
        # Pointing at the card keeps it, so it never vanishes under the cursor.
        window.bind("<Enter>", lambda _event: self._stop_timer())
        window.bind("<Leave>", lambda _event: self._start_timer())

        window.update_idletasks()
        width, height = window.winfo_reqwidth(), window.winfo_reqheight()
        x = window.winfo_screenwidth() - width - EDGE_MARGIN
        if IS_MAC:  # macOS shows its own notifications top right, under the menu bar
            y = top_inset + EDGE_MARGIN
        else:
            y = window.winfo_screenheight() - height - TASKBAR_ROOM
        window.geometry(f"+{x}+{y}")
        window.deiconify()
        self._start_timer()

    def _start_timer(self) -> None:
        self._stop_timer()
        if not self.closed:
            self._job = self.window.after(TOAST_MS, self.close)

    def _stop_timer(self) -> None:
        if self._job is not None:
            try:
                self.window.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None

    def _edit(self) -> None:
        if self.closed:
            return
        self.close()
        self.on_edit()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._stop_timer()
        try:
            self.window.destroy()
        except tk.TclError:
            pass
        self._photo = None
        self.on_close(self)
