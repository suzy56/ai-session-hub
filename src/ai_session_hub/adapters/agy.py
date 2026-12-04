from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import unquote, urlparse

from ai_session_hub.adapters import register_adapter
from ai_session_hub.models import (
    LaunchSpec,
    MessageRecord,
    SessionRef,
    SessionSnapshot,
    SourceSpec,
    Unavailable,
    UsageRecord,
    canonical_session_key,
)
from ai_session_hub.source_io import (
    clean_display_text,
    get_file_stat_stamp,
    iter_jsonl,
    normalize_timestamp_ms,
    open_ro_sqlite,
)
from ai_session_hub.usage import counter

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_WRAPPER_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.DOTALL,
)


def default_agy_root() -> Path:
    """Return the native Antigravity CLI data directory (~/.gemini/antigravity-cli)."""
    return (Path.home() / ".gemini" / "antigravity-cli").resolve()


def _valid_timestamp_ms(val: Any) -> int | None:
    ts = normalize_timestamp_ms(val)
    if ts is None or ts <= 0:
        return None
    return ts


def _decode_workspace_uri(raw: str) -> Path | None:
    text = raw.strip()
    if not text:
        return None
    if text.startswith("file://"):
        parsed = urlparse(text)
        if parsed.scheme != "file":
            return None
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        decoded = unquote(parsed.path)
        if not decoded:
            return None
        candidate = Path(decoded)
        return candidate.resolve() if candidate.is_absolute() else None
    candidate = Path(text)
    return candidate.resolve() if candidate.is_absolute() else None


def _parse_workspace_uris(raw: Any) -> Path | None:
    if not raw:
        return None
    items: list[Any] = []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    items = parsed
            except json.JSONDecodeError:
                items = [stripped]
        else:
            items = [stripped]
    elif isinstance(raw, list):
        items = raw

    for item in items:
        if isinstance(item, str):
            path = _decode_workspace_uri(item)
            if path is not None:
                return path
    return None


def _extract_user_text(content: Any, media: Any) -> str:
    raw = content if isinstance(content, str) else ""
    blocks = [m.strip() for m in _USER_REQUEST_RE.findall(raw) if m.strip()]
    if blocks:
        text = "\n\n".join(blocks)
    else:
        cleaned = _WRAPPER_BLOCK_RE.sub("", raw).strip()
        text = cleaned

    attachments: list[str] = []
    if isinstance(media, list):
        for item in media:
            if not isinstance(item, dict):
                continue
            uri = item.get("uri")
            mime = item.get("mime_type")
            if isinstance(uri, str) and uri.strip():
                label = Path(uri.strip()).name or uri.strip()
                if isinstance(mime, str) and mime.strip():
                    attachments.append(f"[Attachment: {mime.strip()} {label}]")
                else:
                    attachments.append(f"[Attachment: {label}]")
    if attachments:
        suffix = "\n".join(attachments)
        text = f"{text}\n{suffix}" if text else suffix

    return clean_display_text(text).strip()


def _safe_conversation_dir(brain_dir: Path, conversation_id: str) -> Path | None:
    if not conversation_id or "/" in conversation_id or "\\" in conversation_id or conversation_id in {".", ".."}:
        return None
    candidate = (brain_dir / conversation_id).resolve()
    try:
        if not candidate.is_relative_to(brain_dir.resolve()):
            return None
    except ValueError:
        return None
    return candidate


def _find_transcript(root: Path, conversation_id: str) -> tuple[Path | None, str]:
    brain_dir = root / "brain"
    if not brain_dir.is_dir():
        return None, "none"
    conv_dir = _safe_conversation_dir(brain_dir, conversation_id)
    if conv_dir is None:
        return None, "none"
    logs_dir = conv_dir / ".system_generated" / "logs"
    full_path = logs_dir / "transcript_full.jsonl"
    if full_path.is_file():
        return full_path, "full"
    compact_path = logs_dir / "transcript.jsonl"
    if compact_path.is_file():
        return compact_path, "compact"
    return None, "none"


def _summary_revision_digest(
    row: dict[str, Any] | None,
    *,
    archived: bool,
    parented: bool,
) -> str:
    if row is None and not archived and not parented:
        return "nosum"
    payload = [
        (row or {}).get("title"),
        (row or {}).get("preview"),
        (row or {}).get("step_count"),
        (row or {}).get("last_modified_time"),
        (row or {}).get("workspace_uris"),
        (row or {}).get("project_id"),
        (row or {}).get("agent_name"),
        (row or {}).get("parent_conversation_id"),
        (row or {}).get("nesting_depth"),
        archived,
        parented,
    ]
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


class AgyAdapter:
    """Adapter for Google Antigravity CLI (agy) conversations."""

    @staticmethod
    def _load_summaries_index(
        summaries_db: Path,
    ) -> tuple[dict[str, dict[str, Any]], set[str], set[str], set[str]]:
        summaries: dict[str, dict[str, Any]] = {}
        archived_ids: set[str] = set()
        parented_ids: set[str] = set()
        fts_nonempty_ids: set[str] = set()

        with closing(open_ro_sqlite(summaries_db)) as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view');"
                ).fetchall()
            }

            if "conversation_summaries" in tables:
                cols = {
                    r["name"]
                    for r in conn.execute("PRAGMA table_info(conversation_summaries);").fetchall()
                }
                if "conversation_id" in cols:
                    desired = [
                        "conversation_id",
                        "title",
                        "preview",
                        "step_count",
                        "last_modified_time",
                        "workspace_uris",
                        "project_id",
                        "agent_name",
                        "parent_conversation_id",
                        "nesting_depth",
                        "last_user_input_time",
                    ]
                    select_cols = [c for c in desired if c in cols]
                    rows = conn.execute(
                        f"SELECT {', '.join(select_cols)} FROM conversation_summaries;"
                    ).fetchall()
                    for row in rows:
                        cid = row["conversation_id"]
                        if isinstance(cid, str) and cid:
                            summaries[cid] = dict(row)

            if "conversation_parents" in tables:
                p_cols = {
                    r["name"]
                    for r in conn.execute("PRAGMA table_info(conversation_parents);").fetchall()
                }
                if "conversation_id" in p_cols:
                    for row in conn.execute("SELECT conversation_id FROM conversation_parents;").fetchall():
                        cid = row["conversation_id"]
                        if isinstance(cid, str) and cid:
                            parented_ids.add(cid)

            if "conversations_fts" in tables:
                f_cols = {
                    r["name"]
                    for r in conn.execute("PRAGMA table_info(conversations_fts);").fetchall()
                }
                if "conversation_id" in f_cols and "archived" in f_cols:
                    for row in conn.execute(
                        "SELECT DISTINCT conversation_id FROM conversations_fts WHERE archived != 0;"
                    ).fetchall():
                        cid = row["conversation_id"]
                        if isinstance(cid, str) and cid:
                            archived_ids.add(cid)
                if "conversation_id" in f_cols and ("user_body" in f_cols or "agent_body" in f_cols):
                    checks = []
                    if "user_body" in f_cols:
                        checks.append("TRIM(COALESCE(user_body, '')) != ''")
                    if "agent_body" in f_cols:
                        checks.append("TRIM(COALESCE(agent_body, '')) != ''")
                    if checks:
                        for row in conn.execute(
                            f"SELECT DISTINCT conversation_id FROM conversations_fts WHERE {' OR '.join(checks)};"
                        ).fetchall():
                            cid = row["conversation_id"]
                            if isinstance(cid, str) and cid:
                                fts_nonempty_ids.add(cid)

        return summaries, archived_ids, parented_ids, fts_nonempty_ids

    def discover(self, source: SourceSpec) -> Iterable[SessionRef]:
        root = source.canonical_root
        if not root.exists():
            return

        summaries_db = root / "conversation_summaries.db"
        has_db = summaries_db.is_file()
        summaries: dict[str, dict[str, Any]] = {}
        archived_ids: set[str] = set()
        parented_ids: set[str] = set()
        fts_nonempty_ids: set[str] = set()

        if has_db:
            summaries, archived_ids, parented_ids, fts_nonempty_ids = self._load_summaries_index(summaries_db)

        transcripts: dict[str, tuple[Path, str]] = {}
        brain_dir = root / "brain"
        if brain_dir.is_dir():
            for conv_dir in brain_dir.iterdir():
                if not conv_dir.is_dir() or conv_dir.name.startswith("."):
                    continue
                tx_path, tx_kind = _find_transcript(root, conv_dir.name)
                if tx_path is not None:
                    transcripts[conv_dir.name] = (tx_path, tx_kind)

        all_ids = sorted(set(summaries.keys()) | set(transcripts.keys()))
        for cid in all_ids:
            tx_info = transcripts.get(cid)
            summary = summaries.get(cid)

            if tx_info is None:
                # Skip empty zero-step stub conversations with no transcript, title, preview, or FTS body.
                if summary is None:
                    continue
                step_count = summary.get("step_count") or 0
                has_meta_text = bool(
                    (summary.get("title") or "").strip()
                    or (summary.get("preview") or "").strip()
                )
                if step_count <= 0 and not has_meta_text and cid not in fts_nonempty_ids:
                    continue

            locators: list[Path] = []
            if tx_info is not None:
                tx_path, tx_kind = tx_info
                locators.append(tx_path)
                tx_stamp = f"{tx_kind}:{get_file_stat_stamp(tx_path) or 'missing'}"
            else:
                tx_stamp = "none"

            if has_db:
                locators.append(summaries_db)

            summary_digest = _summary_revision_digest(
                summary,
                archived=cid in archived_ids,
                parented=cid in parented_ids,
            )
            revision = f"agy-v1:{tx_stamp}|{summary_digest}"

            yield SessionRef(
                key=canonical_session_key(source.tool, root, cid),
                source=source,
                native_id=cid,
                locators=tuple(locators),
                revision=revision,
            )

    @staticmethod
    def _load_single_summary(
        summaries_db: Path,
        conversation_id: str,
        warnings: list[str],
    ) -> tuple[dict[str, Any] | None, bool, bool, list[dict[str, Any]]]:
        summary: dict[str, Any] | None = None
        archived = False
        parented = False
        fts_chunks: list[dict[str, Any]] = []

        if not summaries_db.is_file():
            return summary, archived, parented, fts_chunks

        try:
            with closing(open_ro_sqlite(summaries_db)) as conn:
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view');"
                    ).fetchall()
                }
                if "conversation_summaries" in tables:
                    row = conn.execute(
                        "SELECT * FROM conversation_summaries WHERE conversation_id = ?;",
                        (conversation_id,),
                    ).fetchone()
                    if row is not None:
                        summary = dict(row)

                if "conversation_parents" in tables:
                    p_row = conn.execute(
                        "SELECT 1 FROM conversation_parents WHERE conversation_id = ? LIMIT 1;",
                        (conversation_id,),
                    ).fetchone()
                    parented = p_row is not None

                if "conversations_fts" in tables:
                    f_cols = {
                        r["name"]
                        for r in conn.execute("PRAGMA table_info(conversations_fts);").fetchall()
                    }
                    if "conversation_id" in f_cols:
                        order_clause = " ORDER BY chunk_index ASC" if "chunk_index" in f_cols else ""
                        select_fields = [
                            c
                            for c in ("chunk_index", "archived", "title", "workspace", "user_body", "agent_body")
                            if c in f_cols
                        ]
                        if select_fields:
                            rows = conn.execute(
                                f"SELECT {', '.join(select_fields)} FROM conversations_fts WHERE conversation_id = ?{order_clause};",
                                (conversation_id,),
                            ).fetchall()
                            for r in rows:
                                item = dict(r)
                                if item.get("archived"):
                                    archived = True
                                fts_chunks.append(item)
        except sqlite3.Error as exc:
            warnings.append(f"Antigravity summary DB read error: {exc}")
        except OSError as exc:
            warnings.append(f"Antigravity summary DB open error: {exc}")

        return summary, archived, parented, fts_chunks

    @staticmethod
    def _lookup_history_workspace(
        root: Path,
        conversation_id: str,
        cancelled: Callable[[], bool],
    ) -> Path | None:
        history_path = root / "history.jsonl"
        if not history_path.is_file():
            return None
        for _, obj, _ in iter_jsonl(history_path, cancelled):
            if obj.get("conversationId") == conversation_id:
                workspace = obj.get("workspace")
                if isinstance(workspace, str):
                    path = _decode_workspace_uri(workspace)
                    if path is not None:
                        return path
        return None

    @staticmethod
    def _parse_usage(
        obj: dict[str, Any],
        source_id: str,
        timestamp_ms: int | None,
        warnings: list[str],
    ) -> UsageRecord | None:
        token_keys = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
        if not any(key in obj for key in token_keys):
            return None

        values = {key: counter(obj.get(key)) for key in token_keys}
        for key in token_keys:
            if key in obj and obj.get(key) is not None and values[key] is None:
                warnings.append(f"AGY usage {source_id}: invalid {key}; affected usage remains unknown")

        raw_input = values["input_tokens"]
        cache_read = values["cache_read_tokens"]
        cache_write = values["cache_write_tokens"]
        output = values["output_tokens"]

        # Antigravity CLI logs uncached input_tokens separately from cache_read_tokens.
        # Only derive inclusive input when all present input/cache components are valid
        # and neither input_tokens nor cache_read_tokens is missing.
        cache_write_valid = "cache_write_tokens" not in obj or cache_write is not None
        if raw_input is not None and cache_read is not None and cache_write_valid:
            inclusive_input = counter(raw_input + cache_read + (cache_write or 0))
        else:
            inclusive_input = None
            if any(v is not None for v in (raw_input, cache_read, cache_write)):
                warnings.append(
                    f"AGY usage {source_id}: input/cache breakdown incomplete; inclusive input remains unknown"
                )

        total_tokens = (
            counter(inclusive_input + output)
            if inclusive_input is not None and output is not None
            else None
        )

        raw_model = obj.get("model")
        model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

        return UsageRecord(
            source_id=source_id,
            timestamp_ms=timestamp_ms,
            model=model,
            provider=None,
            input_tokens=inclusive_input,
            output_tokens=output,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            reasoning_tokens=None,
            total_tokens=total_tokens,
            cost_usd=None,
            cost_kind="unknown",
            granularity="event",
        )

    def read(self, ref: SessionRef, cancelled: Callable[[], bool]) -> SessionSnapshot:
        root = ref.source.canonical_root
        warnings: list[str] = []

        tx_path = next((p for p in ref.locators if p.suffix == ".jsonl" and p.is_file()), None)
        if tx_path is None:
            tx_path, _ = _find_transcript(root, ref.native_id)

        summaries_db = next(
            (p for p in ref.locators if p.name == "conversation_summaries.db" and p.is_file()),
            root / "conversation_summaries.db",
        )
        summary, archived, parented, fts_chunks = self._load_single_summary(
            summaries_db, ref.native_id, warnings
        )

        if tx_path is None and summary is None and not fts_chunks:
            return SessionSnapshot(
                ref=ref,
                client="agy",
                title=ref.native_id,
                project_id=None,
                project_label=None,
                cwd=None,
                started_ms=None,
                updated_ms=None,
                kind="conversation",
                archived=False,
                text_state="unavailable",
                messages=(),
                usage=(),
                warnings=(f"Antigravity conversation not found: {ref.native_id}",),
            )

        messages: list[MessageRecord] = []
        seen_message_ids: set[str] = set()
        usage_by_id: dict[str, UsageRecord] = {}
        started_ms: int | None = None
        updated_ms: int | None = None

        if tx_path is not None and tx_path.is_file():
            for line_no, obj, line_warnings in iter_jsonl(tx_path, cancelled):
                warnings.extend(line_warnings)
                step_type = obj.get("type")
                step_idx = counter(obj.get("step_index"))
                source_id = f"step-{step_idx}" if step_idx is not None else f"line-{line_no}"
                ts = _valid_timestamp_ms(obj.get("created_at"))
                if ts is not None:
                    if started_ms is None or ts < started_ms:
                        started_ms = ts
                    if updated_ms is None or ts > updated_ms:
                        updated_ms = ts

                if step_type == "USER_INPUT":
                    text = _extract_user_text(obj.get("content"), obj.get("media"))
                    if text and source_id not in seen_message_ids:
                        seen_message_ids.add(source_id)
                        messages.append(
                            MessageRecord(
                                source_id=source_id,
                                parent_id=None,
                                ordinal=len(messages) + 1,
                                role="user",
                                text=text,
                                timestamp_ms=ts,
                                flags=(),
                            )
                        )
                elif step_type == "PLANNER_RESPONSE":
                    usage_rec = self._parse_usage(obj, source_id, ts, warnings)
                    if usage_rec is not None:
                        usage_by_id[source_id] = usage_rec

                    raw_content = obj.get("content")
                    if isinstance(raw_content, str):
                        text = clean_display_text(raw_content).strip()
                        if text and source_id not in seen_message_ids:
                            seen_message_ids.add(source_id)
                            messages.append(
                                MessageRecord(
                                    source_id=source_id,
                                    parent_id=None,
                                    ordinal=len(messages) + 1,
                                    role="assistant",
                                    text=text,
                                    timestamp_ms=ts,
                                    flags=(),
                                )
                            )
                elif step_type == "CHECKPOINT":
                    usage_rec = self._parse_usage(obj, source_id, ts, warnings)
                    if usage_rec is not None:
                        usage_by_id[source_id] = usage_rec

            text_state = "native" if messages else "partial"
        else:
            # Fallback to conversations_fts body chunks if transcript JSONL is absent
            for idx, chunk in enumerate(fts_chunks):
                chunk_idx = chunk.get("chunk_index")
                suffix = chunk_idx if chunk_idx is not None else idx
                u_body = clean_display_text(str(chunk.get("user_body") or "")).strip()
                if u_body:
                    mid = f"fts-user-{suffix}"
                    if mid not in seen_message_ids:
                        seen_message_ids.add(mid)
                        messages.append(
                            MessageRecord(
                                source_id=mid,
                                parent_id=None,
                                ordinal=len(messages) + 1,
                                role="user",
                                text=u_body,
                                timestamp_ms=None,
                                flags=("cached",),
                            )
                        )
                a_body = clean_display_text(str(chunk.get("agent_body") or "")).strip()
                if a_body:
                    mid = f"fts-assistant-{suffix}"
                    if mid not in seen_message_ids:
                        seen_message_ids.add(mid)
                        messages.append(
                            MessageRecord(
                                source_id=mid,
                                parent_id=None,
                                ordinal=len(messages) + 1,
                                role="assistant",
                                text=a_body,
                                timestamp_ms=None,
                                flags=("cached",),
                            )
                        )
            text_state = "cached" if messages else "metadata-only"

        # Incorporate summary timestamps when valid
        if summary is not None:
            for field in ("last_modified_time", "last_user_input_time"):
                s_ts = _valid_timestamp_ms(summary.get(field))
                if s_ts is not None:
                    if updated_ms is None or s_ts > updated_ms:
                        updated_ms = s_ts
                    if started_ms is None or s_ts < started_ms:
                        started_ms = s_ts

        # Resolve workspace / CWD
        cwd = _parse_workspace_uris(summary.get("workspace_uris")) if summary else None
        if cwd is None:
            for chunk in fts_chunks:
                ws = chunk.get("workspace")
                if isinstance(ws, str) and ws.strip():
                    cwd = _decode_workspace_uri(ws)
                    if cwd is not None:
                        break
        if cwd is None and not cancelled():
            cwd = self._lookup_history_workspace(root, ref.native_id, cancelled)

        # Determine kind (top-level conversation vs subagent)
        parent_id = str((summary or {}).get("parent_conversation_id") or "").strip()
        nesting_depth = counter((summary or {}).get("nesting_depth")) or 0
        kind = "subagent" if (parent_id or nesting_depth > 0 or parented) else "conversation"

        # Resolve title: summary.title > summary.preview > FTS title > first user message > agent_name > native_id
        title = ""
        if summary is not None:
            title = clean_display_text(str(summary.get("title") or "")).strip()
            if not title:
                title = clean_display_text(str(summary.get("preview") or "")).strip()
        if not title:
            for chunk in fts_chunks:
                ft = clean_display_text(str(chunk.get("title") or "")).strip()
                if ft:
                    title = ft
                    break
        if not title:
            for msg in messages:
                if msg.role == "user" and msg.text.strip():
                    first_line = " ".join(msg.text.strip().splitlines())
                    title = first_line[:96]
                    break
        if not title and summary is not None:
            agent_name = clean_display_text(str(summary.get("agent_name") or "")).strip()
            if agent_name:
                title = f"[{agent_name}] {ref.native_id[:8]}"
        if not title:
            title = ref.native_id

        summary_project_id = (
            str(summary.get("project_id")).strip()
            if summary and isinstance(summary.get("project_id"), str) and summary.get("project_id").strip()
            else None
        )
        project_id = str(cwd) if cwd else summary_project_id
        project_label = cwd.name if cwd else summary_project_id

        return SessionSnapshot(
            ref=ref,
            client="agy",
            title=title,
            project_id=project_id,
            project_label=project_label,
            cwd=cwd,
            started_ms=started_ms,
            updated_ms=updated_ms,
            kind=kind,
            archived=archived,
            text_state=text_state,
            messages=tuple(messages),
            usage=tuple(usage_by_id.values()),
            warnings=tuple(dict.fromkeys(warnings)),
        )

    def prepare_resume(self, ref: SessionRef) -> LaunchSpec | Unavailable:
        root = ref.source.canonical_root

        if not _UUID_RE.fullmatch(ref.native_id):
            return Unavailable("invalid_identity", f"Invalid Antigravity conversation UUID: {ref.native_id}")

        if ref.source.profile not in (None, "", "default"):
            return Unavailable(
                "unsupported_profile",
                f"Antigravity CLI does not support custom profile '{ref.source.profile}'.",
            )

        if root != default_agy_root():
            return Unavailable(
                "unsupported_profile",
                "Antigravity CLI 仅支持恢复默认目录（~/.gemini/antigravity-cli）中的会话，不能安全切换到自定义备份目录。",
            )

        conv_db = root / "conversations" / f"{ref.native_id}.db"
        tx_path, _ = _find_transcript(root, ref.native_id)
        if not conv_db.is_file() and tx_path is None:
            return Unavailable(
                "missing_source",
                f"Antigravity conversation storage not found for {ref.native_id}",
            )

        snapshot = self.read(ref, cancelled=lambda: False)
        if snapshot.archived:
            return Unavailable("archived", "Antigravity conversation is archived.")
        if snapshot.kind == "subagent":
            return Unavailable(
                "secondary_session",
                "Antigravity 子代理会话不能作为顶级会话恢复。",
            )
        if snapshot.text_state == "metadata-only" and not conv_db.is_file():
            return Unavailable(
                "metadata_only",
                "Only metadata is available; native Antigravity conversation data is missing.",
            )

        exe = shutil.which("agy")
        if not exe:
            return Unavailable("missing_executable", "Antigravity CLI executable 'agy' not found on PATH")

        if snapshot.cwd is None:
            return Unavailable("unknown_cwd", "Antigravity 会话未记录有效的绝对工作目录。")
        if not snapshot.cwd.is_dir():
            return Unavailable("missing_cwd", f"Session working directory does not exist: {snapshot.cwd}")

        return LaunchSpec(
            argv=(exe, "--resume", ref.native_id),
            cwd=snapshot.cwd,
        )


register_adapter("agy", AgyAdapter())
