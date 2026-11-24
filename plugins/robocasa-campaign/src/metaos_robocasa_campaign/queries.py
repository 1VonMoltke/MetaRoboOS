"""Owned, bounded read-only tool queries; never retain argv or raw output."""
import os
from pathlib import Path
import selectors
import signal
import subprocess
import time

from metaos_runtime.process import alive, atomic_json, process_identity
from metaos_harness.preflight import inherited_lock


class QueryFailure(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Queries:
    def __init__(self, root):
        self.root, self.rows, self.clean = Path(root), [], True

    def save(self):
        atomic_json(self.root / 'queries.json', {'api': 'metaos.preflight-queries/v1',
            'queries': self.rows, 'cleanup_confirmed': self.clean})

    @staticmethod
    def members(pid):
        result = []
        for path in Path('/proc').iterdir():
            if not path.name.isdigit():
                continue
            try:
                fields = (path / 'stat').read_text().rsplit(')', 1)[1].split()
                if fields[0] != 'Z' and int(fields[3]) == pid:
                    identity = process_identity(int(path.name))
                    if identity:
                        result.append(identity)
            except (OSError, ValueError):
                continue
        return result

    def run(self, operation, argv, env, timeout, *, allow_failure=False):
        row = {'operation': operation, 'state': 'spawning', 'identity': None,
            'pid': None, 'children': [], 'forced': False, 'cleanup_confirmed': False}
        self.rows.append(row)
        self.save()
        try:
            child = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=inherited_lock())
        except OSError:
            row.update(state='not_launched', cleanup_confirmed=True)
            self.save()
            raise QueryFailure('query_spawn_failed') from None
        started = time.monotonic()
        end, output = started + timeout, bytearray()
        selector = None
        primary = None
        try:
            row.update(state='launched', pid=child.pid, identity=process_identity(child.pid))
            self.save()
            selector = selectors.DefaultSelector()
            selector.register(child.stdout, selectors.EVENT_READ)
            while selector.get_map():
                if alive(row['identity']):
                    for identity in self.members(child.pid):
                        if identity != row['identity'] and identity not in row['children']:
                            row['children'].append(identity)
                            self.save()
                if time.monotonic() >= end:
                    raise QueryFailure('query_timeout')
                for key, _ in selector.select(min(.05, max(0., end - time.monotonic()))):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        break
                    output.extend(chunk)
                    if len(output) > 65536:
                        raise QueryFailure('query_output_limit')
            try:
                child.wait(max(.001, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise QueryFailure('query_timeout') from None
            if child.returncode and not allow_failure:
                raise QueryFailure('query_exit_nonzero')
            return bytes(output)
        except BaseException as exc:
            primary = exc
            raise
        finally:
            if selector is not None:
                selector.close()
            # Only identities observed under the live owned session leader can
            # be signalled. Late unknown descendants remain unconfirmed.
            known = [i for i in [row['identity'], *row['children']] if i]
            if alive(row['identity']):
                for identity in self.members(child.pid):
                    if identity not in known:
                        known.append(identity)
                        row['children'].append(identity)
            try:
                self.save()
            except OSError:
                self.clean = False
            for identity in known:
                if alive(identity):
                    try:
                        os.kill(identity['pid'], signal.SIGTERM)
                    except ProcessLookupError:
                        pass
            if row['identity'] is None and child.poll() is None:
                # Popen still owns an unreaped child even if /proc identity
                # registration failed. It cannot yet be a recycled PID.
                child.terminate()
            deadline = time.monotonic() + 1.
            while any(alive(i) for i in known) and time.monotonic() < deadline:
                time.sleep(.01)
            for identity in known:
                if alive(identity):
                    row['forced'] = True
                    try:
                        os.kill(identity['pid'], signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            try:
                child.wait(.5)
            except subprocess.TimeoutExpired:
                pass
            child.stdout.close()
            remaining = self.members(child.pid)
            row.update(state='closed', exit_code=child.poll(), elapsed_s=time.monotonic() - started,
                remaining=remaining, cleanup_confirmed=child.poll() is not None and not row['forced']
                    and not remaining and all(not alive(i) for i in known))
            self.clean = self.clean and row['cleanup_confirmed']
            try:
                self.save()
            except OSError:
                self.clean = False
                if primary is None:
                    raise QueryFailure('query_journal_failed') from None
            if not row['cleanup_confirmed'] and primary is None:
                raise QueryFailure('query_cleanup_unconfirmed')
