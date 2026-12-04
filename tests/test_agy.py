from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from textual.widgets import DataTable, Input, Label, TextArea

from ai_session_hub.adapters.agy import AgyAdapter
from ai_session_hub.config import AppConfig, discover_default_sources, load_config
from ai_session_hub.indexer import Indexer
from ai_session_hub.models import SessionRef, SourceSpec, Unavailable
from ai_session_hub.resume import prepare_resume, run_foreground
from ai_session_hub.store import SearchFilters, Store
from ai_session_hub.ui import HubApp
from ai_session_hub.ui_dialogs import FilterScreen


CONV_A = "11111111-2222-3333-4444-555555555555"
CONV_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CONV_SUB = "22222222-3333-4444-5555-666666666666"
CONV_EMPTY = "33333333-4444-5555-6666-777777777777"
CONV_CACHED = "44444444-5555-6666-7777-888888888888"
CONV_ARCHIVED = "55555555-6666-7777-8888-999999999999"


def _file_uri(path: Path) -> str:
    return "file://" + quote(str(path.resolve()))


def _make_shim(bin_dir: Path, name: str, recorder_file: Path) -> Path:
    shim_path = bin_dir / name
    content = f"""#!/bin/sh
python3 -c "
import sys, os, json
data = {{
    'argv': sys.argv,
    'cwd': os.getcwd(),
    'env': dict(os.environ),
}}
with open('{recorder_file}', 'w') as f:
    json.dump(data, f)
" "$@"
"""
    shim_path.write_text(content, encoding="utf-8")
    shim_path.chmod(shim_path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return shim_path


def _create_summaries_db(db_path: Path, *, wal: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    if wal:
        conn.execute("PRAGMA journal_mode = WAL;")
    conn.executescript(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            preview TEXT NOT NULL DEFAULT '',
            step_count INTEGER NOT NULL DEFAULT 0,
            last_modified_time DATETIME NOT NULL,
            workspace_uris TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            project_id TEXT NOT NULL DEFAULT '',
            agent_name TEXT NOT NULL DEFAULT '',
            parent_conversation_id TEXT NOT NULL DEFAULT '',
            nesting_depth INTEGER NOT NULL DEFAULT 0,
            last_user_input_time DATETIME NOT NULL DEFAULT '0001-01-01 00:00:00+00:00'
        );
        CREATE TABLE conversation_parents (
            conversation_id TEXT PRIMARY KEY,
            parent_id TEXT NOT NULL
        );
        CREATE TABLE conversations_fts (
            conversation_id TEXT,
            chunk_index INTEGER,
            archived INTEGER DEFAULT 0,
            title TEXT DEFAULT '',
            workspace TEXT DEFAULT '',
            project TEXT DEFAULT '',
            user_body TEXT DEFAULT '',
            agent_body TEXT DEFAULT ''
        );
        """
    )
    conn.commit()
    return conn


def _write_transcript(
    root: Path,
    conversation_id: str,
    records: list[dict | str],
    *,
    filename: str = "transcript_full.jsonl",
) -> Path:
    logs_dir = root / "brain" / conversation_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    path = logs_dir / filename
    lines = [r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestAgyAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)
        self.agy_root = self.root / ".gemini" / "antigravity-cli"
        self.agy_root.mkdir(parents=True)

    def test_ingestion_messages_usage_cjk_workspace_and_subagent(self) -> None:
        work_dir = self.root / "项目目录" / "测试空间"
        work_dir.mkdir(parents=True)

        with closing(_create_summaries_db(self.agy_root / "conversation_summaries.db")) as conn:
            conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time,
                    workspace_uris, project_id, agent_name, parent_conversation_id, nesting_depth
                ) VALUES (?, '', 'AGY 升级预览标题', 6, '2026-12-04 01:11:52.514475+00:00', ?, 'default-cli-project', '', '', 0)
                """,
                (CONV_A, json.dumps([_file_uri(work_dir)])),
            )
            conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time,
                    workspace_uris, project_id, agent_name, parent_conversation_id, nesting_depth
                ) VALUES (?, '', '', 4, '2026-12-04 01:10:00+00:00', ?, 'default-cli-project', 'code-reviewer', ?, 1)
                """,
                (CONV_SUB, json.dumps([_file_uri(work_dir)]), CONV_A),
            )
            # Empty zero-step stub should be skipped during discovery
            conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time, workspace_uris
                ) VALUES (?, '', '', 0, '0001-01-01 00:00:00+00:00', '[]')
                """,
                (CONV_EMPTY,),
            )
            # Cached conversation without transcript file (FTS fallback)
            conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time, workspace_uris
                ) VALUES (?, 'Cached Title', '', 2, '2026-11-01 08:00:00+00:00', ?)
                """,
                (CONV_CACHED, json.dumps([_file_uri(work_dir)])),
            )
            conn.execute(
                "INSERT INTO conversations_fts VALUES (?, 0, 0, 'Cached Title', ?, '', 'Cached question', 'Cached answer')",
                (CONV_CACHED, str(work_dir)),
            )
            conn.commit()

        # Write both compact and full transcripts for CONV_A to verify full is preferred
        _write_transcript(
            self.agy_root,
            CONV_A,
            [{"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\ncompact truncated\n</USER_REQUEST>"}],
            filename="transcript.jsonl",
        )
        _write_transcript(
            self.agy_root,
            CONV_A,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-04T01:00:00Z",
                    "content": (
                        "<USER_REQUEST>\n帮我把 agy 对话接入 ai-session-hub\n</USER_REQUEST>\n"
                        "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-03\n</ADDITIONAL_METADATA>\n"
                        "<USER_SETTINGS_CHANGE>\nModel changed\n</USER_SETTINGS_CHANGE>"
                    ),
                    "media": [{"mime_type": "image/jpeg", "uri": "/tmp/sample.jpg"}],
                },
                # Tool-only planning turn: counts usage, emits no assistant prose
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-04T01:00:05Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 1000,
                    "cache_read_tokens": 0,
                    "output_tokens": 200,
                    "tool_calls": [{"name": "read_file", "args": {}}],
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-04T01:00:06Z",
                    "content": "raw tool output should be ignored",
                },
                {
                    "step_index": 3,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-04T01:00:07Z",
                    "content": "<SYSTEM_MESSAGE>internal reminder</SYSTEM_MESSAGE>",
                },
                "MALFORMED JSON LINE",
                # Final assistant response with cache read tokens
                {
                    "step_index": 4,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-04T01:00:10Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 300,
                    "cache_read_tokens": 1200,
                    "output_tokens": 150,
                    "content": "已完成 agy 适配器接入。",
                },
                # Compaction checkpoint with token accounting (model=None)
                {
                    "step_index": 5,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "created_at": "2026-12-04T01:05:00Z",
                    "input_tokens": 100,
                    "cache_read_tokens": 1500,
                    "output_tokens": 50,
                    "content": "# Resuming from a compaction...",
                },
                '{"step_index": 6, "type": "PLANNER_RESPONSE"',
            ],
            filename="transcript_full.jsonl",
        )

        _write_transcript(
            self.agy_root,
            CONV_SUB,
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-04T01:02:00Z",
                    "content": "Review the code changes",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-04T01:02:10Z",
                    "content": "LGTM",
                },
            ],
            filename="transcript.jsonl",
        )

        adapter = AgyAdapter()
        source = SourceSpec(tool="agy", root=self.agy_root)
        refs = {r.native_id: r for r in adapter.discover(source)}

        self.assertEqual(set(refs.keys()), {CONV_A, CONV_SUB, CONV_CACHED})
        self.assertNotIn(CONV_EMPTY, refs)

        # Verify CONV_A
        snap = adapter.read(refs[CONV_A], cancelled=lambda: False)
        self.assertEqual(snap.client, "agy")
        self.assertEqual(snap.title, "AGY 升级预览标题")
        self.assertEqual(snap.cwd, work_dir.resolve())
        self.assertEqual(snap.project_label, "测试空间")
        self.assertEqual(snap.kind, "conversation")
        self.assertEqual(snap.text_state, "native")
        self.assertFalse(snap.archived)
        self.assertEqual(len(snap.messages), 2)
        self.assertEqual(snap.messages[0].role, "user")
        self.assertIn("帮我把 agy 对话接入 ai-session-hub", snap.messages[0].text)
        self.assertIn("[Attachment: image/jpeg sample.jpg]", snap.messages[0].text)
        self.assertNotIn("<ADDITIONAL_METADATA>", snap.messages[0].text)
        self.assertNotIn("<USER_SETTINGS_CHANGE>", snap.messages[0].text)
        self.assertEqual(snap.messages[1].role, "assistant")
        self.assertEqual(snap.messages[1].text, "已完成 agy 适配器接入。")
        self.assertTrue(any("Malformed JSON" in w for w in snap.warnings))

        # Verify usage accounting (inclusive input = raw input + cache_read; cache_write remains None)
        self.assertEqual(len(snap.usage), 3)
        by_id = {u.source_id: u for u in snap.usage}
        u1 = by_id["step-1"]
        self.assertEqual((u1.input_tokens, u1.cache_read_tokens, u1.cache_write_tokens, u1.output_tokens, u1.total_tokens), (1000, 0, None, 200, 1200))
        self.assertEqual(u1.model, "gemini-4-neon-xhigh")
        self.assertIsNone(u1.provider)
        u4 = by_id["step-4"]
        self.assertEqual((u4.input_tokens, u4.cache_read_tokens, u4.cache_write_tokens, u4.output_tokens, u4.total_tokens), (1500, 1200, None, 150, 1650))
        u5 = by_id["step-5"]
        self.assertEqual((u5.input_tokens, u5.cache_read_tokens, u5.output_tokens, u5.total_tokens), (1600, 1500, 50, 1650))
        self.assertIsNone(u5.model)

        # Verify subagent
        sub_snap = adapter.read(refs[CONV_SUB], cancelled=lambda: False)
        self.assertEqual(sub_snap.kind, "subagent")
        self.assertEqual(sub_snap.title, "Review the code changes")
        self.assertEqual(len(sub_snap.messages), 2)
        self.assertEqual(sub_snap.usage, ())

        # Verify FTS cached fallback
        cached_snap = adapter.read(refs[CONV_CACHED], cancelled=lambda: False)
        self.assertEqual(cached_snap.text_state, "cached")
        self.assertEqual(cached_snap.title, "Cached Title")
        self.assertEqual([m.text for m in cached_snap.messages], ["Cached question", "Cached answer"])

    def test_incomplete_and_malformed_usage_never_invents_zeros(self) -> None:
        _write_transcript(
            self.agy_root,
            CONV_A,
            [
                # Missing cache_read_tokens -> inclusive input must remain None
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-04T01:00:00Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": 500,
                    "output_tokens": 40,
                },
                # Invalid negative / bool counters
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-04T01:00:05Z",
                    "model": "gemini-4-neon-xhigh",
                    "input_tokens": -5,
                    "cache_read_tokens": True,
                    "output_tokens": 10,
                },
            ],
        )
        adapter = AgyAdapter()
        ref = next(adapter.discover(SourceSpec("agy", self.agy_root)))
        snap = adapter.read(ref, cancelled=lambda: False)
        by_id = {u.source_id: u for u in snap.usage}
        self.assertIsNone(by_id["step-1"].input_tokens)
        self.assertIsNone(by_id["step-1"].total_tokens)
        self.assertEqual(by_id["step-1"].output_tokens, 40)
        self.assertIsNone(by_id["step-2"].input_tokens)
        self.assertIsNone(by_id["step-2"].cache_read_tokens)
        self.assertEqual(by_id["step-2"].output_tokens, 10)
        self.assertTrue(any("incomplete" in w for w in snap.warnings))
        self.assertTrue(any("invalid" in w for w in snap.warnings))

    def test_wal_update_invalidates_only_changed_conversation(self) -> None:
        work_dir = self.root / "ws"
        work_dir.mkdir()
        conn = _create_summaries_db(self.agy_root / "conversation_summaries.db", wal=True)
        self.addCleanup(conn.close)
        conn.executemany(
            "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time, workspace_uris) VALUES (?, ?, ?, ?, ?)",
            [
                (CONV_A, "Title A", 2, "2026-12-04 01:00:00+00:00", json.dumps([_file_uri(work_dir)])),
                (CONV_B, "Title B", 2, "2026-12-04 01:00:00+00:00", json.dumps([_file_uri(work_dir)])),
            ],
        )
        conn.commit()
        _write_transcript(self.agy_root, CONV_A, [{"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nA1\n</USER_REQUEST>"}])
        _write_transcript(self.agy_root, CONV_B, [{"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nB1\n</USER_REQUEST>"}])

        adapter = AgyAdapter()
        source = SourceSpec(tool="agy", root=self.agy_root)
        refs_before = {r.native_id: r for r in adapter.discover(source)}

        # Update ONLY CONV_A inside WAL while keeping connection open
        conn.execute("UPDATE conversation_summaries SET title = 'Title A Updated', step_count = 3 WHERE conversation_id = ?", (CONV_A,))
        conn.commit()
        self.assertTrue((self.agy_root / "conversation_summaries.db-wal").exists())

        refs_after = {r.native_id: r for r in adapter.discover(source)}
        self.assertNotEqual(refs_before[CONV_A].revision, refs_after[CONV_A].revision)
        self.assertEqual(refs_before[CONV_B].revision, refs_after[CONV_B].revision)

        # Verify indexer picks up the WAL title change
        with closing(Store(self.root / "index.sqlite3")) as store:
            indexer = Indexer(store, [source])
            indexer.scan_all(cancelled=lambda: False)
            res = store.search("Title A Updated", SearchFilters(tool="agy"))
            self.assertEqual(res.total_count, 1)
            self.assertEqual(res.results[0].title, "Title A Updated")

    def test_brain_only_conversation_uses_history_workspace_fallback(self) -> None:
        work_dir = self.root / "from-history"
        work_dir.mkdir()
        (self.agy_root / "history.jsonl").write_text(
            json.dumps({"display": "hi", "timestamp": 1700000000000, "workspace": str(work_dir), "conversationId": CONV_A}) + "\n",
            encoding="utf-8",
        )
        _write_transcript(
            self.agy_root,
            CONV_A,
            [{"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-04T01:00:00Z", "content": "<USER_REQUEST>\nHello from brain\n</USER_REQUEST>"}],
        )
        adapter = AgyAdapter()
        ref = next(adapter.discover(SourceSpec("agy", self.agy_root)))
        snap = adapter.read(ref, cancelled=lambda: False)
        self.assertEqual(snap.cwd, work_dir.resolve())
        self.assertEqual(snap.project_label, "from-history")
        self.assertEqual(snap.title, "Hello from brain")

    def test_default_discovery_and_config_loading(self) -> None:
        with patch("ai_session_hub.config.Path.home", return_value=self.root):
            sources = discover_default_sources()
        agy_sources = [s for s in sources if s.tool == "agy"]
        self.assertEqual(len(agy_sources), 1)
        self.assertEqual(agy_sources[0].canonical_root, self.agy_root.resolve())

        cfg_file = self.root / "config.toml"
        cfg_file.write_text(
            f'discover_defaults = false\n[[sources]]\ntool = "agy"\nroot = "{self.agy_root}"\n',
            encoding="utf-8",
        )
        cfg = load_config(config_path=cfg_file, data_dir=self.root / "hub-data")
        self.assertEqual(len(cfg.sources), 1)
        self.assertEqual(cfg.sources[0].tool, "agy")


class TestAgyResume(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.home = Path(self.td.name)
        self.agy_root = self.home / ".gemini" / "antigravity-cli"
        self.agy_root.mkdir(parents=True)
        self.work_dir = self.home / "project with spaces"
        self.work_dir.mkdir()
        self.bin_dir = self.home / "bin"
        self.bin_dir.mkdir()
        self.recorder = self.home / "launch.json"
        self.agy_shim = _make_shim(self.bin_dir, "agy", self.recorder)

        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin_dir}:{self.old_path}"
        self.addCleanup(lambda: os.environ.__setitem__("PATH", self.old_path))

        # Populate DB + transcripts
        with closing(_create_summaries_db(self.agy_root / "conversation_summaries.db")) as conn:
            conn.execute(
                "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time, workspace_uris) VALUES (?, 'Main', 2, '2026-12-04 01:00:00+00:00', ?)",
                (CONV_A, json.dumps([_file_uri(self.work_dir)])),
            )
            conn.execute(
                "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time, workspace_uris, parent_conversation_id, nesting_depth) VALUES (?, 'Sub', 2, '2026-12-04 01:00:00+00:00', ?, ?, 1)",
                (CONV_SUB, json.dumps([_file_uri(self.work_dir)]), CONV_A),
            )
            conn.execute(
                "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time, workspace_uris) VALUES (?, 'Archived', 2, '2026-12-04 01:00:00+00:00', ?)",
                (CONV_ARCHIVED, json.dumps([_file_uri(self.work_dir)])),
            )
            conn.execute(
                "INSERT INTO conversations_fts (conversation_id, chunk_index, archived) VALUES (?, 0, 1)",
                (CONV_ARCHIVED,),
            )
            conn.commit()

        (self.agy_root / "conversations").mkdir(exist_ok=True)
        for cid in (CONV_A, CONV_SUB, CONV_ARCHIVED):
            (self.agy_root / "conversations" / f"{cid}.db").write_bytes(b"")
            _write_transcript(
                self.agy_root,
                cid,
                [{"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}],
            )

    def test_resume_happy_path_and_execution(self) -> None:
        source = SourceSpec(tool="agy", root=self.agy_root)
        adapter = AgyAdapter()
        refs = {r.native_id: r for r in adapter.discover(source)}

        with patch("ai_session_hub.adapters.agy.Path.home", return_value=self.home):
            spec = prepare_resume(refs[CONV_A])
        self.assertNotIsInstance(spec, Unavailable)
        self.assertEqual(spec.argv, (str(self.agy_shim.resolve()), "--resume", CONV_A))
        self.assertEqual(spec.cwd, self.work_dir.resolve())

        ret = run_foreground(spec)
        self.assertEqual(ret, 0)
        record = json.loads(self.recorder.read_text(encoding="utf-8"))
        self.assertEqual(record["argv"][1:], ["--resume", CONV_A])
        self.assertEqual(record["cwd"], str(self.work_dir.resolve()))

    def test_resume_rejects_unsafe_targets(self) -> None:
        source = SourceSpec(tool="agy", root=self.agy_root)
        adapter = AgyAdapter()
        refs = {r.native_id: r for r in adapter.discover(source)}

        with patch("ai_session_hub.adapters.agy.Path.home", return_value=self.home):
            # Subagent
            res_sub = prepare_resume(refs[CONV_SUB])
            self.assertIsInstance(res_sub, Unavailable)
            self.assertEqual(res_sub.code, "secondary_session")

            # Archived
            res_arch = prepare_resume(refs[CONV_ARCHIVED])
            self.assertIsInstance(res_arch, Unavailable)
            self.assertEqual(res_arch.code, "archived")

            # Invalid UUID
            bad_ref = SessionRef("k", source, "not-a-uuid", (), "r")
            res_bad = prepare_resume(bad_ref)
            self.assertIsInstance(res_bad, Unavailable)
            self.assertEqual(res_bad.code, "invalid_identity")

            # Custom relocated backup directory
            backup_root = self.home / "backup-agy"
            backup_root.mkdir()
            backup_ref = SessionRef("k2", SourceSpec("agy", backup_root), CONV_A, (), "r")
            res_backup = prepare_resume(backup_ref)
            self.assertIsInstance(res_backup, Unavailable)
            self.assertEqual(res_backup.code, "unsupported_profile")

            # Missing executable
            with patch.dict(os.environ, {"PATH": ""}):
                res_exe = prepare_resume(refs[CONV_A])
            self.assertIsInstance(res_exe, Unavailable)
            self.assertEqual(res_exe.code, "missing_executable")


class TestAgyUI(unittest.IsolatedAsyncioTestCase):
    async def test_agy_loads_renders_and_filters_in_hub_app(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_root = root / "agy"
            work_dir = root / "demo-project"
            work_dir.mkdir(parents=True)
            agy_root.mkdir(parents=True)

            with closing(_create_summaries_db(agy_root / "conversation_summaries.db")) as conn:
                conn.execute(
                    "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time, workspace_uris) VALUES (?, 'Antigravity UI Test', 2, '2026-12-04 01:00:00+00:00', ?)",
                    (CONV_A, json.dumps([_file_uri(work_dir)])),
                )
                conn.commit()
            _write_transcript(
                agy_root,
                CONV_A,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-04T01:00:00Z",
                        "content": "<USER_REQUEST>\n测试 Antigravity 对话加载\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-04T01:00:05Z",
                        "model": "gemini-4-neon-xhigh",
                        "input_tokens": 200,
                        "cache_read_tokens": 800,
                        "output_tokens": 100,
                        "content": "Antigravity 对话已成功加载并展示。",
                    },
                ],
            )

            config = AppConfig(
                data_dir=root / "hub-data",
                discover_defaults=False,
                sources=[SourceSpec(tool="agy", root=agy_root)],
            )
            app = HubApp(config)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause(0.4)
                table = app.query_one("#sessions", DataTable)
                self.assertEqual(table.row_count, 1)
                self.assertEqual(str(table.get_row_at(0)[1]), "agy")
                self.assertIn("Antigravity UI Test", str(table.get_row_at(0)[2]))

                preview = app.query_one("#preview", TextArea).text
                self.assertIn("测试 Antigravity 对话加载", preview)
                self.assertIn("Antigravity 对话已成功加载并展示。", preview)
                meta = str(app.query_one("#preview-meta", Label).content)
                self.assertIn("agy", meta)
                self.assertIn("gemini-4-neon-xhigh", meta)

                # Filter modal recognizes both "Antigravity" and "agy"
                await pilot.press("f")
                self.assertIsInstance(app.screen, FilterScreen)
                app.screen.query_one("#filter-query", Input).value = "agy"
                await pilot.pause()
                await pilot.press("enter")
                await pilot.click("#filter-apply")
                await pilot.pause(0.3)
                self.assertEqual(table.row_count, 1)


if __name__ == "__main__":
    unittest.main()
