"""Filesystem infrastructure implementations."""



import os as _os
import tempfile as _tempfile
from pathlib import Path as _Path


def atomic_write_text(path, text: str, *, encoding: str = "utf-8") -> None:
    """原子写文本：同目录临时文件 + os.replace（2026-11-06 壳秒退配套）。

    SIGKILL 强杀下目标文件要么完整旧版要么完整新版，永无半截——POSIX
    rename 同一文件系统内原子。替代直接 write_text 的场景：记忆/状态/配置
    这类"内容更新"写点。日志 append、首次骨架创建无需换（半截无状态损失）。
    """
    p = _Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = _tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
    try:
        with _os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
            f.flush()
            _os.fsync(f.fileno())
        _os.replace(tmp, p)
    except BaseException:
        try:
            _os.unlink(tmp)
        except OSError:
            pass
        raise
