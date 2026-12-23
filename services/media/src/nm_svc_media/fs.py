"""Strict dir_fd-only filesystem adapter for C2 staged same-volume moves.

All mutations operate strictly through verified `dir_fd` handles from `MountGuard`:
- Exclusive same-volume atomic renames (`renameatx_np(..., RENAME_EXCL)` on macOS,
  `renameat2(..., RENAME_NOREPLACE)` on Linux) with zero overwrite, merge, copy,
  hard-link, or EXDEV fallback.
- Exclusive directory creation (`os.mkdir(..., dir_fd=...)`).
- Empty-directory removal strictly scoped to importer-owned `.staging/<id>[.review]`
  directories (never `incoming/`, `review/`, or `Movies/`).
- No regular-file unlink operation is exposed on any shared or library tree.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import stat
import sys
from typing import Protocol

from .discovery import HASH_CHUNK_BYTES, stat_regular_file
from .model import ValidationError, is_owned_staging_dir_name, validate_basename
from .mount import VerifiedMount

_O_OPEN_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_O_OPEN_REG = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

# macOS <sys/stdio.h>: RENAME_EXCL refuses overwriting any existing file or directory.
_MACOS_RENAME_EXCL = 0x00000004
# Linux <linux/fs.h>: RENAME_NOREPLACE refuses overwriting any existing file or directory.
_LINUX_RENAME_NOREPLACE = 1

_SYNC_IGNORED_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("EINVAL", "EOPNOTSUPP", "ENOTSUP", "EROFS", "EBADF")
    if (code := getattr(errno, name, None)) is not None
)

_LIBC: ctypes.CDLL | None = None


def _get_libc() -> ctypes.CDLL:
    global _LIBC
    if _LIBC is None:
        _LIBC = ctypes.CDLL(None, use_errno=True)
    return _LIBC


def _native_rename_exclusive(
    src_dir_fd: int,
    src_name: str,
    dst_dir_fd: int,
    dst_name: str,
) -> None:
    """Perform an atomic same-volume no-overwrite rename via OS dir_fd syscall."""
    validate_basename(src_name)
    validate_basename(dst_name)
    src_bytes = os.fsencode(src_name)
    dst_bytes = os.fsencode(dst_name)
    if b"\x00" in src_bytes or b"\x00" in dst_bytes:
        raise ValidationError("invalid_basename", "Filename contains NUL byte.")

    libc = _get_libc()
    if sys.platform == "darwin":
        fn = getattr(libc, "renameatx_np", None)
        if fn is None:
            raise OSError(errno.ENOSYS, "renameatx_np unavailable on this host")
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        fn.restype = ctypes.c_int
        flags = _MACOS_RENAME_EXCL
    elif sys.platform.startswith("linux"):
        fn = getattr(libc, "renameat2", None)
        if fn is None:
            raise OSError(errno.ENOSYS, "renameat2 unavailable on this host")
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        fn.restype = ctypes.c_int
        flags = _LINUX_RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOSYS, "exclusive renameat syscall unsupported")

    ctypes.set_errno(0)
    rc = fn(src_dir_fd, src_bytes, dst_dir_fd, dst_bytes, flags)
    if rc != 0:
        err = ctypes.get_errno() or errno.EIO
        raise OSError(err, os.strerror(err))


class MediaFilesystem(Protocol):
    """Strict filesystem seam used by C2 importer and recovery."""

    def lstat_entry(self, dir_fd: int, name: str) -> os.stat_result | None: ...

    def list_dir(self, dir_fd: int) -> list[str]: ...

    def open_dir_nofollow(
        self, parent_fd: int, name: str, *, expected_dev: int
    ) -> tuple[int, os.stat_result]: ...

    def mkdir_exclusive(
        self, parent_fd: int, name: str, *, mode: int = 0o700
    ) -> None: ...

    def rename_exclusive(
        self,
        src_dir_fd: int,
        src_name: str,
        dst_dir_fd: int,
        dst_name: str,
    ) -> None: ...

    def rmdir_owned_staging(
        self,
        mount: VerifiedMount,
        staging_dir_name: str,
        *,
        sub_name: str | None = None,
    ) -> None: ...

    def verify_regular_file(
        self,
        dir_fd: int,
        name: str,
        *,
        expected_dev: int,
        expected_ino: int,
        expected_size: int,
        expected_mtime_ns: int,
        expected_sha256: str,
    ) -> tuple[bool, str | None]: ...

    def sync_dir(self, dir_fd: int) -> None: ...


class PosixMediaFilesystem:
    """Production dir_fd-only POSIX/macOS implementation of `MediaFilesystem`."""

    def lstat_entry(self, dir_fd: int, name: str) -> os.stat_result | None:
        validate_basename(name)
        try:
            return os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            return None

    def list_dir(self, dir_fd: int) -> list[str]:
        return sorted(os.listdir(dir_fd))

    def open_dir_nofollow(
        self, parent_fd: int, name: str, *, expected_dev: int
    ) -> tuple[int, os.stat_result]:
        validate_basename(name)
        fd = os.open(name, _O_OPEN_DIR, dir_fd=parent_fd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, "Entry is not a directory")
            if st.st_dev != expected_dev:
                raise OSError(errno.EXDEV, "Directory crossed verified device boundary")
        except BaseException:
            os.close(fd)
            raise
        return fd, st

    def mkdir_exclusive(self, parent_fd: int, name: str, *, mode: int = 0o700) -> None:
        validate_basename(name)
        os.mkdir(name, mode, dir_fd=parent_fd)

    def rename_exclusive(
        self,
        src_dir_fd: int,
        src_name: str,
        dst_dir_fd: int,
        dst_name: str,
    ) -> None:
        _native_rename_exclusive(src_dir_fd, src_name, dst_dir_fd, dst_name)

    def rmdir_owned_staging(
        self,
        mount: VerifiedMount,
        staging_dir_name: str,
        *,
        sub_name: str | None = None,
    ) -> None:
        """Remove an empty importer-owned staging directory under `.staging/` only."""
        if not is_owned_staging_dir_name(staging_dir_name):
            raise ValidationError(
                "invalid_staging_name",
                "Refusing to remove a non-owned staging directory name.",
            )
        staging_root_fd = mount.child_fds[".staging"]
        if sub_name is None:
            os.rmdir(staging_dir_name, dir_fd=staging_root_fd)
            self.sync_dir(staging_root_fd)
            return

        if sub_name not in ("ready", "source"):
            raise ValidationError(
                "invalid_staging_subdir",
                "Refusing to remove an unrecognized staging subdirectory.",
            )
        outer_fd, _outer_stat = self.open_dir_nofollow(
            staging_root_fd, staging_dir_name, expected_dev=mount.root_dev
        )
        try:
            os.rmdir(sub_name, dir_fd=outer_fd)
            self.sync_dir(outer_fd)
        finally:
            os.close(outer_fd)

    def verify_regular_file(
        self,
        dir_fd: int,
        name: str,
        *,
        expected_dev: int,
        expected_ino: int,
        expected_size: int,
        expected_mtime_ns: int,
        expected_sha256: str,
    ) -> tuple[bool, str | None]:
        """Verify regular file, same device, exact stat identity, and streamed SHA-256."""
        validate_basename(name)
        expected_tuple = (expected_dev, expected_ino, expected_size, expected_mtime_ns)
        pre = stat_regular_file(dir_fd, name, expected_dev=expected_dev)
        if pre is None:
            return False, "missing_or_invalid"
        if (pre.st_dev, pre.st_ino, pre.st_size, pre.st_mtime_ns) != expected_tuple:
            return False, "stat_mismatch"

        try:
            fd = os.open(name, _O_OPEN_REG, dir_fd=dir_fd)
        except OSError:
            return False, "open_failed"

        try:
            st_before = os.fstat(fd)
            if not stat.S_ISREG(st_before.st_mode) or st_before.st_dev != expected_dev:
                return False, "not_regular_file"
            if (
                st_before.st_dev,
                st_before.st_ino,
                st_before.st_size,
                st_before.st_mtime_ns,
            ) != expected_tuple:
                return False, "stat_mismatch"

            digest = hashlib.sha256()
            total_read = 0
            while True:
                chunk = os.read(fd, HASH_CHUNK_BYTES)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > expected_size:
                    return False, "size_mismatch"
                digest.update(chunk)

            st_after = os.fstat(fd)
            if (
                total_read != expected_size
                or (
                    st_after.st_dev,
                    st_after.st_ino,
                    st_after.st_size,
                    st_after.st_mtime_ns,
                )
                != expected_tuple
            ):
                return False, "mutated_during_verify"

            post = stat_regular_file(dir_fd, name, expected_dev=expected_dev)
            if (
                post is None
                or (
                    post.st_dev,
                    post.st_ino,
                    post.st_size,
                    post.st_mtime_ns,
                )
                != expected_tuple
            ):
                return False, "mutated_after_verify"

            if digest.hexdigest() != expected_sha256:
                return False, "sha256_mismatch"
            return True, None
        except OSError:
            return False, "read_failed"
        finally:
            os.close(fd)

    def sync_dir(self, dir_fd: int) -> None:
        try:
            os.fsync(dir_fd)
        except OSError as exc:
            if exc.errno not in _SYNC_IGNORED_ERRNOS:
                raise
