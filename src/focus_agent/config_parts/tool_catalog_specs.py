from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any, TypeVar

from ..core.coercion import optional_str
from .catalog_config_types import (
    ApplyPatchToolConfig,
    ArtifactListToolConfig,
    ArtifactReadToolConfig,
    ArtifactSearchToolConfig,
    ArtifactUpdateToolConfig,
    AskUserQuestionToolConfig,
    CodebaseStatsToolConfig,
    ConversationSummaryToolConfig,
    CurrentUtcTimeToolConfig,
    GitDiffToolConfig,
    GitLogToolConfig,
    GitStatusToolConfig,
    ListFilesToolConfig,
    MemoryForgetToolConfig,
    MemorySaveToolConfig,
    MemorySearchToolConfig,
    ProductivityToolConfig,
    ReadFileToolConfig,
    RunWorkspaceCommandToolConfig,
    SearchCodeToolConfig,
    SkillInstallToolConfig,
    SkillsListToolConfig,
    SkillSourcesToolConfig,
    SkillsRefreshIndexToolConfig,
    SkillsSearchToolConfig,
    SkillViewToolConfig,
    WebFetchToolConfig,
    WebSearchConfig,
    WorkspaceSearchToolConfig,
    WorkspaceTreeToolConfig,
    WriteTextArtifactToolConfig,
)
from .common import _split_csv
from .env import parse_bool

_ToolConfigT = TypeVar("_ToolConfigT")

_TOOL_METADATA_OVERLAY_KEYS = frozenset(
    {
        "allowed_roles",
        "cache_scope",
        "cacheable",
        "defer_loading",
        "fallback_group",
        "intent_policies",
        "intent_tags",
        "max_observation_chars",
        "parallel_safe",
        "requires_approval",
        "requires_network",
        "requires_workspace_write",
        "risk_level",
        "side_effect",
        "side_effect_kind",
        "timeout_seconds",
        "toolset",
    }
)
_TOOL_CATALOG_RESERVED_KEYS = frozenset({"providers", "mcp_servers", "permissions", "hooks"})


def _split_listish(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return _split_csv(value)
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return ()


def _copy_toml_value(value: object) -> object:
    if isinstance(value, dict):
        return {str(key): _copy_toml_value(nested) for key, nested in value.items()}
    if isinstance(value, list):
        return [_copy_toml_value(item) for item in value]
    return value


def _copy_toml_mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    return {str(key): _copy_toml_value(nested) for key, nested in value.items()}


def _tool_enabled(raw: object, default: bool = True) -> bool:
    coerced = parse_bool(raw)
    return default if coerced is None else coerced


def _load_basic_tool_config(
    raw_section: object,
    defaults: _ToolConfigT,
    *,
    int_fields: tuple[str, ...] = (),
    optional_string_fields: tuple[str, ...] = (),
    tuple_fields: tuple[str, ...] = (),
) -> _ToolConfigT:
    if not isinstance(raw_section, dict):
        return defaults

    values: dict[str, object] = {}
    for field_name in defaults.__dataclass_fields__:
        default_value = getattr(defaults, field_name)
        raw_value = raw_section.get(field_name)
        if field_name == "enabled":
            values[field_name] = _tool_enabled(raw_value, default_value)
        elif field_name in {"label", "description"} or field_name in optional_string_fields:
            values[field_name] = optional_str(raw_value) or default_value
        elif field_name in int_fields:
            values[field_name] = int(raw_section.get(field_name, default_value))
        elif field_name in tuple_fields:
            values[field_name] = _split_listish(raw_value) or default_value
        else:
            values[field_name] = default_value

    return type(defaults)(**values)


@dataclass(frozen=True, slots=True)
class ToolCatalogSectionSpec:
    defaults_factory: Callable[[], Any]
    int_fields: tuple[str, ...] = ()
    optional_string_fields: tuple[str, ...] = ()
    tuple_fields: tuple[str, ...] = ()


_PRODUCTIVITY_TOOL_FACTORIES: dict[str, Callable[[], ProductivityToolConfig]] = {
    "notes_create": partial(
        ProductivityToolConfig,
        label="Create Note",
        description="Create a personal note owned by the current user.",
    ),
    "notes_search": partial(
        ProductivityToolConfig,
        label="Search Notes",
        description="Search personal notes owned by the current user.",
    ),
    "notes_update": partial(
        ProductivityToolConfig,
        label="Update Note",
        description="Update a personal note owned by the current user.",
    ),
    "tasks_create": partial(
        ProductivityToolConfig,
        label="Create Task",
        description="Create a personal task owned by the current user.",
    ),
    "tasks_list": partial(
        ProductivityToolConfig,
        label="List Tasks",
        description="List personal tasks owned by the current user.",
    ),
    "tasks_update": partial(
        ProductivityToolConfig,
        label="Update Task",
        description="Update a personal task owned by the current user.",
    ),
    "productivity_capture": partial(
        ProductivityToolConfig,
        label="Capture Productivity Item",
        description="Capture a chat or review payload as an explicit note or task.",
    ),
}

_TOOL_CATALOG_SPECS: dict[str, ToolCatalogSectionSpec] = {
    "current_utc_time": ToolCatalogSectionSpec(CurrentUtcTimeToolConfig),
    "write_text_artifact": ToolCatalogSectionSpec(WriteTextArtifactToolConfig),
    "artifact_list": ToolCatalogSectionSpec(
        ArtifactListToolConfig,
        int_fields=("default_max_results", "max_results_cap"),
    ),
    "artifact_read": ToolCatalogSectionSpec(
        ArtifactReadToolConfig,
        int_fields=("max_chars",),
    ),
    "artifact_update": ToolCatalogSectionSpec(ArtifactUpdateToolConfig),
    "artifact_search": ToolCatalogSectionSpec(
        ArtifactSearchToolConfig,
        int_fields=("default_limit", "max_limit"),
    ),
    "list_files": ToolCatalogSectionSpec(
        ListFilesToolConfig,
        int_fields=("default_max_results", "max_results_cap"),
    ),
    "workspace_tree": ToolCatalogSectionSpec(
        WorkspaceTreeToolConfig,
        int_fields=(
            "default_max_depth",
            "max_depth_cap",
            "default_max_entries",
            "max_entries_cap",
        ),
    ),
    "read_file": ToolCatalogSectionSpec(
        ReadFileToolConfig,
        int_fields=("default_end_line", "max_lines", "max_chars"),
    ),
    "search_code": ToolCatalogSectionSpec(
        SearchCodeToolConfig,
        int_fields=("default_max_results", "max_results_cap"),
    ),
    "workspace_search": ToolCatalogSectionSpec(
        WorkspaceSearchToolConfig,
        int_fields=("default_limit", "max_limit"),
    ),
    "codebase_stats": ToolCatalogSectionSpec(
        CodebaseStatsToolConfig,
        int_fields=("default_max_files", "max_files_cap"),
    ),
    "apply_patch": ToolCatalogSectionSpec(
        ApplyPatchToolConfig,
        int_fields=("max_patch_bytes",),
    ),
    "run_workspace_command": ToolCatalogSectionSpec(
        RunWorkspaceCommandToolConfig,
        int_fields=("default_timeout_seconds", "max_timeout_seconds", "max_output_chars"),
        tuple_fields=("allowed_commands",),
    ),
    "git_status": ToolCatalogSectionSpec(GitStatusToolConfig),
    "git_diff": ToolCatalogSectionSpec(
        GitDiffToolConfig,
        int_fields=("default_context_lines", "max_context_lines", "max_diff_chars"),
    ),
    "git_log": ToolCatalogSectionSpec(
        GitLogToolConfig,
        int_fields=("default_limit", "max_limit"),
    ),
    "web_fetch": ToolCatalogSectionSpec(
        WebFetchToolConfig,
        int_fields=("default_max_chars", "max_chars_cap"),
        tuple_fields=("blocked_domains", "allowed_domains"),
    ),
    "memory_save": ToolCatalogSectionSpec(MemorySaveToolConfig),
    "memory_search": ToolCatalogSectionSpec(
        MemorySearchToolConfig,
        int_fields=("default_limit", "max_limit"),
    ),
    "memory_forget": ToolCatalogSectionSpec(MemoryForgetToolConfig),
    "conversation_summary": ToolCatalogSectionSpec(
        ConversationSummaryToolConfig,
        int_fields=("default_recent_messages", "max_recent_messages"),
    ),
    "ask_user_question": ToolCatalogSectionSpec(AskUserQuestionToolConfig),
    "skills_list": ToolCatalogSectionSpec(SkillsListToolConfig),
    "skill_view": ToolCatalogSectionSpec(SkillViewToolConfig),
    "skill_sources": ToolCatalogSectionSpec(SkillSourcesToolConfig),
    "skills_search": ToolCatalogSectionSpec(
        SkillsSearchToolConfig,
        int_fields=("default_limit", "max_limit_cap"),
    ),
    "skill_install": ToolCatalogSectionSpec(SkillInstallToolConfig),
    "skills_refresh_index": ToolCatalogSectionSpec(SkillsRefreshIndexToolConfig),
    "notes_create": ToolCatalogSectionSpec(_PRODUCTIVITY_TOOL_FACTORIES["notes_create"]),
    "notes_search": ToolCatalogSectionSpec(_PRODUCTIVITY_TOOL_FACTORIES["notes_search"]),
    "notes_update": ToolCatalogSectionSpec(_PRODUCTIVITY_TOOL_FACTORIES["notes_update"]),
    "tasks_create": ToolCatalogSectionSpec(_PRODUCTIVITY_TOOL_FACTORIES["tasks_create"]),
    "tasks_list": ToolCatalogSectionSpec(_PRODUCTIVITY_TOOL_FACTORIES["tasks_list"]),
    "tasks_update": ToolCatalogSectionSpec(_PRODUCTIVITY_TOOL_FACTORIES["tasks_update"]),
    "productivity_capture": ToolCatalogSectionSpec(
        _PRODUCTIVITY_TOOL_FACTORIES["productivity_capture"]
    ),
    "web_search": ToolCatalogSectionSpec(
        WebSearchConfig,
        optional_string_fields=("provider", "fallback_provider", "api_key_env", "api_key_default"),
    ),
}


def _load_tool_metadata_overlays(raw: dict[str, object]) -> dict[str, dict[str, object]]:
    overlays: dict[str, dict[str, object]] = {}
    for section_name, raw_section in raw.items():
        if section_name in _TOOL_CATALOG_RESERVED_KEYS:
            continue
        if not isinstance(raw_section, dict):
            continue
        overlay: dict[str, object] = {}
        metadata = raw_section.get("metadata")
        if isinstance(metadata, dict):
            overlay.update(_copy_toml_mapping(metadata))
        for key in _TOOL_METADATA_OVERLAY_KEYS:
            if key in raw_section:
                overlay[key] = _copy_toml_value(raw_section[key])
        if section_name not in _TOOL_CATALOG_SPECS:
            for key, value in raw_section.items():
                if key == "metadata":
                    continue
                overlay.setdefault(str(key), _copy_toml_value(value))
        if overlay:
            overlays[str(section_name)] = overlay
    return overlays
