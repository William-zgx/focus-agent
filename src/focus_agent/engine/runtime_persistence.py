from __future__ import annotations

import inspect
import logging
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ..config import Settings
from ..core.repo_call import has_repo_method
from ..storage.postgres import PostgresConnectionProvider
from .local_persistence import (
    PersistentInMemorySaver,
    PersistentInMemoryStore,
    PersistentSQLiteSaver,
    _checkpoint_file_owner_matches,
    _checkpoint_signature_failure,
)
from .local_persistence_store import PersistentSQLiteStore
from .runtime_memory_setup import _setup_memory_repository_if_available

_FALSE_ENV_VALUES = {"0", "false", "no", "off"}
_SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
_LOGGER = logging.getLogger(__name__)

PostgresRunJournal: object | None = None
SQLiteRunJournal: object | None = None


def _resolved_setting(settings: Settings, key: str) -> str:
    return str(
        getattr(settings, "resolved_env", {}).get(key, "") or os.environ.get(key, "")
    ).strip()


def _local_checkpoint_backend(settings: Settings) -> str:
    return (_resolved_setting(settings, "FOCUS_AGENT_CHECKPOINT_BACKEND") or "sqlite").lower()


def _legacy_pickle_paths(checkpoint_path: Path, store_path: Path) -> tuple[Path, ...]:
    return tuple(
        path
        for path in (checkpoint_path, store_path)
        if path.suffix.lower() not in _SQLITE_SUFFIXES and path.exists()
    )


def _require_verified_legacy_pickles(paths: tuple[Path, ...], hmac_key: str) -> None:
    for path in paths:
        if not _checkpoint_file_owner_matches(path):
            raise ValueError(
                "Cannot safely use legacy pickle persistence with an owner mismatch: "
                f"{path}. Set FOCUS_AGENT_CHECKPOINT_BACKEND=sqlite to start "
                "with new local persistence after preserving the legacy files."
            )
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ValueError(
                "Cannot safely use legacy pickle persistence at "
                f"{path}. Set FOCUS_AGENT_CHECKPOINT_BACKEND=sqlite to start "
                "with new local persistence after preserving the legacy files."
            ) from exc
        failure = _checkpoint_signature_failure(path, data, hmac_key=hmac_key)
        if failure is not None:
            raise ValueError(
                f"Cannot safely use legacy pickle persistence {failure}: "
                f"{path}. Set FOCUS_AGENT_CHECKPOINT_BACKEND=sqlite "
                "to start with new local persistence after preserving the legacy files."
            )


def _use_verified_legacy_pickle_backend(
    settings: Settings,
    checkpoint_path: Path,
    store_path: Path,
) -> bool:
    paths = _legacy_pickle_paths(checkpoint_path, store_path)
    if not paths:
        return False

    hmac_key = _resolved_setting(settings, "FOCUS_AGENT_CHECKPOINT_HMAC_KEY")
    if not hmac_key:
        raise ValueError(
            "Cannot safely use legacy pickle persistence without "
            "FOCUS_AGENT_CHECKPOINT_HMAC_KEY. Set FOCUS_AGENT_CHECKPOINT_BACKEND=sqlite "
            "to start with new local persistence after preserving the legacy files."
        )
    _require_verified_legacy_pickles(paths, hmac_key)
    _LOGGER.warning(
        "Using signed legacy pickle persistence at %s because "
        "FOCUS_AGENT_CHECKPOINT_BACKEND is unset. Set "
        "FOCUS_AGENT_CHECKPOINT_BACKEND=pickle to keep using it explicitly, "
        "or migrate the data to SQLite before selecting sqlite.",
        ", ".join(str(path) for path in paths),
    )
    return True


def _pickle_persistence_options(settings: Settings) -> dict[str, object]:
    verify_value = _resolved_setting(settings, "FOCUS_AGENT_CHECKPOINT_VERIFY_SIGNATURE")
    verify_signature = not verify_value or verify_value.lower() not in _FALSE_ENV_VALUES
    hmac_key = _resolved_setting(settings, "FOCUS_AGENT_CHECKPOINT_HMAC_KEY")
    if verify_signature and not hmac_key:
        raise ValueError(
            "FOCUS_AGENT_CHECKPOINT_HMAC_KEY is required when "
            "FOCUS_AGENT_CHECKPOINT_BACKEND=pickle and signature verification is enabled."
        )
    return {
        "hmac_key": hmac_key or None,
        "verify_signature": verify_signature,
    }


def _sqlite_path(path: Path) -> Path:
    if path.suffix.lower() in _SQLITE_SUFFIXES:
        return path
    return path.with_suffix(".sqlite3")


@contextmanager
def _langgraph_postgres_pool(*, settings: Settings, name: str) -> Iterator[object]:
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    assert settings.database_uri is not None
    min_size = max(0, int(getattr(settings, "postgres_pool_min_size", 2) or 2))
    max_size = max(1, int(getattr(settings, "db_pool_max", 20) or 20))
    if min_size > max_size:
        min_size = max_size
    with ConnectionPool(
        settings.database_uri,
        min_size=min_size,
        max_size=max_size,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
        },
        name=name,
        open=True,
    ) as pool:
        yield pool


def _setup_component_if_available(component: object) -> None:
    if has_repo_method(component, "setup"):
        component.setup()


def _trajectory_enabled(settings: Settings) -> bool:
    if settings.trajectory_enabled is None:
        return bool(settings.database_uri)
    return bool(settings.trajectory_enabled and settings.database_uri)


def _postgres_run_journal_cls() -> object:
    if PostgresRunJournal is not None:
        return PostgresRunJournal
    from ..harness.observability.postgres_run_journal import (
        PostgresRunJournal as PostgresRunJournalClass,
    )

    return PostgresRunJournalClass


def _sqlite_run_journal_cls() -> object:
    if SQLiteRunJournal is not None:
        return SQLiteRunJournal
    from ..harness.observability.sqlite_run_journal import (
        SQLiteRunJournal as SQLiteRunJournalClass,
    )

    return SQLiteRunJournalClass


def _create_postgres_primary_persistence(
    *,
    settings: Settings,
    exit_stack: ExitStack,
    memory_embedding_setup: object,
    postgres_connection_provider: PostgresConnectionProvider | None,
) -> tuple[object, object, object, object, object | None, object, object | None, object, object]:
    from langgraph.checkpoint.postgres import PostgresSaver
    from langgraph.store.postgres import PostgresStore

    from ..repositories.artifact_metadata_repository import ArtifactMetadataRepository
    from ..repositories.postgres_branch_repository import PostgresBranchRepository
    from ..repositories.postgres_memory_repository import PostgresMemoryRepository
    from ..repositories.postgres_productivity_repository import PostgresProductivityRepository
    from ..repositories.postgres_user_repository import PostgresUserRepository

    assert settings.database_uri is not None

    if bool(getattr(settings, "db_pool_enabled", True)) and bool(
        getattr(settings, "postgres_pool_enabled", True)
    ):
        checkpointer_pool = exit_stack.enter_context(
            _langgraph_postgres_pool(settings=settings, name="focus-agent-checkpointer")
        )
        store_pool = exit_stack.enter_context(
            _langgraph_postgres_pool(settings=settings, name="focus-agent-store")
        )
        checkpointer = PostgresSaver(checkpointer_pool)
        store = PostgresStore(store_pool)
    else:
        checkpointer = exit_stack.enter_context(
            PostgresSaver.from_conn_string(settings.database_uri)
        )
        store = exit_stack.enter_context(PostgresStore.from_conn_string(settings.database_uri))
    checkpointer.setup()
    store.setup()

    repo = _create_repository_with_provider(
        PostgresBranchRepository,
        settings.database_uri,
        connection_provider=postgres_connection_provider,
    )
    _setup_component_if_available(repo)
    user_repository = _create_repository_with_provider(
        PostgresUserRepository,
        settings.database_uri,
        connection_provider=postgres_connection_provider,
    )
    _setup_component_if_available(user_repository)

    artifact_metadata_repository = _create_repository_with_provider(
        ArtifactMetadataRepository,
        settings.database_uri,
        connection_provider=postgres_connection_provider,
    )
    _setup_component_if_available(artifact_metadata_repository)

    memory_repository = _create_repository_with_provider(
        PostgresMemoryRepository,
        settings.database_uri,
        connection_provider=postgres_connection_provider,
    )
    _setup_memory_repository_if_available(
        memory_repository,
        settings=settings,
        memory_embedding_setup=memory_embedding_setup,
    )

    productivity_repository = _create_repository_with_provider(
        PostgresProductivityRepository,
        settings.database_uri,
        connection_provider=postgres_connection_provider,
    )
    _setup_component_if_available(productivity_repository)

    trajectory_recorder = None
    if _trajectory_enabled(settings):
        from ..repositories.postgres_trajectory_repository import PostgresTrajectoryRepository

        candidate = _create_repository_with_provider(
            PostgresTrajectoryRepository,
            settings.database_uri,
            connection_provider=postgres_connection_provider,
        )
        try:
            _setup_component_if_available(candidate)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("failed to initialize Postgres trajectory persistence", exc_info=True)
        else:
            trajectory_recorder = candidate

    run_journal = _create_repository_with_provider(
        _postgres_run_journal_cls(),
        settings.database_uri,
        connection_provider=postgres_connection_provider,
    )
    _setup_component_if_available(run_journal)

    return (
        checkpointer,
        store,
        repo,
        user_repository,
        memory_repository,
        productivity_repository,
        trajectory_recorder,
        artifact_metadata_repository,
        run_journal,
    )


def _create_governance_repository(
    settings: Settings,
    *,
    connection_provider: PostgresConnectionProvider | None = None,
) -> object:
    if settings.database_uri:
        from ..repositories.postgres_governance_repository import PostgresGovernanceRepository

        return _create_repository_with_provider(
            PostgresGovernanceRepository,
            settings.database_uri,
            connection_provider=connection_provider,
        )
    from ..repositories.governance_repository import InMemoryGovernanceRepository

    return InMemoryGovernanceRepository()


def _create_repository_with_provider(
    repository_cls: object,
    database_uri: str,
    *,
    connection_provider: PostgresConnectionProvider | None,
) -> object:
    kwargs: dict[str, object] = {}
    if connection_provider is not None:
        signature = inspect.signature(repository_cls)
        if "connection_provider" in signature.parameters:
            kwargs["connection_provider"] = connection_provider
    return repository_cls(database_uri, **kwargs)  # type: ignore[operator]


def _create_local_app_state_repositories(settings: Settings) -> tuple[object, object, object]:
    from ..repositories.sqlite_branch_repository import SQLiteBranchRepository
    from ..repositories.sqlite_productivity_repository import SQLiteProductivityRepository
    from ..repositories.sqlite_user_repository import SQLiteUserRepository

    database_path = str(Path(settings.branch_db_path).expanduser())
    return (
        SQLiteBranchRepository(database_path),
        SQLiteUserRepository(database_path),
        SQLiteProductivityRepository(database_path),
    )


def _create_local_fallback_persistence(
    settings: Settings,
) -> tuple[
    object, object, object, object, object | None, object, object | None, object | None, object
]:
    persistence_dir = Path(settings.branch_db_path).expanduser().parent
    backend = _local_checkpoint_backend(settings)
    checkpoint_path = (
        Path(settings.local_checkpoint_path).expanduser()
        if settings.local_checkpoint_path
        else persistence_dir / "langgraph-checkpoints.pkl"
    )
    configured_store_path = (
        Path(settings.local_store_path).expanduser()
        if settings.local_store_path
        else persistence_dir / "langgraph-store.pkl"
    )
    using_legacy_pickle = (
        backend == "sqlite"
        and not _resolved_setting(settings, "FOCUS_AGENT_CHECKPOINT_BACKEND")
        and _use_verified_legacy_pickle_backend(
            settings,
            checkpoint_path,
            configured_store_path,
        )
    )
    if using_legacy_pickle:
        backend = "pickle"
    pickle_options = _pickle_persistence_options(settings) if backend == "pickle" else None
    if using_legacy_pickle:
        assert pickle_options is not None
        pickle_options["verify_signature"] = True
    checkpointer = _create_local_checkpointer(
        settings,
        persistence_dir,
        checkpoint_path,
        backend=backend,
        pickle_options=pickle_options,
    )
    if backend == "pickle":
        store = PersistentInMemoryStore(
            configured_store_path,
            **(pickle_options or {}),
        )
    elif backend == "sqlite":
        store = PersistentSQLiteStore(_sqlite_path(configured_store_path))
    else:
        raise ValueError(
            f"FOCUS_AGENT_CHECKPOINT_BACKEND must be one of: pickle, sqlite (got {backend!r})."
        )
    repo, user_repository, productivity_repository = _create_local_app_state_repositories(settings)
    run_journal = _sqlite_run_journal_cls()(persistence_dir / "harness_runs.sqlite3")
    _setup_component_if_available(run_journal)
    return (
        checkpointer,
        store,
        repo,
        user_repository,
        None,
        productivity_repository,
        None,
        None,
        run_journal,
    )


def _create_local_checkpointer(
    settings: Settings,
    persistence_dir: Path,
    checkpoint_path: Path,
    *,
    backend: str | None = None,
    pickle_options: dict[str, object] | None = None,
) -> object:
    backend = backend or _local_checkpoint_backend(settings)
    if backend == "pickle":
        options = (
            pickle_options if pickle_options is not None else _pickle_persistence_options(settings)
        )
        return PersistentInMemorySaver(checkpoint_path, **options)
    if backend == "sqlite":
        if settings.local_checkpoint_path:
            sqlite_path = _sqlite_path(Path(settings.local_checkpoint_path).expanduser())
        else:
            sqlite_path = persistence_dir / "langgraph-checkpoints.sqlite3"
        return PersistentSQLiteSaver(sqlite_path)
    raise ValueError(
        f"FOCUS_AGENT_CHECKPOINT_BACKEND must be one of: pickle, sqlite (got {backend!r})."
    )
