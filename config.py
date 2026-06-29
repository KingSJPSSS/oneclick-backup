from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Optional


def project_dir() -> Path:
    """程序/项目根目录：config.json 与此目录同级；打包为 exe 时为 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _legacy_appdata_config() -> Path:
    base = os.environ.get("APPDATA")
    if base:
        return Path(base) / "OneClickBackup" / "config.json"
    return Path.home() / "OneClickBackup" / "config.json"


def config_path() -> Path:
    return project_dir() / "config.json"


def _maybe_migrate_from_appdata() -> None:
    """首次使用项目目录配置时，若存在旧版 APPDATA 下的 config，则复制过来（只尝试一次）。"""
    dest = config_path()
    if dest.exists():
        return
    legacy = _legacy_appdata_config()
    if not legacy.exists():
        return
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(legacy.read_bytes())
    except Exception:
        pass


@dataclass
class AutoScheduleConfig:
    # "interval" or "daily"
    mode: str = "daily"
    # interval mode
    interval_minutes: int = 60
    # daily mode, "HH:MM"
    daily_time: str = "03:00"


@dataclass
class BackupJob:
    id: str
    name: str
    sources: list[str]
    dest_root: str
    auto_enabled: bool
    schedule: AutoScheduleConfig
    last_backup_at: str = ""  # ISO 时间字符串（用于界面展示上次备份时间）


@dataclass
class AppConfig:
    jobs: list[BackupJob]

    @staticmethod
    def default() -> "AppConfig":
        return AppConfig(jobs=[])


def parse_jobs_list(jobs_raw: Any) -> list[BackupJob]:
    """从 JSON 中的 jobs 数组解析任务列表（与 config.json / 导出文件共用）。"""
    if not isinstance(jobs_raw, list):
        return []
    jobs: list[BackupJob] = []
    for item in jobs_raw:
        if not isinstance(item, dict):
            continue
        schedule_raw: Any = item.get("schedule", {}) if isinstance(item.get("schedule", None), dict) else {}
        schedule = AutoScheduleConfig(
            mode=str(schedule_raw.get("mode", "daily")),
            interval_minutes=int(schedule_raw.get("interval_minutes", 60)),
            daily_time=str(schedule_raw.get("daily_time", "03:00")),
        )
        job = BackupJob(
            id=str(item.get("id") or ""),
            name=str(item.get("name") or "任务"),
            sources=list(item.get("sources", [])) if isinstance(item.get("sources", []), list) else [],
            dest_root=str(item.get("dest_root", "")),
            auto_enabled=bool(item.get("auto_enabled", False)),
            schedule=schedule,
            last_backup_at=str(item.get("last_backup_at", "")),
        )
        if job.id:
            jobs.append(job)
    return jobs


def app_config_from_export_dict(raw: Any) -> Optional[AppConfig]:
    """解析导出的任务配置文件（顶层含 jobs 数组）。"""
    if not isinstance(raw, dict):
        return None
    jobs_raw = raw.get("jobs")
    if not isinstance(jobs_raw, list):
        return None
    jobs = parse_jobs_list(jobs_raw)
    return AppConfig(jobs=jobs)


def load_config() -> AppConfig:
    _maybe_migrate_from_appdata()
    p = config_path()
    if not p.exists():
        return AppConfig.default()

    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return AppConfig.default()

    if not isinstance(raw, dict):
        return AppConfig.default()

    jobs_raw = raw.get("jobs", None)
    if isinstance(jobs_raw, list):
        return AppConfig(jobs=parse_jobs_list(jobs_raw))

    # -------- legacy config 兼容（旧版只有一个任务）--------
    schedule_raw_legacy: Any = raw.get("schedule", {}) if isinstance(raw.get("schedule", None), dict) else {}
    schedule_legacy = AutoScheduleConfig(
        mode=str(schedule_raw_legacy.get("mode", "daily")),
        interval_minutes=int(schedule_raw_legacy.get("interval_minutes", 60)),
        daily_time=str(schedule_raw_legacy.get("daily_time", "03:00")),
    )

    legacy_job = BackupJob(
        id="job_default",
        name="默认任务",
        sources=list(raw.get("sources", [])) if isinstance(raw.get("sources", []), list) else [],
        dest_root=str(raw.get("dest_root", "")),
        auto_enabled=bool(raw.get("auto_enabled", False)),
        schedule=schedule_legacy,
        last_backup_at="",
    )
    return AppConfig(jobs=[legacy_job])


def save_config(cfg: AppConfig) -> None:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)

    payload = asdict(cfg)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
