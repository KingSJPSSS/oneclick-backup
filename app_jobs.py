from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Optional

import tkinter as tk
from tkinter import ttk
from tkinter import filedialog, messagebox
from tkinter.scrolledtext import ScrolledText

# 不在此处 import tkinterdnd2 / 不自动 pip：导入阶段若联网装包或加载 DLL 会长时间阻塞主线程，表现为白屏「未响应」。
# 拖拽在 _setup_drag_and_drop 中按需 import；根窗口始终用标准 tk.Tk（TkinterDnD.Tk() 在部分 Windows 上会卡死）。

try:
    from .backup_engine import BackupCancelled, BackupLock, BackupRunResult, backup_one_run
    from .config import AppConfig, AutoScheduleConfig, BackupJob, app_config_from_export_dict, config_path, load_config, project_dir, save_config
except ImportError:  # 兼容直接运行脚本：sys.path 里会包含当前目录
    from backup_engine import BackupCancelled, BackupLock, BackupRunResult, backup_one_run
    from config import AppConfig, AutoScheduleConfig, BackupJob, app_config_from_export_dict, config_path, load_config, project_dir, save_config


def _startup_log_paths() -> list[Path]:
    paths: list[Path] = []
    try:
        paths.append(Path(__file__).resolve().parent / "OneClickBackup_startup.log")
    except Exception:
        pass
    try:
        paths.append(Path(tempfile.gettempdir()) / "OneClickBackup_startup.log")
    except Exception:
        pass
    return paths


def startup_log_append(msg: str) -> None:
    """双击/pythonw 无控制台时用于诊断：同目录与 %%TEMP%% 各写一份。"""
    line = f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
    for p in _startup_log_paths():
        try:
            with p.open("a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass


def _write_startup_failure(tb: str) -> None:
    startup_log_append("FAIL:\n" + tb)
    for base in (Path(__file__).resolve().parent, Path(tempfile.gettempdir())):
        try:
            (base / "startup_error.log").write_text(tb, encoding="utf-8")
        except Exception:
            pass


def _is_valid_hhmm(s: str) -> bool:
    try:
        parts = s.strip().split(":")
        if len(parts) != 2:
            return False
        hh = int(parts[0])
        mm = int(parts[1])
        return 0 <= hh <= 23 and 0 <= mm <= 59
    except Exception:
        return False


# 从日志等文本中提取 Windows 风格路径（用于双击打开）
_PATH_IN_TEXT_RE = re.compile(
    r"(?:[A-Za-z]:[/\\][^\s\n\r\"<>|*]+|\\\\[^\s\n\r\"<>|*]+(?:[/\\][^\s\n\r\"<>|*]+)*)"
)


def extract_first_existing_path_from_line(line: str) -> Optional[str]:
    """从一行文字中找出第一个已存在的文件或目录路径。"""
    if not line or not line.strip():
        return None
    for m in _PATH_IN_TEXT_RE.finditer(line):
        cand = m.group(0).rstrip(".,;，。）)")
        try:
            p = Path(cand).expanduser().resolve()
        except Exception:
            continue
        if p.exists():
            return str(p)
    return None


def _parse_hhmm(s: str) -> Optional[dt.time]:
    if not _is_valid_hhmm(s):
        return None
    hh, mm = map(int, s.strip().split(":"))
    return dt.time(hour=hh, minute=mm)


class JobSchedulerHandle:
    def __init__(self, stop_event: threading.Event, token: int) -> None:
        self.stop_event = stop_event
        self.token = token


# ui-ux-pro-max design-system（search.py "desktop backup utility..." --design-system）
# 映射到 Tkinter：极简白底 + 深色正文 + 金色主操作（无 emoji 图标）
_DESIGN = {
    "bg": "#FFFFFF",
    "bg_muted": "#FAFAFA",
    "text": "#171717",
    "text_secondary": "#404040",
    "text_muted": "#525252",
    "border": "#E5E5E5",
    "accent": "#D4AF37",
    "accent_active": "#C9A432",
    "selection": "#171717",
    "selection_fg": "#FFFFFF",
}


class OneClickBackupJobsApp:
    def __init__(self, root: tk.Tk) -> None:
        startup_log_append("app: __init__ begin")
        self.root = root
        self.root.title("OneClick Backup · I盘备份工具")
        self.root.geometry("980x700")
        self.root.minsize(920, 620)
        self._ds = dict(_DESIGN)
        startup_log_append("app: _init_theme")
        self._init_theme()

        startup_log_append("app: load_config")
        self.cfg: AppConfig = load_config()
        self.active_job_id: Optional[str] = self.cfg.jobs[0].id if self.cfg.jobs else None

        self.job_locks: dict[str, BackupLock] = {}
        self.schedulers: dict[str, JobSchedulerHandle] = {}
        self._scheduler_token = 0

        # UI state
        self._ui_loading = False
        self._syncing_job_trees = False
        self._rendering_job_list = False
        self._tooltip_win: Optional[tk.Toplevel] = None
        self._tooltip_after_id: Optional[str] = None
        self._tooltip_pending_key: Optional[tuple[str, str]] = None  # (row_iid, col)
        self._undo_json: Optional[str] = None  # 上一级配置的 JSON 快照（仅保留一步）
        # 任务表行内拖拽排序
        self._job_drag_iid: Optional[str] = None
        self._job_drag_start_y: int = 0
        self._job_drag_active: bool = False

        startup_log_append("app: _build_ui")
        self._build_ui()
        startup_log_append("app: _build_ui done")
        # 样式美化延后到首帧之后，避免首屏长时间白屏/未响应
        self.root.after(80, self._apply_ui_polish)
        self._bind_shortcuts()
        startup_log_append("app: _render_job_list")
        self._render_job_list()
        startup_log_append("app: _render_job_list done")
        startup_log_append("app: _load_active_job_into_ui")
        self._load_active_job_into_ui()
        startup_log_append("app: _load_active_job_into_ui done")
        self._sync_auto_ui_state()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        # 调度器与拖拽延后到事件循环首轮，避免与首帧绘制抢主线程（减轻「未响应」白屏）
        self.root.after(0, self._deferred_startup)
        startup_log_append("app: __init__ complete")

    def _deferred_startup(self) -> None:
        try:
            self._start_schedulers_for_enabled_jobs()
        except Exception as e:  # noqa: BLE001
            try:
                self.log(f"自动备份调度初始化异常：{e}")
            except Exception:
                pass
        try:
            # 默认自动尝试启用拖拽；可用 ONCLICKBACKUP_DND=0 显式关闭
            if os.environ.get("ONCLICKBACKUP_DND", "1").strip() == "0":
                self.log("拖拽导入：已按环境变量 ONCLICKBACKUP_DND=0 关闭。")
            else:
                self._setup_drag_and_drop()
        except Exception as e:  # noqa: BLE001
            try:
                self.log(f"拖拽初始化异常：{e}")
            except Exception:
                pass
        if not self.cfg.jobs:
            try:
                self.log("当前没有任何任务。点击“添加任务”开始配置。")
            except Exception:
                pass

    def _init_theme(self) -> None:
        # 勿调用 tkinter.font.families()：在部分 Windows 上会阻塞主线程数秒，表现为「未响应」白屏
        self.root.option_add("*Font", "{Segoe UI} 10")

        self.root.configure(bg=self._ds["bg"])

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        bg = self._ds["bg"]
        fg = self._ds["text"]
        style.configure("TLabel", background=bg, foreground=fg)
        style.configure("TLabelframe", background=bg)
        style.configure("TLabelframe.Label", background=bg, foreground=self._ds["text_secondary"], font=("Segoe UI", 10, "bold"))
        style.configure("TButton", padding=(10, 6))
        style.configure("TScrollbar", background=self._ds["bg_muted"], troughcolor=self._ds["bg_muted"], bordercolor=self._ds["border"])
        # 主界面备份进度条用细条，节省纵向空间
        style.configure(
            "TProgressbar",
            troughcolor=self._ds["bg_muted"],
            background=self._ds["accent"],
            bordercolor=self._ds["border"],
            thickness=5,
        )
        # 任务列表表格（Treeview）
        style.configure(
            "Treeview",
            background=self._ds["bg_muted"],
            fieldbackground=self._ds["bg_muted"],
            foreground=self._ds["text"],
            rowheight=26,
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background=self._ds["bg_muted"],
            foreground=self._ds["text_secondary"],
            relief="flat",
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Treeview",
            background=[("selected", self._ds["selection"])],
            foreground=[("selected", self._ds["selection_fg"])],
        )

    def _build_ui(self) -> None:
        # 主区直接铺满根窗口：左侧与右上配置区固定不随整页滚动；仅列表/树/日志等控件内部滚动
        # tk.Frame 的 pady 不支持 (上,下) 元组时会在部分 Tcl 上报错，边距放在 pack 上
        outer = tk.Frame(self.root, bg=self._ds["bg"])
        self._outer_frame = outer
        outer.pack(fill=tk.BOTH, expand=True, padx=16, pady=(6, 12))

        # 顶栏单行压缩：减少标题下空白，右侧功能区尽量顶满内容区
        hdr = tk.Frame(outer, bg=self._ds["bg"])
        hdr.pack(fill=tk.X, pady=(0, 4))
        hdr_row = tk.Frame(hdr, bg=self._ds["bg"])
        hdr_row.pack(anchor="w")
        tk.Label(
            hdr_row,
            text="I 盘备份工具",
            font=("Segoe UI", 13, "bold"),
            fg=self._ds["text"],
            bg=self._ds["bg"],
        ).pack(side=tk.LEFT)
        tk.Frame(outer, height=1, bg=self._ds["border"]).pack(fill=tk.X, pady=(0, 4))

        # ---------- 三栏：左导航 | 右上操作区 | 右下状态区 ----------
        work = tk.Frame(outer, bg=self._ds["bg"])
        work.pack(fill=tk.BOTH, expand=True)

        # 左侧：任务管理 + 自动备份（固定不随右上滚动）
        frm_left = tk.Frame(work, bg=self._ds["bg"])
        frm_left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 6))
        frm_left.configure(width=170)
        frm_left.pack_propagate(False)

        frm_left_tasks = tk.LabelFrame(frm_left, text="任务管理", padx=6, pady=6, bg=self._ds["bg"], fg=self._ds["text_secondary"])
        frm_left_tasks.pack(fill=tk.X)
        btn_add_job = tk.Button(frm_left_tasks, text="添加任务", command=self.add_job)
        btn_rm_job = tk.Button(frm_left_tasks, text="删除任务", command=self.remove_active_job)
        btn_save_cfg = tk.Button(frm_left_tasks, text="保存配置", command=self.save_config_manual)
        btn_export_cfg = tk.Button(frm_left_tasks, text="导出配置", command=self.export_tasks_config)
        btn_import_cfg = tk.Button(frm_left_tasks, text="导入配置", command=self.import_tasks_config)
        btn_add_job.pack(fill=tk.X, pady=(0, 4))
        btn_rm_job.pack(fill=tk.X, pady=(0, 4))
        btn_save_cfg.pack(fill=tk.X, pady=(0, 4))
        btn_export_cfg.pack(fill=tk.X, pady=(0, 4))
        btn_import_cfg.pack(fill=tk.X)

        frm_auto = tk.LabelFrame(frm_left, text="自动备份", padx=6, pady=6, bg=self._ds["bg"], fg=self._ds["text_secondary"])
        frm_auto.pack(fill=tk.X, pady=(10, 0))

        self.auto_enabled_var = tk.BooleanVar(value=False)
        chk_auto = tk.Checkbutton(
            frm_auto,
            text="启用自动备份",
            variable=self.auto_enabled_var,
            command=self.on_toggle_auto,
            bg=self._ds["bg"],
            fg=self._ds["text"],
            activebackground=self._ds["bg"],
            activeforeground=self._ds["text"],
            selectcolor=self._ds["bg"],
        )
        chk_auto.grid(row=0, column=0, columnspan=2, sticky="w")

        self.schedule_mode_var = tk.StringVar(value="daily")
        rb_interval = tk.Radiobutton(
            frm_auto,
            text="每隔 N 分钟",
            variable=self.schedule_mode_var,
            value="interval",
            command=self.on_schedule_mode_changed,
            bg=self._ds["bg"],
            fg=self._ds["text"],
            activebackground=self._ds["bg"],
            activeforeground=self._ds["text"],
            selectcolor=self._ds["bg"],
        )
        rb_daily = tk.Radiobutton(
            frm_auto,
            text="每天固定时间",
            variable=self.schedule_mode_var,
            value="daily",
            command=self.on_schedule_mode_changed,
            bg=self._ds["bg"],
            fg=self._ds["text"],
            activebackground=self._ds["bg"],
            activeforeground=self._ds["text"],
            selectcolor=self._ds["bg"],
        )
        rb_interval.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        rb_daily.grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

        self.interval_var = tk.StringVar(value="60")
        tk.Label(frm_auto, text="N（分钟）：", bg=self._ds["bg"], fg=self._ds["text"]).grid(row=2, column=0, sticky="w", padx=(0, 4))
        self.interval_entry = tk.Entry(frm_auto, textvariable=self.interval_var, width=8)
        self.interval_entry.grid(row=2, column=1, sticky="w")

        self.daily_time_var = tk.StringVar(value="03:00")
        tk.Label(frm_auto, text="时间 HH:MM：", bg=self._ds["bg"], fg=self._ds["text"]).grid(row=4, column=0, sticky="w", padx=(0, 4), pady=(2, 0))
        self.daily_entry = tk.Entry(frm_auto, textvariable=self.daily_time_var, width=8)
        self.daily_entry.grid(row=4, column=1, sticky="w", pady=(2, 0))

        frm_auto.grid_columnconfigure(1, weight=1)

        # 右侧：上下分栏；右下（备份/进度/日志）约占本列高度 1/3，右上约 2/3
        right_col = tk.Frame(work, bg=self._ds["bg"])
        right_col.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        right_col.grid_rowconfigure(0, weight=2)
        right_col.grid_rowconfigure(1, weight=1)
        right_col.grid_columnconfigure(0, weight=1)

        frm_right_top = tk.Frame(right_col, bg=self._ds["bg"])
        frm_right_top.grid(row=0, column=0, sticky="nsew")
        frm_right_bottom = tk.Frame(right_col, bg=self._ds["bg"])
        frm_right_bottom.grid(row=1, column=0, sticky="nsew", pady=(6, 0))

        # 右上：仅本区域可纵向滚动（黄框）；右下按钮/进度/日志固定
        scroll_wrap = tk.Frame(frm_right_top, bg=self._ds["bg"])
        scroll_wrap.pack(fill=tk.BOTH, expand=True)
        self._editor_canvas = tk.Canvas(scroll_wrap, highlightthickness=0, bg=self._ds["bg"])
        self._editor_vscroll = ttk.Scrollbar(scroll_wrap, orient="vertical", command=self._editor_canvas.yview)
        self._editor_canvas.configure(yscrollcommand=self._editor_vscroll.set)
        self._editor_vscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._editor_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        inner = tk.Frame(self._editor_canvas, bg=self._ds["bg"])
        self._editor_inner_window = self._editor_canvas.create_window((0, 0), window=inner, anchor="nw")

        def _on_editor_inner_configure(_event=None):
            self._editor_canvas.configure(scrollregion=self._editor_canvas.bbox("all"))

        def _on_editor_canvas_configure(event):
            self._editor_canvas.itemconfigure(self._editor_inner_window, width=event.width)

        inner.bind("<Configure>", _on_editor_inner_configure)
        self._editor_canvas.bind("<Configure>", _on_editor_canvas_configure)

        # ----- 右上：顶行编辑；四列表格总览（参考线框表）；下方为当前任务的源/目标编辑区 -----
        self.job_name_var = tk.StringVar()
        frm_task_edit = tk.LabelFrame(
            inner,
            text="当前任务",
            padx=8,
            pady=6,
            bg=self._ds["bg"],
            fg=self._ds["text_secondary"],
        )
        frm_task_edit.pack(fill=tk.BOTH, expand=True, pady=(0, 0))
        frm_task_edit.grid_columnconfigure(0, weight=1)
        frm_task_edit.grid_rowconfigure(2, weight=3)
        frm_task_edit.grid_rowconfigure(4, weight=2)

        row_top = tk.Frame(frm_task_edit, bg=self._ds["bg"])
        row_top.grid(row=0, column=0, sticky="ew")
        tk.Label(row_top, text="任务名称：", bg=self._ds["bg"], fg=self._ds["text"]).pack(side=tk.LEFT)
        name_wrap = tk.Frame(row_top, bg=self._ds["bg"])
        name_wrap.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 10))
        self.name_entry = tk.Entry(name_wrap, textvariable=self.job_name_var)
        self.name_entry.pack(fill=tk.X)
        tk.Button(row_top, text="添加文件", command=self.add_files, bg=self._ds["bg_muted"], fg=self._ds["text"]).pack(side=tk.LEFT, padx=(0, 5))
        tk.Button(row_top, text="添加文件夹", command=self.add_dirs, bg=self._ds["bg_muted"], fg=self._ds["text"]).pack(side=tk.LEFT, padx=(0, 5))
        tk.Button(row_top, text="移除选中", command=self.remove_selected_top_bar, bg=self._ds["bg_muted"], fg=self._ds["text"]).pack(side=tk.LEFT, padx=(0, 5))
        tk.Button(row_top, text="清空任务", command=self.clear_entire_current_task, bg=self._ds["bg_muted"], fg=self._ds["text"]).pack(side=tk.LEFT, padx=(0, 0))

        tk.Frame(frm_task_edit, height=1, bg=self._ds["border"]).grid(row=1, column=0, sticky="ew", pady=(6, 6))

        tree_outer = tk.Frame(frm_task_edit, bg=self._ds["border"], bd=1, highlightthickness=0)
        tree_outer.grid(row=2, column=0, sticky="nsew")
        tree_outer.grid_rowconfigure(0, weight=1)
        tree_outer.grid_columnconfigure(0, weight=1)
        inner_tree = tk.Frame(tree_outer, bg=self._ds["bg"])
        inner_tree.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
        inner_tree.grid_rowconfigure(0, weight=1)
        inner_tree.grid_columnconfigure(0, weight=1)

        tree_scroll_y = ttk.Scrollbar(inner_tree, orient="vertical")
        tree_scroll_x = ttk.Scrollbar(inner_tree, orient="horizontal")
        self.jobs_tree = ttk.Treeview(
            inner_tree,
            columns=("name", "last", "sources", "dest"),
            show="headings",
            height=10,
            selectmode="extended",
            yscrollcommand=tree_scroll_y.set,
            xscrollcommand=tree_scroll_x.set,
        )
        tree_scroll_y.config(command=self.jobs_tree.yview)
        tree_scroll_x.config(command=self.jobs_tree.xview)
        self.jobs_tree.heading("name", text="任务名称")
        self.jobs_tree.heading("last", text="上次备份")
        self.jobs_tree.heading("sources", text="备份目录")
        self.jobs_tree.heading("dest", text="备份地址")
        self.jobs_tree.column("name", width=120, minwidth=72, stretch=True, anchor="w")
        self.jobs_tree.column("last", width=145, minwidth=88, stretch=False, anchor="w")
        self.jobs_tree.column("sources", width=260, minwidth=120, stretch=True, anchor="w")
        self.jobs_tree.column("dest", width=280, minwidth=120, stretch=True, anchor="w")
        self.jobs_tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll_y.grid(row=0, column=1, sticky="ns")
        tree_scroll_x.grid(row=1, column=0, sticky="ew")

        self.jobs_tree.bind("<<TreeviewSelect>>", self.on_job_selected)
        self.jobs_tree.bind("<Delete>", self.on_jobs_tree_delete_key)
        self.jobs_tree.bind("<BackSpace>", self.on_jobs_tree_delete_key)
        self.jobs_tree.bind("<Motion>", self._on_jobs_tree_motion)
        self.jobs_tree.bind("<Leave>", self._on_jobs_tree_leave)
        self.jobs_tree.bind("<Double-1>", self.on_jobs_tree_double_click)
        self.jobs_tree.bind("<Shift-Double-1>", self.on_jobs_tree_shift_double_click)
        self._bind_jobs_tree_row_reorder()

        tk.Frame(frm_task_edit, height=1, bg=self._ds["border"]).grid(row=3, column=0, sticky="ew", pady=(4, 4))

        self.dest_var = tk.StringVar()
        frm_paths_split = tk.Frame(frm_task_edit, bg=self._ds["bg"])
        frm_paths_split.grid(row=4, column=0, sticky="nsew")
        frm_paths_split.columnconfigure(0, weight=1, uniform="need_dest")
        frm_paths_split.columnconfigure(1, weight=1, uniform="need_dest")
        frm_paths_split.rowconfigure(0, weight=1)

        frm_need = tk.LabelFrame(
            frm_paths_split,
            text="备份目录（编辑源路径）",
            padx=6,
            pady=5,
            bg=self._ds["bg"],
            fg=self._ds["text_secondary"],
        )
        frm_need.grid(row=0, column=0, sticky="nsew", padx=(0, 3))
        frm_need.grid_columnconfigure(0, weight=1)
        frm_need.grid_rowconfigure(0, weight=1)

        paths_wrap = tk.Frame(frm_need, bg=self._ds["bg"])
        paths_wrap.grid(row=0, column=0, sticky="nsew")
        paths_wrap.grid_columnconfigure(0, weight=1)
        paths_wrap.grid_rowconfigure(0, weight=1)
        lb_scroll = ttk.Scrollbar(paths_wrap, orient="vertical")
        self.sources_listbox = tk.Listbox(paths_wrap, height=6, selectmode=tk.EXTENDED, yscrollcommand=lb_scroll.set)
        lb_scroll.config(command=self.sources_listbox.yview)
        lb_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.sources_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.sources_info_var = tk.StringVar(value="已选 0 个路径")
        tk.Label(frm_need, textvariable=self.sources_info_var, anchor="w", bg=self._ds["bg"], fg=self._ds["text_muted"]).grid(
            row=1, column=0, sticky="w", pady=(6, 0)
        )

        frm_dest_block = tk.LabelFrame(
            frm_paths_split,
            text="备份地址（编辑目标）",
            padx=6,
            pady=5,
            bg=self._ds["bg"],
            fg=self._ds["text_secondary"],
        )
        frm_dest_block.grid(row=0, column=1, sticky="nsew", padx=(3, 0))
        self.dest_drop_zone = frm_dest_block
        # 路径与按钮勿挤在同一行：长中文按钮会占满宽度，导致 Entry 列被压成近 0 宽、路径不显示
        frm_dest_block.grid_columnconfigure(0, weight=1)
        self.dest_entry = tk.Entry(frm_dest_block, textvariable=self.dest_var)
        self.dest_entry.grid(row=0, column=0, padx=5, pady=(4, 4), sticky="ew")
        btn_pick = tk.Button(frm_dest_block, text="选择备份目录", command=self.pick_dest_dir)
        btn_pick.grid(row=1, column=0, padx=5, pady=(0, 4), sticky="w")

        # 右键菜单 + Ctrl+V 粘贴路径
        self._sources_menu = tk.Menu(self.root, tearoff=0)
        self._sources_menu.add_command(label="从剪贴板粘贴路径", command=self.paste_paths_from_clipboard)
        self.sources_listbox.bind("<Button-3>", self.on_sources_right_click)
        self.sources_listbox.bind("<Control-v>", self.on_sources_ctrl_v)
        self.sources_listbox.bind("<Control-V>", self.on_sources_ctrl_v)
        self.sources_listbox.bind("<Delete>", self.on_sources_delete_key)
        self.sources_listbox.bind("<BackSpace>", self.on_sources_delete_key)
        self.sources_listbox.bind("<Double-1>", self.on_sources_listbox_double_click_open)
        self.root.bind_all("<Delete>", self.on_global_delete_key, add="+")
        self.root.bind_all("<BackSpace>", self.on_global_delete_key, add="+")

        # ----- 右下：执行、进度、日志 -----
        frm_actions = tk.Frame(frm_right_bottom, bg=self._ds["bg"])
        frm_actions.pack(fill=tk.X)

        self.btn_backup_current = tk.Button(
            frm_actions,
            text="立即备份当前任务",
            command=self.backup_current_async,
            bg=self._ds["accent"],
            fg=self._ds["text"],
            activebackground=self._ds["accent_active"],
            activeforeground=self._ds["text"],
        )
        self.btn_backup_all = tk.Button(frm_actions, text="立即备份全部任务（异步并行）", command=self.backup_all_async)
        self.btn_backup_current.pack(side=tk.LEFT)
        self.btn_backup_all.pack(side=tk.LEFT, padx=10)

        self.status_var = tk.StringVar(value="就绪")
        lbl_status = tk.Label(frm_actions, textvariable=self.status_var, anchor="w", bg=self._ds["bg"], fg=self._ds["text"])
        lbl_status.pack(side=tk.LEFT, padx=12)
        self.hotkey_var = tk.StringVar(
            value="快捷键：Ctrl+N 新建 | Ctrl+S 备份当前 | Ctrl+Shift+S 备份全部 | Ctrl+A 全选 | Ctrl+Z 撤销 | Ctrl+O 导出 | Ctrl+I 导入 | 任务表 Delete 删任务；拖拽任务行可排序；双击路径打开文件夹；任务表 Shift+双击 切到下方编辑；导出未选=全部"
        )
        tk.Label(frm_actions, textvariable=self.hotkey_var, anchor="w", fg=self._ds["text_muted"], bg=self._ds["bg"]).pack(side=tk.RIGHT)

        # Progress（压缩：细进度条 + 紧凑内边距）
        frm_progress = tk.LabelFrame(frm_right_bottom, text="备份进度", padx=10, pady=4, bg=self._ds["bg"], fg=self._ds["text_secondary"])
        frm_progress.pack(fill=tk.X, pady=(6, 0))
        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress_text_var = tk.StringVar(value="未开始")
        self.progressbar = ttk.Progressbar(frm_progress, maximum=100, variable=self.progress_var)
        self.progressbar.pack(fill=tk.X, pady=(0, 2))
        self.progress_text_label = tk.Label(
            frm_progress,
            textvariable=self.progress_text_var,
            anchor="w",
            bg=self._ds["bg"],
            fg=self._ds["text_muted"],
            font=("Segoe UI", 8),
        )
        self.progress_text_label.pack(fill=tk.X, pady=(0, 0))
        self.progress_text_label.bind("<Double-1>", self.on_progress_text_double_click)

        # Log（压缩默认可视行数，完整内容在框内滚动查看）
        frm_log = tk.LabelFrame(frm_right_bottom, text="运行日志与实时记录", padx=10, pady=6, bg=self._ds["bg"], fg=self._ds["text_secondary"])
        frm_log.pack(fill=tk.BOTH, expand=True, pady=(6, 0))
        self.log_text = ScrolledText(frm_log, height=5, font=("Segoe UI", 9), wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        try:
            self.log_text.text.bind("<Double-1>", self.on_log_text_double_click)
        except Exception:
            pass

        # 输入变更自动保存
        self.dest_entry.bind("<FocusOut>", self.on_ui_fields_focus_out)
        self.name_entry.bind("<FocusOut>", self.on_ui_fields_focus_out)
        self.dest_entry.bind("<Double-1>", self.on_dest_entry_double_click_open)
        self.name_entry.bind("<Double-1>", self.on_name_entry_double_click_open)
        self.interval_entry.bind("<FocusOut>", self.on_schedule_field_focus_out)
        self.daily_entry.bind("<FocusOut>", self.on_schedule_field_focus_out)
        self.interval_entry.bind("<Return>", self.on_schedule_field_focus_out)
        self.daily_entry.bind("<Return>", self.on_schedule_field_focus_out)

        # 鼠标滚轮：任务树/源列表自身滚动；其余落在右上编辑区内时滚动 Canvas
        self._bind_editor_canvas_scroll(self._editor_canvas, inner)
        self._bind_mousewheel(self.jobs_tree)
        self._bind_mousewheel(self.sources_listbox)
        self._bind_mousewheel(self.log_text)
        self._bind_global_mousewheel()

    def _apply_ui_polish(self) -> None:
        # 样式遍历失败时不得阻止程序启动
        try:
            self._apply_ui_polish_inner()
        except Exception:
            pass

    def _apply_ui_polish_inner(self) -> None:
        # ui-ux-pro-max：高对比正文、清晰边框、主 CTA 金色、次级按钮浅灰（Tkinter 近似实现）
        ds = self._ds

        def walk(w):
            for child in w.winfo_children():
                yield child
                yield from walk(child)

        # 内容在 Canvas 内嵌 Frame 中：从 outer 遍历更可靠
        roots = [self.root]
        if hasattr(self, "_outer_frame"):
            roots.append(self._outer_frame)

        seen: set[int] = set()

        for r in roots:
            for widget in walk(r):
                wid = id(widget)
                if wid in seen:
                    continue
                seen.add(wid)
                try:
                    if isinstance(widget, tk.Frame):
                        widget.configure(bg=ds["bg"])
                    elif isinstance(widget, tk.LabelFrame):
                        widget.configure(bg=ds["bg"], fg=ds["text_secondary"], bd=1, relief="solid", highlightbackground=ds["border"])
                    elif isinstance(widget, tk.Label):
                        try:
                            widget.configure(bg=ds["bg"])
                        except Exception:
                            pass
                    elif isinstance(widget, tk.Entry):
                        widget.configure(
                            relief="flat",
                            bd=0,
                            highlightthickness=1,
                            highlightbackground=ds["border"],
                            highlightcolor=ds["text"],
                            bg=ds["bg"],
                            fg=ds["text"],
                            insertbackground=ds["text"],
                        )
                    elif isinstance(widget, tk.Listbox):
                        widget.configure(
                            relief="flat",
                            bd=0,
                            highlightthickness=1,
                            highlightbackground=ds["border"],
                            highlightcolor=ds["text"],
                            bg=ds["bg_muted"],
                            fg=ds["text"],
                            selectbackground=ds["selection"],
                            selectforeground=ds["selection_fg"],
                        )
                    elif isinstance(widget, (tk.Checkbutton, tk.Radiobutton)):
                        widget.configure(
                            bg=ds["bg"],
                            fg=ds["text"],
                            activebackground=ds["bg"],
                            activeforeground=ds["text"],
                            selectcolor=ds["bg"],
                        )
                    elif isinstance(widget, tk.Button):
                        txt = widget.cget("text")
                        widget.configure(cursor="hand2")
                        if "立即备份当前任务" in txt:
                            widget.configure(
                                bg=ds["accent"],
                                fg=ds["text"],
                                activebackground=ds["accent_active"],
                                activeforeground=ds["text"],
                                relief="flat",
                                bd=0,
                                padx=14,
                                pady=8,
                            )
                        else:
                            widget.configure(
                                bg=ds["bg_muted"],
                                fg=ds["text"],
                                activebackground=ds["border"],
                                activeforeground=ds["text"],
                                relief="flat",
                                bd=0,
                                padx=12,
                                pady=6,
                            )
                except Exception:
                    pass

        try:
            self.log_text.configure(
                bg=ds["bg_muted"],
                fg=ds["text"],
                relief="flat",
                bd=0,
                highlightthickness=1,
                highlightbackground=ds["border"],
                highlightcolor=ds["text"],
                insertbackground=ds["text"],
            )
        except Exception:
            pass

    def log(self, msg: str) -> None:
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.log_text.insert(tk.END, f"[{ts}] {msg}\n")
        self.log_text.see(tk.END)

    def _cancel_tooltip_schedule(self) -> None:
        if self._tooltip_after_id:
            try:
                self.root.after_cancel(self._tooltip_after_id)
            except Exception:
                pass
            self._tooltip_after_id = None

    def _hide_tooltip(self) -> None:
        if self._tooltip_win:
            try:
                self._tooltip_win.destroy()
            except Exception:
                pass
            self._tooltip_win = None

    def _on_jobs_tree_leave(self, _event=None) -> None:
        self._tooltip_pending_key = None
        self._cancel_tooltip_schedule()
        self._hide_tooltip()

    def _on_jobs_tree_motion(self, event) -> None:
        row = self.jobs_tree.identify_row(event.y)
        col = self.jobs_tree.identify_column(event.x)
        key = (row, col)
        if not row or col not in ("#3", "#4"):
            if self._tooltip_pending_key is not None:
                self._tooltip_pending_key = None
                self._cancel_tooltip_schedule()
                self._hide_tooltip()
            return
        if key == self._tooltip_pending_key:
            return
        self._tooltip_pending_key = key
        self._cancel_tooltip_schedule()
        self._hide_tooltip()
        self._tooltip_after_id = self.root.after(400, lambda r=row, c=col: self._show_tooltip_for_cell(r, c))

    def _show_tooltip_for_cell(self, row_iid: str, col: str) -> None:
        self._tooltip_after_id = None
        if self._tooltip_pending_key != (row_iid, col):
            return
        job = next((j for j in self.cfg.jobs if j.id == row_iid), None)
        if not job:
            return
        if col == "#3":
            title = "备份目录（源路径）"
            if not job.sources:
                body = "（无）"
            else:
                body = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(job.sources))
        elif col == "#4":
            title = "备份地址（目标）"
            body = job.dest_root.strip() if job.dest_root else "（未设置）"
        else:
            return
        self._hide_tooltip()
        tw = tk.Toplevel(self.root)
        tw.wm_overrideredirect(True)
        try:
            tw.wm_attributes("-topmost", True)
        except Exception:
            pass
        tw.configure(bg="#F5F5F5")
        lbl = tk.Label(
            tw,
            text=f"{title}\n{'-' * min(28, len(title) + 4)}\n{body}",
            justify="left",
            anchor="nw",
            bg="#F5F5F5",
            fg="#171717",
            font=("Segoe UI", 9),
            padx=10,
            pady=8,
            wraplength=720,
        )
        lbl.pack()
        self._tooltip_win = tw
        x = self.root.winfo_pointerx() + 14
        y = self.root.winfo_pointery() + 14
        tw.geometry(f"+{x}+{y}")

    def _setup_drag_and_drop(self) -> None:
        try:
            from tkinterdnd2 import DND_FILES as _dnd_files  # type: ignore
        except Exception:
            self.log("拖拽导入：未启用（请 pip install tkinterdnd2 以支持拖拽文件/文件夹到列表）。")
            return

        try:
            # 在源路径列表上启用拖拽导入
            self.sources_listbox.drop_target_register(_dnd_files)
            self.sources_listbox.dnd_bind("<<Drop>>", self.on_sources_drop)
            # 在目标目录输入区域启用拖拽导入
            self.dest_entry.drop_target_register(_dnd_files)
            self.dest_entry.dnd_bind("<<Drop>>", self.on_dest_drop)
            self.dest_drop_zone.drop_target_register(_dnd_files)
            self.dest_drop_zone.dnd_bind("<<Drop>>", self.on_dest_drop)
            self.jobs_tree.drop_target_register(_dnd_files)
            self.jobs_tree.dnd_bind("<<Drop>>", self.on_jobs_tree_drop)
            self.log(
                "拖拽导入：已启用。可拖到下方列表/目标框；或拖到任务表「备份目录」「备份地址」列对应行，直接为该任务添加源或设置目标。"
            )
        except Exception as e:  # noqa: BLE001
            self.log(f"拖拽导入：启用失败：{e}")

    def _parse_drop_paths(self, event) -> list[str]:
        # event.data 是 Tk list 格式，Windows 下会带 { }，用 splitlist 最稳
        try:
            items = list(self.root.tk.splitlist(event.data))
        except Exception:
            # 兜底：按空格分割（可能不处理带空格路径）
            items = str(event.data).split()
        return [p for p in items if p]

    def on_sources_drop(self, event) -> None:
        items = self._parse_drop_paths(event)

        # 直接沿用 add_paths 的去重与保存逻辑
        self.add_paths(items)

    def on_dest_drop(self, event) -> None:
        items = self._parse_drop_paths(event)
        if not items:
            return
        p = Path(items[0])
        # 目标路径要求目录；拖入文件时自动使用父目录
        dest = p if p.is_dir() else p.parent
        self.dest_var.set(str(dest))
        self.on_ui_fields_focus_out()
        self.log(f"目标目录已通过拖拽设置为：{dest}")

    def open_path_in_file_manager(self, path_str: str) -> None:
        """在系统文件管理器中打开：目录则打开该文件夹；文件则打开所在文件夹并选中该文件。"""
        raw = (path_str or "").strip().strip('"').strip("'")
        if not raw or raw in ("—", "-", "未备份"):
            return
        try:
            p = Path(raw).expanduser()
            p = p.resolve()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("无法打开", f"路径无效：{path_str}\n{e}")
            return
        if not p.exists():
            messagebox.showinfo("提示", f"路径不存在：\n{p}")
            return
        try:
            if os.name == "nt":
                if p.is_dir():
                    os.startfile(str(p))  # noqa: S606
                else:
                    subprocess.Popen(["explorer", "/select,", str(p)])
            else:
                # 非 Windows：打开所在目录
                subprocess.Popen(["xdg-open", str(p if p.is_dir() else p.parent)])
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("打开失败", str(e))

    def on_sources_listbox_double_click_open(self, event) -> str:
        if self.sources_listbox.size() <= 0:
            return "break"
        idx = self.sources_listbox.nearest(event.y)
        if idx < 0 or idx >= self.sources_listbox.size():
            return "break"
        self.open_path_in_file_manager(self.sources_listbox.get(idx))
        return "break"

    def on_dest_entry_double_click_open(self, event) -> str:
        self.open_path_in_file_manager(self.dest_var.get())
        return "break"

    def on_name_entry_double_click_open(self, event) -> str:
        self.open_path_in_file_manager(self.job_name_var.get())
        return "break"

    def on_progress_text_double_click(self, event) -> str:
        line = self.progress_text_var.get() or ""
        path = extract_first_existing_path_from_line(line)
        if path:
            self.open_path_in_file_manager(path)
        return "break"

    def on_log_text_double_click(self, event) -> str:
        w = event.widget
        try:
            pos = w.index(f"@{event.x},{event.y}")
            line_start = w.index(f"{pos} linestart")
            line_end = w.index(f"{pos} lineend")
            line = w.get(line_start, line_end)
        except Exception:
            return "break"
        path = extract_first_existing_path_from_line(line)
        if path:
            self.open_path_in_file_manager(path)
        return "break"

    def _jobs_tree_cell_at_pointer(self) -> tuple[Optional[str], Optional[str]]:
        """根据鼠标指针返回 (row_iid, column)。column 为 Treeview 列 id，如 #3、#4。"""
        try:
            x = self.jobs_tree.winfo_pointerx() - self.jobs_tree.winfo_rootx()
            y = self.jobs_tree.winfo_pointery() - self.jobs_tree.winfo_rooty()
        except Exception:
            return None, None
        row = self.jobs_tree.identify_row(y)
        col = self.jobs_tree.identify_column(x)
        return (row or None), (col or None)

    def on_jobs_tree_drop(self, event) -> None:
        items = self._parse_drop_paths(event)
        if not items:
            return
        row, col = self._jobs_tree_cell_at_pointer()
        if not row or col not in ("#3", "#4"):
            self.log("请将文件/文件夹释放在任务表的「备份目录」或「备份地址」列的某一单元格内。")
            return
        if col == "#3":
            self.add_paths_to_job(row, items)
        else:
            self.set_dest_for_job_drop(row, items)

    def on_jobs_tree_double_click(self, event) -> str:
        """双击任务表：在资源管理器中打开对应路径（任务名称列若为真实路径则打开）。"""
        if self._rendering_job_list or self._ui_loading:
            return ""
        row = self.jobs_tree.identify_row(event.y)
        col = self.jobs_tree.identify_column(event.x)
        if not row:
            return ""
        job = next((j for j in self.cfg.jobs if j.id == row), None)
        if not job:
            return ""
        if col == "#1":
            name = (job.name or "").strip()
            if name and name not in ("—",):
                try:
                    p = Path(name).expanduser().resolve()
                    if p.exists():
                        self.open_path_in_file_manager(name)
                        return "break"
                except Exception:
                    pass
            return ""
        if col == "#2":
            return ""
        if col == "#3":
            if job.sources:
                self.open_path_in_file_manager(job.sources[0])
            else:
                self.log("该任务暂无备份目录，无法打开。")
            return "break"
        if col == "#4":
            dr = (job.dest_root or "").strip()
            if dr:
                self.open_path_in_file_manager(dr)
            else:
                self.log("该任务未设置备份地址。")
            return "break"
        return ""

    def on_jobs_tree_shift_double_click(self, event) -> str:
        """Shift+双击「备份目录 / 备份地址」列：选中该行并切换焦点到下方对应编辑区（与黄框一致）。"""
        if self._rendering_job_list or self._ui_loading:
            return ""
        row = self.jobs_tree.identify_row(event.y)
        col = self.jobs_tree.identify_column(event.x)
        if not row or col not in ("#3", "#4"):
            return ""
        if not any(j.id == row for j in self.cfg.jobs):
            return ""

        if row != self.active_job_id:
            self._save_active_job_from_ui()
            self.active_job_id = row
            self._syncing_job_trees = True
            try:
                self.jobs_tree.selection_set(row)
                self.jobs_tree.focus(row)
                self.jobs_tree.see(row)
            finally:
                self._syncing_job_trees = False
            self._load_active_job_into_ui()
            self._sync_auto_ui_state()

        self.root.after_idle(lambda c=col: self._focus_yellow_editor_for_tree_column(c))
        return "break"

    def _focus_yellow_editor_for_tree_column(self, col: str) -> None:
        if col == "#3":
            try:
                self.sources_listbox.focus_set()
            except Exception:
                pass
        elif col == "#4":
            try:
                self.dest_entry.focus_set()
                self.dest_entry.select_range(0, tk.END)
            except Exception:
                pass

    def add_paths_to_job(self, job_id: str, paths: list[str]) -> None:
        job = next((j for j in self.cfg.jobs if j.id == job_id), None)
        if not job:
            return
        merged: list[str] = list(job.sources)
        seen = set(merged)
        added = 0
        for p in paths:
            try:
                rp = str(Path(p).expanduser().resolve())
            except Exception:
                continue
            if rp in seen:
                continue
            merged.append(rp)
            seen.add(rp)
            added += 1
        if added == 0:
            self.log(f"{job.name}：拖拽路径均已存在，未添加。")
            return
        self._push_undo()
        job.sources = merged
        save_config(self.cfg)
        if self.active_job_id == job_id:
            self._ui_loading = True
            try:
                self.sources_listbox.delete(0, tk.END)
                for s in job.sources:
                    self.sources_listbox.insert(tk.END, s)
            finally:
                self._ui_loading = False
            self._refresh_sources_info()
        if self.jobs_tree.exists(job_id):
            self.jobs_tree.item(job_id, values=self._job_row_values(job))
        self.log(f"{job.name}：在任务表「备份目录」列拖拽添加 {added} 个路径。")

    def set_dest_for_job_drop(self, job_id: str, items: list[str]) -> None:
        if not items:
            return
        job = next((j for j in self.cfg.jobs if j.id == job_id), None)
        if not job:
            return
        p = Path(items[0])
        dest = p if p.is_dir() else p.parent
        dest_s = str(dest)
        if (job.dest_root or "").strip() == dest_s.strip():
            self.log(f"{job.name}：备份地址已是 {dest_s}，未更改。")
            return
        self._push_undo()
        job.dest_root = dest_s
        save_config(self.cfg)
        if self.active_job_id == job_id:
            self.dest_var.set(dest_s)
        if self.jobs_tree.exists(job_id):
            self.jobs_tree.item(job_id, values=self._job_row_values(job))
        self.log(f"{job.name}：在任务表「备份地址」列拖拽设置目标为：{dest_s}")

    def _get_active_job(self) -> Optional[BackupJob]:
        if not self.active_job_id:
            return None
        for j in self.cfg.jobs:
            if j.id == self.active_job_id:
                return j
        return None

    @staticmethod
    def _format_sources_cell(sources: list[str]) -> str:
        if not sources:
            return "—"
        if len(sources) == 1:
            return sources[0]
        return f"{sources[0]}；等 {len(sources)} 项"

    def _job_row_values(self, job: BackupJob) -> tuple[str, str, str, str]:
        last = job.last_backup_at if job.last_backup_at else "未备份"
        dest = job.dest_root.strip() if job.dest_root else "—"
        return (job.name, last, self._format_sources_cell(job.sources), dest)

    def _refresh_active_row_in_jobs_tree(self) -> None:
        if self._ui_loading:
            return
        job = self._get_active_job()
        if not job or not self.jobs_tree.exists(job.id):
            return
        self.jobs_tree.item(job.id, values=self._job_row_values(job))

    def _bind_jobs_tree_row_reorder(self) -> None:
        """任务表：按住行上下拖拽以调整 cfg.jobs 顺序并保存。"""

        def _reset_drag_state() -> None:
            self._job_drag_iid = None
            self._job_drag_start_y = 0
            self._job_drag_active = False
            try:
                self.jobs_tree.configure(cursor="")
            except Exception:
                pass

        self.jobs_tree.bind("<ButtonPress-1>", self._on_jobs_tree_drag_press, add="+")
        self.jobs_tree.bind("<B1-Motion>", self._on_jobs_tree_drag_motion, add="+")
        self.jobs_tree.bind("<ButtonRelease-1>", self._on_jobs_tree_drag_release, add="+")
        self.jobs_tree.bind("<Leave>", lambda _e: _reset_drag_state(), add="+")
        self._reset_jobs_tree_drag = _reset_drag_state  # type: ignore[attr-defined]

    def _on_jobs_tree_drag_press(self, event) -> None:
        if self._rendering_job_list or self._ui_loading:
            return
        row = self.jobs_tree.identify_row(event.y)
        if not row or not any(j.id == row for j in self.cfg.jobs):
            self._job_drag_iid = None
            return
        self._job_drag_iid = row
        self._job_drag_start_y = event.y
        self._job_drag_active = False

    def _on_jobs_tree_drag_motion(self, event) -> None:
        if not self._job_drag_iid:
            return
        if abs(event.y - self._job_drag_start_y) < 8:
            return
        self._job_drag_active = True
        try:
            self.jobs_tree.configure(cursor="hand2")
        except Exception:
            pass
        target = self.jobs_tree.identify_row(event.y)
        if target and target != self._job_drag_iid:
            self._syncing_job_trees = True
            try:
                self.jobs_tree.selection_set(target)
                self.jobs_tree.focus(target)
            finally:
                self._syncing_job_trees = False

    def _on_jobs_tree_drag_release(self, event) -> None:
        source = self._job_drag_iid
        active = self._job_drag_active
        self._reset_jobs_tree_drag()
        if not active or not source:
            return
        target = self.jobs_tree.identify_row(event.y)
        if not target or source == target:
            return
        self._reorder_job_by_drag(source, target, event.y)

    def _reorder_job_by_drag(self, source_id: str, target_id: str, pointer_y: int) -> None:
        jobs = self.cfg.jobs
        src_idx = next((i for i, j in enumerate(jobs) if j.id == source_id), None)
        tgt_idx = next((i for i, j in enumerate(jobs) if j.id == target_id), None)
        if src_idx is None or tgt_idx is None or src_idx == tgt_idx:
            return

        job = jobs.pop(src_idx)
        tgt_idx = next((i for i, j in enumerate(jobs) if j.id == target_id), None)
        if tgt_idx is None:
            jobs.append(job)
            new_idx = len(jobs) - 1
        else:
            insert_after = False
            try:
                bbox = self.jobs_tree.bbox(target_id)
                if bbox:
                    _, by, _, bh = bbox
                    insert_after = pointer_y > by + max(bh // 2, 1)
            except Exception:
                insert_after = src_idx < tgt_idx
            new_idx = tgt_idx + (1 if insert_after else 0)
            jobs.insert(new_idx, job)

        if new_idx == src_idx:
            return

        self._push_undo()
        save_config(self.cfg)
        self._render_job_list()
        moved = next((j for j in self.cfg.jobs if j.id == source_id), None)
        if moved:
            self.log(f"已调整任务顺序：「{moved.name}」→ 第 {new_idx + 1} 位。")

    def _render_job_list(self) -> None:
        # 勿对 Treeview 使用 unbind/bind 刷新（部分 Tcl 版本会异常）；用标志屏蔽程序性刷新时的 on_job_selected
        self._rendering_job_list = True
        try:
            for iid in self.jobs_tree.get_children():
                self.jobs_tree.delete(iid)
            for job in self.cfg.jobs:
                self.jobs_tree.insert("", tk.END, iid=job.id, values=self._job_row_values(job))
            if self.active_job_id and self.jobs_tree.exists(self.active_job_id):
                self._syncing_job_trees = True
                try:
                    self.jobs_tree.selection_set(self.active_job_id)
                    self.jobs_tree.focus(self.active_job_id)
                    self.jobs_tree.see(self.active_job_id)
                finally:
                    self._syncing_job_trees = False
        finally:
            self._rendering_job_list = False

    def _load_active_job_into_ui(self) -> None:
        job = self._get_active_job()
        self._ui_loading = True
        try:
            self.sources_listbox.delete(0, tk.END)
            self.dest_var.set("")
            self.job_name_var.set("")
            self.auto_enabled_var.set(False)
            self.schedule_mode_var.set("daily")
            self.interval_var.set("60")
            self.daily_time_var.set("03:00")

            if not job:
                self.status_var.set("未选择任务")
                self.log_text.delete("1.0", tk.END)
                self.log("请添加任务并选择当前任务。")
                return

            self.dest_var.set(job.dest_root)
            self.job_name_var.set(job.name)
            self.auto_enabled_var.set(job.auto_enabled)
            self.schedule_mode_var.set(job.schedule.mode)
            self.interval_var.set(str(job.schedule.interval_minutes))
            self.daily_time_var.set(job.schedule.daily_time)

            self.sources_listbox.delete(0, tk.END)
            for s in job.sources:
                self.sources_listbox.insert(tk.END, s)
            self._refresh_sources_info()

            self.status_var.set(f"编辑：{job.name}")
        finally:
            self._ui_loading = False

    def _sync_auto_ui_state(self) -> None:
        mode = self.schedule_mode_var.get()
        if mode == "interval":
            self.interval_entry.configure(state="normal")
            self.daily_entry.configure(state="disabled")
        else:
            self.interval_entry.configure(state="disabled")
            self.daily_entry.configure(state="normal")

    def on_job_selected(self, _event=None) -> None:
        if self._ui_loading or self._syncing_job_trees or self._rendering_job_list:
            return
        sel = self.jobs_tree.selection()
        if not sel:
            return
        focus_iid = self.jobs_tree.focus()
        if focus_iid and focus_iid in sel:
            job_id = focus_iid
        else:
            job_id = sel[-1]
        if not any(j.id == job_id for j in self.cfg.jobs):
            return

        # 已是当前任务时（含启动后左右树同步触发的重复选择），勿再 save/load，否则主线程易被拖死
        if job_id == self.active_job_id:
            return

        # 保存当前编辑内容到激活任务
        self._save_active_job_from_ui()

        self.active_job_id = job_id
        self._load_active_job_into_ui()
        self._sync_auto_ui_state()

    def _ensure_job_lock(self, job_id: str) -> BackupLock:
        if job_id not in self.job_locks:
            self.job_locks[job_id] = BackupLock()
        return self.job_locks[job_id]

    def _save_active_job_from_ui(self) -> None:
        job = self._get_active_job()
        if not job:
            return

        if self._ui_loading:
            return

        job.name = self.job_name_var.get().strip() or "任务"
        job.dest_root = self.dest_var.get().strip()
        job.auto_enabled = bool(self.auto_enabled_var.get())

        mode = self.schedule_mode_var.get()
        job.schedule.mode = mode
        if mode == "interval":
            try:
                interval = int(self.interval_var.get().strip())
            except Exception:
                interval = job.schedule.interval_minutes
            job.schedule.interval_minutes = max(1, interval)
        else:
            t = self.daily_time_var.get().strip()
            if _is_valid_hhmm(t):
                job.schedule.daily_time = t

        # sources
        sources: list[str] = []
        for i in range(self.sources_listbox.size()):
            sources.append(self.sources_listbox.get(i))
        job.sources = sources

        save_config(self.cfg)
        self._refresh_active_row_in_jobs_tree()

    def add_job(self) -> None:
        self._save_active_job_from_ui()
        new_id = str(uuid.uuid4())
        next_name = f"任务{len(self.cfg.jobs) + 1}"
        job = BackupJob(
            id=new_id,
            name=next_name,
            sources=[],
            dest_root="",
            auto_enabled=False,
            schedule=AutoScheduleConfig(),
        )
        self.cfg.jobs.append(job)
        self.active_job_id = job.id
        save_config(self.cfg)

        self._render_job_list()
        self._load_active_job_into_ui()
        self._sync_auto_ui_state()
        self.log(f"已添加：{job.name}")

    def remove_active_job(self) -> None:
        self._sync_active_job_id_from_tree_selection()
        sel = tuple(self.jobs_tree.selection())
        if not sel:
            f = self.jobs_tree.focus()
            if f and self.jobs_tree.exists(f):
                self._syncing_job_trees = True
                try:
                    self.jobs_tree.selection_set(f)
                finally:
                    self._syncing_job_trees = False
                sel = tuple(self.jobs_tree.selection())
        if not sel and self.active_job_id and self.jobs_tree.exists(self.active_job_id):
            sel = (self.active_job_id,)
        if not sel:
            return
        jobs_to_remove = [j for j in self.cfg.jobs if j.id in sel]
        if not jobs_to_remove:
            return
        if len(jobs_to_remove) == 1:
            msg = f"确定删除任务「{jobs_to_remove[0].name}」吗？"
        else:
            preview = "、".join(j.name for j in jobs_to_remove[:4])
            if len(jobs_to_remove) > 4:
                preview += f" 等共 {len(jobs_to_remove)} 个"
            msg = f"确定删除选中的 {len(jobs_to_remove)} 个任务吗？\n\n{preview}"
        if not messagebox.askyesno("确认", msg):
            return

        self._push_undo()
        remove_ids = {j.id for j in jobs_to_remove}
        for jid in remove_ids:
            self.stop_scheduler_for_job(jid)
        self.cfg.jobs = [j for j in self.cfg.jobs if j.id not in remove_ids]

        if self.active_job_id in remove_ids:
            self.active_job_id = self.cfg.jobs[0].id if self.cfg.jobs else None
        elif self.active_job_id and not any(j.id == self.active_job_id for j in self.cfg.jobs):
            self.active_job_id = self.cfg.jobs[0].id if self.cfg.jobs else None

        save_config(self.cfg)
        self._render_job_list()
        self._load_active_job_into_ui()
        self._sync_auto_ui_state()
        self.log(f"已删除 {len(jobs_to_remove)} 个任务。")

    def _validate_before_backup(self, job: BackupJob) -> Optional[str]:
        if not job.sources:
            return "请先添加要备份的文件/文件夹。"
        if not job.dest_root.strip():
            return "请先选择备份路径（目标目录）。"
        return None

    def add_files(self) -> None:
        job = self._get_active_job()
        if not job:
            return
        paths = filedialog.askopenfilenames(title="选择要备份的文件")
        if not paths:
            return
        self.add_paths(list(paths))

    def add_dirs(self) -> None:
        job = self._get_active_job()
        if not job:
            return
        p = filedialog.askdirectory(title="选择要备份的文件夹")
        if not p:
            return
        self.add_paths([p])

    def add_paths(self, paths: list[str]) -> None:
        job = self._get_active_job()
        if not job:
            return

        added = 0
        for p in paths:
            rp = str(Path(p).expanduser().resolve())
            already = False
            for i in range(self.sources_listbox.size()):
                if self.sources_listbox.get(i) == rp:
                    already = True
                    break
            if not already:
                self.sources_listbox.insert(tk.END, rp)
                added += 1

        self._save_active_job_from_ui()
        self.log(f"{job.name}：已添加 {added} 个路径（去重后）。")
        self._refresh_sources_info()

    def remove_selected(self) -> None:
        job = self._get_active_job()
        if not job:
            return
        selected = list(self.sources_listbox.curselection())
        if not selected:
            return
        self._push_undo()
        for idx in reversed(selected):
            self.sources_listbox.delete(idx)
        self._save_active_job_from_ui()
        self.log(f"{job.name}：已移除选中的路径。")
        self._refresh_sources_info()

    def paste_paths_from_clipboard(self) -> None:
        job = self._get_active_job()
        if not job:
            return
        try:
            raw = self.root.clipboard_get()
        except Exception:
            messagebox.showinfo("提示", "剪贴板没有文本内容。")
            return

        lines = [ln.strip() for ln in raw.splitlines()]
        # 支持把 "C:\xxx" 或 'C:\xxx' 这种带引号的路径粘贴进来
        cleaned: list[str] = []
        for ln in lines:
            if not ln:
                continue
            if (ln.startswith('"') and ln.endswith('"')) or (ln.startswith("'") and ln.endswith("'")):
                ln = ln[1:-1].strip()
            if ln:
                cleaned.append(ln)

        if not cleaned:
            messagebox.showinfo("提示", "剪贴板文本里没有可解析的路径。")
            return

        added = 0
        invalid: list[str] = []
        for p in cleaned:
            rp = str(Path(p).expanduser().resolve())
            if not Path(rp).exists():
                invalid.append(p)
                continue
            already = False
            for i in range(self.sources_listbox.size()):
                if self.sources_listbox.get(i) == rp:
                    already = True
                    break
            if already:
                continue
            self.sources_listbox.insert(tk.END, rp)
            added += 1

        self._save_active_job_from_ui()
        self._refresh_sources_info()

        if invalid:
            self.log(f"{job.name}：从剪贴板粘贴完成，新增 {added} 条，跳过无效 {len(invalid)} 条。")
            messagebox.showwarning("部分路径无效", "以下路径不存在，已跳过：\n\n" + "\n".join(invalid[:20]) + ("\n\n...(更多已省略)" if len(invalid) > 20 else ""))
        else:
            self.log(f"{job.name}：从剪贴板粘贴完成，新增 {added} 条。")

    def on_sources_ctrl_v(self, _event=None) -> str:
        self.paste_paths_from_clipboard()
        return "break"

    def on_sources_right_click(self, event) -> None:
        try:
            self._sources_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._sources_menu.grab_release()

    def on_sources_delete_key(self, _event=None) -> str:
        self.remove_selected()
        return "break"

    def on_global_delete_key(self, _event=None) -> Optional[str]:
        focus = self.root.focus_get()
        if focus is self.sources_listbox:
            self.remove_selected()
            return "break"
        if focus is self.jobs_tree:
            self._sync_active_job_id_from_tree_selection()
            self.remove_active_job()
            return "break"
        return None

    def _sync_active_job_id_from_tree_selection(self) -> None:
        sel = self.jobs_tree.selection()
        if not sel:
            return
        f = self.jobs_tree.focus()
        if f and f in sel and any(j.id == f for j in self.cfg.jobs):
            self.active_job_id = f
        elif any(j.id == sel[-1] for j in self.cfg.jobs):
            self.active_job_id = sel[-1]

    def on_jobs_tree_delete_key(self, _event=None) -> str:
        """任务列表（左/右 Treeview）键盘删除当前选中任务。"""
        self._sync_active_job_id_from_tree_selection()
        self.remove_active_job()
        return "break"

    def clear_entire_current_task(self) -> None:
        """清空当前任务的备份来源、目标、上次备份时间与自动备份设置（保留任务行与 ID）。"""
        job = self._get_active_job()
        if not job:
            messagebox.showinfo("提示", "请先选择要清空的任务。")
            return
        if not messagebox.askyesno(
            "确认",
            f"将清空任务「{job.name}」的备份目录、备份地址、上次备份记录，并关闭该任务的自动备份与定时（任务名称与列表中的条目保留）。确定吗？",
        ):
            return
        self._push_undo()
        if job.auto_enabled:
            self.stop_scheduler_for_job(job.id)
        job.sources = []
        job.dest_root = ""
        job.last_backup_at = ""
        job.auto_enabled = False
        job.schedule = AutoScheduleConfig()
        save_config(self.cfg)
        self._load_active_job_into_ui()
        self._sync_auto_ui_state()
        self._refresh_active_row_in_jobs_tree()
        self.log(f"{job.name}：已清空任务内容（源、目标与定时已重置）。")

    def pick_dest_dir(self) -> None:
        job = self._get_active_job()
        if not job:
            return
        d = filedialog.askdirectory(title="选择备份目标目录")
        if not d:
            return
        self.dest_var.set(d)
        self._save_active_job_from_ui()
        job = self._get_active_job()
        if job:
            self.log(f"{job.name}：备份目标已设置为：{job.dest_root}")

    def save_config_manual(self) -> None:
        self._save_active_job_from_ui()
        save_config(self.cfg)
        self.log(f"配置已保存到：{config_path()}")

    def export_tasks_config(self) -> None:
        path = filedialog.asksaveasfilename(
            title="导出任务配置",
            defaultextension=".json",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
            initialdir=str(project_dir()),
            initialfile="OneClickBackup_tasks.json",
        )
        if not path:
            return
        self._save_active_job_from_ui()
        try:
            sel = self.jobs_tree.selection()
            if sel:
                jobs = [j for j in self.cfg.jobs if j.id in sel]
                cfg_out = AppConfig(jobs=jobs)
                tip = f"已导出所选 {len(jobs)} 个任务"
            else:
                cfg_out = self.cfg
                tip = "已导出全部任务"
            Path(path).write_text(json.dumps(asdict(cfg_out), ensure_ascii=False, indent=2), encoding="utf-8")
            self.log(f"{tip} 到：{path}")
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("导出失败", str(e))

    def import_tasks_config(self) -> None:
        path = filedialog.askopenfilename(
            title="导入任务配置",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
            initialdir=str(project_dir()),
        )
        if not path:
            return
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("导入失败", f"无法读取或解析文件：{e}")
            return
        new_cfg = app_config_from_export_dict(raw)
        if new_cfg is None:
            messagebox.showerror("导入失败", "文件格式不正确（需要包含 jobs 数组）。")
            return
        if not messagebox.askyesno("确认", "导入将替换当前所有任务配置，是否继续？"):
            return
        self._push_undo()
        for job_id in list(self.schedulers.keys()):
            self.stop_scheduler_for_job(job_id)
        self.cfg = new_cfg
        self.active_job_id = self.cfg.jobs[0].id if self.cfg.jobs else None
        save_config(self.cfg)
        self._render_job_list()
        self._load_active_job_into_ui()
        self._sync_auto_ui_state()
        for job in self.cfg.jobs:
            if job.auto_enabled:
                self.start_scheduler_for_job(job.id)
        self.log(f"已导入任务配置（{len(self.cfg.jobs)} 个任务）。")

    def on_toggle_auto(self) -> None:
        if self._ui_loading:
            return
        job = self._get_active_job()
        if not job:
            return
        self._save_active_job_from_ui()
        if job.auto_enabled:
            self.start_scheduler_for_job(job.id)
        else:
            self.stop_scheduler_for_job(job.id)

    def on_schedule_mode_changed(self) -> None:
        if self._ui_loading:
            return
        self._sync_auto_ui_state()
        self._save_active_job_from_ui()
        job = self._get_active_job()
        if job and job.auto_enabled:
            self.start_scheduler_for_job(job.id)

    def on_ui_fields_focus_out(self, _event=None) -> None:
        if self._ui_loading:
            return
        self._save_active_job_from_ui()

    def on_schedule_field_focus_out(self, _event=None) -> None:
        if self._ui_loading:
            return
        self._save_active_job_from_ui()
        job = self._get_active_job()
        if job and job.auto_enabled:
            self.start_scheduler_for_job(job.id)

    def backup_current_async(self) -> None:
        job = self._get_active_job()
        if not job:
            return
        # 同步 UI->job（确保名称、定时等是当前值）
        self._save_active_job_from_ui()

        err = self._validate_before_backup(job)
        if err:
            messagebox.showwarning("提示", err)
            return

        self.run_backup_async_for_job(job.id, reason="手动备份")

    def backup_all_async(self) -> None:
        self._save_active_job_from_ui()
        for job in list(self.cfg.jobs):
            self.run_backup_async_for_job(job.id, reason="手动备份(全部任务)")

    def run_backup_async_for_job(self, job_id: str, reason: str) -> None:
        job = next((j for j in self.cfg.jobs if j.id == job_id), None)
        if not job:
            return

        lock = self._ensure_job_lock(job_id)
        if not lock.acquire():
            self.log(f"{job.name}：{reason} 检测到任务正在备份中，已跳过。")
            return

        sources_snapshot = list(job.sources)
        dest_snapshot = job.dest_root

        # 冲突策略（本次运行级别）：None=每次冲突都询问；"skip_all"/"replace_all"=后续不再询问
        conflict_mode = {"value": None}  # type: ignore[var-annotated]

        self.status_var.set("备份任务运行中...")
        self._update_progress_ui(job.name, 0, 0, "")
        self.log(f"{job.name}：{reason} 开始。")

        def worker() -> None:
            try:
                def on_progress(total: int, done: int, current: str) -> None:
                    self.root.after(0, self._update_progress_ui, job.name, total, done, current)

                def on_conflict(src: str, dest: str, is_dir: bool) -> str:
                    mode = conflict_mode["value"]
                    if mode == "skip_all":
                        return "skip"
                    if mode == "replace_all":
                        return "replace"

                    # 需要主线程弹窗，后台线程等待结果
                    event = threading.Event()
                    decision = {"action": "skip", "mode": None, "cancel": False}

                    def ask_ui() -> None:
                        try:
                            out = self._ask_conflict_dialog(job.name, src, dest, is_dir)
                            decision.update(out)
                        finally:
                            event.set()

                    self.root.after(0, ask_ui)
                    event.wait()

                    if decision.get("cancel"):
                        raise BackupCancelled("用户取消备份")

                    if decision.get("mode") in ("skip_all", "replace_all"):
                        conflict_mode["value"] = decision["mode"]

                    return decision.get("action", "skip")

                res = backup_one_run(
                    sources_snapshot,
                    dest_snapshot,
                    conflict_handler=on_conflict,
                    default_conflict_action="skip",
                    progress_handler=on_progress,
                )
                self.root.after(0, self.on_backup_done, job_id, res, None)
            except Exception as e:  # noqa: BLE001
                self.root.after(0, self.on_backup_done, job_id, None, str(e))
            finally:
                lock.release()

        t = threading.Thread(target=worker, daemon=True)
        t.start()

    def on_backup_done(self, job_id: str, res: Optional[BackupRunResult], err: Optional[str]) -> None:
        job = next((j for j in self.cfg.jobs if j.id == job_id), None)
        name = job.name if job else job_id[:6]

        if err:
            self.status_var.set("备份失败")
            self.progress_text_var.set(f"{name}：失败")
            self.log(f"{name}：备份失败：{err}")
            messagebox.showerror("备份失败", f"{name}：{err}")
            return

        assert res is not None
        ok = len(res.successes)
        skipped = len(getattr(res, "skipped", []))
        bad = len(res.failures)
        file_bad = len(getattr(res, "file_failures", {}) or {})
        self.status_var.set("备份完成")
        self.log(
            f"{name}：备份完成：成功 {ok}，跳过 {skipped}，源失败 {bad}，文件失败 {file_bad}。"
            f"目标：{res.destination_run} 耗时：{res.elapsed_seconds:.2f}s"
        )
        self.progress_var.set(100.0)
        fail_hint = f" / 文件失败 {file_bad}" if file_bad else ""
        self.progress_text_var.set(f"{name}：完成（成功 {ok} / 跳过 {skipped} / 源失败 {bad}{fail_hint}）")
        # 记录上次备份时间（本次运行结束即记录，便于知道“上次什么时候备份过”）
        if job:
            try:
                # 优先使用引擎返回的 finished_at（更精确）
                ts = getattr(res, "finished_at", "") or ""
                job.last_backup_at = ts if ts else dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                job.last_backup_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            save_config(self.cfg)
            self._render_job_list()
        if bad:
            for src, msg in res.failures.items():
                self.log(f"{name}：源失败：{src} -> {msg}")
        file_failures = getattr(res, "file_failures", None) or {}
        if file_failures:
            shown = 0
            for fpath, msg in file_failures.items():
                self.log(f"{name}：文件失败：{fpath} -> {msg}")
                shown += 1
                if shown >= 20:
                    rest = len(file_failures) - shown
                    if rest > 0:
                        self.log(f"{name}：另有 {rest} 个文件失败（见日志或重试备份）")
                    break

    def _bind_editor_canvas_scroll(self, canvas: tk.Canvas, inner: tk.Frame) -> None:
        """右上编辑区 Canvas 滚轮滚动。勿对 inner 下所有子控件递归绑定，否则 Windows 上易卡顿/未响应。"""

        def _delta(event) -> int:
            try:
                return int(-1 * (event.delta / 120))
            except Exception:
                return -1

        def _wheel(event):
            canvas.yview_scroll(_delta(event), "units")
            return "break"

        canvas.bind("<MouseWheel>", _wheel)
        inner.bind("<MouseWheel>", _wheel)
        canvas.bind("<Button-4>", lambda _e: (canvas.yview_scroll(-1, "units"), "break")[1])
        canvas.bind("<Button-5>", lambda _e: (canvas.yview_scroll(1, "units"), "break")[1])

    def _bind_mousewheel(self, widget) -> None:
        # Windows: event.delta is usually 120/-120 per notch
        def _on_mousewheel(event):
            try:
                delta = int(-1 * (event.delta / 120))
            except Exception:
                delta = -1
            if hasattr(widget, "yview_scroll"):
                widget.yview_scroll(delta, "units")
            elif hasattr(widget, "yview"):
                widget.yview("scroll", delta, "units")
            return "break"

        widget.bind("<MouseWheel>", _on_mousewheel)
        widget.bind("<Button-4>", lambda _e: (widget.yview_scroll(-1, "units"), "break")[1])
        widget.bind("<Button-5>", lambda _e: (widget.yview_scroll(1, "units"), "break")[1])

    def _is_descendant_of(self, child, ancestor) -> bool:
        w = child
        while w is not None:
            if w == ancestor:
                return True
            w = getattr(w, "master", None)
        return False

    def _bind_global_mousewheel(self) -> None:
        """全局滚轮兜底：鼠标在编辑区任意子控件上都能滚动右上 Canvas。"""

        def _scroll_target(target, step: int):
            try:
                target.yview_scroll(step, "units")
                return "break"
            except Exception:
                return None

        def _on_global(event):
            widget = getattr(event, "widget", None)
            if widget is None:
                return None

            try:
                if getattr(event, "num", None) == 4:
                    step = -1
                elif getattr(event, "num", None) == 5:
                    step = 1
                else:
                    step = int(-1 * (event.delta / 120)) if getattr(event, "delta", 0) else -1
            except Exception:
                step = -1

            if self._is_descendant_of(widget, self.jobs_tree):
                return _scroll_target(self.jobs_tree, step)
            if self._is_descendant_of(widget, self.sources_listbox):
                return _scroll_target(self.sources_listbox, step)
            if self._is_descendant_of(widget, self.log_text):
                return _scroll_target(self.log_text, step)
            if self._is_descendant_of(widget, self._editor_canvas):
                return _scroll_target(self._editor_canvas, step)
            return None

        self.root.bind_all("<MouseWheel>", _on_global, add="+")
        self.root.bind_all("<Button-4>", _on_global, add="+")
        self.root.bind_all("<Button-5>", _on_global, add="+")

    def _refresh_sources_info(self) -> None:
        try:
            n = self.sources_listbox.size()
        except Exception:
            n = 0
        self.sources_info_var.set(f"已选 {n} 个路径")

    def _push_undo(self) -> None:
        try:
            self._undo_json = json.dumps(asdict(self.cfg), ensure_ascii=False)
        except Exception:
            self._undo_json = None

    def undo_last(self, _event=None) -> str:
        w = self.root.focus_get()
        if w is not None and isinstance(w, (tk.Entry, ttk.Entry, tk.Text)):
            return ""
        if w is not None and self._is_descendant_of(w, self.log_text) and isinstance(w, tk.Text):
            return ""

        if not self._undo_json:
            self.log("没有可撤销的操作。")
            return "break"
        try:
            raw = json.loads(self._undo_json)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("撤销失败", str(e))
            return "break"
        new_cfg = app_config_from_export_dict(raw)
        if new_cfg is None:
            messagebox.showerror("撤销失败", "快照格式无效。")
            return "break"
        for job_id in list(self.schedulers.keys()):
            self.stop_scheduler_for_job(job_id)
        self.cfg = new_cfg
        self.active_job_id = self.cfg.jobs[0].id if self.cfg.jobs else None
        save_config(self.cfg)
        self._render_job_list()
        self._load_active_job_into_ui()
        self._sync_auto_ui_state()
        for job in self.cfg.jobs:
            if job.auto_enabled:
                self.start_scheduler_for_job(job.id)
        self._undo_json = None
        self.log("已撤销上一步操作。")
        return "break"

    def remove_selected_top_bar(self) -> None:
        """下方列表选中路径时移除路径；否则按任务表选中行删除任务（修复顶栏按钮只绑 listbox 的问题）。"""
        if self.sources_listbox.curselection():
            self.remove_selected()
            return
        self._sync_active_job_id_from_tree_selection()
        sel = tuple(self.jobs_tree.selection())
        if not sel:
            f = self.jobs_tree.focus()
            if f and self.jobs_tree.exists(f):
                self._syncing_job_trees = True
                try:
                    self.jobs_tree.selection_set(f)
                finally:
                    self._syncing_job_trees = False
                sel = tuple(self.jobs_tree.selection())
        self.remove_active_job()

    def _bind_shortcuts(self) -> None:
        self.root.bind("<Control-n>", self._on_shortcut_new_job)
        self.root.bind("<Control-N>", self._on_shortcut_new_job)
        self.root.bind("<Control-s>", self._on_shortcut_backup_current)
        self.root.bind("<Control-S>", self._on_shortcut_backup_current)
        self.root.bind("<Control-Shift-S>", self._on_shortcut_backup_all)
        self.root.bind("<Control-a>", self._on_shortcut_select_all)
        self.root.bind("<Control-A>", self._on_shortcut_select_all)
        self.root.bind("<Control-z>", self.undo_last)
        self.root.bind("<Control-Z>", self.undo_last)
        self.root.bind("<Control-o>", self._on_shortcut_export_config)
        self.root.bind("<Control-O>", self._on_shortcut_export_config)
        self.root.bind("<Control-i>", self._on_shortcut_import_config)
        self.root.bind("<Control-I>", self._on_shortcut_import_config)

    def _on_shortcut_select_all(self, _event=None) -> str:
        w = self.root.focus_get()
        if w is None:
            return "break"
        if w == self.jobs_tree:
            ch = self.jobs_tree.get_children()
            if ch:
                self.jobs_tree.selection_set(ch)
            return "break"
        if w == self.sources_listbox:
            if self.sources_listbox.size():
                self.sources_listbox.select_set(0, tk.END)
            return "break"
        if isinstance(w, (tk.Entry, ttk.Entry)):
            try:
                w.select_range(0, tk.END)
            except Exception:
                pass
            return "break"
        if isinstance(w, tk.Text) and self._is_descendant_of(w, self.log_text):
            w.tag_add("sel", "1.0", tk.END)
            w.mark_set(tk.INSERT, "1.0")
            return "break"
        return ""

    def _on_shortcut_export_config(self, _event=None) -> str:
        self.export_tasks_config()
        return "break"

    def _on_shortcut_import_config(self, _event=None) -> str:
        self.import_tasks_config()
        return "break"

    def _on_shortcut_new_job(self, _event=None) -> str:
        self.add_job()
        return "break"

    def _on_shortcut_backup_current(self, _event=None) -> str:
        self.backup_current_async()
        return "break"

    def _on_shortcut_backup_all(self, _event=None) -> str:
        self.backup_all_async()
        return "break"

    def _update_progress_ui(self, job_name: str, total: int, done: int, current: str) -> None:
        if total <= 0:
            self.progress_var.set(0.0 if done == 0 else 100.0)
            self.progress_text_var.set(f"{job_name}：处理中（空目录或无文件）")
            return

        percent = (done / total) * 100
        if percent < 0:
            percent = 0
        if percent > 100:
            percent = 100

        self.progress_var.set(percent)
        if current:
            self.progress_text_var.set(f"{job_name}：{done}/{total} ({percent:.1f}%) 当前：{current}")
        else:
            self.progress_text_var.set(f"{job_name}：{done}/{total} ({percent:.1f}%)")

    def _ask_conflict_dialog(self, job_name: str, src: str, dest: str, is_dir: bool) -> dict:
        """
        返回：
          - action: "skip" | "replace"
          - mode: None | "skip_all" | "replace_all"
          - cancel: bool
        """
        kind = "文件夹" if is_dir else "文件"

        dlg = tk.Toplevel(self.root)
        dlg.title("发现同名冲突")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        frm = tk.Frame(dlg, padx=12, pady=12)
        frm.pack(fill=tk.BOTH, expand=True)

        msg = (
            f"任务：{job_name}\n"
            f"目标已存在同名{kind}，请选择处理方式（默认跳过）：\n\n"
            f"源：{src}\n"
            f"目标：{dest}"
        )
        tk.Label(frm, text=msg, justify="left", anchor="w").pack(fill=tk.X)

        result = {"action": "skip", "mode": None, "cancel": False}

        def close_as_skip() -> None:
            result["action"] = "skip"
            dlg.destroy()

        def do_skip_once() -> None:
            result["action"] = "skip"
            dlg.destroy()

        def do_replace_once() -> None:
            result["action"] = "replace"
            dlg.destroy()

        def do_skip_all() -> None:
            result["action"] = "skip"
            result["mode"] = "skip_all"
            dlg.destroy()

        def do_replace_all() -> None:
            result["action"] = "replace"
            result["mode"] = "replace_all"
            dlg.destroy()

        def do_cancel() -> None:
            result["cancel"] = True
            dlg.destroy()

        btns = tk.Frame(frm, pady=10)
        btns.pack(fill=tk.X)

        tk.Button(btns, text="跳过本次(默认)", command=do_skip_once, width=14).grid(row=0, column=0, padx=4, pady=4)
        tk.Button(btns, text="替换本次", command=do_replace_once, width=14).grid(row=0, column=1, padx=4, pady=4)
        tk.Button(btns, text="全部跳过", command=do_skip_all, width=14).grid(row=1, column=0, padx=4, pady=4)
        tk.Button(btns, text="全部替换", command=do_replace_all, width=14).grid(row=1, column=1, padx=4, pady=4)
        tk.Button(btns, text="取消备份", command=do_cancel, width=14).grid(row=2, column=0, columnspan=2, padx=4, pady=(10, 0))

        dlg.protocol("WM_DELETE_WINDOW", close_as_skip)

        # 居中
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() // 2) - (dlg.winfo_width() // 2)
        y = self.root.winfo_rooty() + (self.root.winfo_height() // 2) - (dlg.winfo_height() // 2)
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")

        self.root.wait_window(dlg)
        return result

    def _compute_seconds_until_next(self, job: BackupJob, now: dt.datetime) -> Optional[float]:
        mode = job.schedule.mode
        if mode == "interval":
            interval_min = int(job.schedule.interval_minutes)
            if interval_min <= 0:
                return None
            return interval_min * 60.0

        t = _parse_hhmm(job.schedule.daily_time)
        if not t:
            return None
        target = dt.datetime.combine(now.date(), t)
        if target <= now:
            target = target + dt.timedelta(days=1)
        return (target - now).total_seconds()

    def start_scheduler_for_job(self, job_id: str) -> None:
        self.stop_scheduler_for_job(job_id)

        job = next((j for j in self.cfg.jobs if j.id == job_id), None)
        if not job:
            return

        self._scheduler_token += 1
        token = self._scheduler_token
        stop_event = threading.Event()
        self.schedulers[job_id] = JobSchedulerHandle(stop_event=stop_event, token=token)

        def loop() -> None:
            while not stop_event.is_set():
                # token 检查，防止旧线程触发新配置
                if self.schedulers.get(job_id) is None or self.schedulers[job_id].token != token:
                    return

                now = dt.datetime.now()
                current_job = next((j for j in self.cfg.jobs if j.id == job_id), None)
                if not current_job:
                    return

                seconds = self._compute_seconds_until_next(current_job, now)
                if seconds is None:
                    self.root.after(0, self.log, f"{current_job.name}：自动备份配置无效（HH:MM 或间隔分钟）。")
                    if stop_event.wait(10):
                        break
                    continue

                remaining = seconds
                while remaining > 0 and not stop_event.is_set():
                    step = min(30, remaining)
                    stop_event.wait(step)
                    remaining -= step
                    if self.schedulers.get(job_id) is None or self.schedulers[job_id].token != token:
                        return

                if stop_event.is_set():
                    break

                self.root.after(0, self.trigger_auto_backup_for_job, job_id)

        threading.Thread(target=loop, daemon=True).start()
        self.log(f"{job.name}：自动备份：已启动。")

    def trigger_auto_backup_for_job(self, job_id: str) -> None:
        job = next((j for j in self.cfg.jobs if j.id == job_id), None)
        if not job:
            return
        err = self._validate_before_backup(job)
        if err:
            self.log(f"{job.name}：自动备份跳过：{err}")
            return
        self.run_backup_async_for_job(job_id, reason="自动备份")

    def stop_scheduler_for_job(self, job_id: str) -> None:
        handle = self.schedulers.get(job_id)
        if not handle:
            return
        handle.stop_event.set()
        self.schedulers.pop(job_id, None)

    def _start_schedulers_for_enabled_jobs(self) -> None:
        for job in list(self.cfg.jobs):
            if job.auto_enabled:
                self.start_scheduler_for_job(job.id)

        self.log("欢迎使用！你可以添加多个任务，它们之间允许并行备份。")

    def on_close(self) -> None:
        for job_id in list(self.schedulers.keys()):
            self.stop_scheduler_for_job(job_id)
        self.root.destroy()


def _maybe_show_admin_drag_warning(root: tk.Tk) -> None:
    """在 mainloop 已运行、主窗口已能显示后再弹窗，避免阻塞首次绘制。"""
    try:
        import ctypes

        if ctypes.windll.shell32.IsUserAnAdmin():
            messagebox.showwarning(
                "拖拽不可用（管理员权限）",
                "检测到你正在以“管理员权限”运行。\n\n"
                "Windows 会阻止从资源管理器拖拽文件/文件夹到管理员程序，所以拖拽不会生效。\n\n"
                "请用普通方式运行（不要“以管理员身份运行”），再试一次拖拽。",
                parent=root,
            )
    except Exception:
        pass


def main() -> None:
    startup_log_append("main: begin")
    try:
        if os.environ.get("ONCLICKBACKUP_DND", "1").strip() == "0":
            root = tk.Tk()
            startup_log_append("main: DnD disabled by env, using tk.Tk root")
        else:
            try:
                from tkinterdnd2 import TkinterDnD  # type: ignore

                root = TkinterDnD.Tk()
                startup_log_append("main: using TkinterDnD.Tk root")
            except Exception:
                root = tk.Tk()
                startup_log_append("main: TkinterDnD unavailable, fallback tk.Tk root")
    except Exception:
        tb = traceback.format_exc()
        _write_startup_failure("tk.Tk() 失败：\n" + tb)
        raise SystemExit(1)

    root.title("OneClick Backup · I盘备份工具")
    root.geometry("980x700")
    root.minsize(920, 620)
    try:
        root.update_idletasks()
    except Exception:
        pass
    startup_log_append("main: Tk() ok, deferring OneClickBackupJobsApp to after(0)")

    main_thread_id = threading.main_thread().ident
    heartbeat = {"ts": time.monotonic(), "last_dump_ts": 0.0}

    def _pump_heartbeat() -> None:
        heartbeat["ts"] = time.monotonic()
        try:
            root.after(250, _pump_heartbeat)
        except Exception:
            pass

    def _watchdog() -> None:
        while True:
            time.sleep(2.0)
            stale = time.monotonic() - heartbeat["ts"]
            if stale < 6.0:
                continue
            now = time.monotonic()
            if now - heartbeat["last_dump_ts"] < 12.0:
                continue
            heartbeat["last_dump_ts"] = now
            try:
                frame = sys._current_frames().get(main_thread_id) if main_thread_id else None
                if not frame:
                    startup_log_append("watchdog: UI thread stale but frame unavailable")
                    continue
                stack_txt = "".join(traceback.format_stack(frame))
                startup_log_append(f"watchdog: UI thread stale={stale:.1f}s, stack:\n{stack_txt}")
            except Exception as e:  # noqa: BLE001
                startup_log_append(f"watchdog: dump failed: {e}")

    root.after(250, _pump_heartbeat)
    threading.Thread(target=_watchdog, daemon=True).start()

    def _do_init() -> None:
        startup_log_append("main: OneClickBackupJobsApp() starting")
        try:
            OneClickBackupJobsApp(root)
        except Exception:
            tb = traceback.format_exc()
            traceback.print_exc()
            _write_startup_failure(tb)
            try:
                messagebox.showerror(
                    "OneClick Backup 启动失败",
                    "界面初始化失败。请查看程序目录与 %TEMP%（临时目录）下的 OneClickBackup_startup.log、startup_error.log。\n\n"
                    + tb[:3800],
                    parent=root,
                )
            except Exception:
                pass
            try:
                root.destroy()
            except Exception:
                pass
            raise SystemExit(1)

        startup_log_append("main: UI ready")
        root.after(2000, lambda: _maybe_show_admin_drag_warning(root))

    root.after(0, _do_init)
    root.mainloop()


if __name__ == "__main__":
    main()

