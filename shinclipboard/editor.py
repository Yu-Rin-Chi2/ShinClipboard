from __future__ import annotations

import math
import time
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, ttk

from PIL import Image, ImageTk

from . import ocr
from .annotations import (
    PALETTE,
    RASTER_KINDS,
    ROTATABLE_KINDS,
    AnnotationDocument,
    AnnotationHistory,
    Shape,
    badge_radius,
    effective_pixel_block,
    hit_test,
    outline_points,
    render,
    render_raster,
    resolve_font,
    rotate_point,
    text_line_height,
)
from .fonts import CATALOG
from .icons import ICON_SIZE, tool_icon
from .platform_support import IS_MAC, UI_FONT_FAMILY
from .theme import THEMES, is_dark


# Tool id -> (button label, tooltip-ish hint shown in the status bar).
TOOLS: tuple[tuple[str, str, str], ...] = (
    ("select", "選択", "図形をクリックして選び、ドラッグで移動、Deleteで削除します。楕円と矩形は上のつまみで回転できます"),
    ("arrow", "矢印", "ドラッグで矢印を引きます"),
    ("rect", "矩形", "ドラッグで四角を描きます。描いた直後の図形はドラッグで移動、矢印キーで微調整できます"),
    ("ellipse", "楕円", "ドラッグで楕円を描きます。描いた直後の図形はドラッグで移動、上の丸いつまみで回転できます（Shiftで15°刻み）"),
    ("freehand", "ペン", "ドラッグで自由に描いて塗れます。広く塗るときは太さを「極太」にしてください"),
    ("text", "文字", "クリックした位置に文字を入れます"),
    ("number", "番号", "クリックするたびに連番のバッジを置きます"),
    ("highlight", "マーカー", "ドラッグした範囲を半透明で塗ります"),
    ("blur", "ぼかし", "見た目をぼかします。確実に隠すには「矩形」＋「塗りつぶし」を使ってください"),
    ("pixelate", "モザイク", "モザイクを掛けます。確実に隠すには「矩形」＋「塗りつぶし」を使ってください"),
    ("crop", "切り抜き", "ドラッグした範囲だけを残します。Escで解除できます"),
)

DRAG_TOOLS = {"arrow", "rect", "ellipse", "highlight", "blur", "pixelate", "crop"}
CLICK_TOOLS = {"text", "number"}
# Which shapes each toolbar setting means something for, once drawn.
WIDTH_KINDS = {"arrow", "rect", "ellipse", "freehand", "highlight"}
FILLABLE_KINDS = {"rect", "ellipse"}
FONT_SIZE_KINDS = {"text", "number"}

# The toolbar offers a few steps instead of a number box: picking "太" is
# quicker than guessing a pixel width. Shapes still store plain numbers.
WIDTH_LEVELS = (("細", 2), ("中", 4), ("太", 8), ("極太", 16))
DEFAULT_WIDTH = 8  # 太: a thin line is easy to miss on a busy screenshot
FONT_SIZE_LEVELS = (("小", 16), ("中", 24), ("大", 36), ("特大", 56))
ROTATE_HANDLE_GAP = 26  # canvas pixels from the selection frame to the rotate knob
ROTATE_HANDLE_RADIUS = 6
ROTATE_SNAP = 15  # degrees per step while Shift is held
ROTATE_STICK = 3  # degrees within which a free turn sticks to upright or sideways


def nearest_level(value: int, levels: tuple[tuple[str, int], ...]) -> int:
    """The step closest to a stored value, so an old or odd size still lights a button."""
    return min((size for _label, size in levels), key=lambda size: abs(size - value))


MIN_ZOOM = 0.1
MAX_ZOOM = 8.0
EXPORT_DIR = "exports"
EXPORT_MAX_AGE = 24 * 60 * 60
TOOL_INK = {"light": "#1f2937", "dark": "#e5e7eb"}  # tool glyph colour per theme mode
SWATCH_SIZE = 20  # pixels per colour swatch, selection ring not included
TOOL_LABEL_SIZE = 9  # points, for the tool names under the toolbar icons
# The Text widget's own bindings speak Command on macOS, so the shortcuts
# offered next to them do too.
PRIMARY_KEY = "Cmd" if IS_MAC else "Ctrl"
TEXTBOX_HINT = f"{PRIMARY_KEY}+Enter: 確定   Esc: 取りやめ   Enter: 改行"
TEXTBOX_BORDER = 1  # borderwidth and highlightthickness of the inline text box
TEXTBOX_PADX = 2
DEFAULT_FONT_LABEL = "（標準）"  # the font menu's entry for "no family chosen"
FONT_MENU_POLL_MS = 500  # how often the menu looks for the background font scan to finish


class _Tooltip:
    """Small hover label for icon-only buttons."""

    def __init__(self, widget: tk.Misc, text: str, palette=lambda: THEMES["blue"], delay_ms: int = 450):
        self.widget = widget
        self.text = text
        self.palette = palette  # read when shown, so a theme switch needs no rebuild
        self.delay_ms = delay_ms
        self._job: str | None = None
        self._tip: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None) -> None:
        self._cancel()
        self._job = self.widget.after(self.delay_ms, self._show)

    def _show(self) -> None:
        self._job = None
        if self._tip is not None:
            return
        tip = tk.Toplevel(self.widget)
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        colors = self.palette()
        tk.Label(
            tip, text=self.text, background=colors["tooltip"], foreground=colors["foreground"],
            highlightthickness=1, highlightbackground=colors["border"], borderwidth=0,
            padx=8, pady=4, font=(UI_FONT_FAMILY, 9),
        ).pack()
        x = self.widget.winfo_rootx()
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        tip.geometry(f"+{x}+{y}")
        self._tip = tip

    def _cancel(self) -> None:
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None

    def _hide(self, _event=None) -> None:
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None


class ImageEditorWindow:
    """Monosnap-style annotation editor for one picture.

    The window keeps the untouched picture in `self.base` and every edit as a
    vector `Shape`, so annotations stay movable and the export is always redrawn
    at full resolution. The canvas shows a two-layer approximation: a bitmap that
    already has the crop and the pixel-rewriting effects baked in, and native
    canvas items for everything else. `annotations.render()` is the source of
    truth; the canvas is only a draft.
    """

    def __init__(self, app, base: Image.Image, title: str = "画像編集", from_screenshot: bool = False):
        self.app = app
        self.base = base.convert("RGBA")
        # A screenshot's editor is replaced by the next shot's; the others stay.
        self.from_screenshot = from_screenshot
        self.document = AnnotationDocument()
        self.history = AnnotationHistory()
        self.selected_id: str | None = None

        self.window = tk.Toplevel(app.root)
        self.window.title(f"ShinClipboard - {title}")
        # Wide enough for the option row (about 1095 px on Windows since 極太
        # joined it); macOS sets the same row wider still.
        self.window.geometry("1220x760" if IS_MAC else "1140x760")
        self.window.minsize(640, 480)
        self.window.protocol("WM_DELETE_WINDOW", self.close)

        self._colors = app._theme_colors()
        settings = app.config["settings"]
        self.tool_var = tk.StringVar(value="arrow")
        self.color_var = tk.StringVar(value=str(settings.get("annotation_color", PALETTE[0])))
        try:
            width = int(settings.get("annotation_stroke", DEFAULT_WIDTH))
        except (TypeError, ValueError):
            width = DEFAULT_WIDTH
        self.width_var = tk.StringVar(value=str(nearest_level(width, WIDTH_LEVELS)))
        self.font_size_var = tk.StringVar(value="24")
        self.font_var = tk.StringVar(value=font_label(str(settings.get("annotation_font", ""))))
        self.filled_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="ドラッグで矢印を引きます")

        self.zoom = 1.0
        self._photo: ImageTk.PhotoImage | None = None
        self._photo_key: tuple[int, int] | None = None
        self._raster_cache: Image.Image | None = None
        self._drag_start: tuple[float, float] | None = None
        self._draft: Shape | None = None
        # While True the next drag marks the area to read text from, not a shape.
        self._ocr_picking = False
        self._moving: Shape | None = None
        self._rotating: Shape | None = None  # the shape whose knob is being dragged
        self._move_needs_history = False

        self._offset = (0, 0)
        self._fitted = False
        self._layout_job: str | None = None
        self._text_box: tk.Text | None = None
        self._text_box_item: int | None = None
        self._text_box_origin: tuple[float, float] = (0.0, 0.0)
        self._text_box_shape_id: str | None = None  # set when re-editing an existing text
        self._text_box_size = 24  # what the box shows; the toolbar feeds it while it is open
        self._text_box_color = self.color_var.get()
        self._text_box_font = ""
        self._font_family = preview_font_family(self.window)
        self._tk_families: dict[str, str] = {}  # catalog family -> the name Tk draws it under, "" if none
        self._tk_fonts: dict[tuple[str, int], tkfont.Font] = {}  # by family and pixel size, for metrics
        self._font_menu_job: str | None = None
        self.font_size_var.trace_add("write", self._sync_text_box_style)
        self.color_var.trace_add("write", self._sync_text_box_style)
        self.font_var.trace_add("write", self._sync_text_box_style)
        # The toolbar also restyles the selected shape, not just the next one.
        self._showing_shape = False  # set while the toolbar is being filled from a shape
        self._style_edit: tuple[str, str] | None = None  # (shape id, property) of the last restyle
        self.width_var.trace_add("write", self._width_changed)
        self.filled_var.trace_add("write", self._filled_changed)
        self.font_size_var.trace_add("write", self._font_size_changed)

        self._build_toolbar()
        self._build_canvas()
        self._build_actions()
        self._bind_keys()
        self._watch_font_catalog()
        # The canvas reports 1x1 until the window manager has laid it out, so the
        # first fit has to wait for a real <Configure> rather than the idle loop.
        self.canvas.bind("<Configure>", self._on_canvas_configure)

    # ----- construction -----------------------------------------------------------

    def _build_toolbar(self) -> None:
        bar = ttk.Frame(self.window, padding=(12, 10, 12, 6))
        bar.pack(fill="x")
        tools = ttk.Frame(bar)
        tools.pack(side="left")
        self._icons: dict[str, ImageTk.PhotoImage] = {}  # Tk drops images nobody references
        self._tool_buttons: list[tk.Radiobutton | tk.Label] = []
        # Every tile names its tool under the icon: an icon alone left the pen
        # unnoticed, and the label makes the tile a larger target. All tiles
        # share the widest label's width so the row reads as one set.
        # Kept on self: Tk deletes a named font once its Python object is collected.
        self._tool_label_font = label_font = tkfont.Font(self.window, font=(UI_FONT_FAMILY, TOOL_LABEL_SIZE))
        tile_width = max(ICON_SIZE + 12, *(label_font.measure(label) + 12 for _name, label, _hint in TOOLS))
        for name, label, hint in TOOLS:
            # Flat tiles that light up under the pointer and stay tinted while
            # chosen, the way a Windows 11 toolbar marks its current tool.
            tile_options = dict(
                text=label, compound="top", font=label_font, width=tile_width,
                borderwidth=0, highlightthickness=0, padx=4, pady=4, cursor="hand2",
            )
            if IS_MAC:
                # Aqua draws a Radiobutton as a native bezel and ignores its
                # colours; a Label is painted exactly as asked.
                button = tk.Label(tools, **tile_options)
                button.bind("<Button-1>", lambda _event, value=name: self._choose_tool(value))
                button.bind("<Enter>", lambda _event, tile=button: self._hover_tool(tile, True))
                button.bind("<Leave>", lambda _event, tile=button: self._hover_tool(tile, False))
            else:
                button = tk.Radiobutton(
                    tools,
                    value=name,
                    variable=self.tool_var,
                    command=self._tool_changed,
                    indicatoron=False,
                    relief="flat",
                    overrelief="flat",
                    **tile_options,
                )
            button.pack(side="left", padx=1)
            self._tool_buttons.append(button)
            _Tooltip(button, f"{label}　{hint}", palette=lambda: self._colors)
        if IS_MAC:
            self.tool_var.trace_add("write", lambda *_: self._paint_tool_tiles())
        self._paint_tools()

        options = ttk.Frame(self.window, padding=(12, 0, 12, 8))
        options.pack(fill="x")
        ttk.Label(options, text="色").pack(side="left", padx=(0, 4))
        self.swatches = ttk.Frame(options)
        self.swatches.pack(side="left")
        for color in PALETTE:
            # A frame rather than a button: buttons are sized in characters and
            # macOS wraps them in a bezel big enough that eight of them take up
            # a third of the toolbar. A frame is sized in the pixels asked for.
            swatch = tk.Frame(
                self.swatches,
                background=color,
                width=SWATCH_SIZE,
                height=SWATCH_SIZE,
                highlightthickness=2,
                highlightbackground=color,
                borderwidth=0,
                cursor="hand2",
            )
            swatch.pack(side="left", padx=1)
            swatch.bind("<Button-1>", lambda _event, value=color: self._pick_color(value))
        ttk.Button(options, text="…", width=3, command=self._choose_color).pack(side="left", padx=(6, 0))
        ttk.Separator(options, orient="vertical").pack(side="left", fill="y", padx=12, pady=2)
        self._level_tiles: list[tuple[tk.Label, tk.StringVar, str]] = []
        ttk.Label(options, text="太さ").pack(side="left")
        self._level_buttons(options, self.width_var, WIDTH_LEVELS)
        ttk.Label(options, text="文字サイズ").pack(side="left")
        self._level_buttons(options, self.font_size_var, FONT_SIZE_LEVELS)
        ttk.Label(options, text="フォント").pack(side="left")
        # The list is filled when the menu opens: the catalog behind it is
        # scanned in the background and may still be on its way.
        self.font_combo = ttk.Combobox(
            options, textvariable=self.font_var, state="readonly", width=22, postcommand=self._fill_font_menu
        )
        self.font_combo.pack(side="left", padx=(4, 0))
        ttk.Separator(options, orient="vertical").pack(side="left", fill="y", padx=12, pady=2)
        self.font_combo.bind("<<ComboboxSelected>>", self._font_chosen)
        self._fill_font_menu()
        ttk.Checkbutton(options, text="塗りつぶし", variable=self.filled_var).pack(side="left")

        # What is drawn goes above, what is done to the picture goes here. One
        # row held both until macOS, where the same widgets are wide enough that
        # the buttons at the end fall off the window without any sign of it.
        view = ttk.Frame(self.window, padding=(12, 0, 12, 8))
        view.pack(fill="x")
        ttk.Button(view, text="取り消し", command=self.undo).pack(side="right")
        ttk.Button(view, text="やり直し", command=self.redo).pack(side="right", padx=6)
        ttk.Button(view, text="切り抜き解除", command=self.reset_crop).pack(side="right", padx=(0, 12))
        zoom = ttk.Frame(view)
        zoom.pack(side="left")
        ttk.Label(zoom, text="表示").pack(side="left", padx=(0, 4))
        ttk.Button(zoom, text="－", width=3, command=lambda: self.zoom_by(1 / 1.25)).pack(side="left")
        ttk.Button(zoom, text="＋", width=3, command=lambda: self.zoom_by(1.25)).pack(side="left", padx=2)
        ttk.Button(zoom, text="100%", width=5, command=lambda: self.set_zoom(1.0)).pack(side="left")
        ttk.Button(zoom, text="全体", width=5, command=self._zoom_to_fit).pack(side="left", padx=2)
        self._paint_swatches()
        self._paint_level_tiles()

    def _level_buttons(self, parent: tk.Misc, variable: tk.StringVar, levels: tuple[tuple[str, int], ...]) -> None:
        """A row of toggle tiles, one per step, bound to a numeric variable.

        Labels painted by hand, like the macOS tool tiles: Sun Valley's
        Toolbutton shows no difference between the chosen step and the others,
        and Aqua ignores a Radiobutton's colours.
        """
        group = ttk.Frame(parent)
        group.pack(side="left", padx=(4, 12))
        for label, size in levels:
            # Outlined like a button and the chosen one filled with the accent,
            # so the steps read as a set of buttons and not as more labels.
            tile = tk.Label(
                group, text=label, padx=10, pady=2, cursor="hand2", borderwidth=0, highlightthickness=1,
            )
            tile.pack(side="left")
            tile.bind("<Button-1>", lambda _event, value=str(size): variable.set(value))
            tile.bind("<Enter>", lambda _event, item=tile: self._paint_level_tile(item, hover=True))
            tile.bind("<Leave>", lambda _event, item=tile: self._paint_level_tile(item))
            self._level_tiles.append((tile, variable, str(size)))
        variable.trace_add("write", lambda *_: self._paint_level_tiles())

    def _paint_level_tile(self, tile: tk.Label, hover: bool = False) -> None:
        for item, variable, value in self._level_tiles:
            if item is tile:
                colors = self._colors
                if variable.get() == value:
                    tile.configure(
                        background=colors["accent"], foreground="#ffffff",
                        highlightbackground=colors["accent"], highlightcolor=colors["accent"],
                    )
                else:
                    tile.configure(
                        background=colors["tool_hover" if hover else "background"],
                        foreground=colors["foreground"],
                        highlightbackground=colors["swatch_ring"], highlightcolor=colors["swatch_ring"],
                    )
                return

    def _paint_level_tiles(self) -> None:
        for tile, _variable, _value in getattr(self, "_level_tiles", ()):
            self._paint_level_tile(tile)

    def _build_canvas(self) -> None:
        frame = ttk.Frame(self.window)
        frame.pack(fill="both", expand=True, padx=12)
        self.canvas = tk.Canvas(frame, background=self._colors["canvas"], highlightthickness=0, cursor="crosshair")
        vertical = ttk.Scrollbar(frame, orient="vertical", command=self.canvas.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_motion)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", self._on_double_click)
        self.canvas.bind("<Motion>", self._on_hover)
        self.canvas.bind("<Control-MouseWheel>", self._on_zoom_wheel)
        if IS_MAC:
            self.canvas.bind("<Command-MouseWheel>", self._on_zoom_wheel)
        self.canvas.bind("<MouseWheel>", lambda event: self.canvas.yview_scroll(-int(event.delta / 120), "units"))

    def _build_actions(self) -> None:
        bar = ttk.Frame(self.window, padding=(12, 10))
        bar.pack(fill="x")
        ttk.Button(bar, text="クリップボードへコピー", style="Accent.TButton", command=self.copy_to_clipboard).pack(side="left")
        ttk.Button(bar, text="名前を付けて保存", command=self.save_as).pack(side="left", padx=6)
        ttk.Button(bar, text="履歴へ保存", command=self.save_to_history).pack(side="left")
        if ocr.is_available():
            ocr_button = ttk.Button(bar, text="文字をコピー（OCR）", command=self.copy_text)
            ocr_button.pack(side="left", padx=(6, 0))
            _Tooltip(ocr_button, "押してから画像上をドラッグすると、その範囲の文字をテキストとしてクリップボードへコピーします。もう一度押すと画像全体を読みます", palette=lambda: self._colors)
        ttk.Label(bar, textvariable=self.status_var, style="Muted.TLabel").pack(side="right")

    def _bind_keys(self) -> None:
        self._bind_shortcut("z", lambda _: self.undo())
        self._bind_shortcut("y", lambda _: self.redo())
        self._bind_shortcut("Shift-Z", lambda _: self.redo())
        self._bind_shortcut("c", self._on_copy_key)
        self._bind_shortcut("s", lambda _: self.save_as())
        self.window.bind("<Delete>", lambda _: self.delete_selected())
        self.window.bind("<BackSpace>", lambda _: self.delete_selected())
        self.window.bind("<Escape>", self._on_escape)
        for key, (dx, dy) in {"Left": (-1, 0), "Right": (1, 0), "Up": (0, -1), "Down": (0, 1)}.items():
            self.window.bind(f"<{key}>", lambda _event, dx=dx, dy=dy: self.nudge(dx, dy))
            self.window.bind(f"<Shift-{key}>", lambda _event, dx=dx, dy=dy: self.nudge(dx * 10, dy * 10))
        self._bind_shortcut("Key-0", lambda _: self._zoom_to_fit())
        self._bind_shortcut("Key-1", lambda _: self.set_zoom(1.0))
        self._bind_shortcut("plus", lambda _: self.zoom_by(1.25))
        self._bind_shortcut("minus", lambda _: self.zoom_by(1 / 1.25))

    def _bind_shortcut(self, key: str, handler) -> None:
        """Bind Ctrl+key, and on macOS Cmd+key as well: Tk keeps the two apart there."""
        self.window.bind(f"<Control-{key}>", handler)
        if IS_MAC:
            self.window.bind(f"<Command-{key}>", handler)

    # ----- coordinate helpers -----------------------------------------------------

    def _origin(self) -> tuple[int, int]:
        """Top-left of the visible picture in source-image coordinates."""
        return (self.document.crop[0], self.document.crop[1]) if self.document.crop else (0, 0)

    def _to_image(self, x: float, y: float) -> tuple[float, float]:
        origin_x, origin_y = self._origin()
        offset_x, offset_y = self._offset
        return (
            (self.canvas.canvasx(x) - offset_x) / self.zoom + origin_x,
            (self.canvas.canvasy(y) - offset_y) / self.zoom + origin_y,
        )

    def _to_canvas(self, x: float, y: float) -> tuple[float, float]:
        origin_x, origin_y = self._origin()
        offset_x, offset_y = self._offset
        return ((x - origin_x) * self.zoom + offset_x, (y - origin_y) * self.zoom + offset_y)

    def _viewport(self) -> tuple[int, int]:
        return (max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height()))

    def _on_canvas_configure(self, event) -> None:
        if event.width < 20 or event.height < 20:
            return  # not laid out yet
        if not self._fitted:
            self._fitted = True
            self._zoom_to_fit()
            return
        # Re-centre after a resize, but only once the flurry of events settles.
        if self._layout_job is None:
            self._layout_job = self.window.after_idle(self._relayout)

    def _relayout(self) -> None:
        self._layout_job = None
        self.refresh()

    def _zoom_to_fit(self) -> str:
        width, height = self._viewport()
        picture = self._visible_size()
        self.set_zoom(min(1.0, (width - 8) / picture[0], (height - 8) / picture[1]))
        return "break"

    def set_zoom(self, zoom: float) -> None:
        self.zoom = max(MIN_ZOOM, min(MAX_ZOOM, zoom))
        self.refresh()
        self._set_status(f"表示倍率 {self.zoom * 100:.0f}%")

    def zoom_by(self, factor: float) -> str:
        self.set_zoom(self.zoom * factor)
        return "break"

    def _visible_size(self) -> tuple[int, int]:
        if self.document.crop:
            left, top, right, bottom = self.document.crop
            return (max(1, right - left), max(1, bottom - top))
        return self.base.size

    # ----- rendering --------------------------------------------------------------

    def refresh(self, rebuild_raster: bool = False) -> None:
        if rebuild_raster or self._raster_cache is None:
            self._raster_cache = render_raster(self.base, self.document)
            self._photo = None
        width = max(1, int(self._raster_cache.width * self.zoom))
        height = max(1, int(self._raster_cache.height * self.zoom))
        # Rescaling a large screenshot costs more than every canvas item put
        # together, so the backdrop is only rebuilt when the pixels or the zoom
        # actually changed; dragging a shape reuses it.
        if self._photo is None or self._photo_key != (width, height):
            preview = self._raster_cache
            if (width, height) != preview.size:
                preview = preview.resize((width, height), Image.Resampling.LANCZOS)
            self._photo = ImageTk.PhotoImage(preview, master=self.window)
            self._photo_key = (width, height)
        # A picture smaller than the viewport sits in the middle instead of
        # hugging the top-left corner; every canvas item is placed through
        # `_to_canvas`, which applies the same offset.
        view_width, view_height = self._viewport()
        self._offset = (max(0, (view_width - width) // 2), max(0, (view_height - height) // 2))
        # Not delete("all"): an open text box is an embedded window item that must survive.
        self.canvas.delete("backdrop", "shape", "handle", "draft")
        self.canvas.create_image(*self._offset, image=self._photo, anchor="nw", tags="backdrop")
        self.canvas.tag_lower("backdrop")
        self.canvas.configure(scrollregion=(0, 0, max(width, view_width), max(height, view_height)))
        for shape in self.document.shapes:
            if shape.id != self._text_box_shape_id:  # the box stands in for it while editing
                self._draw_shape(shape)
        self._paint_selection()
        if self._text_box is not None:
            self._sync_text_box_style()
            self.canvas.tag_raise("textbox")

    def _draw_shape(self, shape: Shape) -> None:
        if shape.kind in RASTER_KINDS:
            return  # already baked into the backdrop
        points = [self._to_canvas(x, y) for x, y in shape.points]
        width = max(1, int(shape.width * self.zoom))
        tags = ("shape", shape.id)
        if shape.is_rotated():
            # Canvas ovals and rectangles cannot turn; the same polygon the
            # export draws can.
            flat = [value for point in outline_points(shape) for value in self._to_canvas(*point)]
            self.canvas.create_polygon(
                *flat, outline=shape.color, width=width, fill=shape.color if shape.filled else "",
                joinstyle="round", tags=tags,
            )
        elif shape.kind == "arrow":
            self.canvas.create_line(
                *points[0], *points[-1], fill=shape.color, width=width, arrow="last",
                arrowshape=(width * 4, width * 5, width * 2), tags=tags,
            )
        elif shape.kind == "rect":
            self.canvas.create_rectangle(
                *points[0], *points[-1], outline=shape.color, width=width,
                fill=shape.color if shape.filled else "", tags=tags,
            )
        elif shape.kind == "ellipse":
            self.canvas.create_oval(
                *points[0], *points[-1], outline=shape.color, width=width,
                fill=shape.color if shape.filled else "", tags=tags,
            )
        elif shape.kind == "freehand":
            self._draw_stroke(points, shape.color, width, tags)
        elif shape.kind == "text":
            # One item per line: a canvas item spaces lines by Tk's line height,
            # which for CJK faces is far looser than the pitch PIL exports at.
            x, y = shape.points[0]
            pitch = text_line_height(shape.font_size, shape.font)
            for index, line in enumerate(shape.text.split("\n")):
                self.canvas.create_text(
                    *self._text_top(x, y + index * pitch, shape.font_size, shape.font), text=line,
                    fill=shape.color, anchor="nw", font=self._font(shape.font_size, shape.font), tags=tags,
                )
        elif shape.kind == "number":
            radius = badge_radius(shape) * self.zoom
            x, y = points[0]
            self.canvas.create_oval(
                x - radius, y - radius, x + radius, y + radius, fill=shape.color, outline="", tags=tags
            )
            self.canvas.create_text(
                x, y, text=str(shape.number), fill="#ffffff", font=self._font(shape.font_size), tags=tags
            )

    def _draw_stroke(self, points: list[tuple[float, float]], color: str, width: int, tags) -> None:
        """A pen stroke on the canvas, round-ended like `annotations._draw_freehand` exports it."""
        if not points:
            return
        if len(set(points)) == 1:
            # Tk draws nothing for a line that goes nowhere; a click is a dot.
            x, y = points[0]
            r = width / 2
            self.canvas.create_oval(x - r, y - r, x + r, y + r, fill=color, outline="", tags=tags)
            return
        flat = [value for point in points for value in point]
        # PIL joins the samples with straight segments, so the preview must not
        # smooth them or the stroke would shift when it is exported.
        self.canvas.create_line(
            *flat, fill=color, width=width, smooth=False, capstyle="round", joinstyle="round", tags=tags,
        )

    def _font(self, size: int, family: str = "") -> tuple[str, int]:
        """A canvas font measured in pixels, the unit PIL uses.

        Tk reads a positive size as points and scales it by the screen DPI, which
        makes canvas text noticeably larger than the exported text; a negative
        size means pixels and matches `annotations.resolve_font`.
        """
        return (self._tk_family(family), -self._pixels(size))

    def _tk_family(self, family: str) -> str:
        """The Tk family for a catalog family, or the default face when Tk does not know it."""
        if not family:
            return self._font_family
        name = self._tk_families.get(family)
        if name is None:
            face = CATALOG.face(family)
            name = tk_family_for(self.window, family, face.style if face else "")
            if face is not None:
                self._tk_families[family] = name  # a miss before the scan finished must not stick
        return name or self._font_family

    def _pixels(self, size: int) -> int:
        return max(1, int(round(size * self.zoom)))

    def _tk_font(self, pixels: int, family: str = "") -> tkfont.Font:
        """The canvas font as an object, for measuring. Cached: Tk keeps each one alive."""
        key = (family, pixels)
        font = self._tk_fonts.get(key)
        if font is None:
            font = self._tk_fonts[key] = tkfont.Font(self.window, font=(self._tk_family(family), -pixels))
        return font

    def _text_top(self, x: float, y: float, size: int, family: str = "") -> tuple[float, float]:
        """Where a canvas text item goes so its glyphs land where PIL draws them.

        PIL puts the ascender line at the requested point, whereas a canvas item's
        top is that of its line box, which CJK faces pad well above the ascender:
        drawn at the same point the preview sits visibly lower than the export.
        """
        pixels = self._pixels(size)
        pil_font = resolve_font(pixels, family)
        pil_ascent = pil_font.getmetrics()[0] if hasattr(pil_font, "getmetrics") else None
        tk_ascent = self._tk_font(pixels, family).metrics("ascent")
        canvas_x, canvas_y = self._to_canvas(x, y)
        return (canvas_x, canvas_y - (tk_ascent - pil_ascent if pil_ascent is not None else 0))

    def _paint_selection(self) -> None:
        self.canvas.delete("handle")
        if not self.selected_id:
            return
        shape = self.document.find(self.selected_id)
        if shape is None:
            self.selected_id = None
            return
        left, top, right, bottom = shape.bounds()
        pad = max(6.0, shape.width)
        if shape.kind not in ROTATABLE_KINDS:
            x0, y0 = self._to_canvas(left - pad, top - pad)
            x1, y1 = self._to_canvas(right + pad, bottom + pad)
            self.canvas.create_rectangle(x0, y0, x1, y1, outline="#0ea5e9", dash=(4, 3), width=2, tags="handle")
            return
        # The frame turns with the shape, and a knob above it turns the shape.
        frame = [self._to_canvas(*point) for point in outline_points(shape, pad=pad)]
        self.canvas.create_polygon(
            *[value for point in frame for value in point], outline="#0ea5e9", fill="", dash=(4, 3), width=2,
            tags="handle",
        )
        anchor, knob = self._rotate_handle(shape)
        self.canvas.create_line(*anchor, *knob, fill="#0ea5e9", width=2, tags="handle")
        r = ROTATE_HANDLE_RADIUS
        self.canvas.create_oval(
            knob[0] - r, knob[1] - r, knob[0] + r, knob[1] + r, fill="#ffffff", outline="#0ea5e9", width=2,
            tags="handle",
        )

    def _rotate_handle(self, shape: Shape) -> tuple[tuple[float, float], tuple[float, float]]:
        """Canvas points of the frame's top middle and of the rotate knob above it."""
        left, top, right, _bottom = shape.bounds()
        pad = max(6.0, shape.width)
        center = shape.center()
        anchor = self._to_canvas(*rotate_point((left + right) / 2, top - pad, center, shape.rotation))
        angle = math.radians(shape.rotation)
        # "Up" for the shape, turned with it: (0, -1) rotated clockwise.
        return anchor, (anchor[0] + ROTATE_HANDLE_GAP * math.sin(angle), anchor[1] - ROTATE_HANDLE_GAP * math.cos(angle))

    def _on_rotate_handle(self, event) -> Shape | None:
        """The selected shape when the press landed on its rotate knob."""
        shape = self.document.find(self.selected_id) if self.selected_id else None
        if shape is None or shape.kind not in ROTATABLE_KINDS:
            return None
        _anchor, knob = self._rotate_handle(shape)
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        return shape if math.hypot(x - knob[0], y - knob[1]) <= ROTATE_HANDLE_RADIUS + 4 else None

    def _rotate_to(self, event) -> None:
        shape = self._rotating
        if shape is None:
            return
        cx, cy = self._to_canvas(*shape.center())
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        if math.hypot(x - cx, y - cy) < 2:
            return  # straight on the centre the direction means nothing
        # The knob sits straight above the centre at 0°, so measure from "up".
        angle = math.degrees(math.atan2(x - cx, -(y - cy))) % 360
        if event.state & 0x0001:  # Shift
            angle = round(angle / ROTATE_SNAP) * ROTATE_SNAP
        else:
            nearest = round(angle / 90) * 90
            if abs(angle - nearest) <= ROTATE_STICK:
                angle = nearest
        shape.rotation = angle % 360
        self.refresh()
        self._set_status(f"回転 {shape.rotation:.0f}°")

    # ----- mouse ------------------------------------------------------------------

    def _on_press(self, event) -> None:
        if self._text_box is not None:
            # Clicking anywhere else finishes the text being typed.
            self._commit_text_box()
            if self.tool_var.get() == "text":
                return  # one click closes the box; the next one opens a new box
        self.window.focus_set()
        self._style_edit = None
        x, y = self._to_image(event.x, event.y)
        self._drag_start = (x, y)
        if self._ocr_picking:
            return
        # The knob works with any tool: a circle is usually turned right after
        # it is drawn, while the ellipse tool is still chosen.
        rotating = self._on_rotate_handle(event)
        if rotating is not None:
            self.history.push(self.document)
            self._rotating = rotating
            return
        tool = self.tool_var.get()
        if tool == "select":
            shape = hit_test(self.document, x, y, tolerance=self._hit_tolerance())
            self.selected_id = shape.id if shape else None
            self._start_move(shape)
            if shape is not None:
                self._show_shape_style(shape)
            self._paint_selection()
            return
        # The shape just drawn stays selected, and grabbing it moves it with
        # any tool: a box drawn a little off is put right without first going
        # to the select tool. Only the selected shape is grabbed, so drawing
        # over other shapes still draws. The pen never grabs: painting means
        # stroke after stroke over the same spot.
        grabbed = self._selected_under(x, y) if tool != "freehand" else None
        if grabbed is not None:
            self._start_move(grabbed)
            return
        if tool in CLICK_TOOLS:
            return
        self._draft = self._new_shape(tool, [(x, y), (x, y)])

    def _hit_tolerance(self) -> float:
        return max(6.0, 6.0 / max(self.zoom, 0.01))

    def _selected_under(self, x: float, y: float) -> Shape | None:
        """The selected shape, when the image point is on it."""
        shape = self.document.find(self.selected_id) if self.selected_id else None
        if shape is None:
            return None
        return shape if hit_test(AnnotationDocument([shape]), x, y, tolerance=self._hit_tolerance()) else None

    def _start_move(self, shape: Shape | None) -> None:
        self._moving = shape
        self._move_needs_history = shape is not None

    def _on_hover(self, event) -> None:
        """Show what a press would do: turn the knob, move the selection, or the tool."""
        if self._drag_start is not None or self._ocr_picking:
            return
        if self._on_rotate_handle(event) is not None:
            cursor = "exchange"
        elif self._selected_under(*self._to_image(event.x, event.y)) is not None:
            cursor = "fleur"
        else:
            cursor = self._tool_cursor()
        if str(self.canvas.cget("cursor")) != cursor:
            self.canvas.configure(cursor=cursor)

    def _tool_cursor(self) -> str:
        return "arrow" if self.tool_var.get() == "select" else "crosshair"

    def nudge(self, dx: int, dy: int) -> str | None:
        """Move the selected shape with the arrow keys; a run of presses is one undo step."""
        if self._text_box is not None or not self.selected_id:
            return None  # the arrows belong to the text being typed
        shape = self.document.find(self.selected_id)
        if shape is None:
            return None
        key = (shape.id, "nudge")
        if self._style_edit != key:
            self.history.push(self.document)
            self._style_edit = key
        self.document.replace(shape.moved(dx, dy))
        self.refresh(rebuild_raster=shape.kind in RASTER_KINDS)
        return "break"

    def _on_motion(self, event) -> None:
        if self._drag_start is None:
            return
        if self._rotating is not None:
            self._rotate_to(event)
            return
        x, y = self._to_image(event.x, event.y)
        if self._ocr_picking:
            self.canvas.delete("draft")
            self.canvas.create_rectangle(
                *self._to_canvas(*self._drag_start), *self._to_canvas(x, y),
                outline=self._colors["accent"], width=2, dash=(5, 3), tags="draft",
            )
            return
        if self._moving is not None:
            dx, dy = x - self._drag_start[0], y - self._drag_start[1]
            if not dx and not dy:
                return
            self._drag_start = (x, y)
            if self._move_needs_history:
                # Pushed on the first real step, so a plain click is no undo step.
                self.history.push(self.document)
                self._move_needs_history = False
            self.document.replace(self._moving.moved(dx, dy))
            self._moving = self.document.find(self._moving.id)
            self.refresh(rebuild_raster=self._moving is not None and self._moving.kind in RASTER_KINDS)
            return
        if self._draft is None:
            return
        if self._draft.kind == "freehand":
            self._draft.points.append((x, y))
        else:
            self._draft.points = [self._draft.points[0], (x, y)]
        self.canvas.delete("draft")
        self._draw_draft()

    def _on_release(self, event) -> None:
        tool = self.tool_var.get()
        start, self._drag_start = self._drag_start, None
        if self._rotating is not None:
            self._rotating = None
            self.refresh()
            return
        if self._moving is not None:
            self._moving = None
            self.refresh(rebuild_raster=True)
            return
        if start is None:
            return
        x, y = self._to_image(event.x, event.y)
        if self._ocr_picking:
            self.canvas.delete("draft")
            self._read_area(start, (x, y))
            return
        if tool in CLICK_TOOLS:
            self._place_click_shape(tool, x, y)
            return
        draft, self._draft = self._draft, None
        self.canvas.delete("draft")
        if draft is None:
            return
        left, top, right, bottom = draft.bounds()
        if right - left < 3 and bottom - top < 3 and tool != "freehand":  # a pen click leaves a dot
            self.refresh()
            return
        if tool == "crop":
            # Clamp here rather than at render time: `_origin()` places every
            # canvas item against this rectangle, so an out-of-bounds crop would
            # shift the preview away from the exported image.
            crop = (
                max(0, int(left)),
                max(0, int(top)),
                min(self.base.width, int(right)),
                min(self.base.height, int(bottom)),
            )
            if crop[2] - crop[0] < 2 or crop[3] - crop[1] < 2:
                self.refresh()
                return
            self.history.push(self.document)
            self.document.crop = crop
            self._zoom_to_fit()
            self._set_status(f"{crop[2] - crop[0]} × {crop[3] - crop[1]} で切り抜きました")
            return
        self.history.push(self.document)
        self.document.shapes.append(draft)
        # The new shape stays selected, so the toolbar can still adjust it -
        # a thicker arrow is usually wanted right after seeing the first one.
        # Not a pen stroke: a frame round every stroke gets in the way of
        # painting, and a width picked between strokes is meant for the next one.
        self.selected_id = None if draft.kind == "freehand" else draft.id
        self.refresh(rebuild_raster=draft.kind in RASTER_KINDS)

    def _draw_draft(self) -> None:
        if self._draft is None:
            return
        shape = self._draft
        points = [self._to_canvas(x, y) for x, y in shape.points]
        width = max(1, int(shape.width * self.zoom))
        if shape.kind == "freehand":
            self._draw_stroke(points, shape.color, width, "draft")
        elif shape.kind == "arrow":
            self.canvas.create_line(
                *points[0], *points[-1], fill=shape.color, width=width, arrow="last",
                arrowshape=(width * 4, width * 5, width * 2), tags="draft",
            )
        elif shape.kind in ("rect", "highlight", "blur", "pixelate", "crop"):
            dash = (5, 3) if shape.kind == "crop" else None
            self.canvas.create_rectangle(
                *points[0], *points[-1], outline=shape.color, width=width, dash=dash,
                fill=shape.color if shape.filled else "", tags="draft",
            )
        elif shape.kind == "ellipse":
            self.canvas.create_oval(
                *points[0], *points[-1], outline=shape.color, width=width,
                fill=shape.color if shape.filled else "", tags="draft",
            )

    def _place_click_shape(self, tool: str, x: float, y: float) -> None:
        if tool == "number":
            self.history.push(self.document)
            shape = self._new_shape("number", [(x, y)])
            shape.number = self.document.next_number()
            self.document.shapes.append(shape)
            self.selected_id = shape.id
            self.refresh()
            return
        self._open_text_box(x, y)

    def _on_double_click(self, event) -> None:
        """Double-clicking a text annotation reopens it for editing."""
        if self.tool_var.get() not in ("select", "text"):
            return
        x, y = self._to_image(event.x, event.y)
        shape = hit_test(self.document, x, y, tolerance=max(6.0, 6.0 / max(self.zoom, 0.01)))
        if shape is not None and shape.kind == "text":
            self._drag_start = None
            self._draft = None
            self._moving = None
            self._open_text_box(*shape.points[0], shape=shape)

    # ----- inline text box --------------------------------------------------------

    def _open_text_box(self, x: float, y: float, shape: Shape | None = None) -> None:
        """Drop a real Text widget onto the canvas so typing (and the IME) works in place."""
        self._commit_text_box()
        if shape is not None:
            # The toolbar shows the text being edited, so that nudging the size
            # or picking a colour changes this text instead of jumping it to
            # whatever the previous shape was drawn with.
            self.font_size_var.set(str(shape.font_size))
            self.font_var.set(font_label(shape.font))
            self.color_var.set(shape.color)
            self._paint_swatches()
        self._text_box_size = self._int(self.font_size_var, 24, 8, 200)
        self._text_box_color = self.color_var.get()
        self._text_box_font = self._chosen_font()
        box = tk.Text(
            self.canvas,
            width=12,
            height=1,
            wrap="none",
            font=self._font(self._text_box_size, self._text_box_font),
            foreground=self._text_box_color,
            insertbackground=self._text_box_color,
            background="#ffffff",
            relief="solid",
            borderwidth=TEXTBOX_BORDER,
            highlightthickness=TEXTBOX_BORDER,
            highlightcolor="#0ea5e9",
            padx=TEXTBOX_PADX,
            pady=0,
            undo=True,
        )
        if shape is not None:
            box.insert("1.0", shape.text)
        box.bind("<Control-Return>", lambda _: self._commit_text_box() or "break")
        if IS_MAC:
            box.bind("<Command-Return>", lambda _: self._commit_text_box() or "break")
        box.bind("<Escape>", lambda _: self._cancel_text_box() or "break")
        box.bind("<KeyRelease>", lambda _: self._grow_text_box())
        self._text_box = box
        self._text_box_origin = (x, y)
        self._text_box_shape_id = shape.id if shape else None
        self._text_box_item = self.canvas.create_window(
            *self._text_box_position(), window=box, anchor="nw", tags="textbox"
        )
        self.selected_id = None
        self.refresh()
        box.focus_set()
        self._set_status(TEXTBOX_HINT)

    def _text_box_position(self) -> tuple[float, float]:
        """Place the box so the glyphs inside it sit exactly where the text will be drawn."""
        x, y = self._text_top(*self._text_box_origin, self._text_box_size, self._text_box_font)
        return (x - TEXTBOX_PADX - 2 * TEXTBOX_BORDER, y - 2 * TEXTBOX_BORDER)

    def _sync_text_box_style(self, *_args) -> None:
        """Feed the toolbar's size and colour into the open box, and re-place it for the zoom."""
        box = self._text_box
        if box is None:
            return
        try:
            self._text_box_size = max(8, min(200, int(self.font_size_var.get())))
        except (TypeError, ValueError):
            pass  # half-typed in the spinbox; keep the last good size
        self._text_box_color = self.color_var.get()
        self._text_box_font = self._chosen_font()
        box.configure(
            font=self._font(self._text_box_size, self._text_box_font),
            foreground=self._text_box_color,
            insertbackground=self._text_box_color,
        )
        if self._text_box_item is not None:
            self.canvas.coords(self._text_box_item, *self._text_box_position())
        self._grow_text_box()

    def _grow_text_box(self) -> None:
        box = self._text_box
        if box is None:
            return
        lines = box.get("1.0", "end-1c").split("\n")
        # Text sizes itself in "0"s, of which a kana or kanji is about two wide,
        # so the width is measured rather than counted.
        font = self._tk_font(self._pixels(self._text_box_size), self._text_box_font)
        zero = max(1, font.measure("0"))
        widest = max(font.measure(line) for line in lines)
        box.configure(width=max(12, -(-widest // zero) + 2), height=max(1, len(lines)))

    def _commit_text_box(self) -> None:
        box, self._text_box = self._text_box, None
        if box is None:
            return
        text = box.get("1.0", "end-1c").rstrip("\n")
        shape_id, self._text_box_shape_id = self._text_box_shape_id, None
        self._remove_text_box(box)
        existing = self.document.find(shape_id) if shape_id else None
        if not text.strip():
            if existing is not None:
                self.history.push(self.document)
                self.document.remove(existing.id)
            self.refresh()
            return
        self.history.push(self.document)
        if existing is None:
            existing = self._new_shape("text", [self._text_box_origin])
            self.document.shapes.append(existing)
        existing.text = text
        existing.font_size = self._text_box_size
        existing.font = self._text_box_font
        existing.color = self._text_box_color
        self.refresh()
        self.window.focus_set()

    def _cancel_text_box(self) -> None:
        box, self._text_box = self._text_box, None
        self._text_box_shape_id = None
        if box is not None:
            self._remove_text_box(box)
        self.refresh()
        self.window.focus_set()

    def _remove_text_box(self, box: tk.Text) -> None:
        if self._text_box_item is not None:
            try:
                self.canvas.delete(self._text_box_item)
            except tk.TclError:
                pass
            self._text_box_item = None
        try:
            box.destroy()
        except tk.TclError:
            pass

    def _new_shape(self, kind: str, points: list[tuple[float, float]]) -> Shape:
        return Shape(
            kind=kind,
            points=list(points),
            color=self.color_var.get(),
            width=self._int(self.width_var, DEFAULT_WIDTH, 1, 40),
            filled=self.filled_var.get(),
            font_size=self._int(self.font_size_var, 24, 8, 200),
            font=self._chosen_font(),
            strength=max(effective_pixel_block(0), self._int(self.width_var, DEFAULT_WIDTH, 1, 40) * 3),
        )

    def _on_zoom_wheel(self, event) -> str:
        return self.zoom_by(1.1 if event.delta > 0 else 1 / 1.1)

    # ----- commands ---------------------------------------------------------------

    def _tool_changed(self) -> None:
        name = self.tool_var.get()
        self._ocr_picking = False  # choosing a tool abandons picking an area to read
        self.selected_id = None
        self.canvas.configure(cursor=self._tool_cursor())
        self._set_status(next((hint for tool, _label, hint in TOOLS if tool == name), ""))
        self.refresh()

    def _pick_color(self, color: str) -> None:
        self.color_var.set(color)
        self._paint_swatches()
        self._restyle_selected("color", {"color": color})

    def _show_shape_style(self, shape: Shape) -> None:
        """Fill the toolbar with a just-selected shape's own style, without restyling it."""
        self._showing_shape = True
        try:
            self.color_var.set(shape.color)
            if shape.kind in ("blur", "pixelate") or shape.kind in WIDTH_KINDS:
                self.width_var.set(str(shape.width))
            if shape.kind in FILLABLE_KINDS:
                self.filled_var.set(shape.filled)
            if shape.kind in FONT_SIZE_KINDS:
                self.font_size_var.set(str(shape.font_size))
        finally:
            self._showing_shape = False
        self._paint_swatches()

    def _restyle_selected(self, prop: str, values: dict) -> None:
        """Set `values` on the selected shape, as one undo step per run of edits.

        Clicking a spinbox arrow five times is one adjustment, so edits of the
        same property of the same shape share the step the first one pushed;
        a click on the canvas, or an edit of anything else, starts a new one.
        """
        if self._showing_shape or not self.selected_id or not values:
            return
        shape = self.document.find(self.selected_id)
        if shape is None or all(getattr(shape, name) == value for name, value in values.items()):
            return
        key = (shape.id, prop)
        if self._style_edit != key:
            self.history.push(self.document)
            self._style_edit = key
        for name, value in values.items():
            setattr(shape, name, value)
        self.refresh(rebuild_raster=shape.kind in RASTER_KINDS)

    def _selected_kind(self) -> str | None:
        shape = self.document.find(self.selected_id) if self.selected_id else None
        return shape.kind if shape is not None else None

    def _width_changed(self, *_args) -> None:
        try:
            width = max(1, min(40, int(self.width_var.get())))
        except (TypeError, ValueError):
            return  # half-typed in the spinbox
        kind = self._selected_kind()
        if kind in ("blur", "pixelate"):
            # For the effects the toolbar's width is their strength, as when drawn.
            self._restyle_selected("width", {"width": width, "strength": max(effective_pixel_block(0), width * 3)})
        elif kind in WIDTH_KINDS:
            self._restyle_selected("width", {"width": width})

    def _filled_changed(self, *_args) -> None:
        if self._selected_kind() in FILLABLE_KINDS:
            self._restyle_selected("filled", {"filled": bool(self.filled_var.get())})

    def _font_size_changed(self, *_args) -> None:
        if self._text_box is not None:
            return  # the open box takes the size, and hands it on when committed
        try:
            size = max(8, min(200, int(self.font_size_var.get())))
        except (TypeError, ValueError):
            return
        if self._selected_kind() in FONT_SIZE_KINDS:
            self._restyle_selected("font_size", {"font_size": size})

    def _chosen_font(self) -> str:
        return font_family(self.font_var.get())

    def _fill_font_menu(self) -> None:
        self.font_combo["values"] = [DEFAULT_FONT_LABEL, *CATALOG.families()]

    def _watch_font_catalog(self) -> None:
        """Fill the menu as soon as the background scan is done, so the first click sees it."""
        self._font_menu_job = None
        if CATALOG.ready:
            self._fill_font_menu()
            return
        self._font_menu_job = self.window.after(FONT_MENU_POLL_MS, self._watch_font_catalog)

    def _font_chosen(self, _event=None) -> None:
        """A pick from the menu is remembered as the default and applied to a selected text."""
        family = self._chosen_font()
        settings = self.app.config["settings"]
        if settings.get("annotation_font", "") != family:
            settings["annotation_font"] = family
            try:
                self.app.store.save_config(self.app.config)
            except OSError:
                pass  # still applies for this session
        shape = self.document.find(self.selected_id) if self.selected_id else None
        if shape is not None and shape.kind == "text":
            self.history.push(self.document)
            shape.font = family
            self.refresh()

    def _choose_color(self) -> None:
        chosen = colorchooser.askcolor(color=self.color_var.get(), parent=self.window)[1]
        if chosen:
            self._pick_color(chosen)

    def _paint_swatches(self) -> None:
        current = self.color_var.get()
        for child, color in zip(self.swatches.winfo_children(), PALETTE):
            # Every swatch is outlined, or the near-black one vanishes into a
            # dark toolbar; the chosen one gets the text colour instead.
            child.configure(highlightbackground=self._colors["foreground"] if color == current else self._colors["swatch_ring"])

    def _paint_tools(self) -> None:
        colors = self._colors
        mode = "dark" if is_dark(colors) else "light"
        for button, (name, _label, _hint) in zip(self._tool_buttons, TOOLS):
            # The badge's numeral is white, so on a dark bar the disc takes the
            # accent rather than a pale ink it would vanish into.
            ink = colors["accent"] if name == "number" and mode == "dark" else TOOL_INK[mode]
            self._icons[name] = ImageTk.PhotoImage(tool_icon(name, ink=ink), master=self.window)
            if isinstance(button, tk.Radiobutton):
                button.configure(
                    image=self._icons[name],
                    background=colors["window"],
                    activebackground=colors["tool_hover"],
                    selectcolor=colors["tool_selected"],
                    foreground=colors["foreground"],
                    activeforeground=colors["foreground"],
                )
            else:
                button.configure(image=self._icons[name], foreground=colors["foreground"])
        self._paint_level_tiles()
        self._paint_tool_tiles()

    def _paint_tool_tiles(self) -> None:
        """Tint the chosen tool's Label tile, which unlike a Radiobutton does not do it itself."""
        chosen = self.tool_var.get()
        for button, (name, _label, _hint) in zip(self._tool_buttons, TOOLS):
            if isinstance(button, tk.Label):
                button.configure(background=self._colors["tool_selected" if name == chosen else "window"])

    def _choose_tool(self, name: str) -> None:
        self.tool_var.set(name)
        self._tool_changed()

    def _hover_tool(self, tile: tk.Label, inside: bool) -> None:
        if inside and self.tool_var.get() != TOOLS[self._tool_buttons.index(tile)][0]:
            tile.configure(background=self._colors["tool_hover"])
        else:
            self._paint_tool_tiles()

    def apply_theme(self, colors: dict[str, str]) -> None:
        """Repaint the plain Tk parts after the app switched between light and dark."""
        self._colors = colors
        try:
            self._paint_tools()
            self._paint_swatches()
            self.canvas.configure(background=colors["canvas"])
        except tk.TclError:
            pass  # the window is on its way out

    def undo(self) -> str:
        if self._text_box is not None:
            return "break"  # let the Text widget's own undo handle it while typing
        restored = self.history.undo(self.document)
        if restored is not None:
            self.document = restored
            self.selected_id = None
            self.refresh(rebuild_raster=True)
            self._set_status("取り消しました")
        return "break"

    def redo(self) -> str:
        if self._text_box is not None:
            return "break"
        restored = self.history.redo(self.document)
        if restored is not None:
            self.document = restored
            self.selected_id = None
            self.refresh(rebuild_raster=True)
            self._set_status("やり直しました")
        return "break"

    def delete_selected(self) -> str:
        if self.selected_id:
            self.history.push(self.document)
            self.document.remove(self.selected_id)
            self.selected_id = None
            self.refresh(rebuild_raster=True)
        return "break"

    def reset_crop(self) -> None:
        if self.document.crop:
            self.history.push(self.document)
            self.document.crop = None
            self._zoom_to_fit()
            self._set_status("切り抜きを解除しました")

    def _on_escape(self, _event=None) -> None:
        if self._ocr_picking:
            self._end_ocr_pick("OCR を取りやめました")
            return
        if self._text_box is not None:
            self._cancel_text_box()
            return
        if self.selected_id:
            self.selected_id = None
            self._paint_selection()
            return
        self.close()

    def bring_to_front(self) -> None:
        """Same trick as the popup: a brief topmost flip beats Windows' focus-stealing rules."""
        self.window.deiconify()
        self.window.lift()
        self.window.attributes("-topmost", True)
        self.window.after(80, lambda: self.window.attributes("-topmost", False))
        self.window.focus_force()

    def close(self) -> None:
        self.app.editors.discard(self)
        if self._font_menu_job is not None:
            try:
                self.window.after_cancel(self._font_menu_job)
            except tk.TclError:
                pass
            self._font_menu_job = None
        self.window.destroy()

    # ----- output -----------------------------------------------------------------

    def result(self) -> Image.Image:
        self._commit_text_box()  # whatever is being typed belongs in the export
        return render(self.base, self.document)

    def _write_export(self) -> Path:
        return write_export(self.app.store.data_dir, self.result())

    def _on_copy_key(self, _event=None) -> str | None:
        if self._text_box is not None:
            return None  # the Text widget has already copied its selection
        return self.copy_to_clipboard()

    def copy_to_clipboard(self) -> str:
        try:
            self.app._set_clipboard_image(self._write_export())
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("画像編集", str(error), parent=self.window)
            return "break"
        self._set_status("クリップボードへコピーしました")
        if self.app.config["settings"].get("screenshot_save_to_history", True):
            self.save_to_history(quiet=True)
        return "break"

    def copy_text(self) -> str:
        """Start reading text: the next drag marks the area, a second press takes the whole picture."""
        if self._ocr_picking:
            self._end_ocr_pick()
            self.app.ocr_image(self.result(), report=self._set_status)
            return "break"
        if self._text_box is not None:
            self._commit_text_box()
        self._ocr_picking = True
        self.canvas.configure(cursor="crosshair")
        self._set_status("文字を読み取る範囲をドラッグしてください（もう一度押すと画像全体、Escで中止）")
        return "break"

    def _end_ocr_pick(self, message: str | None = None) -> None:
        self._ocr_picking = False
        self.canvas.delete("draft")
        self.canvas.configure(cursor="arrow" if self.tool_var.get() == "select" else "crosshair")
        if message:
            self._set_status(message)

    def _read_area(self, start: tuple[float, float], end: tuple[float, float]) -> None:
        """Read the dragged rectangle (source-image coordinates) of the picture as exported."""
        picture = self.result()
        origin_x, origin_y = self._origin()
        left = max(0, int(min(start[0], end[0]) - origin_x))
        top = max(0, int(min(start[1], end[1]) - origin_y))
        right = min(picture.width, math.ceil(max(start[0], end[0]) - origin_x))
        bottom = min(picture.height, math.ceil(max(start[1], end[1]) - origin_y))
        if right - left < 4 or bottom - top < 4:
            self._set_status("範囲が小さすぎます。文字を囲むようにドラッグしてください（Escで中止）")
            return
        self._end_ocr_pick()
        self.app.ocr_image(picture.crop((left, top, right, bottom)), report=self._set_status)

    def save_as(self) -> str:
        settings = self.app.config["settings"]
        default = str(settings.get("screenshot_format", "png")).lower()
        folder = str(settings.get("screenshot_save_dir", "")) or str(_pictures_dir())
        Path(folder).mkdir(parents=True, exist_ok=True)
        path = filedialog.asksaveasfilename(
            parent=self.window,
            title="画像を保存",
            initialdir=folder,
            initialfile=datetime.now().strftime("shinclipboard-%Y%m%d-%H%M%S"),
            defaultextension=f".{'jpg' if default == 'jpeg' else 'png'}",
            filetypes=[("PNG", "*.png"), ("JPEG", "*.jpg *.jpeg")],
        )
        if not path:
            return "break"
        image = self.result()
        try:
            if Path(path).suffix.lower() in (".jpg", ".jpeg"):
                flattened = Image.new("RGB", image.size, "white")
                flattened.paste(image, mask=image.split()[-1] if image.mode == "RGBA" else None)
                flattened.save(path, "JPEG", quality=92)
            else:
                image.save(path, "PNG")
        except (OSError, ValueError) as error:
            messagebox.showerror("画像編集", str(error), parent=self.window)
            return "break"
        self._set_status(f"保存しました: {path}")
        if settings.get("screenshot_copy_after_save", True):
            self.copy_to_clipboard()
        return "break"

    def save_to_history(self, quiet: bool = False) -> None:
        relative, width, height = self.app.store.save_image(self.result())
        self.app.history.add_image(relative, width, height)
        if self.app.config["settings"].get("save_history", True):
            self.app.store.save_history(self.app.history)
        self.app._refresh_history()
        if not quiet:
            self._set_status(f"履歴へ保存しました（{width}×{height}）")

    # ----- misc -------------------------------------------------------------------

    def _set_status(self, message: str) -> None:
        self.status_var.set(message)

    @staticmethod
    def _int(variable: tk.StringVar, fallback: int, low: int, high: int) -> int:
        try:
            return max(low, min(high, int(variable.get())))
        except (TypeError, ValueError):
            return fallback


def font_label(family: str) -> str:
    """What the font menu shows for a catalog family."""
    return family or DEFAULT_FONT_LABEL


def font_family(label: str) -> str:
    """The catalog family behind a menu entry; empty for the default face."""
    return "" if label in ("", DEFAULT_FONT_LABEL) else label


# Styles Tk folds into a family's normal weight. Windows (GDI) files any other
# weight as a family of its own, so "Yu Gothic" Medium is "Yu Gothic Medium".
REGULAR_STYLES = frozenset({"", "regular", "normal", "book", "roman", "plain"})
# A family no machine has, to learn what Tk substitutes for one it cannot find.
_NO_SUCH_FAMILY = "ShinClipboard No Such Family"


def tk_knows_family(master: tk.Misc, family: str) -> bool:
    """Whether Tk can draw with this family.

    Tk silently substitutes a default for a name it does not know, and
    `actual()` reports the substitute. A face it does know it may still report
    under another name: Japanese Windows lists its fonts by their Japanese
    names, so "Yu Gothic" comes back as "游ゴシック". A name is therefore
    trusted when it is echoed, and otherwise when Tk did not fall back to the
    substitute. (The substitute's own family is the one name this cannot
    vouch for, and it only costs that family its preview.)
    """
    try:
        actual = _actual_family(master, family)
        if actual.lower() == family.lower():
            return True
        return actual != _actual_family(master, _NO_SUCH_FAMILY)
    except tk.TclError:
        return False


def _actual_family(master: tk.Misc, family: str) -> str:
    return str(tkfont.Font(master, font=(family, -24)).actual("family"))


def tk_family_for(master: tk.Misc, family: str, style: str = "") -> str:
    """The name Tk draws a face under, or "" when Tk has no such face.

    The GDI family ("Yu Gothic Medium") is tried before the family the file
    declares, so that the preview keeps the weight the export is drawn with.
    """
    names = [family]
    if style and style.lower() not in REGULAR_STYLES:
        names.insert(0, f"{family} {style}")
    for name in names:
        if name and tk_knows_family(master, name):
            return name
    return ""


def preview_font_family(master: tk.Misc) -> str:
    """The Tk family of the face the export is drawn with by default.

    The canvas is only a draft, but a draft in the UI font shows other glyphs
    (and on macOS smaller kana) than the picture that is copied.
    """
    font = resolve_font(24)
    family, style = font.getname() if hasattr(font, "getname") else ("", "")
    return (tk_family_for(master, family, style) if family else "") or UI_FONT_FAMILY


def _pictures_dir() -> Path:
    return Path.home() / "Pictures" / "ShinClipboard"


def write_export(data_dir: Path, image: Image.Image) -> Path:
    """Save a picture as a scratch PNG the clipboard and drag & drop can hand over."""
    folder = Path(data_dir) / EXPORT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = folder / f"shinclipboard-{stamp}.png"
    image.save(path, "PNG")
    return path


def cleanup_exports(data_dir: Path, max_age: float = EXPORT_MAX_AGE) -> int:
    """Drop drag-and-drop scratch files left behind by earlier sessions."""
    folder = Path(data_dir) / EXPORT_DIR
    if not folder.exists():
        return 0
    cutoff = time.time() - max_age
    removed = 0
    for path in folder.glob("shinclipboard-*"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
