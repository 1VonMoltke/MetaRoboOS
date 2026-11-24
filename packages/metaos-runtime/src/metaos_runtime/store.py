"""Persistent command identities and monotonic fencing epochs; no automatic replay."""

import copy
from collections import deque
import json
import sqlite3
import time
from pathlib import Path
from threading import Event, RLock, Thread

from metaos_contracts import TERMINAL
from .metrics import Timings


class Store:
    def __init__(self, workspace):
        self.root = Path(workspace)
        self.lock = RLock()
        self.journal_lock = RLock()
        self.metrics = Timings(("command.commit", "command.lock_wait", "journal.append", "journal.lock_wait"))
        self.db = sqlite3.connect(self.root / "state.sqlite3", check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS epochs (resource TEXT PRIMARY KEY, epoch INTEGER NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, owner TEXT NOT NULL, digest TEXT NOT NULL, record TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS faults (resource TEXT PRIMARY KEY, reason TEXT NOT NULL)")
        # P0 does not recover a physical execution after gateway loss.
        for command_id, raw in self.db.execute("SELECT id,record FROM commands").fetchall():
            record = json.loads(raw)
            if record["status"] not in {"succeeded", "failed", "cancelled", "outcome_unknown"}:
                record.update(status="outcome_unknown", reason="gateway_restarted_requires_reconciliation")
                self.db.execute("UPDATE commands SET record=? WHERE id=?", (json.dumps(record), command_id))
                self.db.execute("INSERT OR REPLACE INTO faults VALUES (?,?)", (record["resource_id"], record["reason"]))
        self.db.commit()
        self.snapshot_lock = RLock()
        self._commands = {name: (owner, digest, json.loads(raw)) for name, owner, digest, raw in
                          self.db.execute("SELECT id,owner,digest,record FROM commands ORDER BY rowid")}
        self._pending_progress = {}
        self._telemetry = deque(maxlen=256)
        self._telemetry_dropped = 0
        self._progress_stop = Event()
        self._progress_writer = Thread(target=self._flush_progress, name="metaos-progress-writer", daemon=True)
        self._progress_writer.start()

    def epoch(self, resource):
        with self.lock, self.db:
            row = self.db.execute("SELECT epoch FROM epochs WHERE resource=?", (resource,)).fetchone()
            value = row[0] + 1 if row else 1
            self.db.execute("INSERT OR REPLACE INTO epochs VALUES (?,?)", (resource, value))
            return value

    def lookup(self, command_id):
        with self.snapshot_lock:
            row = self._commands.get(command_id)
        return copy.deepcopy(row)

    def save(self, record, digest):
        record = copy.deepcopy(record)
        with self.metrics.wait_lock("command.lock_wait", self.lock):
            with self.metrics.measure("command.commit"), self.db:
                self.db.execute("INSERT OR REPLACE INTO commands VALUES (?,?,?,?)",
                    (record["command_id"], record["owner"], digest, json.dumps(record, allow_nan=False)))
            with self.snapshot_lock:
                self._commands[record["command_id"]] = (record["owner"], digest, record)
                self._pending_progress.pop(record["command_id"], None)

    def progress(self, record, digest):
        # Only telemetry may be volatile/coalesced. Acceptance, state changes,
        # terminal outcomes, epochs and faults still use synchronous transactions.
        record = copy.deepcopy(record)
        with self.snapshot_lock:
            previous = self._commands.get(record["command_id"])
            if previous is None or previous[1] != digest or previous[2]["status"] in TERMINAL:
                raise RuntimeError("Progress must belong to an existing nonterminal command")
            self._commands[record["command_id"]] = (record["owner"], digest, record)
            self._pending_progress[record["command_id"]] = record

    def telemetry(self, kind, **values):
        """Best-effort observations; bounded and never part of authority.

        Command acceptance/terminal state, epochs and faults remain synchronous
        SQLite commits. A journal stall cannot hold their database lock.
        """
        item = {"event": kind, "recorded_at_ns": time.monotonic_ns(), **copy.deepcopy(values)}
        with self.snapshot_lock:
            if len(self._telemetry) == self._telemetry.maxlen:
                self._telemetry_dropped += 1
            self._telemetry.append(item)

    def telemetry_status(self):
        with self.snapshot_lock:
            return {"pending_events": len(self._telemetry), "event_limit": self._telemetry.maxlen,
                "dropped_events": self._telemetry_dropped, "pending_progress": len(self._pending_progress)}

    def _flush_progress(self):
        # At most one pending snapshot per command; slow telemetry I/O cannot
        # grow an unbounded queue or hold a resource/lease or read-side lock.
        while True:
            stopping = self._progress_stop.wait(.5)
            with self.snapshot_lock:
                pending, self._pending_progress = self._pending_progress, {}
                events, self._telemetry = self._telemetry, deque(maxlen=256)
            for name, record in pending.items():
                try:
                    with self.snapshot_lock:
                        current = self._commands.get(name)
                        if current is None or current[2]["status"] in TERMINAL:
                            continue
                    self.event("command_update", **record)
                except Exception as exc:
                    print(json.dumps({"event": "progress_persistence_error", "error_type": type(exc).__name__,
                                      "at_ns": time.monotonic_ns()}), flush=True)
            for item in events:
                try:
                    self.event(item["event"], **{k: v for k, v in item.items() if k != "event"})
                except Exception:
                    with self.snapshot_lock:
                        self._telemetry_dropped += 1
            if stopping:
                return

    def event(self, kind, **values):
        with self.metrics.wait_lock("journal.lock_wait", self.journal_lock), self.metrics.measure("journal.append"):
            with (self.root / "events.jsonl").open("a") as stream:
                stream.write(json.dumps({"event": kind, "recorded_at_ns": time.monotonic_ns(), **values}, allow_nan=False) + "\n")

    def records(self, owner=None):
        with self.snapshot_lock:
            rows = [row[2] for row in self._commands.values() if owner is None or row[0] == owner]
        return copy.deepcopy(rows)

    def faults(self):
        with self.lock:
            return dict(self.db.execute("SELECT resource,reason FROM faults").fetchall())

    def fault(self, resource, reason=None):
        with self.lock, self.db:
            if reason is None:
                self.db.execute("DELETE FROM faults WHERE resource=?", (resource,))
            else:
                self.db.execute("INSERT OR REPLACE INTO faults VALUES (?,?)", (resource, reason))

    def close(self):
        self._progress_stop.set()
        self._progress_writer.join(5)
        if self._progress_writer.is_alive():
            raise RuntimeError("Telemetry writer did not close")
        with self.lock:
            self.db.close()
