"""Public transactional campaign contracts; stdlib only, no resource startup."""
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable


@dataclass(frozen=True)
class AttemptContext:
    run_id: str
    revision: str
    attempt_id: str
    case_id: str
    ordinal: int
    task: dict
    directory: Path
    phase: str
    resources: tuple[dict, ...]


@dataclass(frozen=True)
class ScoreEvidence:
    success: bool
    path: Path


@dataclass(frozen=True)
class CleanupEvidence:
    confirmed: bool
    path: Path | None = None


@dataclass(frozen=True)
class PreflightEvidence:
    path: Path
    deferred: tuple[str, ...] = ()
    cleanup_confirmed: bool = True


class PreflightFailure(Exception):
    def __init__(self, diagnostic, evidence: PreflightEvidence | None = None):
        super().__init__('Preflight prerequisites were not satisfied')
        self.diagnostic, self.evidence = diagnostic, evidence


@dataclass(frozen=True)
class ExecutionError:
    stage: str
    code: str
    category: str = "infrastructure"
    retryable: bool = False
    exception: str | None = None
    diagnostic: dict | None = None
    evidence_path: Path | None = None


@dataclass(frozen=True)
class AttemptObservation:
    score: ScoreEvidence | None = None
    cleanup: CleanupEvidence | None = None
    error: ExecutionError | None = None
    resources: tuple[dict, ...] = ()
    cleanup_errors: tuple[ExecutionError, ...] = ()


@runtime_checkable
class ExecutorAPI(Protocol):
    def identity(self) -> dict:
        """Return public frozen input/policy identity; no resource startup."""
        ...

    def cases(self) -> list[dict]:
        """Return the ordered allowed task identities; no resource startup."""
        ...

    def preflight(self, output: Path) -> PreflightEvidence | None:
        """Check prerequisites without episode resources; clean owned probes.

        output is a new private provider-evidence directory. Optional typed
        evidence reports deferred runtime checks and unconfirmed probe cleanup.
        """
        ...

    def execute(self, attempt: AttemptContext, *, lock_fd: int,
                started: Callable[[list[dict]], None]) -> AttemptObservation:
        """Launch once, inherit lock_fd, publish identity, wait and clean.

        Call started immediately after launch with full owned resource identity.
        On interruption, complete bounded cleanup before raising. Unconfirmed
        cleanup must remain unconfirmed even after supervisor escalation.
        """
        ...

    def reconcile(self, attempt: AttemptContext) -> AttemptObservation:
        """Observe existing identities only; never launch/replay old actions.

        Missing journals or unknown launch intervals cannot prove cleanup. Live
        resources must block the next attempt. Runtime-specific recovery/cleanup
        requires its own identity-checked, bounded implementation.
        """
        ...


@runtime_checkable
class CampaignAPI(Protocol):
    def plan(self) -> dict: ...
    def run(self, *, resume=False) -> dict: ...
