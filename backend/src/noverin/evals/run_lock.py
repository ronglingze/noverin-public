"""Process-shared lock for one benchmark run directory."""

from __future__ import annotations

import errno
import os
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class RunDirectoryLock:
    """Prevent two schedulers from appending to the same Run ID at once."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.fd: int | None = None

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(self.directory / ".scheduler.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                if os.fstat(self.fd).st_size == 0:
                    os.write(self.fd, b"\0")
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno not in {
                errno.EACCES, errno.EAGAIN, errno.EDEADLK,
            }:
                os.close(self.fd)
                self.fd = None
                raise
            os.close(self.fd)
            self.fd = None
            raise RuntimeError(f"Another scheduler already owns Run ID directory {self.directory}") from exc
        if os.name != "nt":
            os.ftruncate(self.fd, 0)
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, f"{os.getpid()}\n".encode("ascii"))
        os.fsync(self.fd)
        return self

    def __exit__(self, *_exc):
        if self.fd is not None:
            if os.name == "nt":
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None
