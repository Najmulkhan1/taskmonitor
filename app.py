import utils.transport
import utils.session
import ctypes
import threading
import tkinter as tk
from ctypes import wintypes
from typing import Optional

import pystray
from PIL import Image, ImageDraw

from config import (
    APP_NAME,
    AppConfig,
    is_autostart_enabled,
    load_config,
    save_config,
    set_autostart,
)
from metrics import MetricsCollector, SystemMetrics, format_speed

# Windows API constants
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
HWND_TOP = wintypes.HWND(0)
HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
GW_HWNDPREV = 3
SPI_GETWORKAREA = 0x0030
VK_LBUTTON = 0x01
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Properly typed Win32 API bindings (critical on 64-bit Windows/Python)
user32 = ctypes.windll.user32
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
user32.SetParent.restype = wintypes.HWND
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
user32.SetWindowLongW.restype = ctypes.c_long
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.SystemParametersInfoW.argtypes = [
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    wintypes.UINT,
]
user32.SystemParametersInfoW.restype = wintypes.BOOL

# Theme colors (Windows 11 dark taskbar aesthetic)
BG_COLOR = "#1c1e22"
BORDER_COLOR = "#343841"
DRAG_BORDER_COLOR = "#38bdf8"
TEXT_PRIMARY = "#f3f4f6"
TEXT_MUTED = "#9ca3af"
ACCENT_RAM = "#38bdf8"
ACCENT_GPU = "#a78bfa"
ACCENT_DOWN = "#4ade80"
ACCENT_UP = "#60a5fa"
WARN_COLOR = "#fbbf24"
CRIT_COLOR = "#f87171"
BAR_BG = "#2b2f38"


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _get_work_area() -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if ctypes.windll.user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right, rect.bottom
    sw = ctypes.windll.user32.GetSystemMetrics(0)
    sh = ctypes.windll.user32.GetSystemMetrics(1)
    return 0, 0, sw, sh - 48


def _get_virtual_screen() -> tuple[int, int, int, int]:
    user32 = ctypes.windll.user32
    vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    if vw <= 0 or vh <= 0:
        return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    return vx, vy, vx + vw, vy + vh


def _get_cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def _is_lbutton_down() -> bool:
    return bool(ctypes.windll.user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)


def _get_taskbar_rect() -> tuple[int, int, int, int, int]:
    """Return (hwnd, left, top, right, bottom) for Shell_TrayWnd, or (0,0,0,0,0)."""
    tray = ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None)
    if not tray:
        return 0, 0, 0, 0, 0
    rect = wintypes.RECT()
    if ctypes.windll.user32.GetWindowRect(tray, ctypes.byref(rect)):
        return tray, rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, 0, 0, 0


def _usage_color(pct: float, base_color: str) -> str:
    if pct >= 90.0:
        return CRIT_COLOR
    if pct >= 75.0:
        return WARN_COLOR
    return base_color


def _create_tray_image() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill="#1c1e22", outline="#38bdf8", width=4)
    # Mini bar graph
    draw.rectangle((14, 34, 22, 50), fill="#38bdf8")
    draw.rectangle((28, 22, 36, 50), fill="#a78bfa")
    draw.rectangle((42, 16, 50, 50), fill="#4ade80")
    return img


class TaskMonitorApp:
    def __init__(self) -> None:
        _enable_dpi_awareness()
        self.cfg: AppConfig = load_config()
        self.collector = MetricsCollector()
        self.tray_icon: Optional[pystray.Icon] = None
        self._running = True
        self._visible = True
        self._menu_open = False
        self._drag_offset_x = 0
        self._drag_offset_y = 0
        self._dragging = False
        self._drag_after_id: Optional[str] = None
        self._drag_last_pos: tuple[int, int] = (0, 0)
        self._hwnd: Optional[int] = None
        self._docked_hwnd: int = 0
        self.container: Optional[tk.Frame] = None
        self._last_metrics: Optional[SystemMetrics] = None

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", self.cfg.opacity)
        self.root.configure(bg=BORDER_COLOR)

        self._build_ui()
        self._apply_window_styles()
        self.root.deiconify()
        self._place_initial()
        self.root.update()
        self._bind_events()
        self._start_tray()

        # Start periodic updates
        self.root.after(150, self._tick)
        self.root.after(50, self._topmost_loop)

    def _build_ui(self) -> None:
        if self.container is not None:
            try:
                self.container.destroy()
            except Exception:
                pass
            self.container = None

        self.container = tk.Frame(self.root, bg=BG_COLOR, padx=10, pady=4)
        self.container.pack(fill="both", expand=True, padx=1, pady=1)

        if self.cfg.compact:
            self._build_compact_ui()
        else:
            self._build_detailed_ui()

        self.root.update_idletasks()

    def _build_compact_ui(self) -> None:
        font_lbl = ("Segoe UI", 8, "bold")
        font_val = ("Consolas", 9, "bold")

        row = tk.Frame(self.container, bg=BG_COLOR)
        row.pack(fill="x")

        # Drag handle grip
        self.grip = tk.Label(row, text="⋮⋮", fg=TEXT_MUTED, bg=BG_COLOR, font=("Segoe UI", 8))
        self.grip.pack(side="left", padx=(0, 5))

        sections = []
        if self.cfg.show_ram:
            sections.append("ram")
        if self.cfg.show_gpu:
            sections.append("gpu")
        if self.cfg.show_net:
            sections.append("net")
        if not sections:
            sections.append("ram")

        for idx, sec in enumerate(sections):
            is_last = idx == len(sections) - 1
            right_pad = 0 if is_last else 10
            if sec == "ram":
                self.ram_dot = tk.Label(row, text="●", fg=ACCENT_RAM, bg=BG_COLOR, font=("Segoe UI", 8))
                self.ram_dot.pack(side="left", padx=(0, 3))
                tk.Label(row, text="RAM", fg=TEXT_MUTED, bg=BG_COLOR, font=font_lbl).pack(side="left")
                self.ram_val = tk.Label(row, text="--%", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val)
                self.ram_val.pack(side="left", padx=(3, right_pad))
            elif sec == "gpu":
                self.gpu_dot = tk.Label(row, text="●", fg=ACCENT_GPU, bg=BG_COLOR, font=("Segoe UI", 8))
                self.gpu_dot.pack(side="left", padx=(0, 3))
                tk.Label(row, text="GPU", fg=TEXT_MUTED, bg=BG_COLOR, font=font_lbl).pack(side="left")
                self.gpu_val = tk.Label(row, text="--%", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val)
                self.gpu_val.pack(side="left", padx=(3, right_pad))
            elif sec == "net":
                tk.Label(row, text="↓", fg=ACCENT_DOWN, bg=BG_COLOR, font=font_val).pack(side="left")
                self.down_val = tk.Label(row, text="0B/s", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val, width=7, anchor="e")
                self.down_val.pack(side="left", padx=(1, 6))

                tk.Label(row, text="↑", fg=ACCENT_UP, bg=BG_COLOR, font=font_val).pack(side="left")
                self.up_val = tk.Label(row, text="0B/s", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val, width=7, anchor="e")
                self.up_val.pack(side="left", padx=(1, right_pad))

    def _build_detailed_ui(self) -> None:
        font_lbl = ("Segoe UI", 8, "bold")
        font_val = ("Consolas", 9, "bold")

        # Header
        hdr = tk.Frame(self.container, bg=BG_COLOR)
        hdr.pack(fill="x", pady=(0, 4))
        tk.Label(hdr, text="PC MONITOR", fg=TEXT_MUTED, bg=BG_COLOR, font=("Segoe UI", 7, "bold")).pack(side="left")
        self.lock_badge = tk.Label(
            hdr,
            text="🔒" if self.cfg.locked else "✥",
            fg=TEXT_MUTED,
            bg=BG_COLOR,
            font=("Segoe UI", 8),
        )
        self.lock_badge.pack(side="right")

        show_ram = self.cfg.show_ram or (not self.cfg.show_gpu and not self.cfg.show_net)

        if show_ram:
            ram_row = tk.Frame(self.container, bg=BG_COLOR)
            ram_row.pack(fill="x", pady=1)
            tk.Label(ram_row, text="RAM", fg=ACCENT_RAM, bg=BG_COLOR, font=font_lbl, width=4, anchor="w").pack(side="left")
            self.ram_val = tk.Label(ram_row, text="-- / -- GB (--%)", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val)
            self.ram_val.pack(side="right")

            self.ram_bar = tk.Canvas(self.container, height=4, bg=BAR_BG, highlightthickness=0)
            self.ram_bar.pack(fill="x", pady=(1, 5 if (self.cfg.show_gpu or self.cfg.show_net) else 2))

        if self.cfg.show_gpu:
            gpu_row = tk.Frame(self.container, bg=BG_COLOR)
            gpu_row.pack(fill="x", pady=1)
            tk.Label(gpu_row, text="GPU", fg=ACCENT_GPU, bg=BG_COLOR, font=font_lbl, width=4, anchor="w").pack(side="left")
            self.gpu_val = tk.Label(gpu_row, text="--%", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val)
            self.gpu_val.pack(side="right")

            self.gpu_bar = tk.Canvas(self.container, height=4, bg=BAR_BG, highlightthickness=0)
            self.gpu_bar.pack(fill="x", pady=(1, 5 if self.cfg.show_net else 2))

        if self.cfg.show_net:
            net_row = tk.Frame(self.container, bg=BG_COLOR)
            net_row.pack(fill="x", pady=(1, 2))
            tk.Label(net_row, text="NET", fg=TEXT_MUTED, bg=BG_COLOR, font=font_lbl, width=4, anchor="w").pack(side="left")
            self.up_val = tk.Label(net_row, text="↑ 0B/s", fg=ACCENT_UP, bg=BG_COLOR, font=font_val)
            self.up_val.pack(side="right", padx=(8, 0))
            self.down_val = tk.Label(net_row, text="↓ 0B/s", fg=ACCENT_DOWN, bg=BG_COLOR, font=font_val)
            self.down_val.pack(side="right")

    def _apply_window_styles(self) -> None:
        self.root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
        if not hwnd:
            hwnd = self.root.winfo_id()
        self._hwnd = hwnd
        ex_style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style)
        ctypes.windll.user32.SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

    def _keep_topmost(self) -> None:
        if not self._hwnd or not self._visible:
            return
        prev_hwnd = user32.GetWindow(self._hwnd, GW_HWNDPREV)
        if prev_hwnd:
            user32.SetWindowPos(
                self._hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )

    def _move_and_dock(self, screen_x: int, screen_y: int) -> None:
        """Move widget to screen (x, y) as a top-level topmost window always above the taskbar."""
        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        self.root.geometry(f"{w}x{h}+{screen_x}+{screen_y}")
        if not self._hwnd:
            return
        if self._docked_hwnd:
            user32.SetParent(self._hwnd, wintypes.HWND(0))
            self._docked_hwnd = 0
        user32.SetWindowPos(
            self._hwnd,
            HWND_TOPMOST,
            screen_x,
            screen_y,
            w,
            h,
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )

    def _sync_window_size(self) -> None:
        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        if self._hwnd:
            rect = wintypes.RECT()
            user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
            x, y = self._clamp_to_virtual_screen(rect.left, rect.top)
        else:
            x, y = self._clamp_to_virtual_screen(self.root.winfo_x(), self.root.winfo_y())
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        if self._hwnd:
            user32.SetWindowPos(
                self._hwnd,
                HWND_TOPMOST,
                x,
                y,
                w,
                h,
                SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )

    def _clamp_to_virtual_screen(self, x: int, y: int) -> tuple[int, int]:
        vx, vy, vr, vb = _get_virtual_screen()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        clamped_x = max(vx, min(x, vr - w))
        clamped_y = max(vy, min(y, vb - h))
        return clamped_x, clamped_y

    def _place_initial(self) -> None:
        if self.cfg.x >= 0 and self.cfg.y >= 0:
            x, y = self._clamp_to_virtual_screen(self.cfg.x, self.cfg.y)
            self._move_and_dock(x, y)
        else:
            self._snap_taskbar_left(save=False)

    def _snap_taskbar_left(self, save: bool = True) -> None:
        self.root.update_idletasks()
        _, _, _, work_bottom = _get_work_area()
        sh = self.root.winfo_screenheight()
        h = self.root.winfo_reqheight()
        taskbar_h = max(40, sh - work_bottom)
        x = 12
        y = work_bottom + max(2, (taskbar_h - h) // 2)
        if work_bottom >= sh:
            y = sh - h - 8
        self._move_and_dock(x, y)
        if save:
            self.cfg.x, self.cfg.y = x, y
            save_config(self.cfg)

    def _snap_taskbar_right(self) -> None:
        self.root.update_idletasks()
        _, _, work_right, work_bottom = _get_work_area()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        taskbar_h = max(40, sh - work_bottom)
        x = max(0, work_right - w - 210)
        if x + w > sw:
            x = sw - w - 12
        y = work_bottom + max(2, (taskbar_h - h) // 2)
        self._move_and_dock(x, y)
        self.cfg.x, self.cfg.y = x, y
        save_config(self.cfg)

    def _snap_corner(self, corner: str) -> None:
        self.root.update_idletasks()
        left, top, right, bottom = _get_work_area()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        pad = 14
        if corner == "top_left":
            x, y = left + pad, top + pad
        elif corner == "top_right":
            x, y = right - w - pad, top + pad
        elif corner == "bottom_right":
            x, y = right - w - pad, bottom - h - pad
        else:
            x, y = left + pad, bottom - h - pad
        self._move_and_dock(x, y)
        self.cfg.x, self.cfg.y = x, y
        save_config(self.cfg)

    def _bind_events(self) -> None:
        self._bind_recursive(self.root)

    def _bind_recursive(self, widget: tk.Widget) -> None:
        widget.configure(cursor="arrow" if self.cfg.locked else "fleur")
        widget.bind("<ButtonPress-1>", self._on_drag_start)
        widget.bind("<B1-Motion>", self._on_drag_motion)
        widget.bind("<ButtonRelease-1>", self._on_drag_end)
        widget.bind("<Double-Button-1>", self._on_double_click)
        widget.bind("<Button-3>", self._on_right_click)
        for child in widget.winfo_children():
            self._bind_recursive(child)

    def _set_cursor_recursive(self, widget: tk.Widget, cursor: str) -> None:
        try:
            widget.configure(cursor=cursor)
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            self._set_cursor_recursive(child, cursor)

    def _on_drag_start(self, _event: tk.Event) -> None:
        if self.cfg.locked:
            return
        if self._dragging:
            return
        cx, cy = _get_cursor_pos()
        if self._hwnd:
            rect = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
            left, top = rect.left, rect.top
            if self._docked_hwnd:
                ctypes.windll.user32.SetParent(self._hwnd, 0)
                self._docked_hwnd = 0
                ctypes.windll.user32.SetWindowPos(
                    self._hwnd,
                    HWND_TOPMOST,
                    left,
                    top,
                    0,
                    0,
                    SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                )
        else:
            left, top = self.root.winfo_x(), self.root.winfo_y()

        self._dragging = True
        self._drag_offset_x = cx - left
        self._drag_offset_y = cy - top
        self._drag_last_pos = (left, top)
        self.root.configure(bg=DRAG_BORDER_COLOR)
        self._schedule_drag_poll()

    def _schedule_drag_poll(self) -> None:
        if self._drag_after_id is not None:
            try:
                self.root.after_cancel(self._drag_after_id)
            except Exception:
                pass
            self._drag_after_id = None
        if self._running and self._dragging:
            self._drag_after_id = self.root.after(12, self._drag_poll)

    def _apply_drag_position(self) -> None:
        cx, cy = _get_cursor_pos()
        x, y = self._clamp_to_virtual_screen(cx - self._drag_offset_x, cy - self._drag_offset_y)
        if (x, y) == self._drag_last_pos:
            return
        self._drag_last_pos = (x, y)
        if self._hwnd:
            ctypes.windll.user32.SetWindowPos(
                self._hwnd,
                HWND_TOPMOST,
                x,
                y,
                0,
                0,
                SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
        else:
            self.root.geometry(f"+{x}+{y}")

    def _drag_poll(self) -> None:
        self._drag_after_id = None
        if not self._running or not self._dragging:
            return
        if not _is_lbutton_down():
            self._finish_drag()
            return
        self._apply_drag_position()
        self._schedule_drag_poll()

    def _on_drag_motion(self, _event: tk.Event) -> None:
        if self.cfg.locked or not self._dragging:
            return
        self._apply_drag_position()

    def _on_drag_end(self, _event: tk.Event) -> None:
        self._finish_drag()

    def _finish_drag(self) -> None:
        if not self._dragging:
            return
        self._dragging = False
        if self._drag_after_id is not None:
            try:
                self.root.after_cancel(self._drag_after_id)
            except Exception:
                pass
            self._drag_after_id = None
        self.root.configure(bg=BORDER_COLOR)
        if self._hwnd:
            rect = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
            x, y = rect.left, rect.top
        else:
            x, y = self.root.winfo_x(), self.root.winfo_y()
        x, y = self._clamp_to_virtual_screen(x, y)
        self.cfg.x = x
        self.cfg.y = y
        save_config(self.cfg)
        self._move_and_dock(x, y)

    def _on_double_click(self, _event: tk.Event) -> None:
        self._toggle_compact()

    def _on_right_click(self, event: tk.Event) -> None:
        menu = tk.Menu(
            self.root,
            tearoff=0,
            bg="#252830",
            fg=TEXT_PRIMARY,
            activebackground="#3b82f6",
            activeforeground="#ffffff",
            bd=0,
        )
        defer = lambda fn: (lambda: self.root.after(15, fn))

        menu.add_command(
            label="Switch to Detailed View" if self.cfg.compact else "Switch to Compact Taskbar View",
            command=defer(self._toggle_compact),
        )
        menu.add_command(
            label="Speed Unit: Mbps (click for KB/s)" if self.cfg.use_bits else "Speed Unit: KB/s (click for Mbps)",
            command=defer(self._toggle_speed_unit),
        )
        metrics_menu = tk.Menu(menu, tearoff=0, bg="#252830", fg=TEXT_PRIMARY, activebackground="#3b82f6", activeforeground="#ffffff")
        metrics_menu.add_command(
            label="✓ RAM" if self.cfg.show_ram else "   RAM",
            command=defer(lambda: self._toggle_metric("show_ram")),
        )
        metrics_menu.add_command(
            label="✓ GPU" if self.cfg.show_gpu else "   GPU",
            command=defer(lambda: self._toggle_metric("show_gpu")),
        )
        metrics_menu.add_command(
            label="✓ Network (Speed)" if self.cfg.show_net else "   Network (Speed)",
            command=defer(lambda: self._toggle_metric("show_net")),
        )
        menu.add_cascade(label="Show Metrics", menu=metrics_menu)
        menu.add_separator()

        snap_menu = tk.Menu(menu, tearoff=0, bg="#252830", fg=TEXT_PRIMARY, activebackground="#3b82f6", activeforeground="#ffffff")
        snap_menu.add_command(label="Taskbar Left", command=defer(lambda: self._snap_taskbar_left(save=True)))
        snap_menu.add_command(label="Taskbar Right", command=defer(self._snap_taskbar_right))
        snap_menu.add_command(label="Top Left", command=defer(lambda: self._snap_corner("top_left")))
        snap_menu.add_command(label="Top Right", command=defer(lambda: self._snap_corner("top_right")))
        snap_menu.add_command(label="Bottom Right", command=defer(lambda: self._snap_corner("bottom_right")))
        menu.add_cascade(label="Move / Snap To", menu=snap_menu)

        opacity_menu = tk.Menu(menu, tearoff=0, bg="#252830", fg=TEXT_PRIMARY, activebackground="#3b82f6", activeforeground="#ffffff")
        for pct in (100, 94, 85, 75):
            opacity_menu.add_command(label=f"{pct}%", command=defer(lambda p=pct: self._set_opacity(p / 100.0)))
        menu.add_cascade(label="Opacity", menu=opacity_menu)

        menu.add_command(
            label="✓ Pin / Lock Position" if self.cfg.locked else "📌 Pin / Lock Position",
            command=defer(self._toggle_lock),
        )
        autostart = is_autostart_enabled()
        menu.add_command(
            label="✓ Run at Windows Startup" if autostart else "Run at Windows Startup",
            command=defer(lambda: set_autostart(not autostart)),
        )
        menu.add_separator()
        menu.add_command(label="Hide to Tray", command=defer(self._hide_window))
        menu.add_command(label="Exit", command=defer(self._quit))

        self._menu_open = True
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu_open = False
            menu.grab_release()
            self.root.after(100, menu.destroy)

    def _toggle_compact(self) -> None:
        self.cfg.compact = not self.cfg.compact
        save_config(self.cfg)
        self._rebuild_and_resize()

    def _toggle_metric(self, attr: str) -> None:
        current = bool(getattr(self.cfg, attr))
        if current:
            active_count = sum(bool(getattr(self.cfg, k)) for k in ("show_ram", "show_gpu", "show_net"))
            if active_count <= 1:
                return
        setattr(self.cfg, attr, not current)
        save_config(self.cfg)
        self._rebuild_and_resize()

    def _rebuild_and_resize(self) -> None:
        self._build_ui()
        if self._last_metrics is not None:
            self._render_metrics(self._last_metrics)
        self._bind_events()
        self._sync_window_size()
        self.root.update()
        self._keep_topmost()

    def _toggle_speed_unit(self) -> None:
        self.cfg.use_bits = not self.cfg.use_bits
        save_config(self.cfg)

    def _toggle_lock(self) -> None:
        self.cfg.locked = not self.cfg.locked
        save_config(self.cfg)
        self._set_cursor_recursive(self.root, "arrow" if self.cfg.locked else "fleur")
        if not self.cfg.compact and hasattr(self, "lock_badge"):
            self.lock_badge.config(text="🔒" if self.cfg.locked else "✥")

    def _set_opacity(self, alpha: float) -> None:
        self.cfg.opacity = alpha
        self.root.attributes("-alpha", alpha)
        save_config(self.cfg)

    def _show_window(self) -> None:
        self._visible = True
        self.root.deiconify()
        self._keep_topmost()

    def _hide_window(self) -> None:
        self._visible = False
        self.root.withdraw()

    def _toggle_visibility(self) -> None:
        if self._visible:
            self._hide_window()
        else:
            self._show_window()

    def _start_tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem("Show / Hide", lambda: self.root.after(0, self._toggle_visibility), default=True),
            pystray.MenuItem("Snap to Taskbar Left", lambda: self.root.after(0, self._snap_taskbar_left)),
            pystray.MenuItem("Snap to Taskbar Right", lambda: self.root.after(0, self._snap_taskbar_right)),
            pystray.MenuItem("Toggle Compact / Detailed", lambda: self.root.after(0, self._toggle_compact)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", lambda: self.root.after(0, self._quit)),
        )
        self.tray_icon = pystray.Icon(APP_NAME, _create_tray_image(), "PC Task Monitor", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _update_bar(self, canvas: tk.Canvas, pct: float, color: str) -> None:
        w = canvas.winfo_width()
        if w <= 1:
            w = 180
        fill_w = max(0, min(w, int(w * (pct / 100.0))))
        canvas.delete("all")
        canvas.create_rectangle(0, 0, fill_w, 4, fill=color, outline="")

    def _render_metrics(self, m: SystemMetrics) -> None:
        ram_col = _usage_color(m.ram_percent, ACCENT_RAM)
        gpu_col = _usage_color(m.gpu_percent, ACCENT_GPU)
        down_str = format_speed(m.net_down_bps, self.cfg.use_bits)
        up_str = format_speed(m.net_up_bps, self.cfg.use_bits)

        if self.cfg.compact:
            if self.cfg.show_ram and hasattr(self, "ram_val") and self.ram_val.winfo_exists():
                self.ram_dot.config(fg=ram_col)
                self.ram_val.config(text=f"{m.ram_used_gb:.1f}G ({m.ram_percent:.0f}%)", fg=TEXT_PRIMARY)
            if self.cfg.show_gpu and hasattr(self, "gpu_val") and self.gpu_val.winfo_exists():
                self.gpu_dot.config(fg=gpu_col)
                self.gpu_val.config(text=f"{m.gpu_percent:.0f}%", fg=TEXT_PRIMARY)
            if self.cfg.show_net and hasattr(self, "down_val") and self.down_val.winfo_exists():
                self.down_val.config(text=down_str)
                self.up_val.config(text=up_str)
        else:
            if hasattr(self, "ram_val") and self.ram_val.winfo_exists():
                self.ram_val.config(
                    text=f"{m.ram_used_gb:.1f}/{m.ram_total_gb:.0f}GB ({m.ram_percent:.0f}%)",
                    fg=ram_col if m.ram_percent >= 75 else TEXT_PRIMARY,
                )
                self._update_bar(self.ram_bar, m.ram_percent, ram_col)
            if hasattr(self, "gpu_val") and self.gpu_val.winfo_exists():
                self.gpu_val.config(
                    text=f"{m.gpu_percent:.0f}%",
                    fg=gpu_col if m.gpu_percent >= 75 else TEXT_PRIMARY,
                )
                self._update_bar(self.gpu_bar, m.gpu_percent, gpu_col)
            if hasattr(self, "down_val") and self.down_val.winfo_exists():
                self.down_val.config(text=f"↓ {down_str}")
                self.up_val.config(text=f"↑ {up_str}")

    def _topmost_loop(self) -> None:
        if not self._running:
            return
        if self._visible and not self._menu_open:
            self._keep_topmost()
        self.root.after(50, self._topmost_loop)

    def _tick(self) -> None:
        if not self._running:
            return
        try:
            m = self.collector.sample()
            self._last_metrics = m
            self._render_metrics(m)
        except Exception:
            pass
        self.root.after(self.cfg.refresh_ms, self._tick)

    def _quit(self) -> None:
        self._running = False
        if self._drag_after_id is not None:
            try:
                self.root.after_cancel(self._drag_after_id)
            except Exception:
                pass
            self._drag_after_id = None
        try:
            self.collector.close()
        except Exception:
            pass
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def _acquire_single_instance_mutex():
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, "Local\\TaskMonitor_SingleInstance_Mutex")
    if ctypes.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


if __name__ == "__main__":
    _mutex = _acquire_single_instance_mutex()
    if _mutex is None:
        raise SystemExit(0)
    try:
        TaskMonitorApp().run()
    except Exception:
        import traceback
        from config import get_config_path

        log_path = get_config_path().parent / "error.log"
        log_path.write_text(traceback.format_exc(), encoding="utf-8")
        raise
