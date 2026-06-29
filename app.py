from __future__ import annotations

import datetime as dt
import threading
import time
from pathlib import Path
from typing import Optional

import tkinter as tk
from tkinter import filedialog, messagebox
from tkinter.scrolledtext import ScrolledText

try:
    from .backup_engine import BackupLock, backup_one_run
    from .config import AppConfig, AutoScheduleConfig, load_config, save_config
except ImportError:
    from backup_engine import BackupLock, backup_one_run
    from config import AppConfig, AutoScheduleConfig, load_config, save_config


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


def _parse_hhmm(s: str) -> Optional[dt.time]:
    if not _is_valid_hhmm(s):
        return None
    hh, mm = map(int, s.strip().split(":"))
    return dt.time(hour=hh, minute=mm)


class OneClickBackupApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("OneClick Backup - 一键备份工具")
        self.root.geometry("820x560")

        self.cfg: AppConfig = load_config()
        self.sources: list[str] = list(self.cfg.sources)
        self.backup_lock = BackupLock()

        self._scheduler_stop_event: Optional[threading.Event] = None
        self._scheduler_token = 0

        self._build_ui()
        self._load_into_ui()
        self._sync_auto_ui_state()

        # 开启自动备份：只有配置允许才启动
        if self.cfg.auto_enabled:
            self.start_scheduler()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, padx=10, pady=10)
        outer.pack(fill=tk.BOTH, expand=True)

        # Sources
        frm_sources = tk.LabelFrame(outer, text="1) 选择需要备份的文件/文件夹", padx=10, pady=10)
        frm_sources.pack(fill=tk.X)

        btn_add_file = tk.Button(frm_sources, text="添加文件", command=self.add_files)
        btn_add_dir = tk.Button(frm_sources, text="添加文件夹", command=self.add_dirs)
        btn_remove = tk.Button(frm_sources, text="移除选中", command=self.remove_selected)
        btn_clear = tk.Button(frm_sources, text="清空", command=self.clear_sources)

        btn_add_file.grid(row=0, column=0, padx=5, pady=5, sticky="w")
        btn_add_dir.grid(row=0, column=1, padx=5, pady=5, sticky="w")
        btn_remove.grid(row=0, column=2, padx=5, pady=5, sticky="w")
        btn_clear.grid(row=0, column=3, padx=5, pady=5, sticky="w")

        self.listbox = tk.Listbox(frm_sources, height=6, selectmode=tk.EXTENDED)
        self.listbox.grid(row=1, column=0, columnspan=4, padx=5, pady=5, sticky="nsew")
        frm_sources.grid_columnconfigure(0, weight=1)
        frm_sources.grid_rowconfigure(1, weight=1)

        # Destination
        frm_dest = tk.LabelFrame(outer, text="2) 设置备份路径", padx=10, pady=10)
        frm_dest.pack(fill=tk.X, pady=(10, 0))

        self.dest_var = tk.StringVar()
        dest_entry = tk.Entry(frm_dest, textvariable=self.dest_var)
        dest_entry.grid(row=0, column=0, padx=5, pady=5, sticky="ew")
        btn_pick = tk.Button(frm_dest, text="选择备份目录", command=self.pick_dest_dir)
        btn_pick.grid(row=0, column=1, padx=5, pady=5)

        frm_dest.grid_columnconfigure(0, weight=1)

        # Actions
        frm_actions = tk.Frame(outer)
        frm_actions.pack(fill=tk.X, pady=(10, 0))

        self.btn_backup = tk.Button(frm_actions, text="立即备份", command=self.on_backup_clicked, bg="#2d7ff9", fg="white")
        self.btn_backup.pack(side=tk.LEFT)

        self.status_var = tk.StringVar(value="就绪")
        lbl_status = tk.Label(frm_actions, textvariable=self.status_var, anchor="w")
        lbl_status.pack(side=tk.LEFT, padx=12)

        # Auto schedule
        frm_auto = tk.LabelFrame(outer, text="3) 自动备份（可选）", padx=10, pady=10)
        frm_auto.pack(fill=tk.X, pady=(10, 0))

        self.auto_enabled_var = tk.BooleanVar(value=self.cfg.auto_enabled)
        chk_auto = tk.Checkbutton(frm_auto, text="启用自动备份", variable=self.auto_enabled_var, command=self.on_toggle_auto)
        chk_auto.grid(row=0, column=0, sticky="w")

        self.schedule_mode_var = tk.StringVar(value=self.cfg.schedule.mode)
        rb_interval = tk.Radiobutton(frm_auto, text="每隔 N 分钟", variable=self.schedule_mode_var, value="interval", command=self.on_schedule_mode_changed)
        rb_daily = tk.Radiobutton(frm_auto, text="每天固定时间 HH:MM", variable=self.schedule_mode_var, value="daily", command=self.on_schedule_mode_changed)
        rb_interval.grid(row=1, column=0, sticky="w", padx=(0, 10), pady=3)
        rb_daily.grid(row=1, column=1, sticky="w", pady=3)

        self.interval_var = tk.StringVar(value=str(self.cfg.schedule.interval_minutes))
        tk.Label(frm_auto, text="N：").grid(row=2, column=0, sticky="w")
        self.interval_entry = tk.Entry(frm_auto, textvariable=self.interval_var, width=10)
        self.interval_entry.grid(row=2, column=0, padx=(25, 0), sticky="w")

        self.daily_time_var = tk.StringVar(value=self.cfg.schedule.daily_time)
        tk.Label(frm_auto, text="时间：").grid(row=2, column=1, sticky="w")
        self.daily_entry = tk.Entry(frm_auto, textvariable=self.daily_time_var, width=10)
        self.daily_entry.grid(row=2, column=1, padx=(60, 0), sticky="w")

        frm_auto.grid_columnconfigure(0, weight=1)

        # Log
        frm_log = tk.LabelFrame(outer, text="4) 运行日志", padx=10, pady=10)
        frm_log.pack(fill=tk.BOTH, expand=True, pady=(10, 0))

        self.log_text = ScrolledText(frm_log, height=10)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.log("欢迎使用！选择好源路径与备份目录后，点击“立即备份”。")

    def _load_into_ui(self) -> None:
        self.listbox.delete(0, tk.END)
        for s in self.sources:
            self.listbox.insert(tk.END, s)
        self.dest_var.set(self.cfg.dest_root)

        self.auto_enabled_var.set(self.cfg.auto_enabled)
        self.schedule_mode_var.set(self.cfg.schedule.mode)
        self.interval_var.set(str(self.cfg.schedule.interval_minutes))
        self.daily_time_var.set(self.cfg.schedule.daily_time)

    def _sync_auto_ui_state(self) -> None:
        mode = self.schedule_mode_var.get()
        if mode == "interval":
            self.interval_entry.configure(state="normal")
            self.daily_entry.configure(state="disabled")
        else:
            self.interval_entry.configure(state="disabled")
            self.daily_entry.configure(state="normal")

    def log(self, msg: str) -> None:
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.log_text.insert(tk.END, f"[{ts}] {msg}\n")
        self.log_text.see(tk.END)

    def add_files(self) -> None:
        paths = filedialog.askopenfilenames(title="选择要备份的文件")
        if not paths:
            return
        self.add_paths(list(paths))

    def add_dirs(self) -> None:
        paths = filedialog.askdirectory(title="选择要备份的文件夹")
        if not paths:
            return
        self.add_paths([paths])

    def add_paths(self, paths: list[str]) -> None:
        changed = False
        for p in paths:
            rp = str(Path(p).expanduser().resolve())
            if rp not in self.sources:
                self.sources.append(rp)
                changed = True
                self.listbox.insert(tk.END, rp)
        if changed:
            self._persist_sources()
            self.log(f"已添加 {len(paths)} 个路径（去重后共 {len(self.sources)} 个）。")

    def remove_selected(self) -> None:
        selected = list(self.listbox.curselection())
        if not selected:
            return
        # 倒序删除，避免索引变化
        for idx in reversed(selected):
            p = self.listbox.get(idx)
            self.listbox.delete(idx)
            if p in self.sources:
                self.sources.remove(p)
        self._persist_sources()
        self.log("已移除选中的路径。")

    def clear_sources(self) -> None:
        if not messagebox.askyesno("确认", "确定要清空已选路径吗？"):
            return
        self.listbox.delete(0, tk.END)
        self.sources.clear()
        self._persist_sources()
        self.log("已清空已选路径。")

    def pick_dest_dir(self) -> None:
        d = filedialog.askdirectory(title="选择备份目标目录")
        if not d:
            return
        self.dest_var.set(d)
        self.cfg.dest_root = str(Path(d).expanduser().resolve())
        save_config(self.cfg)
        self.log(f"备份目标目录已设置：{self.cfg.dest_root}")

    def _persist_sources(self) -> None:
        self.cfg.sources = list(self.sources)
        save_config(self.cfg)

    def _validate_before_backup(self) -> Optional[str]:
        if not self.sources:
            return "请先添加要备份的文件/文件夹。"
        dest = self.dest_var.get().strip()
        if not dest:
            return "请先选择备份路径（目标目录）。"
        dest_resolved = str(Path(dest).expanduser().resolve())
        if not Path(dest_resolved).exists():
            # 允许不存在的目录：引擎会创建，但这里给出更友好提示
            # 直接尝试即可，这里不拦
            return None
        return None

    def on_backup_clicked(self) -> None:
        err = self._validate_before_backup()
        if err:
            messagebox.showwarning("提示", err)
            return
        self.cfg.dest_root = str(Path(self.dest_var.get().strip()).expanduser().resolve())
        save_config(self.cfg)
        self.run_backup_async(reason="手动备份")

    def run_backup_async(self, reason: str) -> None:
        if not self.backup_lock.acquire():
            self.log(f"{reason}：检测到上一轮备份仍在进行，已跳过。")
            return

        self.btn_backup.configure(state="disabled")
        self.status_var.set("备份中...")
        self.log(f"{reason}：开始。")

        def worker() -> None:
            try:
                res = backup_one_run(self.sources, self.cfg.dest_root)
                self.root.after(0, self.on_backup_done, res, None)
            except Exception as e:  # noqa: BLE001
                self.root.after(0, self.on_backup_done, None, str(e))
            finally:
                self.backup_lock.release()

        t = threading.Thread(target=worker, daemon=True)
        t.start()

    def on_backup_done(self, res, err: Optional[str]) -> None:
        self.btn_backup.configure(state="normal")
        if err:
            self.status_var.set("备份失败")
            self.log(f"备份失败：{err}")
            messagebox.showerror("备份失败", err)
            return

        assert res is not None
        self.status_var.set("备份完成")
        ok = len(res.successes)
        bad = len(res.failures)
        self.log(
            f"备份完成：成功 {ok}，失败 {bad}。"
            f" 目标：{res.destination_run}"
            f" 耗时：{res.elapsed_seconds:.2f}s"
        )
        if bad:
            for src, msg in res.failures.items():
                self.log(f"失败：{src} -> {msg}")

    def on_schedule_mode_changed(self) -> None:
        self._sync_auto_ui_state()
        self._persist_auto_cfg()

    def on_toggle_auto(self) -> None:
        self.cfg.auto_enabled = bool(self.auto_enabled_var.get())
        self._persist_auto_cfg()
        if self.cfg.auto_enabled:
            self.start_scheduler()
        else:
            self.stop_scheduler()

    def _persist_auto_cfg(self) -> None:
        mode = self.schedule_mode_var.get()
        self.cfg.schedule.mode = mode

        if mode == "interval":
            try:
                interval = int(self.interval_var.get().strip())
            except Exception:
                interval = self.cfg.schedule.interval_minutes
            self.cfg.schedule.interval_minutes = max(1, interval)
        else:
            t = self.daily_time_var.get().strip()
            if _is_valid_hhmm(t):
                self.cfg.schedule.daily_time = t
        save_config(self.cfg)

    def _compute_seconds_until_next(self, now: dt.datetime) -> Optional[float]:
        mode = self.cfg.schedule.mode
        if mode == "interval":
            interval_min = int(self.cfg.schedule.interval_minutes)
            if interval_min <= 0:
                return None
            return interval_min * 60.0

        t = _parse_hhmm(self.cfg.schedule.daily_time)
        if not t:
            return None
        target = dt.datetime.combine(now.date(), t)
        if target <= now:
            target = target + dt.timedelta(days=1)
        return (target - now).total_seconds()

    def start_scheduler(self) -> None:
        # 先停止旧的
        self.stop_scheduler()

        if not self.sources:
            # 允许启动，但会导致每次备份提示缺少配置；这里直接提示一次
            self.log("自动备份已启用，但尚未添加源路径。")

        token = self._scheduler_token + 1
        self._scheduler_token = token
        stop_event = threading.Event()
        self._scheduler_stop_event = stop_event

        def loop() -> None:
            while not stop_event.is_set() and token == self._scheduler_token:
                now = dt.datetime.now()
                seconds = self._compute_seconds_until_next(now)
                if seconds is None:
                    self.root.after(0, self.on_auto_config_invalid)
                    # 等一会儿再检查配置，避免高频刷日志
                    if stop_event.wait(10):
                        break
                    continue

                # 提前小步等待，便于响应停止
                remaining = seconds
                while remaining > 0:
                    if stop_event.is_set() or token != self._scheduler_token:
                        return
                    step = min(30, remaining)
                    stop_event.wait(step)
                    remaining -= step

                if stop_event.is_set() or token != self._scheduler_token:
                    return

                # 触发自动备份
                self.root.after(0, self.trigger_auto_backup)

        self._scheduler_thread = threading.Thread(target=loop, daemon=True)
        self._scheduler_thread.start()
        self.log("自动备份：已启动。")
        self.status_var.set("自动备份运行中")

    def on_auto_config_invalid(self) -> None:
        self.log("自动备份配置无效：请检查时间格式（HH:MM）或间隔分钟。")

    def trigger_auto_backup(self) -> None:
        # 如果目标路径为空，给提示并跳过
        err = self._validate_before_backup()
        if err:
            self.log(f"自动备份跳过：{err}")
            return
        self.cfg.dest_root = str(Path(self.dest_var.get().strip()).expanduser().resolve())
        save_config(self.cfg)
        self.run_backup_async(reason="自动备份")

    def stop_scheduler(self) -> None:
        if self._scheduler_stop_event is not None:
            self._scheduler_stop_event.set()
        self._scheduler_stop_event = None
        # 不强制 join，避免阻塞 GUI

    def on_close(self) -> None:
        self.stop_scheduler()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    app = OneClickBackupApp(root)
    root.mainloop()


if __name__ == "__main__":
    # 入口只创建一次 Tk（见 app_jobs.main）；勿在此处再建临时 Tk 后销毁，否则 Windows 上第二个主窗口可能无法显示
    import tempfile
    import traceback
    from pathlib import Path

    try:
        from app_jobs import main as jobs_main

        jobs_main()
    except Exception:
        tb = traceback.format_exc()
        for base in (Path(__file__).resolve().parent, Path(tempfile.gettempdir())):
            try:
                (base / "startup_error.log").write_text(tb, encoding="utf-8")
                (base / "OneClickBackup_startup.log").write_text(
                    "app.py 在导入或启动 main 前失败：\n" + tb, encoding="utf-8"
                )
            except Exception:
                pass
        raise SystemExit(1)

