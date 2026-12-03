"""批次工作文件回收：删除上传 ZIP、解包目录与缩图，但保留已出的样张。

回收是“尽力而为、可重试”的：逐文件删除，删除失败的路径记入错误与剩余清单，
不抛出到批次状态；调用方（:class:`app.jobs.JobManager`）负责把结果写进批次状态，
让值班员看到原因并只重试剩余文件。

样张 ``proof_sheet.png`` 位于批次目录根部，不在回收目标内，因此原下载链接
在回收期间及回收完成后始终有效。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# 只回收这些工作文件；批次目录根部的 proof_sheet.png 不在其中。
WORK_TARGET_ATTRS = ("input_zip", "outer_dir", "volumes_dir", "thumbs_dir")


@dataclass
class CleanupResult:
    deleted_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    remaining: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors and not self.remaining


def work_targets(job) -> list[Path]:
    return [Path(getattr(job, attr)) for attr in WORK_TARGET_ATTRS]


def _relative(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


def _record_error(result: CleanupResult, path: Path, base: Path, exc: BaseException) -> None:
    result.errors.append(
        f"{_relative(path, base)}：{type(exc).__name__}: {exc}"[:240]
    )


def _unlink(path: Path, base: Path, result: CleanupResult) -> None:
    try:
        if path.is_symlink() or path.is_file():
            size = path.stat().st_size if path.is_file() else 0
            path.unlink()
            result.deleted_bytes += size
    except FileNotFoundError:
        return
    except OSError as exc:  # PermissionError / 占用 / 只读挂载等
        _record_error(result, path, base, exc)


def _delete_tree(path: Path, base: Path, result: CleanupResult) -> None:
    """递归删除一个目标文件或目录；不跟随符号链接。单个失败不中断其余文件。"""
    if path.is_symlink():
        _unlink(path, base, result)
        return
    if path.is_dir():
        try:
            with os.scandir(path) as entries:
                children = list(entries)
        except FileNotFoundError:
            return
        except OSError as exc:
            _record_error(result, path, base, exc)
            return
        for entry in children:
            child = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                _delete_tree(child, base, result)
            else:
                _unlink(child, base, result)
        try:
            os.rmdir(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            # 目录里还有删不掉的文件 / 权限不足，记原因，剩余清单会再统计。
            _record_error(result, path, base, exc)
        return
    _unlink(path, base, result)


def _collect_remaining(path: Path, base: Path, found: list[str], errors: list[str]) -> None:
    if path.is_symlink():
        found.append(_relative(path, base))
        return
    if path.is_dir():
        try:
            with os.scandir(path) as entries:
                children = list(entries)
        except FileNotFoundError:
            return
        except OSError as exc:
            found.append(_relative(path, base))
            errors.append(f"{_relative(path, base)}：{type(exc).__name__}: {exc}"[:240])
            return
        if not children:
            # 已空但尚未 rmdir 的目录也算剩余项（通常是 rmdir 权限问题）。
            found.append(_relative(path, base))
        for entry in children:
            _collect_remaining(Path(entry.path), base, found, errors)
        return
    if path.exists():
        found.append(_relative(path, base))


def remaining_work_files(job) -> list[str]:
    """尽力统计仍存在的工作文件/目录（相对批次目录，供页面展示与重试）。"""
    base = Path(job.dir)
    found: list[str] = []
    ignored: list[str] = []
    for target in work_targets(job):
        _collect_remaining(target, base, found, ignored)
    return sorted(set(found))


def delete_work_files(job) -> CleanupResult:
    """删除该批的上传 ZIP、解包目录和缩图；返回释放字节数、错误与剩余清单。"""
    base = Path(job.dir)
    result = CleanupResult()
    for target in work_targets(job):
        _delete_tree(target, base, result)
    result.remaining = remaining_work_files(job)
    return result
