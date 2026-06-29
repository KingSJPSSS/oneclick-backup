from __future__ import annotations

import datetime as _dt
import os
import re
import shutil
import stat
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Literal, Optional


_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*]')

ConflictAction = Literal["skip", "replace"]
ConflictHandler = Callable[[str, str, bool], ConflictAction]
ProgressHandler = Callable[[int, int, str], None]

# Windows 目录备份加速：robocopy 多线程（仅加速，不改变备份范围与策略）
_ROBOCOPY_THREADS = 16


class BackupCancelled(Exception):
    pass


def _ensure_writable(path: Path) -> None:
    """清除只读属性，便于在 Windows 上覆盖 .git 等只读目标文件。"""
    try:
        if not path.exists():
            return
        mode = path.stat().st_mode
        if not (mode & stat.S_IWRITE):
            os.chmod(path, mode | stat.S_IWRITE)
    except Exception:
        pass


def _copy2_overwrite(src_file: Path, dest_file: Path) -> None:
    """覆盖写入：先去掉目标只读，失败时尝试删除后再拷贝。"""
    _ensure_writable(dest_file)
    try:
        shutil.copy2(src_file, dest_file)
        return
    except PermissionError:
        _ensure_writable(dest_file)
        try:
            dest_file.unlink(missing_ok=True)
        except Exception:
            pass
        shutil.copy2(src_file, dest_file)


def _same_file(src: Path, dest: Path) -> bool:
    """
    判定“同名文件是否相同”：
    - 大小相同
    - 修改时间相同（取秒级，避免不同文件系统精度差异）
    """
    try:
        s1 = src.stat()
        s2 = dest.stat()
        return s1.st_size == s2.st_size and int(s1.st_mtime) == int(s2.st_mtime)
    except Exception:
        return False


def _copy_file_with_policy(
    src_file: Path,
    dest_file: Path,
    *,
    conflict_handler: Optional[ConflictHandler],
    default_conflict_action: ConflictAction,
    skipped: list[str],
    file_failures: dict[str, str],
    progress_handler: Optional[ProgressHandler],
    progress_state: dict[str, int],
) -> None:
    def _tick() -> None:
        progress_state["done"] += 1
        if progress_handler:
            progress_handler(progress_state["total"], progress_state["done"], str(src_file))

    if dest_file.exists():
        if _same_file(src_file, dest_file):
            skipped.append(str(src_file))
            _tick()
            return

        action = conflict_handler(str(src_file), str(dest_file), False) if conflict_handler else default_conflict_action
        if action == "skip":
            skipped.append(str(src_file))
            _tick()
            return
        try:
            _copy2_overwrite(src_file, dest_file)
        except Exception as e:  # noqa: BLE001
            file_failures[str(src_file)] = f"{type(e).__name__}: {e}"
        _tick()
        return

    dest_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(src_file, dest_file)
    except Exception as e:  # noqa: BLE001
        file_failures[str(src_file)] = f"{type(e).__name__}: {e}"
    _tick()


def _copy_dir_merge(
    src_dir: Path,
    dest_dir: Path,
    *,
    conflict_handler: Optional[ConflictHandler],
    default_conflict_action: ConflictAction,
    skipped: list[str],
    file_failures: dict[str, str],
    progress_handler: Optional[ProgressHandler],
    progress_state: dict[str, int],
) -> None:
    """
    目录合并拷贝：
    - 目标目录存在则合并，不再整目录跳过/整目录替换
    - 逐文件处理冲突：相同(大小+mtime)自动跳过；否则按 handler/默认策略处理
    """
    dest_dir.mkdir(parents=True, exist_ok=True)

    for root, dirs, files in os.walk(src_dir):
        root_p = Path(root)
        rel = root_p.relative_to(src_dir)
        dest_root = dest_dir / rel
        dest_root.mkdir(parents=True, exist_ok=True)

        for d in dirs:
            (dest_root / d).mkdir(parents=True, exist_ok=True)

        for f in files:
            sfile = root_p / f
            dfile = dest_root / f
            _copy_file_with_policy(
                sfile,
                dfile,
                conflict_handler=conflict_handler,
                default_conflict_action=default_conflict_action,
                skipped=skipped,
                file_failures=file_failures,
                progress_handler=progress_handler,
                progress_state=progress_state,
            )


def _robocopy_exe() -> Optional[Path]:
    if os.name != "nt":
        return None
    sysroot = os.environ.get("SystemRoot", r"C:\Windows")
    exe = Path(sysroot) / "System32" / "robocopy.exe"
    return exe if exe.is_file() else None


def _can_use_robocopy(*, conflict_handler: Optional[ConflictHandler]) -> bool:
    if _robocopy_exe() is None:
        return False
    # 有交互式冲突处理时必须走 Python 引擎
    return conflict_handler is None


def _run_robocopy_dir(
    src_dir: Path,
    dest_dir: Path,
    *,
    default_conflict_action: ConflictAction,
    file_failures: dict[str, str],
) -> None:
    """Windows 加速：robocopy 多线程合并拷贝（完整目录树，无排除）。"""
    exe = _robocopy_exe()
    if exe is None:
        raise RuntimeError("robocopy 不可用")

    dest_dir.mkdir(parents=True, exist_ok=True)
    cmd: list[str] = [
        str(exe),
        str(src_dir),
        str(dest_dir),
        "/E",
        "/R:2",
        "/W:2",
        f"/MT:{_ROBOCOPY_THREADS}",
        "/256",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NP",
        "/BYTES",
        "/XC",
    ]
    if default_conflict_action == "skip":
        cmd.extend(["/XN", "/XO"])
    else:
        cmd.append("/IS")

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as e:  # noqa: BLE001
        file_failures[str(src_dir)] = f"robocopy 启动失败: {type(e).__name__}: {e}"
        return

    if proc.returncode >= 8:
        detail = (proc.stderr or proc.stdout or "").strip()
        file_failures[str(src_dir)] = (
            f"robocopy 失败(代码 {proc.returncode}){(': ' + detail[:500]) if detail else ''}"
        )


def _count_total_files(sources: list[str]) -> int:
    total = 0
    for src in sources:
        src_p = Path(src)
        if not src_p.exists():
            continue
        if src_p.is_file():
            total += 1
            continue
        for _root, _dirs, files in os.walk(src_p):
            total += len(files)
    return total


def sanitize_abs_path(abs_path: str) -> str:
    """
    将绝对路径转换为仅包含安全字符的文件/文件夹名片段。
    目标是避免 Windows 保留字符和路径分隔符冲突。
    """
    s = abs_path.strip()
    s = s.replace("\\", "__").replace("/", "__")
    s = _INVALID_FS_CHARS.sub("_", s)
    s = s.strip()
    return s[:220] if len(s) > 220 else s


def make_run_folder(dest_root: str) -> Path:
    dest_root_p = Path(dest_root).expanduser().resolve()
    dest_root_p.mkdir(parents=True, exist_ok=True)

    ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    base = dest_root_p / f"backup_{ts}"
    idx = 0
    while True:
        run_folder = base if idx == 0 else Path(f"{base}_{idx}")
        try:
            run_folder.mkdir(parents=True, exist_ok=False)
            return run_folder
        except FileExistsError:
            idx += 1


@dataclass
class BackupRunResult:
    started_at: str
    finished_at: str
    destination_run: str
    sources: list[str]
    successes: list[str]
    skipped: list[str]
    failures: dict[str, str]
    file_failures: dict[str, str] = field(default_factory=dict)
    elapsed_seconds: float = 0.0


def backup_one_run(
    sources: Iterable[str],
    dest_root: str,
    *,
    conflict_handler: Optional[ConflictHandler] = None,
    default_conflict_action: ConflictAction = "skip",
    progress_handler: Optional[ProgressHandler] = None,
) -> BackupRunResult:
    """
    将 sources 中的文件/文件夹拷贝到 dest_root 下（不创建额外 backup_ 目录、不生成 json 清单）。
    Windows 下目录备份默认使用 robocopy 多线程加速；逻辑与原版一致（完整拷贝、合并目录、冲突策略不变）。
    """
    started = _dt.datetime.now()
    dest_root_p = Path(dest_root).expanduser().resolve()
    dest_root_p.mkdir(parents=True, exist_ok=True)

    sources_list = [str(Path(p).expanduser().resolve()) for p in sources]
    successes: list[str] = []
    skipped: list[str] = []
    failures: dict[str, str] = {}
    file_failures: dict[str, str] = {}

    use_robo = _can_use_robocopy(conflict_handler=conflict_handler)
    total_files = 0 if use_robo else _count_total_files(sources_list)
    progress_state = {"total": total_files, "done": 0}
    if progress_handler:
        progress_handler(total_files, 0, "")

    for src in sources_list:
        try:
            src_p = Path(src)
            if not src_p.exists():
                raise FileNotFoundError(f"源路径不存在: {src}")

            if src_p.is_file():
                dest_file = dest_root_p / src_p.name
                _copy_file_with_policy(
                    src_p,
                    dest_file,
                    conflict_handler=conflict_handler,
                    default_conflict_action=default_conflict_action,
                    skipped=skipped,
                    file_failures=file_failures,
                    progress_handler=progress_handler,
                    progress_state=progress_state,
                )
            elif use_robo:
                dest_dir = dest_root_p / src_p.name
                _run_robocopy_dir(
                    src_p,
                    dest_dir,
                    default_conflict_action=default_conflict_action,
                    file_failures=file_failures,
                )
                if progress_handler:
                    progress_handler(0, 0, str(src_p))
            else:
                dest_dir = dest_root_p / src_p.name
                _copy_dir_merge(
                    src_p,
                    dest_dir,
                    conflict_handler=conflict_handler,
                    default_conflict_action=default_conflict_action,
                    skipped=skipped,
                    file_failures=file_failures,
                    progress_handler=progress_handler,
                    progress_state=progress_state,
                )

            successes.append(src)
        except BackupCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            failures[src] = f"{type(e).__name__}: {e}"

    finished = _dt.datetime.now()
    elapsed = (finished - started).total_seconds()

    result = BackupRunResult(
        started_at=started.isoformat(timespec="seconds"),
        finished_at=finished.isoformat(timespec="seconds"),
        destination_run=str(dest_root_p),
        sources=sources_list,
        successes=successes,
        skipped=skipped,
        failures=failures,
        file_failures=file_failures,
        elapsed_seconds=elapsed,
    )

    if progress_handler:
        progress_handler(total_files, progress_state["done"], "")

    return result


class BackupLock:
    """防止连续点击/自动触发时并发备份导致 IO 压力或同一目的地逻辑混乱。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self) -> bool:
        return self._lock.acquire(blocking=False)

    def release(self) -> None:
        self._lock.release()
