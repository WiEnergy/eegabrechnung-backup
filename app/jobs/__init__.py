import re
import threading

# Es läuft immer nur ein Job gleichzeitig (Backup, Replikation, Restore).
JOB_LOCK = threading.Lock()


def slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9äöüÄÖÜß_-]+", "-", name).strip("-")
    return s[:60] or "eeg"
