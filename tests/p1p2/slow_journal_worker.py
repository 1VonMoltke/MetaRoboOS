"""Test-only independent Worker; inject journal I/O, never installed as a plugin."""
from pathlib import Path
import sys
import time

from metaos_runtime.store import Store
from metaos_runtime.worker import main

directory = Path(sys.argv[sys.argv.index("--directory") + 1])
original = Store.event


def event(self, kind, **values):
    if (directory / "block-journal").exists():
        with self.journal_lock:
            (directory / "journal-blocked").touch()
            deadline = time.monotonic() + 45.
            while not (directory / "release-journal").exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("Test must release its injected journal stall")
                time.sleep(.02)
            return original(self, kind, **values)
    return original(self, kind, **values)


Store.event = event
raise SystemExit(main())
