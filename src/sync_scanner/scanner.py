"""Metadata-only local traversal, with no symlink following."""

import fnmatch
import os
import stat
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import lru_cache

from .config import DEFAULT_EXCLUDES
from .errors import ScannerError
from .paths import is_safe_relative_path


@dataclass(frozen=True)
class FileInfo:
    rel_path: str
    size: int
    mtime_ns: int
    inode: int


@dataclass
class ScanStats:
    files: int = 0
    skipped: int = 0
    directories: int = 0
    errors: int = 0
    elapsed: float = 0.0
    warnings: list = field(default_factory=list)
    unsafe_prefixes: list = field(default_factory=list)

    def as_dict(self):
        return asdict(self)

    def warn(self, message):
        if len(self.warnings) < 100:
            self.warnings.append(message)


def _directory_flags():
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def require_safe_filesystem():
    """Reject runtimes that cannot anchor traversal to directory descriptors."""
    supported = (os.scandir in os.supports_fd
                 and {os.open, os.stat}.issubset(os.supports_dir_fd)
                 and os.stat in os.supports_follow_symlinks
                 and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"))
    if not supported:
        raise ScannerError("当前 Python 构建缺少安全扫描接口（scandir(fd)、open/stat(dir_fd)、O_NOFOLLOW）；请使用支持这些接口的 Linux/macOS Python 3.8+ 构建，并重新执行 doctor")


def open_source_root(root):
    require_safe_filesystem()
    try:
        return os.open(root, _directory_flags())
    except OSError as exc:
        raise ScannerError("源目录不存在、不可读、不是目录或是符号链接: {} ({})".format(root, exc))


def _open_relative_directory(root_fd, relative):
    descriptor = os.dup(root_fd)
    try:
        if relative:
            for component in relative.split("/"):
                next_descriptor = os.open(component, _directory_flags(), dir_fd=descriptor)
                os.close(descriptor)
                descriptor = next_descriptor
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def stat_if_exists(root, rel_path):
    """Stat an ordinary file, returning None only when it is definitively absent.

    Directory descriptors anchor lookups even if a parent is concurrently
    renamed. Any unreadable parent, unsafe type or permission failure raises
    ScannerError so callers must not infer a deletion from an incomplete check.
    """
    if not is_safe_relative_path(rel_path):
        raise ScannerError("不安全或不支持的相对路径: {!r}".format(rel_path))
    root_fd = open_source_root(root)
    parent_fd = None
    try:
        parent, _, basename = rel_path.rpartition("/")
        try:
            parent_fd = _open_relative_directory(root_fd, parent)
            metadata = os.stat(basename, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(metadata.st_mode):
            raise ScannerError("路径不是普通文件或已变为符号链接: {!r}".format(rel_path))
        return FileInfo(rel_path, metadata.st_size, metadata.st_mtime_ns, metadata.st_ino)
    except OSError as exc:
        raise ScannerError("无法安全读取文件元数据 {!r}: {}".format(rel_path, exc))
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(root_fd)


def safe_stat(root, rel_path):
    """Stat an ordinary file and fail when it is absent or cannot be verified."""
    info = stat_if_exists(root, rel_path)
    if info is None:
        raise ScannerError("无法安全读取文件元数据 {!r}: 文件不存在".format(rel_path))
    return info


@contextmanager
def safe_open(root, rel_path):
    """Read an ordinary file without following links or waiting on a FIFO."""
    if not is_safe_relative_path(rel_path):
        raise ScannerError("不安全或不支持的相对路径: {!r}".format(rel_path))
    root_fd = open_source_root(root)
    parent_fd = None
    file_fd = None
    try:
        parent, _, basename = rel_path.rpartition("/")
        parent_fd = _open_relative_directory(root_fd, parent)
        file_fd = os.open(basename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            raise ScannerError("路径不是普通文件或已变为特殊文件: {!r}".format(rel_path))
        stream = os.fdopen(file_fd, "rb")
        file_fd = None
        with stream:
            yield stream
    except OSError as exc:
        raise ScannerError("无法安全读取文件 {!r}: {}".format(rel_path, exc))
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if parent_fd is not None:
            os.close(parent_fd)
        os.close(root_fd)


def _path_glob(path, pattern):
    """Segment-aware glob, including zero-directory ** matches."""
    if "/" not in pattern:
        return fnmatch.fnmatchcase(path.rsplit("/", 1)[-1], pattern)
    path_parts = tuple(path.split("/"))
    pattern_parts = tuple(pattern.lstrip("/").split("/"))

    @lru_cache(maxsize=None)
    def match(path_index, pattern_index):
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)
        part = pattern_parts[pattern_index]
        if part == "**":
            return match(path_index, pattern_index + 1) or (
                path_index < len(path_parts) and match(path_index + 1, pattern_index)
            )
        return path_index < len(path_parts) and fnmatch.fnmatchcase(path_parts[path_index], part) and match(path_index + 1, pattern_index + 1)

    return match(0, 0)


def _matches(path, patterns, is_directory=False):
    for pattern in patterns:
        if pattern.endswith("/"):
            if is_directory and _path_glob(path, pattern.rstrip("/")):
                return True
        elif _path_glob(path, pattern):
            return True
        elif is_directory and pattern.endswith("/**") and _path_glob(path, pattern[:-3]):
            return True
    return False


def _included(path, patterns):
    if not patterns or _matches(path, patterns):
        return True
    # A trailing slash in include selects all descendants of that directory.
    ancestors = path.split("/")[:-1]
    for end in range(1, len(ancestors) + 1):
        if _matches("/".join(ancestors[:end]), [p for p in patterns if p.endswith("/")], True):
            return True
    return False


def scan_source(source, stats):
    """Yield regular file metadata while pruning exclusions before descent.

    A failed subtree is listed in unsafe_prefixes so callers can preserve its
    old manifest entries instead of incorrectly declaring them missing.
    """
    started = time.monotonic()
    root = source["root"]
    root_fd = open_source_root(root)
    excludes = list(DEFAULT_EXCLUDES)
    excludes.extend(pattern for pattern in source.get("exclude", []) if pattern not in excludes)
    includes = source.get("include", [])
    pending = [""]
    try:
        while pending:
            relative = pending.pop()
            directory_fd = None
            try:
                directory_fd = _open_relative_directory(root_fd, relative)
                with os.scandir(directory_fd) as entries:
                    stats.directories += 1
                    case_names = {}
                    for entry in entries:
                        path = relative + "/" + entry.name if relative else entry.name
                        if not is_safe_relative_path(path):
                            stats.errors += 1
                            stats.skipped += 1
                            # The parent is always UTF-8 safe, whereas an
                            # undecodable file name cannot be stored by SQLite.
                            stats.unsafe_prefixes.append(relative)
                            stats.warn("跳过不支持的文件名: {!r}".format(path))
                            continue
                        try:
                            if entry.is_symlink():
                                stats.skipped += 1
                                stats.unsafe_prefixes.append(path)
                                stats.warn("跳过符号链接: {!r}".format(path))
                                continue
                            is_directory = entry.is_dir(follow_symlinks=False)
                            if _matches(path, excludes, is_directory):
                                stats.skipped += 1
                                continue
                            case_key = entry.name.casefold()
                            previous = case_names.get(case_key)
                            if previous is not None and previous != entry.name:
                                stats.warn("大小写冲突: {!r} 与 {!r} (目录 {!r})".format(previous, entry.name, relative))
                            else:
                                case_names[case_key] = entry.name
                            if is_directory:
                                pending.append(path)
                                continue
                            if not _included(path, includes):
                                stats.skipped += 1
                                continue
                            metadata = entry.stat(follow_symlinks=False)
                            if not stat.S_ISREG(metadata.st_mode):
                                stats.skipped += 1
                                stats.unsafe_prefixes.append(path)
                                stats.warn("跳过非普通文件: {!r}".format(path))
                                continue
                            stats.files += 1
                            yield FileInfo(path, metadata.st_size, metadata.st_mtime_ns, metadata.st_ino)
                        except OSError as exc:
                            stats.errors += 1
                            stats.skipped += 1
                            stats.unsafe_prefixes.append(path)
                            stats.warn("无法读取元数据 {!r}: {}".format(path, exc))
            except OSError as exc:
                if not relative:
                    raise ScannerError("无法扫描源目录 {}: {}".format(root, exc))
                stats.errors += 1
                stats.unsafe_prefixes.append(relative)
                stats.warn("无法扫描目录 {!r}: {}".format(relative, exc))
            finally:
                if directory_fd is not None:
                    os.close(directory_fd)
    finally:
        os.close(root_fd)
        stats.elapsed = time.monotonic() - started
        if stats.elapsed > 120:
            stats.warn("本地扫描耗时 {:.1f} 秒，超过 warm-cache 目标 120 秒".format(stats.elapsed))
        if stats.files > 1000000:
            stats.warn("扫描文件数超过 100 万，请观察内存和扫描耗时")
