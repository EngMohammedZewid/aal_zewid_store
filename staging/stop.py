"""Stop a staging API or frontend process recorded by the staging runner."""

import os
import signal
from pathlib import Path


def stop_pidfile(path):
    pid_path = Path(path)
    if not pid_path.exists():
        return False
    pid = int(pid_path.read_text(encoding="utf-8").strip())
    os.kill(pid, signal.SIGTERM)
    pid_path.unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m staging.stop PIDFILE")
    stop_pidfile(sys.argv[1])
