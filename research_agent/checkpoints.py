"""Durable workflow state and replay for completed chat requests."""

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any

from research_agent.diagnostics import credential_pattern, redact


class CheckpointError(RuntimeError):
    """A checkpoint operation could not be completed."""


class CheckpointLockError(CheckpointError):
    """A live process owns the run lease."""


class CheckpointMismatchError(CheckpointError):
    """Run inputs or the request sequence changed during resume."""


class CheckpointNotFoundError(CheckpointError):
    """The requested run does not exist."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed', 'budget_exceeded')),
    fingerprint TEXT NOT NULL,
    mode TEXT NOT NULL,
    category TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    workplace TEXT NOT NULL,
    last_session_id TEXT,
    request_json TEXT NOT NULL,
    usage_json TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    owner_pid INTEGER,
    owner_token TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stages (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    stage_order INTEGER NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    output_text TEXT NOT NULL,
    output_file TEXT NOT NULL,
    session_id TEXT,
    duration_seconds REAL NOT NULL,
    usage_json TEXT,
    artifacts_json TEXT NOT NULL,
    skills_json TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, stage)
);
CREATE TABLE IF NOT EXISTS requests (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    seq INTEGER NOT NULL,
    request_fingerprint TEXT NOT NULL,
    model TEXT NOT NULL,
    source TEXT NOT NULL,
    response_json TEXT NOT NULL,
    usage_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, scope, seq)
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _json_default(value: Any) -> Any:
    if callable(dump := getattr(value, "model_dump", None)):
        return dump(mode="json")
    if callable(dump := getattr(value, "dict", None)):
        return dump()
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, SimpleNamespace):
        return vars(value)
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f"Cannot serialize {type(value).__name__} to checkpoint JSON.")


def _json(value: Any) -> str:
    return json.dumps(
        value,
        default=_json_default,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def compute_run_fingerprint(payload: Mapping[str, Any]) -> str:
    """Hash canonical run inputs and workflow configuration."""
    return hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()


def compute_request_fingerprint(
    model: str,
    messages: Any,
    extra: Mapping[str, Any] | None = None,
) -> str:
    """Hash the model, ordered messages, and response-affecting parameters."""
    return compute_run_fingerprint(
        {"model": model, "messages": messages, "extra": extra or {}}
    )


def validate_run_id(run_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", run_id):
        raise ValueError("Run ID must be a simple name without path separators.")


def new_run_id(category: str, instance_id: str) -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{category}-{instance_id}-{timestamp}-{os.urandom(4).hex()}"


def checkpoint_options(env: Mapping[str, str]) -> dict[str, Any]:
    directory = env.get("CHECKPOINT_DIR", "").strip()
    run_id = env.get("CHECKPOINT_RUN_ID", "").strip() or None
    flag = env.get("RESUME_RUN", "").strip().lower()
    if not directory and not run_id and not flag:
        return {}
    if flag not in {"", "false", "no", "off", "0", "true", "yes", "on", "1"}:
        raise ValueError("RESUME_RUN must be true or false.")
    resume = flag in {"true", "yes", "on", "1"}
    if not directory:
        if run_id or resume:
            raise ValueError(
                "Set --checkpoint-dir or CHECKPOINT_DIR to use a run ID or resume."
            )
        return {}
    if run_id is not None:
        validate_run_id(run_id)
    if resume and not run_id:
        raise ValueError("Resuming requires --run-id or CHECKPOINT_RUN_ID.")
    path = Path(directory).expanduser().absolute()
    if path.exists() and not path.is_dir():
        raise ValueError("The checkpoint path must be a directory.")
    return {"checkpoint_dir": path, "run_id": run_id, "resume": resume}


def checkpoint_resume_overrides(
    saved: Mapping[str, Any],
    directory: Path,
    env: Mapping[str, str],
) -> dict[str, str]:
    """Restore the saved workflow settings while honoring current budget overrides."""
    request = saved["request"]
    overrides = {
        "CATEGORY": saved["category"],
        "INSTANCE_ID": saved["instance_id"],
        "AGENT_HARNESS": saved["harness"],
        "TASK_LEVEL": request["task_level"],
        "EXECUTION_MODE": request["execution_mode"],
        "CHECKPOINT_DIR": str(directory),
        "CHECKPOINT_RUN_ID": saved["run_id"],
        "RESUME_RUN": "true",
    }
    if saved["harness"] == "builtin":
        settings = request["builtin_settings"]
        for key in (
            "COMPLETION_MODEL",
            "CHEEP_MODEL",
            "LLM_PROVIDER",
            "SEARCH_PROVIDER",
            "WORKPLACE_NAME",
            "CONTAINER_NAME",
            "CACHE_PATH",
            "PORT",
            "MAX_ITER_TIMES",
        ):
            overrides[key] = str(settings[key])
    else:
        overrides.update(
            HARNESS_MODEL=request["harness_model"] or "",
            LLM_PROVIDER=request["harness_provider"] or "",
        )
    if saved["usage"] is not None:
        for field, setting in (
            ("max_tokens", "MAX_TOKENS_BUDGET"),
            ("max_cost_usd", "MAX_COST_USD"),
        ):
            if setting not in env:
                overrides[setting] = str(saved["usage"].get(field) or 0)
    return overrides


def atomic_write_text(path: Path, content: str) -> None:
    """Replace a UTF-8 file with a fully written copy in the same directory."""
    temporary = path.with_name(f".{path.name}.{os.urandom(8).hex()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _live_owner(row: sqlite3.Row) -> bool:
    if not row["owner_token"]:
        return False
    pid = row["owner_pid"]
    if not pid or pid < 1:
        return False
    if pid == os.getpid() or os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _decode_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        (key.removesuffix("_json") if key.endswith("_json") else key): (
            json.loads(value) if value is not None and key.endswith("_json") else value
        )
        for key, value in dict(row).items()
        if key != "owner_token"
    }


def _enable_wal(connection: sqlite3.Connection) -> None:
    # SQLite can return BUSY immediately when two connections try to switch modes.
    deadline = monotonic() + 5
    while True:
        try:
            if connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                return
            if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal":
                return
            raise CheckpointError("The checkpoint database requires SQLite WAL mode.")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            sleep(0.01)


class CheckpointStore:
    """Store checkpoints in a private SQLite database, with one writer per run."""

    DB_FILENAME = "checkpoints.sqlite3"

    def __init__(
        self,
        checkpoint_dir: str | Path,
        *,
        credentials: re.Pattern | None = None,
        create: bool = True,
    ) -> None:
        self.directory = Path(checkpoint_dir).expanduser().absolute()
        self.path = self.directory / self.DB_FILENAME
        self.credentials = credentials or credential_pattern(os.environ)
        if create:
            self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        for path in (
            self.path,
            self.path.with_suffix(".sqlite3-wal"),
            self.path.with_suffix(".sqlite3-shm"),
        ):
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise CheckpointError(
                    "Checkpoint database files must be regular files."
                )
        if not create and not self.path.is_file():
            raise CheckpointNotFoundError(
                "No checkpoint database exists in the selected directory."
            )
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        if create:
            flags |= os.O_CREAT
        descriptor = os.open(self.path, flags, 0o600)
        try:
            if os.name == "posix":
                os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        try:
            with closing(sqlite3.connect(self.path)) as connection:
                _enable_wal(connection)
                connection.executescript(_SCHEMA)
        except sqlite3.Error as error:
            raise CheckpointError(
                self._safe_text(f"Could not open the checkpoint database: {error}")
            ) from None

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            with closing(
                sqlite3.connect(self.path, isolation_level=None)
            ) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys=ON")
                if write:
                    connection.execute("PRAGMA synchronous=FULL")
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                with connection:
                    yield connection
        except sqlite3.Error as error:
            raise CheckpointError(
                self._safe_text(f"Checkpoint database operation failed: {error}")
            ) from None

    def _safe_text(self, value: str | None) -> str | None:
        return redact(value, self.credentials)

    def _safe_json(self, value: Any) -> str | None:
        if value is None:
            return None
        return _json(redact(json.loads(_json(value)), self.credentials, keys=True))

    @staticmethod
    def _run(connection: sqlite3.Connection, run_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise CheckpointNotFoundError(
                "The requested checkpoint run does not exist."
            )
        return row

    def _require_owner(
        self, connection: sqlite3.Connection, run_id: str, token: str
    ) -> None:
        row = self._run(connection, run_id)
        if not token or row["owner_token"] != token or row["owner_pid"] != os.getpid():
            raise CheckpointLockError("The checkpoint run lease is no longer held.")

    def acquire_run(
        self,
        run_id: str,
        fingerprint: str,
        *,
        request: Mapping[str, Any] | None = None,
        workplace: str | Path = "",
        resume: bool = False,
        allow_mismatch: bool = False,
    ) -> str:
        """Acquire a new or resumable run and return its lease token."""
        validate_run_id(run_id)
        if self._safe_text(run_id) != run_id:
            raise CheckpointError("Run ID contains a configured credential.")
        fingerprint = self._safe_text(fingerprint)
        token = os.urandom(16).hex()
        now = _now()
        with self._connection(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is not None and _live_owner(row):
                raise CheckpointLockError(
                    "The checkpoint run is owned by an active process."
                )
            if resume:
                if row is None:
                    raise CheckpointNotFoundError(
                        "The requested checkpoint run does not exist."
                    )
                if row["fingerprint"] != fingerprint and not allow_mismatch:
                    raise CheckpointMismatchError(
                        "Checkpoint inputs or configuration changed."
                    )
                connection.execute(
                    """UPDATE runs SET owner_pid = ?, owner_token = ?, updated_at = ?
                    WHERE run_id = ?""",
                    (os.getpid(), token, now, run_id),
                )
            else:
                if row is not None:
                    history = (
                        row["status"] != "running"
                        or row["usage_json"] is not None
                        or (
                            connection.execute(
                                """SELECT 1 FROM stages WHERE run_id = ?
                            UNION ALL SELECT 1 FROM requests WHERE run_id = ? LIMIT 1""",
                                (run_id, run_id),
                            ).fetchone()
                            is not None
                        )
                    )
                    if history:
                        raise CheckpointError(
                            "Run ID already has checkpoint history. Use --resume or a fresh --run-id."
                        )
                    connection.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
                request = request or {}
                connection.execute(
                    """INSERT INTO runs
                    (run_id, status, fingerprint, mode, category, instance_id, harness,
                     workplace, request_json, owner_pid, owner_token, created_at, updated_at)
                    VALUES (?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id,
                        fingerprint,
                        *(
                            self._safe_text(request.get(key, ""))
                            for key in ("mode", "category", "instance_id", "harness")
                        ),
                        self._safe_text(str(workplace)),
                        self._safe_json(request),
                        os.getpid(),
                        token,
                        now,
                        now,
                    ),
                )
        return token

    def release_run(self, run_id: str, owner_token: str) -> None:
        with self._connection(write=True) as connection:
            connection.execute(
                """UPDATE runs SET owner_pid = NULL, owner_token = NULL
                WHERE run_id = ? AND owner_pid = ? AND owner_token = ?""",
                (run_id, os.getpid(), owner_token),
            )

    @contextmanager
    def run_lease(
        self,
        run_id: str,
        fingerprint: str,
        **options: Any,
    ) -> Iterator[str]:
        token = self.acquire_run(run_id, fingerprint, **options)
        try:
            yield token
        finally:
            self.release_run(run_id, token)

    def save_progress(
        self,
        run_id: str,
        owner_token: str,
        *,
        status: str,
        usage: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        stage: Mapping[str, Any] | None = None,
        stage_order: int = 0,
    ) -> None:
        """Commit run status and an optional stage outcome together."""
        now = _now()
        with self._connection(write=True) as connection:
            self._require_owner(connection, run_id, owner_token)
            if stage is not None:
                connection.execute(
                    """INSERT INTO stages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id, stage) DO UPDATE SET
                      stage_order = excluded.stage_order, status = excluded.status,
                      exit_code = excluded.exit_code, output_text = excluded.output_text,
                      output_file = excluded.output_file, session_id = excluded.session_id,
                      duration_seconds = excluded.duration_seconds, usage_json = excluded.usage_json,
                      artifacts_json = excluded.artifacts_json, skills_json = excluded.skills_json,
                      metadata_json = excluded.metadata_json, updated_at = excluded.updated_at""",
                    (
                        run_id,
                        self._safe_text(stage["stage"]),
                        stage_order,
                        self._safe_text(stage["status"]),
                        stage["exit_code"],
                        self._safe_text(stage.get("output_text", "")),
                        self._safe_text(stage.get("output_file", "")),
                        self._safe_text(stage.get("session_id")),
                        stage.get("duration_seconds", 0.0),
                        self._safe_json(stage.get("usage")),
                        self._safe_json(stage.get("artifacts", [])),
                        self._safe_json(stage.get("skills_used", [])),
                        self._safe_json(stage.get("metadata", {})),
                        now,
                    ),
                )
                if stage["status"] == "completed" and stage["exit_code"] == 0:
                    connection.execute(
                        "UPDATE runs SET last_session_id = ? WHERE run_id = ?",
                        (self._safe_text(stage.get("session_id")), run_id),
                    )
            connection.execute(
                """UPDATE runs SET status = ?, usage_json = COALESCE(?, usage_json),
                   metadata_json = ?, updated_at = ? WHERE run_id = ?""",
                (
                    status,
                    self._safe_json(usage),
                    self._safe_json(metadata or {}),
                    now,
                    run_id,
                ),
            )

    def list_runs(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT run_id, status, mode, category, instance_id, harness, workplace,
                   usage_json, request_json, created_at, updated_at,
                   (SELECT count(*) FROM stages WHERE stages.run_id = runs.run_id) AS recorded_stages,
                   (SELECT count(*) FROM stages WHERE stages.run_id = runs.run_id
                    AND stages.status = 'completed' AND stages.exit_code = 0) AS completed_stages
                   FROM runs ORDER BY created_at DESC, run_id DESC"""
            ).fetchall()
        runs = [_decode_row(row) for row in rows]
        for run in runs:
            run["total_stages"] = len(run.pop("request").get("stages") or ())
        return runs

    def get_run(self, run_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            run = _decode_row(self._run(connection, run_id))
            run["stages"] = [
                _decode_row(row)
                for row in connection.execute(
                    "SELECT * FROM stages WHERE run_id = ? ORDER BY stage_order, stage",
                    (run_id,),
                )
            ]
            run["request_count"] = connection.execute(
                "SELECT count(*) FROM requests WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0]
        return run

    def delete_run(self, run_id: str) -> None:
        with self._connection(write=True) as connection:
            if _live_owner(self._run(connection, run_id)):
                raise CheckpointLockError(
                    "Cannot delete a checkpoint run owned by an active process."
                )
            connection.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))

    def clean_runs(self, *, completed_only: bool = True) -> list[str]:
        with self._connection(write=True) as connection:
            rows = connection.execute(
                "SELECT * FROM runs WHERE NOT ? OR status = 'completed' ORDER BY created_at, run_id",
                (completed_only,),
            )
            deleted = [row["run_id"] for row in rows if not _live_owner(row)]
            connection.executemany(
                "DELETE FROM runs WHERE run_id = ?", ((run_id,) for run_id in deleted)
            )
        return deleted


def _has_content(value: Any) -> bool:
    return (isinstance(value, str) and bool(value.strip())) or (
        isinstance(value, list) and bool(value)
    )


def _complete_choice(choice: Any) -> bool:
    if (
        not isinstance(choice, dict)
        or not isinstance(message := choice.get("message"), dict)
        or not message
    ):
        return False
    return bool(choice.get("finish_reason") or message.get("function_call")) or any(
        _has_content(message.get(key))
        for key in ("content", "refusal", "reasoning_content", "tool_calls")
    )


class RequestCheckpointJournal:
    """Replay a sequence of committed responses within each request scope."""

    def __init__(
        self,
        store: CheckpointStore,
        run_id: str,
        owner_token: str,
        *,
        stage: str = "",
    ) -> None:
        self.store = store
        self.run_id = run_id
        self.owner_token = owner_token
        self._prefix = f"{stage}/"
        self._positions: dict[str, int] = {}

    def fingerprint(self, params: Mapping[str, Any]) -> str:
        extra = {
            key: value
            for key, value in params.items()
            if key not in {"model", "messages", "api_key", "stream", "timeout"}
        }
        inputs = json.loads(_json([params["model"], params["messages"], extra]))
        model, messages, extra = redact(inputs, self.store.credentials, keys=True)
        return compute_request_fingerprint(model, messages, extra)

    def next_replay_entry(
        self,
        scope: str,
        request_fingerprint: str,
    ) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
        scope = self._prefix + self.store._safe_text(scope)
        seq = self._positions.get(scope, 0)
        with self.store._connection() as connection:
            row = connection.execute(
                """SELECT request_fingerprint, response_json, usage_json FROM requests
                   WHERE run_id = ? AND scope = ? AND seq = ?""",
                (self.run_id, scope, seq),
            ).fetchone()
        if row is None:
            return None
        if row["request_fingerprint"] != self.store._safe_text(request_fingerprint):
            raise CheckpointMismatchError(
                f"Checkpoint request {seq + 1} in {scope!r} changed. Check the prompt and model."
            )
        self._positions[scope] = seq + 1
        usage = row["usage_json"]
        return json.loads(row["response_json"]), json.loads(
            usage
        ) if usage is not None else None

    def next_replay(
        self, scope: str, request_fingerprint: str
    ) -> dict[str, Any] | None:
        entry = self.next_replay_entry(scope, request_fingerprint)
        return entry[0] if entry is not None else None

    def ensure_replayed(self) -> None:
        """Reject a successful attempt that skipped a previously committed request."""
        with self.store._connection() as connection:
            scopes = connection.execute(
                """SELECT scope, count(*) FROM requests WHERE run_id = ?
                   AND substr(scope, 1, ?) = ? GROUP BY scope""",
                (self.run_id, len(self._prefix), self._prefix),
            )
            if any(count != self._positions.get(scope, 0) for scope, count in scopes):
                raise CheckpointMismatchError(
                    "The workflow skipped previously checkpointed requests."
                )

    def record_completion(
        self,
        scope: str,
        request_fingerprint: str,
        response: Any,
        *,
        model: str = "",
        source: str = "llm",
        usage: Mapping[str, Any] | None = None,
        usage_snapshot: Mapping[str, Any] | None = None,
    ) -> None:
        """Commit a complete response and, when available, its cumulative budget snapshot."""
        payload = json.loads(_json(response))
        if not isinstance(payload, dict):
            raise ValueError("Expected a completed chat response.")
        choices = payload.get("choices")
        if not _has_content(payload.get("content")) and not (
            isinstance(choices, list)
            and choices
            and all(map(_complete_choice, choices))
        ):
            raise ValueError(
                "Expected a completed chat response with a message or content."
            )
        scope = self._prefix + self.store._safe_text(scope)
        seq = self._positions.get(scope, 0)
        now = _now()
        with self.store._connection(write=True) as connection:
            self.store._require_owner(connection, self.run_id, self.owner_token)
            cursor = connection.execute(
                """INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id, scope, seq) DO NOTHING""",
                (
                    self.run_id,
                    scope,
                    seq,
                    self.store._safe_text(request_fingerprint),
                    self.store._safe_text(model),
                    self.store._safe_text(source),
                    self.store._safe_json(payload),
                    self.store._safe_json(usage),
                    now,
                ),
            )
            if cursor.rowcount != 1:
                raise CheckpointMismatchError(
                    "This request was already committed. Replay it before continuing."
                )
            connection.execute(
                """UPDATE runs SET usage_json = COALESCE(?, usage_json), updated_at = ?
                   WHERE run_id = ?""",
                (self.store._safe_json(usage_snapshot), now, self.run_id),
            )
        self._positions[scope] = seq + 1


_ACTIVE_JOURNAL: ContextVar[RequestCheckpointJournal | None] = ContextVar(
    "active_request_journal",
    default=None,
)


def get_active_journal() -> RequestCheckpointJournal | None:
    return _ACTIVE_JOURNAL.get()


@contextmanager
def use_request_journal(
    journal: RequestCheckpointJournal,
) -> Iterator[RequestCheckpointJournal]:
    token = _ACTIVE_JOURNAL.set(journal)
    try:
        yield journal
    finally:
        _ACTIVE_JOURNAL.reset(token)
