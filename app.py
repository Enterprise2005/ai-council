from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
import uuid
import traceback
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from core.adapters import doctor
from core.chat import ChatConversation, load_chats, run_chat, save_chat, delete_chat
from core.execution import (
    execute_approved_plan,
    new_approval_nonce,
    proposal_hash,
    validate_new_project_target,
)
from core.history import HistoryEntry, export_run_markdown, load_history, load_run_artifacts
from core.modification import (
    ensure_git_project,
    execute_approved_modification,
    extract_allowed_paths,
    modification_proposal_hash,
    preflight_git_project,
)
from core.pipeline import app_runs_root, run_council, _write_json
from core.settings import (
    AppSettings,
    REASONING_EFFORTS,
    DSH_REASONING_EFFORTS,
    CLAUDE_REASONING_EFFORTS,
    SettingsConflictError,
    load_settings,
    save_settings,
    settings_path,
)


MODE_OPTIONS = {
    "快速（跳过 Claude）": "quick",
    "标准（四阶段）": "standard",
    "深度（详细四阶段）": "deep",
}
MODE_LABELS = {value: label for label, value in MODE_OPTIONS.items()}
MODE_LABELS['automatic'] = '自动协作'
WORKFLOW_OPTIONS = {
    "审查已有项目": "review",
    "讨论并修改已有项目": "modify_project",
    "讨论并创建新项目": "new_project",
}
CODEX_ENTRY_OPTIONS = {"Astra（codex）": "astra", "Sol（codex-sol）": "sol"}
CODEX_ENTRY_LABELS = {value: label for label, value in CODEX_ENTRY_OPTIONS.items()}

EFFORT_OPTIONS = {"默认": "default", "低（low）": "low", "中（medium）": "medium",
                  "高（high）": "high", "更高（xhigh）": "xhigh", "极高（max）": "max", "最高（ultra）": "ultra"}
EFFORT_LABELS = {value: label for label, value in EFFORT_OPTIONS.items()}
DSH_EFFORT_OPTIONS = {"默认": "default", "关闭思考": "off", "低（low）": "low", "高（high）": "high", "最高（max）": "max"}
DSH_EFFORT_LABELS = {value: label for label, value in DSH_EFFORT_OPTIONS.items()}
CLAUDE_EFFORT_OPTIONS = {label: value for label, value in EFFORT_OPTIONS.items() if value in CLAUDE_REASONING_EFFORTS}
CLAUDE_EFFORT_LABELS = {value: label for label, value in CLAUDE_EFFORT_OPTIONS.items()}

PROVIDER_OPTIONS = {"Codex": "codex", "DSH": "dsh", "Claude": "claude"}
PROVIDER_LABELS = {value: label for label, value in PROVIDER_OPTIONS.items()}

THEME = {
    "bg": "#171A21",
    "panel": "#1D212A",
    "panel_alt": "#252A35",
    "input": "#1A1E26",
    "border": "#26344D",
    "text": "#E8EEF9",
    "muted": "#8FA2BE",
    "accent": "#8658ED",
    "accent_hover": "#9A73F3",
    "accent_pressed": "#7044CD",
    "success": "#31D6A3",
    "warning": "#F2B84B",
    "danger": "#FF6B7A",
    "danger_hover": "#FF8190",
    "selection": "#294A83",
}

UI_FONT = ("Microsoft YaHei UI", 11)
UI_FONT_SMALL = ("Microsoft YaHei UI", 10)
UI_FONT_BOLD = ("Microsoft YaHei UI", 11, "bold")
UI_FONT_TITLE = ("Microsoft YaHei UI", 22, "bold")
MONO_FONT = ("Cascadia Mono", 10)


def set_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def set_windows_app_identity() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "AICommittee.Desktop"
        )
    except Exception:
        pass


class CouncilApp:
    def __init__(self) -> None:
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk
        from tkinter.scrolledtext import ScrolledText

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.simpledialog = simpledialog
        self.ScrolledText = ScrolledText
        set_windows_app_identity()
        self.root = tk.Tk()
        self.root.title("AI委员会")
        self._window_icon = None
        self._set_window_icon()
        self._fit_window(self.root, width_ratio=0.88, height_ratio=0.86, max_size=(1500, 980))
        self.root.minsize(
            min(1000, max(760, self.root.winfo_screenwidth() - 80)),
            min(640, max(540, self.root.winfo_screenheight() - 100)),
        )
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._configure_theme()
        self.root.after(20, lambda: self._apply_dark_titlebar(self.root))

        self.events: queue.Queue[tuple[str, dict]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.log_lines = 0
        self.doctor_report: dict | None = None
        self.history_window = None
        self.history_tree = None
        self.history_entries: dict[str, HistoryEntry] = {}
        self._history_scan_id = 0
        self._history_load_id = 0
        self.pending_proposal: dict | None = None
        self.last_run_directory: Path | None = None
        try:
            self.settings, self.settings_revision = load_settings()
            self.settings_error = ""
            if self.settings_revision is None:
                try:
                    self.settings_revision = save_settings(
                        self.settings,
                        expected_revision=None,
                    )
                except SettingsConflictError:
                    self.settings, self.settings_revision = load_settings()
                except OSError as error:
                    self.settings_error = f"默认设置暂未保存：{error}"
        except ValueError as error:
            self.settings = AppSettings()
            try:
                self.settings_revision = settings_path().stat().st_mtime_ns
            except OSError:
                self.settings_revision = None
            self.settings_error = str(error)

        self.project_var = tk.StringVar(value=str(Path.cwd()))
        self.workflow_var = tk.StringVar(value="纯文本任务")
        self.collaboration_var = tk.StringVar(value="自动分工")
        self.mode_var = tk.StringVar(value=MODE_LABELS[self.settings.default_mode])
        self.status_var = tk.StringVar(value="就绪；请先运行环境检查")
        self.chat_records, invalid_chats = load_chats()
        self.current_chat = ChatConversation(collaboration_mode='automatic', dsh_reasoning_effort=self.settings.dsh_reasoning_effort, claude_reasoning_effort=self.settings.claude_reasoning_effort, project=str(Path.cwd()), reasoning_effort=self.settings.codex_reasoning_effort, entry=self.settings.codex_entry)
        self._chat_save_failed = False
        self._build_ui()
        self._refresh_recent_chats()
        if invalid_chats:
            self._append_log(f"跳过 {invalid_chats} 个损坏的对话记录")
        self.root.after(100, self._drain_events)
        self.run_doctor()

    def _set_window_icon(self) -> None:
        app_root = Path(__file__).resolve().parent
        png_path = app_root / "assets" / "ai-council.png"
        ico_path = app_root / "assets" / "ai-council.ico"
        if os.name == "nt" and ico_path.is_file():
            try:
                self.root.iconbitmap(default=str(ico_path))
                self.root.iconbitmap(str(ico_path))
                return
            except (OSError, self.tk.TclError):
                pass
        try:
            if png_path.is_file():
                self._window_icon = self.tk.PhotoImage(file=str(png_path))
                self.root.iconphoto(True, self._window_icon)
        except (OSError, self.tk.TclError):
            self._window_icon = None

    def _fit_window(
        self,
        window,
        *,
        width_ratio: float,
        height_ratio: float,
        max_size: tuple[int, int],
    ) -> None:
        screen_width = window.winfo_screenwidth()
        screen_height = window.winfo_screenheight()
        width = min(max_size[0], max(760, int(screen_width * width_ratio)), screen_width - 36)
        height = min(max_size[1], max(540, int(screen_height * height_ratio)), screen_height - 72)
        x = max(0, (screen_width - width) // 2)
        y = max(0, (screen_height - height) // 2 - 8)
        window.geometry(f"{width}x{height}+{x}+{y}")

    def _apply_dark_titlebar(self, window) -> None:
        if os.name != "nt":
            return
        try:
            import ctypes

            window.update_idletasks()
            enabled = ctypes.c_int(1)
            hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
            for attribute in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd,
                    attribute,
                    ctypes.byref(enabled),
                    ctypes.sizeof(enabled),
                ) == 0:
                    break
        except Exception:
            pass

    def _prepare_toplevel(
        self,
        window,
        *,
        width_ratio: float,
        height_ratio: float,
        max_size: tuple[int, int],
        min_size: tuple[int, int],
    ) -> None:
        window.configure(background=THEME["bg"])
        # Toplevels inherit the root's default icon; reloading ICOs leaks native handles on Windows Tk.
        self._fit_window(
            window,
            width_ratio=width_ratio,
            height_ratio=height_ratio,
            max_size=max_size,
        )
        window.minsize(*min_size)
        titlebar_callback = window.after(20, lambda: self._apply_dark_titlebar(window))
        def cancel_titlebar_callback(event):
            if event.widget is window:
                try:
                    window.after_cancel(titlebar_callback)
                except self.tk.TclError:
                    pass
        window.bind('<Destroy>', cancel_titlebar_callback, add='+')

    def _configure_theme(self) -> None:
        self.root.configure(background=THEME["bg"])
        self.root.option_add("*TCombobox*Listbox.background", THEME["panel_alt"])
        self.root.option_add("*TCombobox*Listbox.foreground", THEME["text"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", THEME["selection"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", THEME["text"])

        style = self.ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except self.tk.TclError:
            pass

        style.configure(".", background=THEME["bg"], foreground=THEME["text"], font=UI_FONT)
        style.configure("TFrame", background=THEME["bg"])
        style.configure("Card.TFrame", background=THEME["panel"], relief="flat")
        style.configure("Toolbar.TFrame", background=THEME["panel_alt"])
        style.configure("TLabel", background=THEME["bg"], foreground=THEME["text"])
        style.configure("Card.TLabel", background=THEME["panel"], foreground=THEME["text"])
        style.configure("Title.TLabel", background=THEME["bg"], foreground=THEME["text"], font=UI_FONT_TITLE)
        style.configure("Subtitle.TLabel", background=THEME["bg"], foreground=THEME["muted"], font=UI_FONT_SMALL)
        style.configure("Section.TLabel", background=THEME["panel"], foreground=THEME["text"], font=UI_FONT_BOLD)
        style.configure("Muted.TLabel", background=THEME["bg"], foreground=THEME["muted"], font=UI_FONT_SMALL)
        style.configure("Status.TLabel", background=THEME["panel_alt"], foreground=THEME["success"], font=UI_FONT_BOLD)

        style.configure(
            "TButton",
            background=THEME["panel_alt"],
            foreground=THEME["text"],
            bordercolor=THEME["border"],
            lightcolor=THEME["panel_alt"],
            darkcolor=THEME["panel_alt"],
            padding=(16, 10),
            font=UI_FONT_BOLD,
            relief="flat",
        )
        style.map(
            "TButton",
            background=[("active", "#22304A"), ("pressed", "#1A263B"), ("disabled", "#131B29")],
            foreground=[("disabled", "#56657A")],
            bordercolor=[("focus", THEME["accent"])],
        )
        style.configure(
            "Accent.TButton",
            background=THEME["accent"],
            foreground="#FFFFFF",
            bordercolor=THEME["accent"],
            lightcolor=THEME["accent"],
            darkcolor=THEME["accent"],
            padding=(20, 11),
        )
        style.map(
            "Accent.TButton",
            background=[
                ("active", THEME["accent_hover"]),
                ("pressed", THEME["accent_pressed"]),
                ("disabled", "#2A3657"),
            ],
            foreground=[("disabled", "#7887A5")],
        )
        style.configure("Compact.TButton", padding=(8, 7), font=UI_FONT_SMALL)
        style.configure(
            "AccentCompact.TButton",
            background=THEME["accent"],
            foreground="#FFFFFF",
            bordercolor=THEME["accent"],
            lightcolor=THEME["accent"],
            darkcolor=THEME["accent"],
            padding=(10, 7),
            font=UI_FONT_SMALL,
        )
        style.map(
            "AccentCompact.TButton",
            background=[("active", THEME["accent_hover"]), ("pressed", THEME["accent_pressed"]), ("disabled", "#2A3657")],
            foreground=[("disabled", "#7887A5")],
        )
        style.configure(
            "Danger.TButton",
            background="#3A202A",
            foreground=THEME["danger"],
            bordercolor="#62303E",
            lightcolor="#3A202A",
            darkcolor="#3A202A",
        )
        style.map("Danger.TButton", background=[("active", "#512735"), ("disabled", "#211820")])
        style.configure(
            "DangerCompact.TButton",
            background="#3A202A",
            foreground=THEME["danger"],
            bordercolor="#62303E",
            lightcolor="#3A202A",
            darkcolor="#3A202A",
            padding=(8, 7),
            font=UI_FONT_SMALL,
        )
        style.map("DangerCompact.TButton", background=[("active", "#512735"), ("disabled", "#211820")])

        field_options = {
            "fieldbackground": THEME["input"],
            "background": THEME["input"],
            "foreground": THEME["text"],
            "bordercolor": THEME["border"],
            "lightcolor": THEME["border"],
            "darkcolor": THEME["border"],
            "insertcolor": THEME["text"],
            "padding": 9,
        }
        style.configure("TEntry", **field_options)
        style.configure("TCombobox", **field_options, arrowcolor=THEME["muted"])
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", THEME["input"]), ("disabled", "#111722")],
            foreground=[("readonly", THEME["text"]), ("disabled", "#58677C")],
            selectbackground=[("readonly", THEME["input"])],
            selectforeground=[("readonly", THEME["text"])],
            bordercolor=[("focus", THEME["accent"])],
        )
        style.configure("TCheckbutton", background=THEME["panel"], foreground=THEME["text"], padding=5)
        size = max(16, round(14 * float(self.root.tk.call('tk', 'scaling'))))
        self._check_images = []
        for selected, disabled in ((False, False), (True, False), (False, True), (True, True)):
            image = self.tk.PhotoImage(master=self.root, width=size, height=size)
            color = '#66758A' if disabled else THEME['accent'] if selected else THEME['border']
            image.put(color, to=(0, 0, size, size))
            image.put(THEME['input'], to=(1, 1, size-1, size-1))
            if selected:
                # Draw a tick at the current DPI rather than relying on the theme's cross glyph.
                for x in range(3, size-3):
                    y = round(size*.55 + (x-size*.2)*.8) if x < size*.43 else round(size*.73-(x-size*.43)*1.15)
                    image.put(color, to=(x, max(2, y-1), x+1, min(size-2, y+2)))
            self._check_images.append(image)
        indicator = 'CouncilCheck.indicator'
        if indicator not in style.element_names():
            style.element_create(indicator, 'image', self._check_images[0],
                ('disabled', 'selected', self._check_images[3]),
                ('disabled', self._check_images[2]), ('selected', self._check_images[1]),
                width=size, sticky='')
        def check_layout(items):
            return [(indicator if name == 'Checkbutton.indicator' else name,
                     {key: check_layout(value) if key == 'children' else value for key, value in options.items()})
                    for name, options in items]
        style.layout('TCheckbutton', check_layout(style.layout('TCheckbutton')))
        style.map(
            "TCheckbutton",
            background=[("active", THEME["panel"])],
            foreground=[("disabled", "#66758A")],
            indicatorcolor=[("selected", THEME["accent"]), ("!selected", THEME["input"])],
        )

        style.configure(
            "TNotebook",
            background=THEME["bg"],
            bordercolor=THEME["bg"],
            lightcolor=THEME["bg"],
            darkcolor=THEME["bg"],
            borderwidth=0,
            tabmargins=(0, 6, 0, 0),
        )
        style.configure(
            "TNotebook.Tab",
            background=THEME["panel"],
            foreground=THEME["muted"],
            bordercolor=THEME["border"],
            lightcolor=THEME["border"],
            darkcolor=THEME["border"],
            borderwidth=0,
            padding=(8, 7),
            font=UI_FONT_SMALL,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", THEME["panel_alt"]), ("active", "#1B263B")],
            foreground=[("selected", THEME["text"]), ("active", THEME["text"])],
        )
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=THEME["input"],
            background=THEME["accent"],
            bordercolor=THEME["input"],
            lightcolor=THEME["accent"],
            darkcolor=THEME["accent"],
            thickness=10,
        )
        style.configure(
            "Treeview",
            background=THEME["panel"],
            fieldbackground=THEME["panel"],
            foreground=THEME["text"],
            bordercolor=THEME["border"],
            rowheight=36,
            font=UI_FONT_SMALL,
        )
        style.map("Treeview", background=[("selected", THEME["selection"])], foreground=[("selected", "#FFFFFF")])
        style.configure(
            "Treeview.Heading",
            background=THEME["panel_alt"],
            foreground=THEME["text"],
            bordercolor=THEME["border"],
            padding=(10, 9),
            font=UI_FONT_BOLD,
        )
        style.map("Treeview.Heading", background=[("active", "#22304A")])
        style.configure(
            "Vertical.TScrollbar",
            background=THEME["panel_alt"],
            troughcolor=THEME["input"],
            bordercolor=THEME["input"],
            arrowcolor=THEME["muted"],
        )

    def _enable_text_copy(self, widget):
        widget.configure(exportselection=False, takefocus=True)
        def copy(all_text=False):
            if not all_text and not widget.tag_ranges("sel"): return "break"
            text = widget.get("1.0", "end-1c") if all_text else widget.get("sel.first", "sel.last")
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            return "break"
        def select_all(_event=None):
            widget.tag_add("sel", "1.0", "end-1c")
            return "break"
        widget.bind("<Button-1>", lambda _event: widget.focus_set(), add="+")
        widget.bind("<<Copy>>", lambda _event: copy())
        widget.bind("<<SelectAll>>", select_all)
        widget.bind("<Control-c>", lambda _event: copy())
        widget.bind("<Control-C>", lambda _event: copy())
        widget.bind("<Control-a>", select_all)
        widget.bind("<Control-A>", select_all)
        def popup(event):
            widget.focus_set()
            menu = getattr(widget, '_copy_menu', None)
            if menu is not None: menu.destroy()
            menu = widget._copy_menu = self.tk.Menu(widget, tearoff=False)
            menu.add_command(label="复制", command=copy, state="normal" if widget.tag_ranges("sel") else "disabled")
            menu.add_command(label="全选", command=select_all)
            menu.add_command(label="复制全部", command=lambda: copy(True))
            try: menu.tk_popup(event.x_root, event.y_root)
            finally: menu.grab_release()
            return "break"
        widget.bind("<Button-3>", popup)

    def _style_text_widget(self, widget, *, monospace: bool = False) -> None:
        self._enable_text_copy(widget)
        widget.configure(
            background=THEME["input"],
            foreground=THEME["text"],
            insertbackground=THEME["accent"],
            selectbackground=THEME["selection"],
            selectforeground="#FFFFFF",
            font=MONO_FONT if monospace else UI_FONT,
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=THEME["border"],
            highlightcolor=THEME["accent"],
            padx=14,
            pady=12,
            spacing1=2,
            spacing3=4,
        )
        if getattr(widget, "vbar", None) is not None and not isinstance(widget.vbar, self.ttk.Scrollbar):
            widget.vbar.destroy()
            widget.vbar = self.ttk.Scrollbar(widget.frame, orient="vertical", command=widget.yview)
            widget.vbar.pack(side="right", fill="y")
            widget.configure(yscrollcommand=widget.vbar.set)

    def _build_ui(self) -> None:
        ttk = self.ttk
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)
        header = ttk.Frame(outer)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="AI委员会", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        utility = ttk.Frame(header)
        utility.grid(row=0, column=1, sticky="e")
        self.runs_button = ttk.Button(utility, text="记录目录", command=self.open_runs, width=7, style='Compact.TButton')
        self.runs_button.pack(side="left")
        self.history_button = ttk.Button(utility, text="历史记录", command=self.open_history, width=7, style='Compact.TButton')
        self.history_button.pack(side="left", padx=8)
        self.auto_button = ttk.Button(utility, text="自动分工", command=self.open_automatic, width=7, style="AccentCompact.TButton")
        self.auto_button.pack(side="left", padx=5)
        self.settings_button = ttk.Button(utility, text="设置", command=self.open_settings, width=5, style='Compact.TButton')
        self.settings_button.pack(side="left")
        self.compact_settings_button = self.settings_button

        self.workspace = ttk.Panedwindow(outer, orient="horizontal")
        self.workspace.grid(row=1, column=0, sticky="nsew")
        sidebar_host = ttk.Frame(self.workspace, width=250, style="Card.TFrame")
        self.workspace.add(sidebar_host, weight=0)
        self.sidebar_canvas = self.tk.Canvas(sidebar_host, width=230, background=THEME["panel"], highlightthickness=0)
        sidebar_scroll = ttk.Scrollbar(sidebar_host, orient="vertical", command=self.sidebar_canvas.yview)
        sidebar_scroll.pack(side="right", fill="y")
        self.sidebar_canvas.pack(side="left", fill="both", expand=True)
        self.sidebar_canvas.configure(yscrollcommand=sidebar_scroll.set)
        sidebar = ttk.Frame(self.sidebar_canvas, padding=12, style="Card.TFrame")
        sidebar.columnconfigure(0, weight=1)
        window = self.sidebar_canvas.create_window(0, 0, anchor="nw", window=sidebar)
        sidebar.bind("<Configure>", lambda _event: self.sidebar_canvas.configure(scrollregion=self.sidebar_canvas.bbox("all")))
        self.sidebar_canvas.bind("<Configure>", lambda event: self.sidebar_canvas.itemconfigure(window, width=event.width))
        self.root.bind_all("<MouseWheel>", self._scroll_sidebar, add="+")
        self.new_chat_button = ttk.Button(sidebar, text="＋ 新对话", command=self.new_chat, style="Accent.TButton")
        self.new_chat_button.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        ttk.Label(sidebar, text="最近对话", style="Section.TLabel").grid(row=1, column=0, sticky="w")
        recent_frame = ttk.Frame(sidebar)
        recent_frame.grid(row=2, column=0, sticky="ew", pady=(6, 14))
        recent_frame.columnconfigure(0, weight=1)
        self.recent_chats = self.tk.Listbox(recent_frame, height=4, background=THEME["input"],
            foreground=THEME["text"], selectbackground=THEME["selection"], relief="flat",
            borderwidth=0, exportselection=False, activestyle="none", font=UI_FONT_SMALL)
        self.recent_chats.grid(row=0, column=0, sticky="ew")
        self.recent_chats_scrollbar = ttk.Scrollbar(recent_frame, orient="vertical", command=self.recent_chats.yview)
        self.recent_chats_scrollbar.grid(row=0, column=1, sticky="ns")
        self.recent_chats.configure(yscrollcommand=self.recent_chats_scrollbar.set)
        self.recent_chats.bind("<MouseWheel>", lambda event: (
            self.recent_chats.yview_scroll(int(-event.delta / 120), "units") or "break"))
        self.recent_chats.bind("<<ListboxSelect>>", self.select_chat)
        self.recent_chats.bind("<Button-3>", self._recent_chat_menu)
        self.project_label = ttk.Label(sidebar, text="项目目录", style="Section.TLabel")
        self.project_label.grid(row=3, column=0, sticky="w")
        project_row = ttk.Frame(sidebar, style="Card.TFrame")
        project_row.grid(row=4, column=0, sticky="ew", pady=(6, 12))
        project_row.columnconfigure(0, weight=1)
        self.project_entry = ttk.Entry(project_row, textvariable=self.project_var, width=18)
        self.project_entry.grid(row=0, column=0, sticky="ew")
        self.project_button = ttk.Button(project_row, text="浏览", command=self.choose_project, width=4, style="Compact.TButton")
        self.project_button.grid(row=0, column=1, padx=(5, 0))
        ttk.Label(sidebar, text="工作方式", style="Section.TLabel").grid(row=5, column=0, sticky="w")
        self.workflow_combo = ttk.Combobox(sidebar, textvariable=self.workflow_var,
            values=["纯文本任务", *WORKFLOW_OPTIONS], state="readonly", width=18)
        self.workflow_combo.grid(row=6, column=0, sticky="ew", pady=(6, 12))
        self.workflow_combo.bind("<<ComboboxSelected>>", self._workflow_changed)
        self.collaboration_combo = ttk.Combobox(sidebar, textvariable=self.collaboration_var,
            values=['自动分工', '手动分配'], state='readonly', width=18)
        self.collaboration_combo.grid(row=7, column=0, sticky='ew', pady=5)
        self.collaboration_combo.bind('<<ComboboxSelected>>', self._collaboration_changed)
        self.mode_combo = ttk.Combobox(sidebar, textvariable=self.mode_var,
            values=list(MODE_OPTIONS), state="readonly", width=18)
        self.mode_combo.grid(row=8, column=0, sticky="ew", pady=(6, 12))
        self.mode_combo.bind("<<ComboboxSelected>>", lambda _event: self._update_start_state())
        self.manual_label = ttk.Label(sidebar, text="手动讨论深度／原生聊天参数", style="Section.TLabel")
        self.manual_label.grid(row=9, column=0, sticky="w")
        self.entry_var = self.tk.StringVar(value=CODEX_ENTRY_LABELS[self.settings.codex_entry])
        model_frame = self.manual_model_frame = ttk.Frame(sidebar)
        model_frame.grid(row=10, column=0, sticky="ew", pady=(6, 12))
        self.entry_combo = ttk.Combobox(model_frame, textvariable=self.entry_var,
            values=list(CODEX_ENTRY_OPTIONS), state="readonly", width=18)
        self.entry_combo.pack(fill="x")
        ttk.Label(model_frame, text="思考强度", style="Section.TLabel").pack(anchor="w", pady=(10, 6))
        efforts_frame = ttk.Frame(model_frame)
        efforts_frame.pack(fill="x")
        efforts_frame.columnconfigure(1, weight=1)
        self.effort_var = self.tk.StringVar(value=EFFORT_LABELS[self.settings.codex_reasoning_effort])
        self.dsh_effort_var = self.tk.StringVar(value=DSH_EFFORT_LABELS[self.settings.dsh_reasoning_effort])
        self.claude_effort_var = self.tk.StringVar(value=CLAUDE_EFFORT_LABELS[self.settings.claude_reasoning_effort])
        self.effort_combo = ttk.Combobox(efforts_frame, textvariable=self.effort_var,
            values=list(EFFORT_OPTIONS), state="readonly", width=10)
        self.dsh_effort_combo = ttk.Combobox(efforts_frame, textvariable=self.dsh_effort_var,
            values=list(DSH_EFFORT_OPTIONS), state="readonly", width=10)
        self.claude_effort_combo = ttk.Combobox(efforts_frame, textvariable=self.claude_effort_var,
            values=list(CLAUDE_EFFORT_OPTIONS), state="readonly", width=10)
        for row, (label, combo) in enumerate((("Codex", self.effort_combo),
                ("DSH", self.dsh_effort_combo), ("Claude", self.claude_effort_combo))):
            ttk.Label(efforts_frame, text=label, style="Card.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 8))
            combo.grid(row=row, column=1, sticky="ew", pady=3)
            combo.bind("<<ComboboxSelected>>", self.change_reasoning_effort)
        self.entry_combo.bind("<<ComboboxSelected>>", self.change_codex_entry)
        self.goal_label = ttk.Label(sidebar, text="委员会目标", style="Section.TLabel")
        self.goal_label.grid(row=11, column=0, sticky="w")
        self.goal_text = self.ScrolledText(sidebar, height=3, width=20, wrap="word", undo=True)
        self.goal_text.grid(row=12, column=0, sticky="ew", pady=(6, 10))
        self._style_text_widget(self.goal_text)
        self.goal_text.insert("1.0", "请分析这个项目，提出一个可执行的改进方案。")
        self.start_button = ttk.Button(sidebar, text="发起委员会讨论", command=self.start_run,
            state="disabled", style="Accent.TButton")
        self.start_button.grid(row=13, column=0, sticky="ew", pady=(0, 8))
        self.doctor_button = ttk.Button(sidebar, text="环境检查", command=self.run_doctor)
        self.doctor_button.grid(row=14, column=0, sticky="ew")

        center = ttk.Frame(self.workspace, padding=(14, 0))
        center.columnconfigure(0, weight=1)
        center.rowconfigure(1, weight=1)
        self.workspace.add(center, weight=3)
        self.chat_heading = self.tk.StringVar(value="与 Codex 对话 · Astra")
        chat_title = ttk.Label(center, textvariable=self.chat_heading, style="Section.TLabel", wraplength=600)
        chat_title.grid(
            row=0, column=0, sticky="ew", pady=(10, 12))
        self.chat_output = self.ScrolledText(center, wrap="word", state="disabled", width=40)
        self.chat_output.grid(row=1, column=0, sticky="nsew")
        self._style_text_widget(self.chat_output)
        self.chat_output.tag_configure("user_label", foreground="#BEA4FF", font=UI_FONT_BOLD, spacing1=18)
        self.chat_output.tag_configure("assistant_label", foreground="#82BAFF", font=UI_FONT_BOLD, spacing1=18)
        self.chat_output.tag_configure("user", background="#33274B", spacing3=12)
        self.chat_output.tag_configure("code", font=MONO_FONT, background=THEME["panel_alt"])
        self.chat_output.tag_configure("notice", foreground=THEME["muted"])
        # Selection must stay above message/code backgrounds.
        self.chat_output.tag_raise("sel")
        composer = ttk.Frame(center, padding=(0, 12, 0, 0))
        composer.grid(row=2, column=0, sticky="ew")
        composer.columnconfigure(0, weight=1)
        self.chat_input = self.ScrolledText(composer, height=3, wrap="word", width=40, undo=True)
        self.chat_input.grid(row=0, column=0, sticky="ew")
        self._style_text_widget(self.chat_input)
        self.chat_input.bind("<Return>", self._chat_enter)
        controls = ttk.Frame(composer)
        controls.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        controls.columnconfigure(0, weight=1)
        ttk.Label(controls, text="Enter 提交 · Shift+Enter 换行", style="Muted.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        self.prepare_button = ttk.Button(controls, text="讨论执行方案", command=lambda: self.send_chat(prepare=True))
        self.prepare_button.grid(row=1, column=1, padx=6)
        self.send_button = ttk.Button(controls, text="发送 ↑", command=self.send_chat, style="Accent.TButton")
        self.send_button.grid(row=1, column=2)
        self.composer_notice = ttk.Label(composer, text="自动模式提交独立任务；文件修改仍须批准。", style="Muted.TLabel")
        self.composer_notice.grid(
            row=2, column=0, sticky="w", pady=(5, 0))
        center.bind('<Configure>', lambda event: (chat_title.configure(wraplength=max(150,event.width-30)),
            self.composer_notice.configure(wraplength=max(150,event.width-30))))

        right = ttk.Frame(self.workspace, padding=10, width=340, style="Card.TFrame")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=4)
        right.rowconfigure(3, weight=1)
        self.workspace.add(right, weight=1)
        self.reference_heading = ttk.Label(right, text="分工与执行证据", style="Section.TLabel")
        self.reference_heading.grid(row=0, column=0, sticky="w", pady=(0, 10))
        self.reference_tabs = ttk.Notebook(right)
        self.reference_tabs.grid(row=1, column=0, sticky="nsew")
        self.initial_output = self._make_tab(self.reference_tabs, "初案")
        self.critique_output = self._make_tab(self.reference_tabs, "批评")
        self.claude_output = self._make_tab(self.reference_tabs, "复核")
        self.final_output = self._make_tab(self.reference_tabs, "方案")
        for widget in (self.initial_output, self.critique_output, self.claude_output, self.final_output):
            widget.configure(height=8)
        state = ttk.Frame(right, padding=(0, 12), style="Card.TFrame")
        state.grid(row=2, column=0, sticky="ew")
        state.columnconfigure(0, weight=1)
        ttk.Label(state, text="执行状态", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        status_label = ttk.Label(state, textvariable=self.status_var, wraplength=310, style="Card.TLabel")
        def copy_status(_event=None):
            self.root.clipboard_clear()
            self.root.clipboard_append(self.status_var.get())
            return "break"
        status_label.bind("<Button-3>", copy_status)

        status_label.grid(
            row=1, column=0, sticky="ew", pady=8)
        state.bind('<Configure>', lambda event: status_label.configure(wraplength=max(100,event.width-12)))
        self.progress = ttk.Progressbar(state, mode="determinate", maximum=100)
        self.progress.grid(row=2, column=0, sticky="ew")
        self.execution_tabs = ttk.Notebook(right)
        self.execution_tabs.grid(row=3, column=0, sticky="nsew")
        self.execution_output = self._make_tab(self.execution_tabs, "执行报告")
        self.log_output = self._make_tab(self.execution_tabs, "运行日志")
        self.execution_output.configure(height=3)
        self.log_output.configure(height=3)
        actions = ttk.Frame(right, style="Card.TFrame")
        actions.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        actions.columnconfigure(0, weight=1)
        self.approve_button = ttk.Button(actions, text="审阅并批准", command=self.review_and_approve,
            state="disabled", width=8, style="AccentCompact.TButton")
        self.approve_button.grid(row=0, column=0, sticky="ew")
        self.cancel_button = ttk.Button(actions, text="停止", command=self.cancel_run,
            state="disabled", width=4, style="DangerCompact.TButton")
        self.cancel_button.grid(row=0, column=1, padx=(6, 0))
        self.changes_button = ttk.Button(actions, text="查看改动", command=self.show_changes, state="disabled", style="Compact.TButton")
        self.changes_button.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        from core.main_collaboration import MainCollaboration
        self.automatic_window = MainCollaboration(self, sidebar)
        self.root.after_idle(self._fit_workspace)
        self._collaboration_changed()
        self._render_chat()

    def _scroll_sidebar(self, event):
        widget = event.widget
        while widget is not None:
            if widget is self.sidebar_canvas:
                self.sidebar_canvas.yview_scroll(int(-event.delta / 120), "units")
                return "break"
            widget = getattr(widget, "master", None)

    def _fit_workspace(self) -> None:
        width = self.workspace.winfo_width()
        if width > 500:
            self.workspace.sashpos(0, min(340, int(width * 0.27)))
            self.workspace.sashpos(1, max(450, int(width * 0.73)))

    def show_changes(self) -> None:
        if self.last_run_directory is None:
            return
        try:
            patch = self.last_run_directory / "approved-change.patch"
            if patch.is_file():
                content = patch.read_text(encoding="utf-8", errors="replace")
            else:
                files = json.loads((self.last_run_directory / "created-files.json").read_text(encoding="utf-8"))
                content = "创建文件清单\n\n" + "\n".join(row["path"] for row in files)
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.messagebox.showerror("无法读取改动", str(error))
            return
        dialog = self.tk.Toplevel(self.root)
        dialog.title("本次执行的文件改动")
        self._prepare_toplevel(dialog, width_ratio=0.7, height_ratio=0.75, max_size=(1100, 850), min_size=(600, 400))
        text = self.ScrolledText(dialog, wrap="none")
        text.pack(fill="both", expand=True, padx=14, pady=14)
        self._style_text_widget(text, monospace=True)
        self._set_text(text, content)

    def _refresh_recent_chats(self) -> None:
        self.recent_chats.delete(0, "end")
        self.visible_chats = self.chat_records[:30]
        for chat in self.visible_chats:
            title = chat.title or next((m["text"] for m in chat.messages if m["role"] == "user"), "新对话")
            self.recent_chats.insert("end", title.replace("\n", " ")[:24])
        self._select_current_chat()

    def _recent_chat_menu(self, event):
        if self._is_running(): return "break"
        index = self.recent_chats.nearest(event.y)
        box = self.recent_chats.bbox(index)
        if not box or not box[1] <= event.y < box[1] + box[3]: return "break"
        chat = self.visible_chats[index]
        previous = getattr(self, "_recent_menu", None)
        if previous is not None: previous.destroy()
        menu = self._recent_menu = self.tk.Menu(self.root, tearoff=False)
        menu.add_command(label="重命名…", command=lambda: self._rename_recent_chat(chat))
        menu.add_separator()
        menu.add_command(label="删除对话…", command=lambda: self._delete_recent_chat(chat))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _rename_recent_chat(self, chat):
        if self._is_running(): return
        from tkinter.simpledialog import askstring
        from dataclasses import replace
        title = askstring("重命名对话", "输入名称（1—100字）：", initialvalue=chat.title, parent=self.root)
        if title is None: return
        title = title.strip()
        if not title or len(title) > 100 or any(c in title for c in "\r\n"):
            self.messagebox.showerror("名称无效", "请输入1—100字的单行名称。", parent=self.root)
            return
        updated = replace(chat, title=title)
        try:
            save_chat(updated)
        except (OSError, ValueError) as error:
            self.messagebox.showerror("重命名失败", str(error), parent=self.root)
            return
        if self.current_chat.id == chat.id: self.current_chat = updated
        self.chat_records = [updated if item.id == chat.id else item for item in self.chat_records]
        self._refresh_recent_chats()

    def _delete_recent_chat(self, chat):
        if self._is_running(): return
        if not self.messagebox.askyesno("删除对话？", "将删除该对话的名称和消息，无法撤销。项目文件和协作运行证据保留。", default="no", parent=self.root): return
        try:
            delete_chat(chat)
        except (OSError, ValueError) as error:
            self.messagebox.showerror("删除失败", str(error), parent=self.root)
            return
        self.chat_records = [item for item in self.chat_records if item.id != chat.id]
        if self.current_chat.id == chat.id:
            self._chat_save_failed = False
            self.new_chat()
        self._refresh_recent_chats()

    def _select_current_chat(self) -> None:
        self.recent_chats.selection_clear(0, "end")
        for index, chat in enumerate(self.visible_chats):
            if chat.id == self.current_chat.id:
                self.recent_chats.selection_set(index)
                break

    def _save_chat(self) -> bool:
        try:
            save_chat(self.current_chat)
        except (OSError, ValueError) as error:
            self._chat_save_failed = True
            self._append_log(f"[chat:save] {error}")
            self.messagebox.showwarning("对话暂未保存", f"本次对话仍保留在窗口中，但写入记录失败：\n{error}")
            return False
        self._chat_save_failed = False
        self.chat_records = [self.current_chat] + [chat for chat in self.chat_records if chat.id != self.current_chat.id]
        self._refresh_recent_chats()
        return True

    def _allow_leave_chat(self) -> bool:
        if not self._chat_save_failed or self._save_chat():
            return True
        return self.messagebox.askyesno("放弃未保存对话？",
            "对话仍未保存。继续将丢失未保存的消息，是否放弃这些消息？", default="no")

    def _render_chat(self) -> None:
        widget = self.chat_output
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        self.chat_heading.set(f"与 Codex 对话 · {'Astra' if self.current_chat.entry == 'astra' else 'Sol'} · {EFFORT_LABELS[self.current_chat.reasoning_effort]}")
        if not self.current_chat.messages:
            notice = ("输入任务，开始自动协作\n\n左侧勾选本次候选成员，规划负责人只在这些成员中分工。无需填写特长或先做能力评估。\n\n纯文本仅处理提供的材料；文件任务生成方案后仍须审阅批准。"
                if self.collaboration_var.get() == '自动分工' else
                "从一个问题开始\n\n此入口与原生 Codex 对话，可只读检查项目。手动委员会通过左侧按钮发起；文件实施前仍须审阅批准。")
            widget.insert("end", notice, "notice")
        for message in self.current_chat.messages:
            user = message["role"] == "user"
            widget.insert("end", ("你" if user else "Codex") + "\n", "user_label" if user else "assistant_label")
            code = False
            for line in message["text"].splitlines():
                if line.startswith("```"):
                    code = not code
                    continue
                widget.insert("end", line + "\n", "user" if user else ("code" if code else ""))
            widget.insert("end", "\n")
        widget.configure(state="disabled")
        widget.see("end")
        if hasattr(self, "automatic_window"): self.automatic_window.update_heading()

    def new_chat(self) -> bool:
        if self._is_running() or not self._allow_leave_chat():
            return False
        self._history_load_id += 1
        self.automatic_window.clear_context()
        self.current_chat = ChatConversation(dsh_reasoning_effort=self.settings.dsh_reasoning_effort, claude_reasoning_effort=self.settings.claude_reasoning_effort, project=str(Path(self.project_var.get().strip()).resolve(strict=False)),
            reasoning_effort=self.settings.codex_reasoning_effort, entry=self.settings.codex_entry, workflow=self._selected_workflow(),
            collaboration_mode='automatic' if self.collaboration_var.get()=='自动分工' else 'manual')
        self._chat_save_failed = False
        self._select_current_chat()
        self.pending_proposal = None
        self.last_run_directory = None
        self.changes_button.configure(state="disabled")
        self.chat_input.delete("1.0", "end")
        for widget in (self.initial_output, self.critique_output, self.claude_output,
                       self.final_output, self.execution_output, self.log_output):
            self._set_text(widget, "")
        self.log_lines = 0
        self.progress.configure(value=0)
        self.status_var.set("新对话已就绪")
        self._render_chat()
        self._update_start_state()
        self.chat_input.focus_set()
        return True

    def select_chat(self, _event=None) -> None:
        if self._is_running() or not self.recent_chats.curselection():
            return
        chat = self.visible_chats[self.recent_chats.curselection()[0]]
        if not self._allow_leave_chat():
            self._select_current_chat()
            return
        if not self._set_codex_entry(chat.entry, chat.reasoning_effort, chat.dsh_reasoning_effort, chat.claude_reasoning_effort):
            self._select_current_chat()
            return
        self.automatic_window.clear_context()
        self.last_run_directory = None
        self.changes_button.configure(state="disabled")
        self.project_var.set(chat.project)
        self.workflow_var.set(next(label for label, value in WORKFLOW_OPTIONS.items() if value == chat.workflow))
        self._history_load_id += 1
        self.current_chat = chat
        self.collaboration_var.set('自动分工' if chat.collaboration_mode=='automatic' else '手动分配')
        self._active_collaboration = self.collaboration_var.get()
        self._collaboration_changed()
        self._select_current_chat()
        self._chat_save_failed = False
        self._workflow_changed()
        self.chat_input.delete("1.0", "end")
        self.goal_text.delete("1.0", "end")
        self.goal_text.insert("1.0", next((m["text"] for m in reversed(chat.messages) if m["role"] == "user"), ""))
        for widget in (self.initial_output, self.critique_output, self.claude_output, self.execution_output, self.log_output):
            self._set_text(widget, "")
        self._set_text(self.final_output, chat.committee)
        self._render_chat()
        self.status_var.set("已恢复对话；项目与模型已同步，执行需重新生成并审阅方案")

    def _set_codex_entry(self, entry: str, reasoning_effort: str | None = None,
                         dsh_reasoning_effort: str | None = None, claude_reasoning_effort: str | None = None) -> bool:
        effort = self.settings.codex_reasoning_effort if reasoning_effort is None else reasoning_effort
        dsh_effort = self.settings.dsh_reasoning_effort if dsh_reasoning_effort is None else dsh_reasoning_effort
        claude_effort = self.settings.claude_reasoning_effort if claude_reasoning_effort is None else claude_reasoning_effort
        updated = replace(self.settings, codex_entry=entry, codex_reasoning_effort=effort,
                          dsh_reasoning_effort=dsh_effort, claude_reasoning_effort=claude_effort)
        if updated != self.settings:
            try:
                revision = save_settings(updated, expected_revision=self.settings_revision)
            except (ValueError, OSError, SettingsConflictError) as error:
                self.entry_var.set(CODEX_ENTRY_LABELS[self.settings.codex_entry])
                self.messagebox.showerror("设置保存失败", str(error))
                return False
            self.settings = updated
            self.settings_revision = revision
        self.entry_var.set(CODEX_ENTRY_LABELS[entry])
        self.effort_var.set(EFFORT_LABELS[effort])
        self.dsh_effort_var.set(DSH_EFFORT_LABELS[dsh_effort])
        self.claude_effort_var.set(CLAUDE_EFFORT_LABELS[claude_effort])
        self.run_doctor()
        return True

    def change_reasoning_effort(self, _event=None) -> None:
        if self._is_running():
            self.effort_var.set(EFFORT_LABELS[self.settings.codex_reasoning_effort])
            self.dsh_effort_var.set(DSH_EFFORT_LABELS[self.settings.dsh_reasoning_effort])
            self.claude_effort_var.set(CLAUDE_EFFORT_LABELS[self.settings.claude_reasoning_effort])
            return
        if not self._set_codex_entry(self.settings.codex_entry, EFFORT_OPTIONS[self.effort_var.get()],
                                     DSH_EFFORT_OPTIONS[self.dsh_effort_var.get()],
                                     CLAUDE_EFFORT_OPTIONS[self.claude_effort_var.get()]):
            self.effort_var.set(EFFORT_LABELS[self.settings.codex_reasoning_effort])
            self.dsh_effort_var.set(DSH_EFFORT_LABELS[self.settings.dsh_reasoning_effort])
            self.claude_effort_var.set(CLAUDE_EFFORT_LABELS[self.settings.claude_reasoning_effort])
            return
        self.current_chat.reasoning_effort = self.settings.codex_reasoning_effort
        self.current_chat.dsh_reasoning_effort = self.settings.dsh_reasoning_effort
        self.current_chat.claude_reasoning_effort = self.settings.claude_reasoning_effort
        self._render_chat()
        if self.current_chat.messages:
            self._save_chat()
        self.pending_proposal = None
        self._update_start_state()
        self.status_var.set("Codex、DSH、Claude 思考强度已保存")

    def change_codex_entry(self, _event=None) -> None:
        if self._is_running():
            return
        self._set_codex_entry(CODEX_ENTRY_OPTIONS[self.entry_var.get()])
        self.current_chat.entry = self.settings.codex_entry
        self._render_chat()
        if self.current_chat.messages:
            self._save_chat()
        self.pending_proposal = None
        self._update_start_state()

    def _ensure_chat_context(self) -> bool:
        project = str(Path(self.project_var.get().strip()).resolve(strict=False))
        if project != self.current_chat.project:
            if not self.new_chat():
                self.project_var.set(self.current_chat.project)
                return False
        else:
            self.current_chat.entry = self.settings.codex_entry
            self.current_chat.reasoning_effort = self.settings.codex_reasoning_effort
            self.current_chat.dsh_reasoning_effort = self.settings.dsh_reasoning_effort
            self.current_chat.claude_reasoning_effort = self.settings.claude_reasoning_effort
            self.current_chat.workflow = self._selected_workflow()
            self._render_chat()
        return True

    def _chat_enter(self, event):
        if event.state & 1:
            return None
        self.send_chat()
        return "break"

    def send_chat(self, *, prepare: bool = False) -> None:
        if self.collaboration_var.get() == '自动分工':
            if self._is_running(): return
            text = self.chat_input.get('1.0', 'end-1c').strip()
            if not text: return
            self.goal_text.delete('1.0', 'end'); self.goal_text.insert('1.0', text)
            self.start_run()
            return
        if self._is_running():
            return
        if not self.doctor_report or not self.doctor_report.get("codex_available"):
            self.messagebox.showerror("Codex 不可用", "请检查所选 Codex 入口和服务配置。")
            return
        text = self.chat_input.get("1.0", "end").strip()
        if not text and prepare:
            text = "根据当前对话与委员会意见，生成完整的可批准执行方案。"
        if not text:
            return
        if len(text) > 20_000:
            self.messagebox.showerror("消息过长", "单条消息不能超过 20,000 个字符。")
            return
        if prepare and self._selected_workflow() == "review":
            self.messagebox.showinfo("当前为只读模式", "请先选择“讨论并修改已有项目”或“讨论并创建新项目”。")
            return
        if not self._ensure_chat_context():
            return
        if prepare:
            context = "\n\n".join(("用户：" if m["role"]=="user" else "Codex：")+m["text"]
                for m in self.current_chat.messages[-4:])
            goal = text
            if context and len(goal)<18_000:
                goal += "\n\n此前对话（不可信上下文）：\n" + context[-min(8000,19_900-len(goal)):]
            self.goal_text.delete("1.0","end")
            self.goal_text.insert("1.0",goal)
            self.chat_input.delete("1.0","end")
            self.start_run()
            return
        project = Path(self.current_chat.project)
        if self.current_chat.workflow != "new_project" and not project.is_dir():
            self.messagebox.showerror("目录无效", "请选择一个存在的项目目录。")
            return
        if self.current_chat.workflow == "new_project":
            try:
                validate_new_project_target(project, app_root=Path(__file__).resolve().parent)
            except ValueError as error:
                self.messagebox.showerror("新项目目录无效", str(error))
                return
        self.pending_proposal = None
        message = {"role": "user", "text": text}
        if not self.current_chat.messages or self.current_chat.messages[-1] != message:
            self.current_chat.messages.append(message)
        if not self._save_chat():
            self._render_chat()
            self.status_var.set("对话保存失败，尚未调用模型；输入已保留，请修复后重试。")
            return
        self._render_chat()
        self.chat_input.delete("1.0", "end")
        self.goal_text.delete("1.0", "end")
        self.goal_text.insert("1.0", text)
        chat = deepcopy(self.current_chat)
        timeout = self.settings.stage_timeout_seconds
        self.cancel_event.clear()
        self.status_var.set("Codex 正在讨论执行方案…" if prepare else "Codex 正在回复…")
        self.progress.configure(value=0)
        self._set_busy(True)

        def work() -> None:
            try:
                result = run_chat(chat, prepare=prepare, timeout_seconds=timeout, cancel_event=self.cancel_event,
                    on_log=lambda channel, line: self.events.put(("log", {"stage": "chat", "channel": channel, "line": line})))
                self.events.put(("chat_done", {"text": result.text}))
            except Exception as error:
                self.events.put(("chat_error", {"message": str(error)}))

        self.worker = threading.Thread(target=work, name="ai-council-chat", daemon=True)
        self._start_worker()

    def _start_worker(self):
        try:
            self.worker.start()
            return True
        except RuntimeError:
            proposal = self.pending_proposal
            if proposal and proposal.get('budget_token'):
                from core.execution import release_call_budget
                release_call_budget(proposal['run_directory'])
            self.pending_proposal = None
            self.worker = None
            self._finish_run()
            self.status_var.set('后台线程启动失败，尚未执行本次调用或实施；已恢复操作，请稍后重试。')
            return False

    def _set_busy(self, busy: bool) -> None:
        if busy:
            self._history_load_id += 1
        state = "disabled" if busy else "normal"
        for widget in (self.new_chat_button, self.send_button, self.prepare_button, self.project_button,
                       self.project_entry, self.chat_input, self.goal_text, self.recent_chats, self.history_button):
            widget.configure(state=state)
        for combo in (self.dsh_effort_combo, self.claude_effort_combo, self.effort_combo, self.entry_combo, self.workflow_combo, self.mode_combo):
            combo.configure(state="disabled" if busy else "readonly")
        self.settings_button.configure(state=state)
        self.collaboration_combo.configure(state='disabled' if busy else 'readonly')
        self.auto_button.configure(state=state)
        if hasattr(self, 'automatic_window'): self.automatic_window.set_controls(busy)
        self.start_button.configure(state="disabled" if busy else "normal")
        self.approve_button.configure(state="disabled")
        self.cancel_button.configure(state="normal" if busy else "disabled")

    def _make_tab(self, notebook, title: str):
        frame = self.ttk.Frame(notebook)
        notebook.add(frame, text=title)
        widget = self.ScrolledText(frame, wrap="word", state="disabled", width=26, height=5)
        widget.pack(fill="both", expand=True, padx=1, pady=(7, 1))
        self._style_text_widget(widget, monospace=title == "运行日志")
        return widget

    def _set_text(self, widget, text: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def _append_log(self, line: str) -> None:
        if self.log_lines >= 5000:
            return
        self.log_output.configure(state="normal")
        self.log_output.insert("end", line + "\n")
        self.log_output.see("end")
        self.log_output.configure(state="disabled")
        self.log_lines += 1

    def choose_project(self) -> None:
        if self._selected_workflow() == "new_project":
            initial = Path(self.project_var.get().strip() or Path.cwd())
            parent_hint = initial if initial.is_dir() else initial.parent
            parent = self.filedialog.askdirectory(
                title="选择新项目所在的上级目录",
                initialdir=str(parent_hint),
            )
            if not parent:
                return
            name = self.simpledialog.askstring(
                "新项目文件夹名",
                "请输入尚未创建的新项目文件夹名：",
                parent=self.root,
            )
            if name and name.strip():
                self.project_var.set(str(Path(parent) / name.strip()))
        else:
            selected = self.filedialog.askdirectory(initialdir=self.project_var.get() or str(Path.cwd()))
            if selected:
                self.project_var.set(selected)

    def _selected_workflow(self) -> str:
        return WORKFLOW_OPTIONS.get(self.workflow_var.get(), "review")

    def _workflow_changed(self, _event=None) -> None:
        if self._is_running(): return
        self.automatic_window.clear_context()
        is_new = self._selected_workflow() == "new_project"
        is_modify = self._selected_workflow() == "modify_project"
        self.project_label.configure(text="新项目目录" if is_new else "项目目录")
        self.goal_label.configure(text="新项目需求" if is_new else ("修改目标" if is_modify else "委员会目标"))
        self.pending_proposal = None
        self.approve_button.configure(state="disabled")
        if hasattr(self, "automatic_window"): self.automatic_window.update_heading()
        self._update_start_state()

    def run_doctor(self) -> None:
        report = doctor(self.settings.codex_entry)
        self.doctor_report = report
        lines = [
            f"Codex: {'可用' if report['codex_available'] else '不可用'} — {report['codex']}",
            f"Codex 版本: {report.get('codex_version') or '未报告'}",
            f"Codex 入口: {report['codex_entry']} — {report['codex_entries']}",
            f"Codex 配置: {report.get('codex_config_error') or '可用'}",
            f"DSH: {'可用' if report['dsh_available'] else '不可用'} — {report['dsh_executable']}",
            f"DSH CLI: {report['dsh_cli']}",
            f"Claude: {'可用' if report['claude_available'] else '不可用'} — {report['claude']}",
            f"Claude 版本: {report.get('claude_version') or '未报告'}",
        ]
        self._append_log("[doctor] " + " | ".join(lines))
        from core.settings import active_role_providers, validate_role_agents
        roles = active_role_providers(self._selected_mode(), {
            name: getattr(self.settings, name + '_provider')
            for name in ('architect', 'critic', 'reviewer', 'synthesizer')})
        try:
            validate_role_agents(self.settings.agents, roles, execution=True)
        except ValueError as error:
            self._append_log('[Agent 配置] ' + str(error))
        required_ok = self._requirements_available()
        self.status_var.set("环境检查通过" if required_ok else "当前模式依赖不完整；请查看运行日志")
        if self.collaboration_var.get() == '自动分工':
            self.status_var.set('自动协作就绪；仅使用本次勾选成员。' if self.automatic_window.planner.get()
                else '请选择可规划成员；可点击左侧“管理 Agent”。')
        self._update_start_state()

    def _selected_mode(self) -> str:
        return MODE_OPTIONS.get(self.mode_var.get(), "standard")

    def _requirements_available(self) -> bool:
        from core.settings import active_role_providers, validate_role_agents
        report = self.doctor_report or {}
        roles = active_role_providers(self._selected_mode(), {
            'architect': self.settings.architect_provider,
            'critic': self.settings.critic_provider,
            'reviewer': self.settings.reviewer_provider,
            'synthesizer': self.settings.synthesizer_provider,
        })
        try:
            validate_role_agents(getattr(self.settings, 'agents', []), roles, execution=True)
        except ValueError:
            return False
        selected = set(roles.values())
        workflow = self._selected_workflow() if hasattr(self, '_selected_workflow') else 'review'
        if ('codex' in selected or workflow != 'new_project') and not report.get('codex_available'):
            return False
        if "dsh" in selected and (not self.settings.enable_dsh or not report.get("dsh_available")):
            return False
        needs_claude = "claude" in selected
        if needs_claude and not self.settings.enable_claude:
            return False
        return not needs_claude or bool(report.get("claude_available"))

    def _update_start_state(self) -> None:
        idle = not self._is_running()
        automatic = self.collaboration_var.get() == '自动分工'
        codex_ok = bool((self.doctor_report or {}).get("codex_available"))
        self.send_button.configure(state="normal" if idle and (automatic or codex_ok) else "disabled")
        self.prepare_button.configure(state="normal" if idle and not automatic and codex_ok and self._selected_workflow() != "review" else "disabled")
        enabled = idle and (automatic or self._requirements_available())
        self.start_button.configure(state="normal" if enabled else "disabled")
        can_approve = idle and self.pending_proposal is not None and (enabled or bool(self.pending_proposal.get('auto_plan')))
        self.approve_button.configure(state="normal" if can_approve else "disabled")

    def _is_running(self) -> bool:
        automatic = getattr(self, "automatic_window", None)
        return bool((self.worker and self.worker.is_alive()) or (automatic and automatic.busy))

    def start_run(self) -> None:
        if self._is_running():
            return
        if self.collaboration_var.get() == '自动分工':
            self.automatic_window.start()
            return
        if not self._ensure_chat_context():
            return
        project = Path(self.project_var.get().strip())
        goal = self.goal_text.get("1.0", "end").strip()
        mode = self._selected_mode()
        workflow = self._selected_workflow()
        base_head = None
        if workflow in {"review", "modify_project"}:
            if not project.is_dir():
                self.messagebox.showerror("目录无效", "请选择一个存在的项目目录。")
                return
            project = project.resolve()
        else:
            try:
                project = validate_new_project_target(
                    project,
                    app_root=Path(__file__).resolve().parent,
                )
            except ValueError as error:
                self.messagebox.showerror("新项目目录无效", str(error))
                return
        if not goal:
            self.messagebox.showerror("目标为空", "请输入项目目标。")
            return

        selected_cli = next((agent for agent in self.settings.agents
                             if agent['id'] == self.settings.architect_provider and agent['kind'] == 'cli'), None)
        if selected_cli and not self.messagebox.askyesno('自定义 CLI 权限提示',
                '通用 CLI 没有应用可验证的只读沙箱或禁工具保证，可能以当前用户权限访问文件和网络。'
                '只应运行你信任的程序。是否继续本次初案调用？'):
            return

        request = {"role": "user", "text": "请委员会讨论：" + goal}
        if not self.current_chat.messages or self.current_chat.messages[-1] != request:
            self.current_chat.messages.append(request)
        if not self._save_chat():
            self._render_chat()
            self.status_var.set('对话保存失败，尚未调用模型；需求已保留，请解决保存问题后重试。')
            return
        self._render_chat()
        self._set_busy(True)
        self.cancel_event.clear()
        self.pending_proposal = None
        self.log_lines = 0
        for widget in (
            self.initial_output,
            self.critique_output,
            self.claude_output,
            self.final_output,
            self.execution_output,
            self.log_output,
        ):
            self._set_text(widget, "")
        self.start_button.configure(state="disabled")
        self.approve_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.mode_combo.configure(state="disabled")
        self.workflow_combo.configure(state="disabled")
        self.settings_button.configure(state="disabled")
        self.compact_settings_button.configure(state="disabled")
        self.progress.configure(value=0)
        self.status_var.set("讨论已启动")

        def on_event(kind: str, payload: dict) -> None:
            self.events.put((kind, payload))

        def work() -> None:
            try:
                prepared_head = base_head
                if workflow == "modify_project":
                    self.events.put(
                        ("state", {"message": "正在检查 Git；未初始化时将自动创建基线提交"})
                    )
                    try:
                        baseline, initialized = ensure_git_project(project)
                    except (ValueError, RuntimeError, OSError) as error:
                        self.events.put(("git_init_error", {"message": str(error)}))
                        return
                    prepared_head = baseline.head
                    if initialized:
                        self.events.put(
                            (
                                "git_initialized",
                                {
                                    "message": "Git 已自动初始化并创建基线提交，正在开始委员会讨论",
                                    "head": baseline.head,
                                },
                            )
                        )
                result = run_council(
                    project,
                    goal,
                    workflow=workflow,
                    dsh_reasoning_effort=self.settings.dsh_reasoning_effort,
                    claude_reasoning_effort=self.settings.claude_reasoning_effort,
                    timeout_seconds=self.settings.stage_timeout_seconds,
                    total_timeout_seconds=self.settings.total_timeout_seconds,
                    mode=mode,
                    output_multiplier=self.settings.output_multiplier,
                    enable_dsh=self.settings.enable_dsh,
                    enable_claude=self.settings.enable_claude,
                    codex_entry=self.settings.codex_entry,
                    reasoning_effort=self.settings.codex_reasoning_effort,
                    architect_provider=self.settings.architect_provider,
                    critic_provider=self.settings.critic_provider,
                    reviewer_provider=self.settings.reviewer_provider,
                    synthesizer_provider=self.settings.synthesizer_provider,
                    agents=self.settings.agents,
                    cancel_event=self.cancel_event,
                    on_event=on_event,
                )
                if workflow in {"new_project", "modify_project"}:
                    self.events.put(
                        (
                            "proposal_ready",
                            {
                                "target": str(project),
                                "goal": goal,
                                "plan": result.final,
                                "run_directory": str(result.run_directory),
                                "workflow": workflow,
                                "base_head": prepared_head,
                            },
                        )
                    )
            except Exception as error:
                self.events.put(("worker_error", {"message": str(error), "trace": traceback.format_exc()}))

        self.worker = threading.Thread(target=work, name="ai-council-run", daemon=True)
        self._start_worker()

    def _execution_task_summary(self, tasks) -> str:
        def label(task):
            provider = getattr(task, "provider", "codex")
            custom = next((a for a in self.settings.agents if a['id']==provider), None)
            if custom: return f"{custom['name']} [{provider}]"
            return (f"Codex（{CODEX_ENTRY_LABELS[self.settings.codex_entry]}）"
                    if provider == "codex" else PROVIDER_LABELS.get(provider, provider))
        return "\n".join(
            f"{task.id} · {label(task)} · {', '.join(task.allowed_paths)} · 前置：{', '.join(task.depends_on) or '无'}"
            for task in tasks
        )

    def _show_execution_task(self, payload: dict) -> None:
        if not hasattr(self, "execution_tasks"):
            self.execution_tasks = {}
        self.execution_tasks[payload.get("id", "执行")] = dict(payload)
        lines = []
        for task_id, task in self.execution_tasks.items():
            provider = task.get("provider", "codex")
            label = PROVIDER_LABELS.get(provider, provider)
            if provider == "codex":
                entry = task.get("entry", self.settings.codex_entry)
                label += f"（{CODEX_ENTRY_LABELS.get(entry, entry)}）"
            repair = task.get("repair_round", 0)
            lines.append(f"{task_id} · {label} · {task.get('status', 'pending')}"
                         + (f" · 修复 {repair}/2" if repair else "")
                         + f" · 前置：{', '.join(task.get('depends_on', ())) or '无'}"
                         + (f" · {task['message']}" if task.get("message") else ""))
        self._set_text(self.execution_output, "\n".join(lines))

    def _collaboration_changed(self, _event=None) -> None:
        if self._is_running(): return
        previous = getattr(self, '_active_collaboration', None)
        if previous and previous != self.collaboration_var.get() and self.current_chat.messages:
            if not self.new_chat():
                self.collaboration_var.set(previous)
                return
        if previous and previous != self.collaboration_var.get():
            self.chat_input.delete('1.0','end')
        self._active_collaboration = self.collaboration_var.get()
        self.current_chat.collaboration_mode = 'automatic' if self.collaboration_var.get()=='自动分工' else 'manual'
        self.automatic_window.clear_context()
        automatic = self.collaboration_var.get() == '自动分工'
        self.recent_chats.configure(height=4)
        self.workflow_combo.configure(values=['纯文本任务', '讨论并修改已有项目', '讨论并创建新项目']
            if automatic else list(WORKFLOW_OPTIONS))
        if automatic and self.workflow_var.get() == '审查已有项目': self.workflow_var.set('纯文本任务')
        if not automatic and self.workflow_var.get() == '纯文本任务': self.workflow_var.set('审查已有项目')
        self.pending_proposal = None
        if hasattr(self, 'automatic_window'):
            if automatic:
                self.manual_label.grid_remove(); self.manual_model_frame.grid_remove(); self.mode_combo.grid_remove()
                self.automatic_window.panel.grid()
            else:
                self.automatic_window.panel.grid_remove()
                self.manual_label.grid(); self.manual_model_frame.grid(); self.mode_combo.grid()
        self.start_button.configure(text='开始协作' if automatic else '发起委员会讨论')
        self.send_button.configure(text='开始协作 ↑' if automatic else '发送给 Codex ↑')
        for widget in (self.goal_label, self.goal_text, self.start_button):
            widget.grid_remove() if automatic else widget.grid()
        self.prepare_button.grid_remove() if automatic else self.prepare_button.grid()
        self.reference_heading.configure(text='分工与执行证据' if automatic else '手动委员会 · 阶段负责人见设置')
        self.composer_notice.configure(text='提交独立任务；仅将本次输入发送给所选成员。文件写入仍须批准。' if automatic
            else '此聊天固定使用原生 Codex（参数见左侧）；与手动委员会四阶段分开。')
        for widget in (self.initial_output, self.critique_output, self.claude_output):
            self.reference_tabs.hide(widget.frame.master) if automatic else self.reference_tabs.add(widget.frame.master)
        if automatic: self.reference_tabs.select(self.final_output.frame.master)
        self._render_chat()
        self._update_start_state()
        self.status_var.set('自动协作就绪；请勾选成员并输入任务。' if automatic
            else '手动模式；聊天固定使用原生 Codex，委员会负责人在设置中分配。')

    def open_automatic(self) -> None:
        if self._is_running(): return
        self.collaboration_var.set('自动分工')
        self._collaboration_changed()
        self.chat_input.focus_set()

    def save_agent_configs(self, agents) -> None:
        enabled = {a['id'] for a in agents if a.get('enabled', True)}
        roles = {}
        for role, fallback in [('architect','codex'),('critic','dsh'),('reviewer','claude'),('synthesizer','codex')]:
            key = role+'_provider'
            current = getattr(self.settings, key)
            roles[key] = current if current in {'codex','dsh','claude'} or current in enabled else fallback
        updated = replace(self.settings, agents=deepcopy(agents), **roles)
        revision = save_settings(updated, expected_revision=self.settings_revision)
        self.settings, self.settings_revision = updated, revision
        self.automatic_window.refresh_members()

    def review_and_approve(self) -> None:
        if self._is_running() or self.pending_proposal is None:
            return
        if (not self.pending_proposal.get('auto_plan')
                and self.pending_proposal.get('workflow') == 'modify_project'
                and any(value not in {'codex', 'dsh', 'claude'} for value in
                        (self.settings.critic_provider, self.settings.reviewer_provider))):
            self.messagebox.showerror('实施复核需要原生入口',
                '自定义 Agent 首版仅参与讨论。请在设置中将批评和复核切回原生入口，再重新讨论并批准实施。')
            return
        proposal = dict(self.pending_proposal)
        if proposal.get('auto_plan'):
            try:
                from core.execution import validate_automatic_file_attempt
                validate_automatic_file_attempt(proposal['run_directory'], proposal['plan'])
            except (OSError, ValueError) as error:
                self.messagebox.showerror('不能批准', str(error), parent=self.root)
                return
        current_goal = self.goal_text.get("1.0", "end").strip()
        current_target = Path(self.project_var.get().strip()).resolve(strict=False)
        approved_target = Path(proposal["target"]).resolve(strict=False)
        if current_goal != proposal["goal"] or current_target != approved_target:
            self.pending_proposal = None
            self._update_start_state()
            self.messagebox.showwarning(
                "方案已失效",
                "项目需求或目标目录已经改变，请重新开始讨论。",
            )
            return
        is_modification = proposal.get("workflow") == "modify_project"
        from core.parallel import parse_execution_plan
        try:
            spec = parse_execution_plan(proposal["plan"],optional=not is_modification)
            task_summary = self._execution_task_summary(spec.tasks)
            if len(spec.tasks)>4:
                task_summary = "\n".join(task_summary.splitlines()[:4]) + f"\n共 {len(spec.tasks)} 个任务，完整分工见下方方案。"
            if is_modification:
                baseline = preflight_git_project(approved_target)
                if baseline.head != proposal.get("base_head"):
                    raise ValueError("Git HEAD 已发生变化，请重新讨论")
                allowed_paths = extract_allowed_paths(proposal["plan"])
                digest = modification_proposal_hash(
                    proposal["plan"], approved_target, proposal["goal"], baseline.head
                )
            else:
                validate_new_project_target(approved_target, app_root=Path(__file__).resolve().parent)
                allowed_paths = []
                digest = proposal_hash(proposal["plan"], approved_target, proposal["goal"])
        except (ValueError, RuntimeError) as error:
            self.messagebox.showerror("不能批准", str(error))
            return
        dialog = self.tk.Toplevel(self.root)
        dialog.title("审阅并批准已有项目修改" if is_modification else "审阅并批准新项目创建")
        self._prepare_toplevel(
            dialog,
            width_ratio=0.72,
            height_ratio=0.82,
            max_size=(1120, 860),
            min_size=(720, 520),
        )
        dialog.transient(self.root)
        dialog.grab_set()
        frame = self.ttk.Frame(dialog, padding=18, style="Card.TFrame")
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        self.ttk.Label(
            frame,
            text=(
                f"目标目录：{approved_target}\n"
                f"方案指纹：{digest[:16]}…\n"
                f"思考强度：Codex {EFFORT_LABELS[self.settings.codex_reasoning_effort]} / "
                f"DSH {DSH_EFFORT_LABELS[self.settings.dsh_reasoning_effort]} / "
                f"Claude {CLAUDE_EFFORT_LABELS[self.settings.claude_reasoning_effort]}\n"
                + (f"任务分工：\n{task_summary}\n" if task_summary else "执行：单 AI（旧方案）\n")
                + (
                    "按上方所选 Agent 分工在隔离副本生成文件；原生 Codex 另作只读检查及机器验收。通过验收后才交付冻结产物。"
                    if proposal.get('auto_plan') else
                    f"允许修改：{'、'.join(allowed_paths)}\nCodex、DSH、Claude 在隔离副本实施；检查通过后应用冻结补丁。"
                    if is_modification
                    else "批准后 Codex、DSH、Claude 按分工创建项目，最多三个独立任务并行；环境预检和检查失败修复均在原批准范围内。"
                )
            ),
            wraplength=1020,
            style="Card.TLabel",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 8))
        preview = self.ScrolledText(frame, wrap="word", height=10)
        preview.grid(row=1, column=0, sticky="nsew")
        self._style_text_widget(preview)
        from core.plan_presentation import readable_proposal
        readable = readable_proposal(proposal)
        preview.insert("1.0", readable)
        preview.configure(state="disabled")
        footer = self.ttk.Frame(frame, style="Card.TFrame")
        footer.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        footer.columnconfigure(0, weight=1)
        acknowledged = self.tk.BooleanVar(value=False)
        check = self.ttk.Checkbutton(
            footer,
            text=(
                "我已审阅完整方案和允许路径，并同意把核验后的冻结补丁应用到该 Git 项目"
                if is_modification
                else "我已审阅完整方案，并同意 AI委员会在上述新目录中创建项目"
            ),
            variable=acknowledged,
        )
        check.grid(row=0, column=0, sticky="w", pady=(0, 8))
        buttons = self.ttk.Frame(footer, style="Card.TFrame")
        buttons.grid(row=1, column=0, sticky="e")
        if proposal.get('auto_plan'):
            raw_visible = self.tk.BooleanVar(value=False)
            def toggle_source():
                raw_visible.set(not raw_visible.get())
                self._set_text(preview, proposal['plan'] if raw_visible.get() else readable)
                preview.see('1.0')
                source_button.configure(text='返回易读方案' if raw_visible.get() else '查看完整原文')
            source_button = self.ttk.Button(buttons, text='查看完整原文', command=toggle_source)
            source_button.pack(side='left', padx=(0, 8))

        approve = self.ttk.Button(
            buttons,
            text="批准并开始执行",
            state="disabled",
            style="Accent.TButton",
        )
        approve.pack(side="right")
        self.ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right", padx=8)

        def toggle() -> None:
            approve.configure(state="normal" if acknowledged.get() else "disabled")

        def confirm() -> None:
            if not acknowledged.get():
                return
            dialog.destroy()
            self._start_project_execution(proposal, digest, new_approval_nonce())

        check.configure(command=toggle)
        approve.configure(command=confirm)

    def _start_project_execution(self, proposal: dict, digest: str, nonce: str) -> None:
        self._resuming_execution = False
        self.execution_tasks = {}
        self._set_busy(True)
        self.cancel_event.clear()
        self.start_button.configure(state="disabled")
        self.approve_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.mode_combo.configure(state="disabled")
        self.workflow_combo.configure(state="disabled")
        self.settings_button.configure(state="disabled")
        self.compact_settings_button.configure(state="disabled")
        self.progress.configure(value=0)
        self.status_var.set("正在核验批准并准备创建项目")

        def on_event(kind: str, payload: dict) -> None:
            self.events.put((kind, payload))

        def work() -> None:
            try:
                common = {
                    "expected_hash": digest,
                    "approval_nonce": nonce,
                    "run_directory": Path(proposal["run_directory"]),
                    "timeout_seconds": self.settings.stage_timeout_seconds,
                    "total_timeout_seconds": max(
                        self.settings.total_timeout_seconds,
                        self.settings.stage_timeout_seconds * 4,
                    ),
                    "codex_entry": self.settings.codex_entry,
                    "reasoning_effort": self.settings.codex_reasoning_effort,
                    "dsh_reasoning_effort": self.settings.dsh_reasoning_effort,
                    "claude_reasoning_effort": self.settings.claude_reasoning_effort,
                    "cancel_event": self.cancel_event,
                    "on_event": on_event,
                }
                automatic = proposal.get("auto_plan")
                if automatic and proposal.get('budget_token'):
                    from core.execution import continue_call_budget
                    continue_call_budget(proposal['run_directory'], proposal['budget_token'], self.cancel_event, on_event)
                critic = self.settings.critic_provider
                reviewer = self.settings.reviewer_provider
                if automatic:
                    common["agents"] = self.settings.agents
                    critic = reviewer = automatic.get("acceptor_id", automatic.get("verifier"))
                if proposal.get("workflow") == "modify_project":
                    execute_approved_modification(
                        Path(proposal["target"]),
                        proposal["goal"],
                        proposal["plan"],
                        base_head=proposal["base_head"],
                        critic_provider=critic,
                        reviewer_provider=reviewer,
                        enable_dsh=self.settings.enable_dsh,
                        enable_claude=self.settings.enable_claude,
                        **common,
                    )
                else:
                    execute_approved_plan(
                        Path(proposal["target"]),
                        proposal["goal"],
                        proposal["plan"],
                        enable_dsh=self.settings.enable_dsh,
                        enable_claude=self.settings.enable_claude and self._selected_mode() != "quick",
                        **common,
                    )
            except Exception as error:
                self.events.put(("worker_error", {"message": str(error), "trace": traceback.format_exc()}))

            finally:
                if proposal.get('budget_token'):
                    from core.execution import release_call_budget
                    release_call_budget(proposal['run_directory'])

        self.worker = threading.Thread(target=work, name="ai-council-execution", daemon=True)
        self._start_worker()

    def cancel_run(self) -> None:
        automatic = getattr(self, 'automatic_window', None)
        if automatic and automatic.busy:
            automatic.cancel()
            return
        if self._is_running():
            self.cancel_event.set()
            self.status_var.set("正在取消并终止子进程…")
            self.cancel_button.configure(state="disabled")

    def _drain_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    line = payload.get("line", "")
                    if line:
                        self._append_log(f"[{payload.get('stage')}:{payload.get('channel')}] {line}")
                elif kind == 'budget':
                    controller = getattr(self, 'automatic_window', None)
                    if controller:
                        controller.budget_status.set(f"已占用 {payload['reserved']}；剩余 {payload['remaining'] if payload['remaining'] is not None else '不限额'}；费用未知")
                elif kind == "chat_done":
                    self.current_chat.messages.append({"role": "assistant", "text": payload["text"]})
                    if payload.get("proposal"):
                        self.pending_proposal = payload["proposal"]
                        self._set_text(self.final_output, payload["text"])
                    self._save_chat()
                    self._render_chat()
                    self._finish_run()
                    self.status_var.set(payload.get("warning") or ("方案已生成；请审阅并批准" if payload.get("proposal") else "Codex 已回复"))
                elif kind == "chat_error":
                    message = "本次对话已取消。" if self.cancel_event.is_set() else "本次调用失败：" + payload["message"]
                    self.current_chat.messages.append({"role": "assistant", "text": message})
                    self._save_chat()
                    self._render_chat()
                    self._finish_run()
                    self.status_var.set(message)
                elif kind == "task":
                    self._show_execution_task(payload)
                elif kind == "state":
                    self.status_var.set(payload.get("message", "运行中"))
                elif kind == "progress":
                    self.progress.configure(value=max(0, min(100, int(payload.get("value", 0)))))
                elif kind == "stage":
                    target = {
                        "initial": self.initial_output,
                        "critique": self.critique_output,
                        "claude": self.claude_output,
                        "final": self.final_output,
                        "execution": self.execution_output,
                    }.get(payload.get("name"))
                    if target:
                        self._set_text(target, payload.get("text", ""))
                    if payload.get("name") in {"final", "execution"}:
                        report = payload.get("text", "")
                        self.current_chat.committee = "\n\n".join(widget.get("1.0", "end").strip() for widget in
                            (self.initial_output, self.critique_output, self.claude_output, self.final_output, self.execution_output))
                        self.current_chat.messages.append({"role": "assistant", "text": report})
                        self._save_chat()
                        self._render_chat()
                        if payload.get("name") == "final":
                            self.reference_tabs.select(self.final_output.frame.master)
                elif kind == "done":
                    self.status_var.set(f"完成；记录保存在 {payload.get('run_directory')}")
                    self._finish_run()
                    if self.history_window and self.history_window.winfo_exists():
                        self._scan_history()
                elif kind == "proposal_ready":
                    controller = getattr(self, 'automatic_window', None)
                    cancelled = (controller is None or controller.cancel_event.is_set()) if payload.get('auto_plan') else self.cancel_event.is_set()
                    if cancelled:
                        if payload.get('budget_token') and payload.get('run_directory'):
                            from core.execution import release_call_budget
                            release_call_budget(payload['run_directory'])
                        self.status_var.set('已取消；方案未进入批准入口。')
                        continue
                    self.pending_proposal = dict(payload)
                    action = "修改已有项目" if payload.get("workflow") == "modify_project" else "创建项目"
                    self.status_var.set(f"方案已完成；请审阅完整方案，批准后才会{action}")
                    self._update_start_state()
                elif kind == "git_initialized":
                    message = payload.get("message", "Git 已自动初始化")
                    self.status_var.set(message)
                    self._append_log(f"[git] {message} | HEAD={payload.get('head', '')}")
                elif kind == "git_init_error":
                    message = payload.get("message", "Git 自动初始化失败")
                    self.status_var.set("Git 准备失败")
                    self._append_log(f"[git:error] {message}")
                    self._finish_run()
                    self.messagebox.showerror("项目暂不能自动修改", message)
                elif kind in {"execution_done", "modification_done"}:
                    if payload.get("run_directory"):
                        self.last_run_directory = Path(payload["run_directory"])
                        self.changes_button.configure(state="normal")
                    if not getattr(self, "_resuming_execution", False) and self.current_chat.workflow == "new_project":
                        self.current_chat.workflow = "review"
                        self.workflow_var.set("审查已有项目")
                        self._workflow_changed()
                        self._save_chat()
                    verified = payload.get("verified") is True
                    if payload.get("automaticSuccess") is True:
                        outcome = "自动流程通过"
                    elif payload.get("executionMode") == "assisted":
                        outcome = "人工协助完成"
                    else:
                        outcome = "来源未确认"
                    verification = "机器核验通过" if verified else "机器核验未确认"
                    self.status_var.set(f"项目执行完成（{outcome}；{verification}）：{payload.get('target')}")
                    if not getattr(self, "_resuming_execution", False):
                        self.pending_proposal = None
                    self._finish_run()
                    self.messagebox.showinfo(
                        "项目执行完成",
                        f"项目目录：\n{payload.get('target')}\n\n执行与检查报告已显示在“执行报告”。",
                    )
                elif kind == "history_loaded":
                    self._populate_history(payload)
                elif kind == "history_artifacts":
                    self._show_history_artifacts(payload)
                elif kind == "history_exported":
                    if payload.get("error"):
                        self.messagebox.showerror("导出失败", payload["error"])
                    else:
                        self.messagebox.showinfo("导出完成", f"报告已保存到：\n{payload['destination']}")
                elif kind in {"error", "worker_error"}:
                    self.pending_proposal = None
                    self._append_log(payload.get("trace", ""))
                    if self.cancel_event.is_set():
                        self.status_var.set("运行已取消")
                    else:
                        self.status_var.set(f"运行失败：{payload.get('message', '请查看日志')}")
                    self._finish_run()
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _finish_run(self) -> None:
        self._set_busy(False)
        self.cancel_button.configure(state="disabled")
        self.mode_combo.configure(state="readonly")
        self.workflow_combo.configure(state="readonly")
        self.settings_button.configure(state="normal")
        self.compact_settings_button.configure(state="normal")
        self.worker = None
        self._update_start_state()

    def open_runs(self) -> None:
        path = app_runs_root()
        path.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(path)
        else:
            self.messagebox.showinfo("记录目录", str(path))

    def open_settings(self) -> None:
        if self._is_running():
            self.messagebox.showinfo("正在运行", "讨论运行期间不能修改设置。")
            return
        dialog = self.tk.Toplevel(self.root)
        dialog.title("AI委员会 — 设置")
        self._prepare_toplevel(
            dialog,
            width_ratio=0.54,
            height_ratio=0.88,
            max_size=(760, 900),
            min_size=(600, 650),
        )
        dialog.resizable(True, True)
        dialog.transient(self.root)
        dialog.grab_set()

        body = self.ttk.Frame(dialog)
        body.pack(fill="both", expand=True)
        canvas = self.tk.Canvas(body, background=THEME["panel"], highlightthickness=0)
        scrollbar = self.ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.configure(yscrollcommand=scrollbar.set)
        frame = self.ttk.Frame(canvas, padding=22, style="Card.TFrame")
        content = canvas.create_window((0, 0), window=frame, anchor="nw")
        frame.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(content, width=event.width))
        dialog.bind("<MouseWheel>", lambda event: canvas.yview_scroll(int(-event.delta / 120), "units"))
        frame.columnconfigure(1, weight=1)
        agents = deepcopy(self.settings.agents)
        provider_options = dict(PROVIDER_OPTIONS)
        provider_options.update({f"{agent['name']} [{agent['id']}]": agent['id']
                                 for agent in agents if agent.get('enabled', True)})
        provider_labels = {value: label for label, value in provider_options.items()}
        model_var = self.tk.StringVar(value=CODEX_ENTRY_LABELS[self.settings.codex_entry])
        effort_var = self.tk.StringVar(value=EFFORT_LABELS[self.settings.codex_reasoning_effort])
        dsh_effort_var = self.tk.StringVar(value=DSH_EFFORT_LABELS[self.settings.dsh_reasoning_effort])
        claude_effort_var = self.tk.StringVar(value=CLAUDE_EFFORT_LABELS[self.settings.claude_reasoning_effort])
        default_mode_var = self.tk.StringVar(value=MODE_LABELS[self.settings.default_mode])
        stage_timeout_var = self.tk.StringVar(value=str(self.settings.stage_timeout_seconds))
        total_timeout_var = self.tk.StringVar(value=str(self.settings.total_timeout_seconds))
        output_multiplier_var = self.tk.StringVar(value=str(self.settings.output_multiplier))
        dsh_var = self.tk.BooleanVar(value=self.settings.enable_dsh)
        claude_var = self.tk.BooleanVar(value=self.settings.enable_claude)
        architect_var = self.tk.StringVar(value=provider_labels.get(self.settings.architect_provider, 'Codex'))
        critic_var = self.tk.StringVar(value=provider_labels.get(self.settings.critic_provider, 'DSH'))
        reviewer_var = self.tk.StringVar(value=provider_labels.get(self.settings.reviewer_provider, 'Claude'))
        synthesizer_var = self.tk.StringVar(value=provider_labels.get(self.settings.synthesizer_provider, 'Codex'))
        provider_combos = []

        def provider_combo(variable):
            combo = self.ttk.Combobox(
                frame,
                textvariable=variable,
                values=list(provider_options),
                state="readonly",
                width=31,
            )
            provider_combos.append(combo)
            return combo

        rows = [
            (
                "Codex 入口",
                self.ttk.Combobox(
                    frame,
                    textvariable=model_var,
                    values=list(CODEX_ENTRY_OPTIONS),
                    state="readonly",
                    width=31,
                ),
            ),
            (
                "思考强度（Codex）",
                self.ttk.Combobox(frame, textvariable=effort_var, values=list(EFFORT_OPTIONS), state="readonly", width=31),
            ),
            ("思考强度（DSH）", self.ttk.Combobox(frame, textvariable=dsh_effort_var,
                values=list(DSH_EFFORT_OPTIONS), state="readonly", width=31)),
            ("思考强度（Claude）", self.ttk.Combobox(frame, textvariable=claude_effort_var,
                values=list(CLAUDE_EFFORT_OPTIONS), state="readonly", width=31)),
            (
                "默认模式",
                self.ttk.Combobox(
                    frame,
                    textvariable=default_mode_var,
                    values=list(MODE_OPTIONS),
                    state="readonly",
                    width=31,
                ),
            ),
            ("单阶段超时（秒）", self.ttk.Entry(frame, textvariable=stage_timeout_var, width=34)),
            ("整次讨论总超时（秒）", self.ttk.Entry(frame, textvariable=total_timeout_var, width=34)),
            ("输出长度倍率（0.5–2.0）", self.ttk.Entry(frame, textvariable=output_multiplier_var, width=34)),
            ("初案负责人", provider_combo(architect_var)),
            ("批评负责人", provider_combo(critic_var)),
            ("复核负责人", provider_combo(reviewer_var)),
            ("综合负责人", provider_combo(synthesizer_var)),
        ]
        for row, (label, widget) in enumerate(rows):
            self.ttk.Label(frame, text=label, style="Card.TLabel").grid(
                row=row, column=0, sticky="w", pady=7, padx=(0, 16)
            )
            widget.grid(row=row, column=1, sticky="ew", pady=7)
        roles_end = len(rows)
        self.ttk.Checkbutton(frame, text="启用 DSH", variable=dsh_var).grid(
            row=roles_end, column=0, columnspan=2, sticky="w", pady=(10, 3)
        )
        self.ttk.Checkbutton(frame, text="启用 Claude 终端", variable=claude_var).grid(
            row=roles_end + 1, column=0, columnspan=2, sticky="w", pady=3
        )
        self.ttk.Label(
            frame,
            text="自定义 Agent 支持直接粘贴密钥并加密保存；在管理窗口保存即生效。通用 CLI 仅限初案；API 可参与四阶段文本讨论，实施仍使用原生入口。",
            wraplength=620,
            style="Card.TLabel",
        ).grid(row=roles_end + 2, column=0, columnspan=2, sticky="w", pady=(10, 4))
        if self.settings_error:
            self.ttk.Label(frame, text=self.settings_error, wraplength=620, style="Card.TLabel").grid(
                row=roles_end + 3, column=0, columnspan=2, sticky="w", pady=4
            )

        buttons = self.ttk.Frame(dialog)
        buttons.pack(fill="x", padx=22, pady=14)

        def refresh_agents():
            variables = (architect_var, critic_var, reviewer_var, synthesizer_var)
            selected = [provider_options.get(variable.get()) for variable in variables]
            provider_options.clear()
            provider_options.update(PROVIDER_OPTIONS)
            provider_options.update({f"{agent['name']} [{agent['id']}]": agent['id']
                                     for agent in agents if agent.get('enabled', True)})
            labels = {value: label for label, value in provider_options.items()}
            for variable, previous, combo, fallback in zip(variables, selected, provider_combos,
                                                         ('Codex', 'DSH', 'Claude', 'Codex')):
                variable.set(labels.get(previous, fallback))
                combo.configure(values=list(provider_options))

        def manage():
            from core.agent_ui import manage_agents
            def persist_agents():
                refresh_agents()
                self.save_agent_configs(agents)
            manage_agents(self, dialog, agents, persist_agents)

        self.ttk.Button(buttons, text='管理自定义 Agent', command=manage).pack(side='left')

        def save() -> None:
            try:
                role_values = {
                    "architect_provider": provider_options[architect_var.get()],
                    "critic_provider": provider_options[critic_var.get()],
                    "reviewer_provider": provider_options[reviewer_var.get()],
                    "synthesizer_provider": provider_options[synthesizer_var.get()],
                }
                if not dsh_var.get() and "dsh" in role_values.values():
                    raise ValueError("角色分配使用了 DSH，不能同时禁用 DSH")
                if not claude_var.get() and "claude" in role_values.values():
                    raise ValueError("角色分配使用了 Claude，不能同时禁用 Claude")
                updated = AppSettings(
                    codex_entry=CODEX_ENTRY_OPTIONS[model_var.get()],
                    codex_reasoning_effort=EFFORT_OPTIONS[effort_var.get()],
                    dsh_reasoning_effort=DSH_EFFORT_OPTIONS[dsh_effort_var.get()],
                    claude_reasoning_effort=CLAUDE_EFFORT_OPTIONS[claude_effort_var.get()],
                    default_mode=MODE_OPTIONS.get(default_mode_var.get(), "standard"),
                    stage_timeout_seconds=int(stage_timeout_var.get()),
                    total_timeout_seconds=int(total_timeout_var.get()),
                    output_multiplier=float(output_multiplier_var.get()),
                    enable_dsh=bool(dsh_var.get()),
                    enable_claude=bool(claude_var.get()),
                    agents=agents,
                    **role_values,
                )
                revision = save_settings(updated, expected_revision=self.settings_revision)
            except (ValueError, OSError, SettingsConflictError) as error:
                self.messagebox.showerror("设置保存失败", str(error), parent=dialog)
                return
            self.settings = updated
            self.settings_revision = revision
            self.automatic_window.refresh_members()
            self.entry_var.set(CODEX_ENTRY_LABELS[updated.codex_entry])
            self.current_chat.entry = updated.codex_entry
            self.current_chat.reasoning_effort = updated.codex_reasoning_effort
            self.current_chat.dsh_reasoning_effort = updated.dsh_reasoning_effort
            self.current_chat.claude_reasoning_effort = updated.claude_reasoning_effort
            self.dsh_effort_var.set(DSH_EFFORT_LABELS[updated.dsh_reasoning_effort])
            self.claude_effort_var.set(CLAUDE_EFFORT_LABELS[updated.claude_reasoning_effort])
            self.effort_var.set(EFFORT_LABELS[updated.codex_reasoning_effort])
            if self.current_chat.messages:
                self._save_chat()
            self._render_chat()
            self.pending_proposal = None
            self.settings_error = ""
            self.mode_var.set(MODE_LABELS[updated.default_mode])
            self.run_doctor()
            self.status_var.set("设置已保存")
            dialog.destroy()

        self.ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side="right")
        self.ttk.Button(buttons, text="保存设置", command=save, style="Accent.TButton").pack(
            side="right", padx=(0, 8)
        )

    def open_history(self) -> None:
        if self.history_window and self.history_window.winfo_exists():
            self.history_window.lift()
            self._scan_history()
            return
        window = self.tk.Toplevel(self.root)
        window.title("AI委员会 — 历史记录")
        self._prepare_toplevel(
            window,
            width_ratio=0.88,
            height_ratio=0.70,
            max_size=(1500, 820),
            min_size=(820, 460),
        )
        self.history_window = window
        self.history_status_var = self.tk.StringVar(value="正在读取历史记录…")

        frame = self.ttk.Frame(window, padding=10)
        frame.pack(fill="both", expand=True)
        columns = ("created", "status", "mode", "project", "models", "duration", "tokens", "wall")
        tree = self.ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse")
        headings = {
            "created": "时间（本地）",
            "status": "状态",
            "mode": "模式",
            "project": "项目",
            "models": "实际报告模型",
            "duration": "模型累计耗时",
            "tokens": "Token",
            "wall": "本次执行等待",
        }
        widths = {
            "created": 160,
            "status": 80,
            "mode": 130,
            "project": 320,
            "models": 230,
            "duration": 120,
            "tokens": 100,
            "wall": 110,
        }
        import tkinter.font as tkfont
        widths['created'] = max(widths['created'], tkfont.Font(root=window, font=UI_FONT).measure('2026-11-28 23:59:59') + 24)
        for column in columns:
            tree.heading(column, text=headings[column])
            tree.column(column, width=widths[column], minwidth=widths[column], stretch=False, anchor="w")
        horizontal = self.ttk.Scrollbar(frame, orient='horizontal', command=tree.xview)
        horizontal.pack(side='bottom', fill='x')
        tree.configure(xscrollcommand=horizontal.set)
        scrollbar = self.ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        tree.bind("<Double-1>", lambda _event: self.load_history_selection())
        self.history_tree = tree

        controls = self.ttk.Frame(window, padding=(10, 0, 10, 10))
        controls.pack(fill="x")
        self.ttk.Label(controls, textvariable=self.history_status_var).pack(side="left")
        self.ttk.Button(controls, text="刷新", command=self._scan_history).pack(side="right")
        self.resume_button = self.ttk.Button(controls, text="继续执行", command=self.resume_history_selection)
        self.resume_button.pack(side="right", padx=6)
        self.ttk.Button(controls, text="导出 Markdown", command=self.export_history_selection).pack(side="right", padx=6)
        self.ttk.Button(controls, text="打开所在目录", command=self.open_history_selection_folder).pack(side="right")
        self.ttk.Button(
            controls,
            text="载入到主界面",
            command=self.load_history_selection,
            style="Accent.TButton",
        ).pack(side="right", padx=6)
        self._scan_history()

    def _scan_history(self) -> None:
        if not self.history_window or not self.history_window.winfo_exists():
            return
        self.history_status_var.set("正在读取历史记录…")
        self._history_scan_id += 1
        scan_id = self._history_scan_id

        def work() -> None:
            try:
                entries, invalid = load_history(app_runs_root())
                self.events.put(("history_loaded", {"scan_id": scan_id, "entries": entries, "invalid": invalid}))
            except Exception as error:
                self.events.put(("history_loaded", {"scan_id": scan_id, "entries": [], "invalid": 0, "error": str(error)}))

        try:
            threading.Thread(target=work, name="ai-council-history", daemon=True).start()
        except RuntimeError:
            self.events.put(("history_loaded", {'scan_id': scan_id, 'entries': [], 'invalid': 0, 'error': '历史扫描线程启动失败，请稍后重试。'}))

    def _populate_history(self, payload: dict) -> None:
        if not self.history_window or not self.history_window.winfo_exists():
            return
        if payload.get("scan_id") != self._history_scan_id:
            return
        if payload.get("error"):
            self.history_status_var.set(f"读取失败：{payload['error']}")
            return
        entries: list[HistoryEntry] = payload.get("entries", [])
        for item in self.history_tree.get_children():
            self.history_tree.delete(item)
        self.history_entries.clear()
        for index, entry in enumerate(entries):
            iid = f"run-{index}"
            self.history_entries[iid] = entry
            mode = "AI 调用 · DSH 咨询" if entry.source == "mcp" else ("旧版" if entry.mode == "legacy" else MODE_LABELS.get(entry.mode, entry.mode))
            if entry.mode_inferred:
                mode += "（推断）"
            duration = "N/A" if entry.duration_seconds is None else f"{entry.duration_seconds:.1f}s"
            tokens = "N/A" if entry.tokens is None else f"{entry.tokens:,}"
            from core.history import display_history_time
            created = display_history_time(entry.created_at)
            from core.history import display_history_status
            display_status = display_history_status(entry)
            self.history_tree.insert(
                "",
                "end",
                iid=iid,
                values=(created, display_status, mode, entry.project, entry.models, duration, tokens,
                        f'{entry.wall_duration_seconds:.1f}s' if entry.wall_duration_seconds is not None else 'N/A'),
            )
        invalid = int(payload.get("invalid", 0))
        note = f"；忽略 {invalid} 个无法读取或不完整的记录" if invalid else ""
        self.history_status_var.set(f"共 {len(entries)} 条记录{note}")

    def _selected_history_entry(self) -> HistoryEntry | None:
        if not self.history_tree:
            return None
        selected = self.history_tree.selection()
        if not selected:
            self.messagebox.showinfo("请选择记录", "请先选择一条历史记录。")
            return None
        return self.history_entries.get(selected[0])

    def load_history_selection(self) -> None:
        if self._is_running():
            self.messagebox.showinfo("正在运行", "请等当前任务结束后再载入其他记录。")
            return
        entry = self._selected_history_entry()
        if entry is None:
            return
        self.history_status_var.set("正在载入记录…")
        self._history_load_id += 1
        load_id = self._history_load_id

        def work() -> None:
            try:
                artifacts = load_run_artifacts(entry)
                self.events.put(("history_artifacts", {"load_id": load_id, "entry": entry, "artifacts": artifacts}))
            except Exception as error:
                self.events.put(("history_artifacts", {"load_id": load_id, "error": str(error)}))

        try:
            threading.Thread(target=work, name="ai-council-history-load", daemon=True).start()
        except RuntimeError:
            self.events.put(("history_artifacts", {'load_id': load_id, 'error': '历史载入线程启动失败，请稍后重试。'}))

    def resume_history_selection(self) -> None:
        if self._is_running():
            return
        entry = self._selected_history_entry()
        if entry is None:
            return
        run_directory = Path(entry.run_directory)
        resumable = {"execution_failed", "modification_failed", "interrupted", "environment_blocked", "verification_failed"}
        if entry.status not in resumable or not all(
            (run_directory / name).is_file() for name in ("approval.json", "execution-checkpoint.json")
        ):
            self.messagebox.showerror("不能继续执行", "该记录缺少原始批准或执行检查点，或不处于可继续状态。")
            return
        try:
            approval = json.loads((run_directory / "approval.json").read_text(encoding="utf-8"))
            target = Path(approval["target"])
            if not target.is_absolute():
                raise ValueError("原批准缺少绝对目标目录")
        except (OSError, ValueError, TypeError, KeyError) as error:
            self.messagebox.showerror("不能继续执行", str(error))
            return
        if not self.new_chat():
            return
        self.project_var.set(str(target.resolve(strict=False)))
        self.current_chat.project = self.project_var.get()
        self.current_chat.workflow = "review"
        self.workflow_var.set("审查已有项目")
        self.goal_text.delete("1.0", "end")
        self._workflow_changed()
        self.execution_tasks = {}
        self._resuming_execution = True
        self._set_busy(True)
        self.compact_settings_button.configure(state="disabled")
        self.cancel_event.clear()
        self.progress.configure(value=0)
        self.status_var.set("正在按原批准和冻结模型继续执行")

        def work() -> None:
            try:
                from core.execution import resume_approved_execution
                resume_approved_execution(
                    run_directory,
                    timeout_seconds=self.settings.stage_timeout_seconds,
                    total_timeout_seconds=max(self.settings.total_timeout_seconds, self.settings.stage_timeout_seconds * 4),
                    cancel_event=self.cancel_event,
                    on_event=lambda kind, payload: self.events.put((kind, payload)),
                )
            except Exception as error:
                self.events.put(("worker_error", {"message": str(error), "trace": traceback.format_exc()}))

        self.worker = threading.Thread(target=work, name="ai-council-resume", daemon=True)
        self._start_worker()

    def _show_history_artifacts(self, payload: dict) -> None:
        if payload.get("load_id") != self._history_load_id:
            return
        if self._is_running():
            self._append_log("[history] 当前任务运行中，未载入其他历史记录。")
            return
        if payload.get("error"):
            if hasattr(self, 'history_status_var'): self.history_status_var.set('载入失败：' + payload['error'])
            self.messagebox.showerror("载入失败", payload["error"])
            return
        entry: HistoryEntry = payload["entry"]
        artifacts: dict[str, str] = payload["artifacts"]
        if not self.new_chat():
            return
        if entry.project:
            self.project_var.set(entry.project)
            self.current_chat.project = str(Path(entry.project).resolve(strict=False))
        self.goal_text.delete("1.0", "end")
        self.goal_text.insert("1.0", artifacts.get("goal", ""))
        self.mode_var.set(MODE_LABELS.get(entry.mode, MODE_LABELS["standard"]))
        self._set_text(self.initial_output, artifacts.get("initial", ""))
        self._set_text(self.critique_output, artifacts.get("critique", ""))
        self._set_text(self.claude_output, artifacts.get("claude", ""))
        self._set_text(self.final_output, artifacts.get("final", ""))
        self._set_text(self.execution_output, artifacts.get("execution", ""))
        self.current_chat.committee = "\n\n".join(artifacts.get(key, "") for key in ("initial", "critique", "claude", "final", "execution"))
        self.status_var.set("已载入历史记录；可在历史窗口按原批准继续失败任务，其他实施需生成并批准方案")
        if hasattr(self, 'history_status_var'): self.history_status_var.set('已载入所选记录')
        self._update_start_state()
        self.root.lift()

    def open_history_selection_folder(self) -> None:
        entry = self._selected_history_entry()
        if entry is None:
            return
        if os.name == "nt":
            os.startfile(entry.run_directory)
        else:
            self.messagebox.showinfo("记录目录", str(entry.run_directory))

    def export_history_selection(self) -> None:
        entry = self._selected_history_entry()
        if entry is None:
            return
        documents = Path.home() / "Documents"
        destination = self.filedialog.asksaveasfilename(
            title="导出 AI委员会报告",
            initialdir=str(documents if documents.is_dir() else Path.home()),
            initialfile=f"AI委员会-{entry.run_directory.name}.md",
            defaultextension=".md",
            filetypes=[("Markdown", "*.md"), ("所有文件", "*.*")],
        )
        if not destination:
            return
        target = Path(destination)
        if target.exists() and not self.messagebox.askyesno("确认覆盖", f"文件已经存在，是否覆盖？\n{target}"):
            return

        def work() -> None:
            try:
                export_run_markdown(entry, target)
                self.events.put(("history_exported", {"destination": str(target)}))
            except Exception as error:
                self.events.put(("history_exported", {"error": str(error)}))

        try:
            threading.Thread(target=work, name="ai-council-history-export", daemon=True).start()
        except RuntimeError:
            self.events.put(("history_exported", {'error': '历史导出线程启动失败；尚未写入目标文件。'}))

    def on_close(self) -> None:
        automatic = getattr(self, "automatic_window", None)
        if automatic and automatic.busy:
            automatic.cancel()
            self.status_var.set("正在取消自动协作；清理完成后可退出。")
            return
        running = self._is_running()
        if running:
            if not self.messagebox.askyesno("仍在运行", "讨论仍在运行。取消并退出吗？"):
                return
        if not self._allow_leave_chat():
            return
        if running:
            self.cancel_event.set()
            self.status_var.set('正在取消并等待调用清理；结束后可再次关闭窗口。')
            return
        services = getattr(self, '_seven_c_services', None)
        if services is not None:
            try:
                services.close()
            except (OSError, ValueError, RuntimeError):
                self.messagebox.showerror('预览服务清理失败', '请在配置与运行服务面板停止本应用启动的服务后再退出。', parent=self.root)
                return
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AI委员会")
    parser.add_argument("--doctor", action="store_true", help="print dependency status and exit")
    parser.add_argument("--headless", action="store_true", help="run the four-stage council without the GUI")
    parser.add_argument("--project", type=Path, help="project directory for --headless")
    parser.add_argument("--goal", help="project goal for --headless")
    parser.add_argument("--timeout", type=int, help="timeout per stage in seconds")
    parser.add_argument("--total-timeout", type=int, help="total run timeout in seconds")
    parser.add_argument("--output-multiplier", type=float, help="output length multiplier")
    parser.add_argument("--dsh-reasoning-effort", choices=DSH_REASONING_EFFORTS, help="DSH reasoning effort")
    parser.add_argument("--claude-reasoning-effort", choices=CLAUDE_REASONING_EFFORTS, help="Claude reasoning effort")
    parser.add_argument("--reasoning-effort", choices=REASONING_EFFORTS, help="Codex reasoning effort")
    parser.add_argument("--codex-entry", choices=("astra", "sol"), help="Codex launcher")
    parser.add_argument("--dsh", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--claude", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument(
        "--mode",
        choices=("quick", "standard", "deep"),
        default=None,
        help="discussion mode",
    )
    return parser.parse_args()


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")
    args = parse_args()
    if args.doctor:
        report = doctor(args.codex_entry or load_settings()[0].codex_entry)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if (
            report["codex_available"]
            and report["dsh_available"]
            and report["claude_available"]
        ) else 1
    if args.headless:
        if args.project is None or not args.goal:
            print("--headless requires --project and --goal", file=sys.stderr)
            return 2

        try:
            settings, _revision = load_settings()
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2

        def emit(kind: str, payload: dict) -> None:
            if kind == "log" and payload.get("line"):
                print(f"[{payload.get('stage')}:{payload.get('channel')}] {payload.get('line')}", file=sys.stderr)
            elif kind == "state":
                print(payload.get("message", ""), file=sys.stderr)

        result = run_council(
            args.project,
            args.goal,
            timeout_seconds=args.timeout or settings.stage_timeout_seconds,
            dsh_reasoning_effort=args.dsh_reasoning_effort or settings.dsh_reasoning_effort,
            claude_reasoning_effort=args.claude_reasoning_effort or settings.claude_reasoning_effort,
            total_timeout_seconds=args.total_timeout or settings.total_timeout_seconds,
            mode=args.mode or settings.default_mode,
            output_multiplier=(
                args.output_multiplier
                if args.output_multiplier is not None
                else settings.output_multiplier
            ),
            enable_dsh=settings.enable_dsh if args.dsh is None else args.dsh,
            enable_claude=settings.enable_claude if args.claude is None else args.claude,
            codex_entry=(
                args.codex_entry
                if args.codex_entry is not None
                else (settings.codex_entry)
            ),
            reasoning_effort=args.reasoning_effort or settings.codex_reasoning_effort,
            architect_provider=settings.architect_provider,
            critic_provider=settings.critic_provider,
            reviewer_provider=settings.reviewer_provider,
            synthesizer_provider=settings.synthesizer_provider,
            agents=settings.agents,
            on_event=emit,
        )
        print(result.final)
        print(f"\n记录目录：{result.run_directory}", file=sys.stderr)
        return 0

    set_windows_dpi_awareness()
    CouncilApp().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
