"""Prevent overlapping instances of the manual browser-presence harness."""

import json
import os
from pathlib import Path

from overleaf_mcp.registry import pid_alive


class BrowserSessionLease:
    """Owns a persistent lock file; OS locks release automatically on crashes."""

    def __init__(self, path: Path):
        self.path = path
        self._handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open('a+', encoding='utf-8')
        try:
            if os.name == 'nt':
                import msvcrt

                if handle.tell() == 0:
                    handle.write(' ')
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError('Live browser already running; reuse its session.') from None
        try:
            handle.seek(0)
            contents = handle.read()
            try:
                owner = json.loads(contents) if contents.strip() else {}
            except json.JSONDecodeError:
                owner = {}
            # Also recognize an already-running pre-guard session adopted by the
            # operator, without having to interrupt its browser connection.
            if isinstance(owner, dict) and isinstance(owner.get('pid'), int) and pid_alive(
                owner['pid']
            ):
                raise RuntimeError('Live browser already running; reuse its session.')
            handle.seek(0)
            handle.truncate()
            json.dump({'pid': os.getpid()}, handle)
            handle.flush()
            self._handle = handle
            return self
        except BaseException:
            handle.close()
            raise

    def __exit__(self, _kind, _value, _traceback):
        handle = self._handle
        if handle is not None:
            handle.seek(0)
            handle.truncate()
            handle.flush()
            handle.close()
            self._handle = None

