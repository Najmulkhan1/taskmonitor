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
HWND_TOP = 0
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
GW_HWNDPREV = 3
SPI_GETWORKAREA = 0x0030

# Theme colors (Windows 11 dark taskbar aesthetic)
BG_COLOR = "#1c1e22"
BORDER_COLOR = "#343841"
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
        self._drag_offset_x = 0
        self._drag_offset_y = 0
        self._dragging = False
        self._hwnd: Optional[int] = None
        self._docked_hwnd: int = 0

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", self.cfg.opacity)
        self.root.configure(bg=BORDER_COLOR)

        self._build_ui()
        self._apply_window_styles()
        self._place_initial()
        self._bind_events()
        self._start_tray()

        # Start periodic updates
        self.root.after(150, self._tick)
        self.root.after(80, self._topmost_loop)

    def _build_ui(self) -> None:
        for child in self.root.winfo_children():
            child.destroy()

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

        # RAM
        self.ram_dot = tk.Label(row, text="●", fg=ACCENT_RAM, bg=BG_COLOR, font=("Segoe UI", 8))
        self.ram_dot.pack(side="left", padx=(0, 3))
        tk.Label(row, text="RAM", fg=TEXT_MUTED, bg=BG_COLOR, font=font_lbl).pack(side="left")
        self.ram_val = tk.Label(row, text="--%", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val)
        self.ram_val.pack(side="left", padx=(3, 10))

        # GPU
        self.gpu_dot = tk.Label(row, text="●", fg=ACCENT_GPU, bg=BG_COLOR, font=("Segoe UI", 8))
        self.gpu_dot.pack(side="left", padx=(0, 3))
        tk.Label(row, text="GPU", fg=TEXT_MUTED, bg=BG_COLOR, font=font_lbl).pack(side="left")
        self.gpu_val = tk.Label(row, text="--%", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val)
        self.gpu_val.pack(side="left", padx=(3, 10))

        # Network Down / Up
        tk.Label(row, text="↓", fg=ACCENT_DOWN, bg=BG_COLOR, font=font_val).pack(side="left")
        self.down_val = tk.Label(row, text="0B/s", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val, width=7, anchor="e")
        self.down_val.pack(side="left", padx=(1, 6))

        tk.Label(row, text="↑", fg=ACCENT_UP, bg=BG_COLOR, font=font_val).pack(side="left")
        self.up_val = tk.Label(row, text="0B/s", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val, width=7, anchor="e")
        self.up_val.pack(side="left", padx=(1, 0))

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

        # RAM row + bar
        ram_row = tk.Frame(self.container, bg=BG_COLOR)
        ram_row.pack(fill="x", pady=1)
        tk.Label(ram_row, text="RAM", fg=ACCENT_RAM, bg=BG_COLOR, font=font_lbl, width=4, anchor="w").pack(side="left")
        self.ram_val = tk.Label(ram_row, text="-- / -- GB (--%)", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val)
        self.ram_val.pack(side="right")

        self.ram_bar = tk.Canvas(self.container, height=4, bg=BAR_BG, highlightthickness=0)
        self.ram_bar.pack(fill="x", pady=(1, 5))

        # GPU row + bar
        gpu_row = tk.Frame(self.container, bg=BG_COLOR)
        gpu_row.pack(fill="x", pady=1)
        tk.Label(gpu_row, text="GPU", fg=ACCENT_GPU, bg=BG_COLOR, font=font_lbl, width=4, anchor="w").pack(side="left")
        self.gpu_val = tk.Label(gpu_row, text="--%", fg=TEXT_PRIMARY, bg=BG_COLOR, font=font_val)
        self.gpu_val.pack(side="right")

        self.gpu_bar = tk.Canvas(self.container, height=4, bg=BAR_BG, highlightthickness=0)
        self.gpu_bar.pack(fill="x", pady=(1, 5))

        # Network row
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
        if self._docked_hwnd:
            ctypes.windll.user32.SetWindowPos(
                self._hwnd,
                HWND_TOP,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        else:
            prev_hwnd = ctypes.windll.user32.GetWindow(self._hwnd, GW_HWNDPREV)
            if prev_hwnd:
                ctypes.windll.user32.SetWindowPos(
                    self._hwnd,
                    HWND_TOPMOST,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                )

    def _move_and_dock(self, screen_x: int, screen_y: int) -> None:
        """Move widget to screen (x, y) and dock to Shell_TrayWnd if overlapping taskbar."""
        if not self._hwnd:
            self.root.geometry(f"+{screen_x}+{screen_y}")
            return
        self.root.update_idletasks()
        h = self.root.winfo_reqheight()
        tray, t_left, t_top, t_right, t_bottom = _get_taskbar_rect()
        in_taskbar = bool(tray) and (screen_y + h // 2 >= t_top) and (screen_y < t_bottom)

        if in_taskbar:
            if self._docked_hwnd != tray:
                ctypes.windll.user32.SetParent(self._hwnd, tray)
                self._docked_hwnd = tray
            rel_x = screen_x - t_left
            rel_y = screen_y - t_top
            ctypes.windll.user32.SetWindowPos(
                self._hwnd,
                HWND_TOP,
                rel_x,
                rel_y,
                0,
                0,
                SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )
        else:
            if self._docked_hwnd:
                ctypes.windll.user32.SetParent(self._hwnd, 0)
                self._docked_hwnd = 0
            ctypes.windll.user32.SetWindowPos(
                self._hwnd,
                HWND_TOPMOST,
                screen_x,
                screen_y,
                0,
                0,
                SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )

    def _place_initial(self) -> None:
        if self.cfg.x >= 0 and self.cfg.y >= 0:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            w = self.root.winfo_reqwidth()
            h = self.root.winfo_reqheight()
            x = max(0, min(self.cfg.x, sw - w))
            y = max(0, min(self.cfg.y, sh - h))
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
        widget.bind("<ButtonPress-1>", self._on_drag_start)
        widget.bind("<B1-Motion>", self._on_drag_motion)
        widget.bind("<ButtonRelease-1>", self._on_drag_end)
        widget.bind("<Double-Button-1>", self._on_double_click)
        widget.bind("<Button-3>", self._on_right_click)
        for child in widget.winfo_children():
            self._bind_recursive(child)

    def _on_drag_start(self, event: tk.Event) -> None:
        if self.cfg.locked:
            return
        self._dragging = True
        if self._hwnd:
            rect = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
            if self._docked_hwnd:
                ctypes.windll.user32.SetParent(self._hwnd, 0)
                self._docked_hwnd = 0
                ctypes.windll.user32.SetWindowPos(
                    self._hwnd,
                    HWND_TOPMOST,
                    rect.left,
                    rect.top,
                    0,
                    0,
                    SWP_NOSIZE | SWP_NOACTIVATE,
                )
            self._drag_offset_x = event.x_root - rect.left
            self._drag_offset_y = event.y_root - rect.top
        else:
            self._drag_offset_x = event.x_root - self.root.winfo_x()
            self._drag_offset_y = event.y_root - self.root.winfo_y()

    def _on_drag_motion(self, event: tk.Event) -> None:
        if self.cfg.locked or not self._dragging:
            return
        x = event.x_root - self._drag_offset_x
        y = event.y_root - self._drag_offset_y
        if self._hwnd:
            ctypes.windll.user32.SetWindowPos(
                self._hwnd,
                HWND_TOPMOST,
                x,
                y,
                0,
                0,
                SWP_NOSIZE | SWP_NOACTIVATE,
            )
        else:
            self.root.geometry(f"+{x}+{y}")

    def _on_drag_end(self, _event: tk.Event) -> None:
        if self._dragging:
            self._dragging = False
            if self._hwnd:
                rect = wintypes.RECT()
                ctypes.windll.user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
                x, y = rect.left, rect.top
            else:
                x, y = self.root.winfo_x(), self.root.winfo_y()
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
        menu.add_command(
            label="Switch to Detailed View" if self.cfg.compact else "Switch to Compact Taskbar View",
            command=self._toggle_compact,
        )
        menu.add_command(
            label="Speed Unit: Mbps (click for KB/s)" if self.cfg.use_bits else "Speed Unit: KB/s (click for Mbps)",
            command=self._toggle_speed_unit,
        )
        menu.add_separator()

        snap_menu = tk.Menu(menu, tearoff=0, bg="#252830", fg=TEXT_PRIMARY, activebackground="#3b82f6", activeforeground="#ffffff")
        snap_menu.add_command(label="Taskbar Left", command=lambda: self._snap_taskbar_left(save=True))
        snap_menu.add_command(label="Taskbar Right", command=self._snap_taskbar_right)
        snap_menu.add_command(label="Top Left", command=lambda: self._snap_corner("top_left"))
        snap_menu.add_command(label="Top Right", command=lambda: self._snap_corner("top_right"))
        snap_menu.add_command(label="Bottom Right", command=lambda: self._snap_corner("bottom_right"))
        menu.add_cascade(label="Move / Snap To", menu=snap_menu)

        opacity_menu = tk.Menu(menu, tearoff=0, bg="#252830", fg=TEXT_PRIMARY, activebackground="#3b82f6", activeforeground="#ffffff")
        for pct in (100, 94, 85, 75):
            opacity_menu.add_command(label=f"{pct}%", command=lambda p=pct: self._set_opacity(p / 100.0))
        menu.add_cascade(label="Opacity", menu=opacity_menu)

        menu.add_command(
            label="✓ Pin / Lock Position" if self.cfg.locked else "📌 Pin / Lock Position",
            command=self._toggle_lock,
        )
        autostart = is_autostart_enabled()
        menu.add_command(
            label="✓ Run at Windows Startup" if autostart else "Run at Windows Startup",
            command=lambda: set_autostart(not autostart),
        )
        menu.add_separator()
        menu.add_command(label="Hide to Tray", command=self._hide_window)
        menu.add_command(label="Exit", command=self._quit)

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _toggle_compact(self) -> None:
        self.cfg.compact = not self.cfg.compact
        save_config(self.cfg)
        self._build_ui()
        self._bind_events()
        self._keep_topmost()

    def _toggle_speed_unit(self) -> None:
        self.cfg.use_bits = not self.cfg.use_bits
        save_config(self.cfg)

    def _toggle_lock(self) -> None:
        self.cfg.locked = not self.cfg.locked
        save_config(self.cfg)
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
            self.ram_dot.config(fg=ram_col)
            self.ram_val.config(text=f"{m.ram_used_gb:.1f}G ({m.ram_percent:.0f}%)", fg=TEXT_PRIMARY)
            self.gpu_dot.config(fg=gpu_col)
            self.gpu_val.config(text=f"{m.gpu_percent:.0f}%", fg=TEXT_PRIMARY)
            self.down_val.config(text=down_str)
            self.up_val.config(text=up_str)
        else:
            self.ram_val.config(
                text=f"{m.ram_used_gb:.1f}/{m.ram_total_gb:.0f}GB ({m.ram_percent:.0f}%)",
                fg=ram_col if m.ram_percent >= 75 else TEXT_PRIMARY,
            )
            self.gpu_val.config(
                text=f"{m.gpu_percent:.0f}%",
                fg=gpu_col if m.gpu_percent >= 75 else TEXT_PRIMARY,
            )
            self.down_val.config(text=f"↓ {down_str}")
            self.up_val.config(text=f"↑ {up_str}")
            self._update_bar(self.ram_bar, m.ram_percent, ram_col)
            self._update_bar(self.gpu_bar, m.gpu_percent, gpu_col)

    def _topmost_loop(self) -> None:
        if not self._running:
            return
        if self._visible and not self._dragging:
            self._keep_topmost()
        self.root.after(80, self._topmost_loop)

    def _tick(self) -> None:
        if not self._running:
            return
        try:
            m = self.collector.sample()
            self._render_metrics(m)
        except Exception:
            pass
        self.root.after(self.cfg.refresh_ms, self._tick)

    def _quit(self) -> None:
        self._running = False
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


if __name__ == "__main__":
    TaskMonitorApp().run()
