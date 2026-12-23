#!/usr/bin/env python3
"""Isolated unit & integration tests for cli_to_app_sync.py and decode_proto_wire.py.

All tests run strictly inside temporary directories with synthetic SQLite databases
and an optional in-process mock HTTP server on 127.0.0.1. Zero real user files are touched.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cli_to_app_sync as sync_mod  # noqa: E402
import decode_proto_wire as wire_mod  # noqa: E402


def _encode_timestamp(seconds: int, nanos: int = 0) -> bytes:
    fields: List[Tuple[int, int, Any]] = [(1, 0, seconds)]
    if nanos:
        fields.append((2, 0, nanos))
    return wire_mod.encode_wire_fields(fields)


def _build_metadata_blob(
    *,
    cascade_id: str,
    created_sec: int,
    created_nanos: int = 123456789,
    project_id: Optional[str] = "default-cli-project",
    workspace_uri: str = "file:///C:/work/sample-app",
    interaction_mode: int = 1,
    extra_unknown_bytes: bytes = b"keep-me-intact",
) -> bytes:
    ws_sub = wire_mod.encode_wire_fields([(1, 2, workspace_uri.encode("utf-8"))])
    fields: List[Tuple[int, int, Any]] = [
        (1, 2, ws_sub),
        (2, 2, _encode_timestamp(created_sec, created_nanos)),
        (6, 2, cascade_id.encode("utf-8")),
        (7, 2, workspace_uri.encode("utf-8")),
        (25, 0, interaction_mode),
        (99, 2, extra_unknown_bytes),
    ]
    if project_id is not None:
        fields.append((18, 2, project_id.encode("utf-8")))
    return wire_mod.encode_wire_fields(fields)


def _build_step_metadata(ts_sec: int, nanos: int = 555000000) -> bytes:
    return wire_mod.encode_wire_fields(
        [
            (1, 2, _encode_timestamp(ts_sec, nanos)),
            (6, 2, _encode_timestamp(ts_sec + 1, nanos)),
            (7, 2, _encode_timestamp(ts_sec + 2, nanos)),
            (8, 2, _encode_timestamp(ts_sec + 3, nanos)),
            (22, 2, _encode_timestamp(ts_sec + 4, nanos)),
            (32, 2, _encode_timestamp(ts_sec - 1, nanos)),
            (42, 0, 777),
            (55, 2, b"step-meta-preserved"),
        ]
    )


def _build_step_payload(step_type: int, step_meta_bytes: bytes) -> bytes:
    return wire_mod.encode_wire_fields(
        [
            (1, 0, step_type),
            (5, 2, step_meta_bytes),
            (14, 2, b"payload-body-preserved"),
        ]
    )


def _create_synthetic_cli_conv(
    gemini_dir: Path,
    *,
    cli_uuid: Optional[str] = None,
    created_sec: int = 1_796_000_000,
    step_count: int = 2,
    project_id: Optional[str] = "default-cli-project",
    workspace_uri: str = "file:///C:/work/sample-app",
    interaction_mode: int = 1,
    title: str = "",
    preview: str = "Synthetic prompt preview",
    pbtxt_title: Optional[str] = None,
    brain_files: Optional[Dict[str, str]] = None,
    include_user_input_step: bool = True,
) -> Tuple[str, Path]:
    cli_uuid = cli_uuid or str(uuid.uuid4())
    cli_dir = gemini_dir / "antigravity-cli"
    convs_dir = cli_dir / "conversations"
    convs_dir.mkdir(parents=True, exist_ok=True)
    db_path = convs_dir / f"{cli_uuid}.db"

    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE trajectory_meta (trajectory_id TEXT, cascade_id TEXT, source INTEGER)"
        )
        con.execute(
            "CREATE TABLE trajectory_metadata_blob (id INTEGER PRIMARY KEY, data BLOB)"
        )
        con.execute(
            "CREATE TABLE steps (idx INTEGER, step_type INTEGER, status INTEGER, "
            "metadata BLOB, step_payload BLOB, step_format INTEGER)"
        )
        con.execute(
            "INSERT INTO trajectory_meta VALUES (?, ?, ?)",
            (str(uuid.uuid4()), cli_uuid, 2),
        )
        meta_blob = _build_metadata_blob(
            cascade_id=cli_uuid,
            created_sec=created_sec,
            project_id=project_id,
            workspace_uri=workspace_uri,
            interaction_mode=interaction_mode,
        )
        con.execute("INSERT INTO trajectory_metadata_blob VALUES (1, ?)", (meta_blob,))
        for idx in range(step_count):
            step_type = 14 if (idx == 0 and include_user_input_step) else 15
            sm = _build_step_metadata(created_sec + 10 * (idx + 1), nanos=100_000_000 + idx)
            sp = _build_step_payload(step_type, sm)
            con.execute(
                "INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)",
                (idx, step_type, 2, sm, sp, 0),
            )
        con.commit()
    finally:
        con.close()

    # Optional summary preview DB
    sum_db = cli_dir / "conversation_summaries.db"
    scon = sqlite3.connect(str(sum_db))
    try:
        scon.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT)"
        )
        scon.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?)",
            (cli_uuid, title, preview),
        )
        scon.commit()
    finally:
        scon.close()

    if pbtxt_title is not None:
        ann_dir = cli_dir / "annotations"
        ann_dir.mkdir(parents=True, exist_ok=True)
        (ann_dir / f"{cli_uuid}.pbtxt").write_text(
            f'title:"{sync_mod.escape_pbtxt_string(pbtxt_title)}"\n', encoding="utf-8"
        )

    if brain_files:
        bdir = cli_dir / "brain" / cli_uuid
        for rel, body in brain_files.items():
            fp = bdir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(body, encoding="utf-8")

    return cli_uuid, db_path


def _register_app_project(gemini_dir: Path, project_id: str, name: str, folder_uri: str) -> None:
    pdir = gemini_dir / "config" / "projects"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / f"{project_id}.json").write_text(
        json.dumps(
            {
                "id": project_id,
                "name": name,
                "projectResources": {
                    "resources": [{"localFolder": {"folderUri": folder_uri}}]
                },
            }
        ),
        encoding="utf-8",
    )


def _extract_db_timestamps(db_path: Path) -> Dict[str, Any]:
    con = sqlite3.connect(str(db_path))
    try:
        row = con.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        traj_fields = wire_mod.parse_wire_fields(bytes(row[0]))
        traj_created = None
        traj_proj = None
        traj_extra = None
        for fn, wt, val in traj_fields:
            if fn == 2 and wt == 2:
                traj_created = wire_mod.parse_protobuf_timestamp(val)
            elif fn == 18 and wt == 2:
                traj_proj = val.decode("utf-8")
            elif fn == 99 and wt == 2:
                traj_extra = val

        step_meta_ts: List[Dict[int, Tuple[int, int]]] = []
        payload_f5_ts: List[Dict[int, Tuple[int, int]]] = []
        payload_bodies: List[bytes] = []
        for meta_b, payload_b in con.execute("SELECT metadata, step_payload FROM steps ORDER BY idx"):
            md: Dict[int, Tuple[int, int]] = {}
            for fn, wt, val in wire_mod.parse_wire_fields(bytes(meta_b)):
                if wt == 2 and fn in sync_mod.STEP_METADATA_TIMESTAMP_FIELDS:
                    ts = wire_mod.parse_protobuf_timestamp(val)
                    if ts:
                        md[fn] = ts
            step_meta_ts.append(md)

            pd: Dict[int, Tuple[int, int]] = {}
            for fn, wt, val in wire_mod.parse_wire_fields(bytes(payload_b)):
                if fn == 5 and wt == 2:
                    for sfn, swt, sval in wire_mod.parse_wire_fields(val):
                        if swt == 2 and sfn in sync_mod.STEP_METADATA_TIMESTAMP_FIELDS:
                            ts = wire_mod.parse_protobuf_timestamp(sval)
                            if ts:
                                pd[sfn] = ts
                elif fn == 14 and wt == 2:
                    payload_bodies.append(val)
            payload_f5_ts.append(pd)

        return {
            "traj_created": traj_created,
            "traj_proj": traj_proj,
            "traj_extra": traj_extra,
            "step_meta_ts": step_meta_ts,
            "payload_f5_ts": payload_f5_ts,
            "payload_bodies": payload_bodies,
        }
    finally:
        con.close()


class _MockLSServer:
    """In-process mock for local product.v1.ConversationService RPCs."""

    def __init__(self, app_dir: Path, csrf: str = "test-csrf-token") -> None:
        self.app_dir = app_dir
        self.csrf = csrf
        self.calls: List[Tuple[str, Dict[str, Any]]] = []
        self.pbtxt_snapshots_at_update: Dict[str, str] = {}
        self.annotations_store: Dict[str, Dict[str, Any]] = {}
        self.fail_methods: set[str] = set()
        self._server: Optional[http.server.ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> str:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def do_POST(self) -> None:
                if self.headers.get("x-antigravity-csrf-token") != parent.csrf:
                    self.send_response(403)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                method = self.path.rsplit("/", 1)[-1]
                parent.calls.append((method, body))

                if method in parent.fail_methods:
                    self.send_response(500)
                    self.end_headers()
                    return

                cid = body.get("conversationId", "")
                if method == "UpdateConversation":
                    ann_file = parent.app_dir / "annotations" / f"{cid}.pbtxt"
                    parent.pbtxt_snapshots_at_update[cid] = (
                        ann_file.read_text(encoding="utf-8") if ann_file.exists() else ""
                    )
                    cur = dict(parent.annotations_store.get(cid, {}))
                    for k, v in (body.get("annotations") or {}).items():
                        cur[k] = v
                    parent.annotations_store[cid] = cur
                    resp = {"conversationId": cid, "annotations": cur}
                elif method == "GetConversation":
                    resp = {
                        "conversationId": cid,
                        "annotations": parent.annotations_store.get(cid, {}),
                    }
                elif method == "DeleteConversation":
                    parent.annotations_store.pop(cid, None)
                    for p in (
                        parent.app_dir / "conversations" / f"{cid}.db",
                        parent.app_dir / "annotations" / f"{cid}.pbtxt",
                    ):
                        if p.exists():
                            p.unlink()
                    resp = {}
                else:
                    resp = {}

                out = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"127.0.0.1:{port}"

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class TestProtoWireTimestamps(unittest.TestCase):
    def test_shift_preserves_nanos_and_other_fields(self) -> None:
        orig_sec = 1_796_887_414
        orig_nanos = 394_247_300
        blob = _build_metadata_blob(
            cascade_id="abc-123",
            created_sec=orig_sec,
            created_nanos=orig_nanos,
            project_id="proj-1",
            extra_unknown_bytes=b"opaque-binary-data",
        )
        shift = 10 * sync_mod.SECONDS_PER_YEAR
        shifted, max_sec = wire_mod.shift_nested_timestamp_fields(blob, {2}, shift)
        self.assertEqual(max_sec, orig_sec - shift)

        fields = wire_mod.parse_wire_fields(shifted)
        by_fn = {fn: (wt, val) for fn, wt, val in fields}
        self.assertEqual(wire_mod.parse_protobuf_timestamp(by_fn[2][1]), (orig_sec - shift, orig_nanos))
        self.assertEqual(by_fn[6][1], b"abc-123")
        self.assertEqual(by_fn[18][1], b"proj-1")
        self.assertEqual(by_fn[25][1], 1)
        self.assertEqual(by_fn[99][1], b"opaque-binary-data")

    def test_shift_clamps_to_min_epoch(self) -> None:
        old_ts = _encode_timestamp(950_000_000, 42)
        shifted, eff = wire_mod.shift_protobuf_timestamp(old_ts, 315_360_000)
        self.assertEqual(eff, wire_mod.MIN_TIMESTAMP_EPOCH)
        self.assertEqual(wire_mod.parse_protobuf_timestamp(shifted), (wire_mod.MIN_TIMESTAMP_EPOCH, 42))

    def test_shift_zero_is_byte_identical(self) -> None:
        sm = _build_step_metadata(1_796_000_000, nanos=777)
        sp = _build_step_payload(14, sm)
        out, max_sec = wire_mod.shift_step_payload_timestamps(
            sp, sync_mod.STEP_METADATA_TIMESTAMP_FIELDS, 0
        )
        self.assertEqual(out, sp)
        self.assertEqual(max_sec, 1_796_000_004)


class TestHotConfigLoader(unittest.TestCase):
    def test_hot_reload_and_malformed_json_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cli_sync_config.json"
            loader = sync_mod.HotConfigLoader(cfg_path)

            # Missing file -> defaults
            cfg, changed, err = loader.load_if_changed(quiet=True)
            self.assertFalse(changed)
            self.assertIsNone(err)
            self.assertTrue(cfg["enabled"])
            self.assertFalse(cfg["auto_mark_read"])

            # Write valid custom config
            cfg_path.write_text(
                json.dumps(
                    {
                        "auto_mark_read": True,
                        "sort_to_bottom": True,
                        "sort_to_bottom_years": 15,
                        "project_routing": "standalone",
                        "filters": {
                            "min_steps": 3,
                            "exclude_non_interactive": True,
                            "exclude_title_regex": ["^secret", "[broken-regex"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            cfg, changed, err = loader.load_if_changed(quiet=True)
            self.assertTrue(changed)
            self.assertIsNone(err)
            self.assertTrue(cfg["auto_mark_read"])
            self.assertEqual(cfg["sort_to_bottom_years"], 15)
            self.assertEqual(cfg["project_routing"], "standalone")
            self.assertEqual(cfg["filters"]["min_steps"], 3)
            # Invalid regex safely dropped while valid regex retained
            self.assertEqual(cfg["filters"]["exclude_title_regex"], ["^secret"])

            # No change -> unchanged
            _, changed2, err2 = loader.load_if_changed(quiet=True)
            self.assertFalse(changed2)
            self.assertIsNone(err2)

            # Malformed JSON -> keeps last valid config, never crashes
            time.sleep(0.02)
            cfg_path.write_text("{broken json", encoding="utf-8")
            cfg3, changed3, err3 = loader.load_if_changed(quiet=True)
            self.assertFalse(changed3)
            self.assertIsNotNone(err3)
            self.assertTrue(cfg3["auto_mark_read"])
            self.assertEqual(cfg3["sort_to_bottom_years"], 15)

            # Delete file -> reverts cleanly to defaults
            cfg_path.unlink()
            cfg4, changed4, err4 = loader.load_if_changed(quiet=True)
            self.assertTrue(changed4)
            self.assertIsNone(err4)
            self.assertFalse(cfg4["auto_mark_read"])

    def test_cli_override_precedence(self) -> None:
        parser = sync_mod.build_arg_parser()
        base = sync_mod.default_config()
        base["auto_mark_read"] = True
        base["sort_to_bottom"] = False
        base["project_routing"] = "standalone"

        args = parser.parse_args(
            ["--no-auto-mark-read", "--sort-to-bottom", "--sort-to-bottom-years", "12", "--keep-project"]
        )
        merged = sync_mod.merge_cli_overrides(base, args)
        self.assertFalse(merged["auto_mark_read"])
        self.assertTrue(merged["sort_to_bottom"])
        self.assertEqual(merged["sort_to_bottom_years"], 12)
        self.assertEqual(merged["project_routing"], "keep")


class TestPbtxtPatch(unittest.TestCase):
    def test_patch_preserves_other_fields_and_clears_multiline_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "test.pbtxt"
            p.write_text(
                'title:"My Custom Title"\n'
                "starred:true\n"
                "pinned:true\n"
                "marked_as_unread:true\n"
                'tags:"user-keep"\n'
                'conversation_group_id:"grp-1"\n'
                "last_user_view_time: {\n"
                "  seconds: 1000\n"
                "  nanos: 5\n"
                "}\n",
                encoding="utf-8",
            )
            sync_mod.patch_pbtxt_file(
                p,
                last_user_view_sec=2_000_000_000,
                clear_marked_as_unread=True,
                inbox_resolved_sec=2_000_000_000,
                add_tags=["cli-sync"],
            )
            txt = p.read_text(encoding="utf-8")
            self.assertIn('title:"My Custom Title"', txt)
            self.assertIn("starred:true", txt)
            self.assertIn("pinned:true", txt)
            self.assertIn('conversation_group_id:"grp-1"', txt)
            self.assertNotIn("marked_as_unread", txt)
            self.assertNotIn("seconds: 1000", txt)
            self.assertIn("last_user_view_time:{seconds:2000000000 nanos:0}", txt)
            self.assertIn("inbox_resolved_at:{seconds:2000000000 nanos:0}", txt)
            self.assertIn('tags:"user-keep"', txt)
            self.assertIn('tags:"cli-sync"', txt)

            meta = sync_mod.read_pbtxt_metadata(p)
            self.assertEqual(meta["title"], "My Custom Title")
            self.assertTrue(meta["starred"])
            self.assertTrue(meta["pinned"])
            self.assertNotIn("marked_as_unread", meta)
            self.assertEqual(meta["last_user_view_time_sec"], 2_000_000_000)
            self.assertEqual(meta["inbox_resolved_at_sec"], 2_000_000_000)
            self.assertEqual(meta["tags"], ["user-keep", "cli-sync"])

    def test_patch_single_line_pbtxt_with_octal_and_embedded_keywords(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "single_line.pbtxt"
            # Mimics real single-line prototext output with octal UTF-8 and quoted keywords
            p.write_text(
                'title:"hello \\"archived:true\\" \\346\\270\\254\\350\\251\\246" '
                'archived:true starred:true marked_as_unread:true '
                'last_user_view_time:{seconds:1000 nanos:0} '
                'tags:"user-tag"\n',
                encoding="utf-8",
            )
            meta_before = sync_mod.read_pbtxt_metadata(p)
            self.assertEqual(meta_before["title"], 'hello "archived:true" 測試')
            self.assertTrue(meta_before["archived"])
            self.assertTrue(meta_before["starred"])
            self.assertTrue(meta_before["marked_as_unread"])
            self.assertEqual(meta_before["last_user_view_time_sec"], 1000)
            self.assertEqual(meta_before["tags"], ["user-tag"])

            sync_mod.patch_pbtxt_file(
                p,
                last_user_view_sec=2_000_000_000,
                clear_marked_as_unread=True,
                archived=False,
                add_tags=["cli-sync"],
            )
            txt = p.read_text(encoding="utf-8")
            self.assertEqual(txt.count("last_user_view_time"), 1)
            self.assertNotIn("marked_as_unread", txt)
            self.assertNotIn("seconds:1000", txt)
            self.assertIn("starred:true", txt)
            meta_after = sync_mod.read_pbtxt_metadata(p)
            self.assertEqual(meta_after["title"], 'hello "archived:true" 測試')
            self.assertNotIn("archived", meta_after)
            self.assertTrue(meta_after["starred"])
            self.assertNotIn("marked_as_unread", meta_after)
            self.assertEqual(meta_after["last_user_view_time_sec"], 2_000_000_000)
            self.assertEqual(meta_after["tags"], ["user-tag", "cli-sync"])


class TestSyncReadabilityAndSafety(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_sync_test_")
        self.gemini_dir = Path(self._tmp.name)
        self.app_dir = self.gemini_dir / "antigravity"
        self.cli_dir = self.gemini_dir / "antigravity-cli"
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.cli_dir.mkdir(parents=True, exist_ok=True)

        self._orig_env = {
            k: os.environ.get(k)
            for k in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_CSRF_TOKEN")
        }
        for k in self._orig_env:
            os.environ.pop(k, None)

        self.mock_ls = _MockLSServer(self.app_dir)
        self.ls_addr = self.mock_ls.start()

    def tearDown(self) -> None:
        self.mock_ls.stop()
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _enable_mock_ls_env(self) -> None:
        os.environ["ANTIGRAVITY_LS_ADDRESS"] = self.ls_addr
        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = self.mock_ls.csrf

    def test_sort_to_bottom_shifts_all_three_locations_and_preserves_order_and_source(self) -> None:
        self._enable_mock_ls_env()
        ts_newer = 1_796_887_400
        ts_older = ts_newer - 3600

        id_new, db_new = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=ts_newer, step_count=2, include_user_input_step=True
        )
        id_old, db_old = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=ts_older, step_count=2, include_user_input_step=False
        )
        sha_new_before = hashlib.sha256(db_new.read_bytes()).hexdigest()
        sha_old_before = hashlib.sha256(db_old.read_bytes()).hexdigest()

        cfg = sync_mod.default_config()
        cfg["sort_to_bottom"] = True
        cfg["sort_to_bottom_years"] = 10
        cfg["auto_mark_read"] = True
        cfg["inbox_auto_resolve"] = True

        stats = sync_mod.run_sync_pass(
            gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg
        )
        self.assertEqual(stats["created"], 2)
        self.assertEqual(stats["hot_reloaded"], 2)

        # Source CLI DBs must be completely untouched
        self.assertEqual(hashlib.sha256(db_new.read_bytes()).hexdigest(), sha_new_before)
        self.assertEqual(hashlib.sha256(db_old.read_bytes()).hexdigest(), sha_old_before)

        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        app_new = self.app_dir / "conversations" / f"{imap[id_new]['app_uuid']}.db"
        app_old = self.app_dir / "conversations" / f"{imap[id_old]['app_uuid']}.db"

        info_new = _extract_db_timestamps(app_new)
        info_old = _extract_db_timestamps(app_old)

        shift = 10 * sync_mod.SECONDS_PER_YEAR
        # 1) trajectory_metadata_blob.f2
        self.assertEqual(info_new["traj_created"], (ts_newer - shift, 123456789))
        self.assertEqual(info_old["traj_created"], (ts_older - shift, 123456789))
        self.assertEqual(info_new["traj_created"][0] - info_old["traj_created"][0], 3600)
        # Unknown metadata field preserved losslessly
        self.assertEqual(info_new["traj_extra"], b"keep-me-intact")

        # 2) steps.metadata & 3) steps.step_payload.f5 both shifted identically
        for idx in range(2):
            expected_base = ts_newer + 10 * (idx + 1) - shift
            self.assertEqual(info_new["step_meta_ts"][idx][1][0], expected_base)
            self.assertEqual(info_new["payload_f5_ts"][idx][1][0], expected_base)
            self.assertEqual(info_new["step_meta_ts"][idx][8][0], expected_base + 3)
            self.assertEqual(info_new["payload_f5_ts"][idx][8][0], expected_base + 3)
            self.assertEqual(info_new["step_meta_ts"][idx][32][0], expected_base - 1)
            self.assertEqual(info_new["payload_f5_ts"][idx][32][0], expected_base - 1)
        self.assertEqual(info_new["payload_bodies"], [b"payload-body-preserved", b"payload-body-preserved"])

        # Relative ordering across step timestamps strictly preserved (3600s apart)
        self.assertEqual(
            info_new["payload_f5_ts"][1][8][0] - info_old["payload_f5_ts"][1][8][0], 3600
        )

        # Verify auto_mark_read & inbox_auto_resolve were written BEFORE UpdateConversation
        app_new_uuid = imap[id_new]["app_uuid"]
        snap_pbtxt = self.mock_ls.pbtxt_snapshots_at_update[app_new_uuid]
        self.assertIn("last_user_view_time:", snap_pbtxt)
        self.assertIn("inbox_resolved_at:", snap_pbtxt)
        meta_pbtxt = sync_mod.read_pbtxt_metadata(self.app_dir / "annotations" / f"{app_new_uuid}.pbtxt")
        self.assertGreaterEqual(meta_pbtxt["last_user_view_time_sec"], info_new["payload_f5_ts"][1][8][0])

    def test_mark_imported_read_in_place_without_changing_uuid(self) -> None:
        self._enable_mock_ls_env()
        cid, _ = _create_synthetic_cli_conv(self.gemini_dir, created_sec=1_796_500_000)
        cfg = sync_mod.default_config()
        cfg["auto_mark_read"] = False
        sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)

        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        app_uuid = imap[cid]["app_uuid"]
        ann_path = self.app_dir / "annotations" / f"{app_uuid}.pbtxt"
        # Simulate user starring + marking unread in App
        with open(ann_path, "a", encoding="utf-8") as fh:
            fh.write("starred:true\nmarked_as_unread:true\n")

        self.mock_ls.calls.clear()
        res = sync_mod.run_batch_action(
            action="mark_imported_read",
            gemini_dir=self.gemini_dir,
            cfg=cfg,
            params={"inbox_auto_resolve": True},
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["stats"]["updated"], 1)
        self.assertEqual(res["stats"]["hot_reloaded"], 1)

        # Same UUID preserved, marked_as_unread removed, starred preserved, UpdateConversation({}) called
        imap2 = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertEqual(imap2[cid]["app_uuid"], app_uuid)
        meta = sync_mod.read_pbtxt_metadata(ann_path)
        self.assertTrue(meta.get("starred"))
        self.assertNotIn("marked_as_unread", meta)
        self.assertGreaterEqual(meta["last_user_view_time_sec"], 1_796_500_060)
        self.assertGreaterEqual(meta["inbox_resolved_at_sec"], 1_796_500_060)
        self.assertEqual(
            self.mock_ls.calls[-1],
            ("UpdateConversation", {"conversationId": app_uuid, "annotations": {}}),
        )

    def test_filters_project_routing_and_hide_show_imported(self) -> None:
        self._enable_mock_ls_env()
        _register_app_project(self.gemini_dir, "proj-alpha", "Alpha App", "file:///C:/work/alpha")
        _register_app_project(self.gemini_dir, "proj-beta", "Beta Tool", "file:///C:/work/beta")

        # 1) Interactive in Alpha (should import)
        c_keep, _ = _create_synthetic_cli_conv(
            self.gemini_dir,
            workspace_uri="file:///C:/work/alpha/sub",
            interaction_mode=1,
            step_count=3,
            preview="Refactor auth flow",
        )
        # 2) Non-interactive (-p) in Alpha (filtered when exclude_non_interactive=True)
        c_nonint, _ = _create_synthetic_cli_conv(
            self.gemini_dir,
            workspace_uri="file:///C:/work/alpha",
            interaction_mode=2,
            step_count=3,
            preview="One-shot script",
        )
        # 3) Excluded project Beta
        c_beta, _ = _create_synthetic_cli_conv(
            self.gemini_dir,
            workspace_uri="file:///C:/work/beta",
            interaction_mode=1,
            step_count=3,
            preview="Beta task",
        )
        # 4) Excluded workspace pattern
        c_scratch, _ = _create_synthetic_cli_conv(
            self.gemini_dir,
            workspace_uri="file:///C:/tmp/scratch-lab",
            interaction_mode=1,
            step_count=3,
            preview="Scratch experiment",
        )
        # 5) Excluded title regex
        c_regex, _ = _create_synthetic_cli_conv(
            self.gemini_dir,
            workspace_uri="file:///C:/work/alpha",
            interaction_mode=1,
            step_count=3,
            preview="SMOKE-TEST ignore me",
        )
        # 6) Unmatched workspace (tests fallback_unmatched_to_standalone)
        c_unmatched, _ = _create_synthetic_cli_conv(
            self.gemini_dir,
            workspace_uri="file:///C:/work/other-repo",
            interaction_mode=1,
            step_count=3,
            preview="Unmatched repo session",
        )

        cfg = sync_mod.default_config()
        cfg["archive_on_import"] = True
        cfg["import_tags"] = ["cli-sync"]
        cfg["filters"]["exclude_non_interactive"] = True
        cfg["filters"]["exclude_projects"] = ["Beta Tool"]
        cfg["filters"]["exclude_workspace_patterns"] = ["*/tmp/*"]
        cfg["filters"]["exclude_title_regex"] = [r"^smoke-test"]

        stats = sync_mod.run_sync_pass(
            gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg
        )
        self.assertEqual(stats["created"], 2)
        self.assertEqual(stats["skipped_filtered"], 4)

        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertIn(c_keep, imap)
        self.assertIn(c_unmatched, imap)
        self.assertNotIn(c_nonint, imap)
        self.assertNotIn(c_beta, imap)
        self.assertNotIn(c_scratch, imap)
        self.assertNotIn(c_regex, imap)

        # Verify project routing: Alpha mapped, unmatched fell back to outside-of-project
        self.assertEqual(imap[c_keep]["target_project_id"], "proj-alpha")
        self.assertEqual(imap[c_unmatched]["target_project_id"], sync_mod.STANDALONE_PROJECT_ID)
        unmatched_db = self.app_dir / "conversations" / f"{imap[c_unmatched]['app_uuid']}.db"
        self.assertEqual(_extract_db_timestamps(unmatched_db)["traj_proj"], sync_mod.STANDALONE_PROJECT_ID)

        # Verify archived on import + tag
        keep_aid = imap[c_keep]["app_uuid"]
        self.assertTrue(self.mock_ls.annotations_store[keep_aid]["archived"])
        self.assertIn("cli-sync", self.mock_ls.annotations_store[keep_aid]["tags"])

        # Delete one copy in App; batch show_imported must respect deletion and only unarchive the remaining one
        unmatched_aid = imap[c_unmatched]["app_uuid"]
        (self.app_dir / "conversations" / f"{unmatched_aid}.db").unlink()

        res_show = sync_mod.run_batch_action(
            action="show_imported", gemini_dir=self.gemini_dir, cfg=cfg
        )
        self.assertEqual(res_show["stats"]["updated"], 1)
        self.assertEqual(res_show["stats"]["skipped_deleted"], 1)
        self.assertFalse(self.mock_ls.annotations_store[keep_aid]["archived"])
        self.assertFalse((self.app_dir / "conversations" / f"{unmatched_aid}.db").exists())

        res_hide = sync_mod.run_batch_action(
            action="hide_imported", gemini_dir=self.gemini_dir, cfg=cfg
        )
        self.assertEqual(res_hide["stats"]["updated"], 1)
        self.assertTrue(self.mock_ls.annotations_store[keep_aid]["archived"])

    def test_project_routing_standalone_and_dedicated(self) -> None:
        _register_app_project(self.gemini_dir, "proj-cli", "CLI Bucket", "file:///C:/work/cli-bucket")
        c1, _ = _create_synthetic_cli_conv(self.gemini_dir, workspace_uri="file:///C:/work/any")

        cfg = sync_mod.default_config()
        cfg["project_routing"] = "standalone"
        sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids={c1}, config=cfg)
        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertEqual(imap[c1]["target_project_id"], "outside-of-project")

        # Now apply_existing with dedicated project routing
        cfg["project_routing"] = "dedicated"
        cfg["dedicated_project_id"] = "proj-cli"
        res = sync_mod.run_batch_action(action="apply_existing", gemini_dir=self.gemini_dir, cfg=cfg)
        self.assertEqual(res["stats"]["updated"], 1)
        imap2 = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertEqual(imap2[c1]["target_project_id"], "proj-cli")
        app_db = self.app_dir / "conversations" / f"{imap2[c1]['app_uuid']}.db"
        self.assertEqual(_extract_db_timestamps(app_db)["traj_proj"], "proj-cli")

    def test_apply_sort_to_bottom_hot_replace_restore_and_divergence_guard(self) -> None:
        self._enable_mock_ls_env()
        orig_ts = 1_796_900_000
        c_normal, _ = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=orig_ts, step_count=2, brain_files={"notes.md": "hello"}
        )
        c_diverged, _ = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=orig_ts, step_count=2
        )

        cfg = sync_mod.default_config()
        cfg["sort_to_bottom"] = False
        sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)

        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        old_normal_aid = imap[c_normal]["app_uuid"]
        diverged_aid = imap[c_diverged]["app_uuid"]

        # Customize annotations on normal conversation in App
        self.mock_ls.annotations_store[old_normal_aid]["title"] = "User Renamed Title"
        self.mock_ls.annotations_store[old_normal_aid]["starred"] = True
        self.mock_ls.annotations_store[old_normal_aid]["tags"] = ["custom-tag"]

        # Simulate user adding a step inside App on c_diverged
        div_db = self.app_dir / "conversations" / f"{diverged_aid}.db"
        con = sqlite3.connect(str(div_db))
        con.execute("INSERT INTO steps VALUES (2, 14, 2, ?, ?, 0)", (b"", b""))
        con.commit()
        con.close()

        # Enable sort_to_bottom and apply to existing -> normal Hot-Replaced, diverged skipped!
        cfg["sort_to_bottom"] = True
        cfg["sort_to_bottom_years"] = 10
        res = sync_mod.run_batch_action(
            action="apply_sort_to_bottom", gemini_dir=self.gemini_dir, cfg=cfg
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["stats"]["updated"], 1)
        self.assertEqual(res["stats"]["hot_replaced"], 1)
        self.assertEqual(res["stats"]["skipped_diverged"], 1)

        imap2 = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        new_normal_aid = imap2[c_normal]["app_uuid"]
        self.assertNotEqual(new_normal_aid, old_normal_aid)
        self.assertFalse((self.app_dir / "conversations" / f"{old_normal_aid}.db").exists())
        self.assertTrue((self.app_dir / "conversations" / f"{new_normal_aid}.db").exists())
        self.assertEqual(imap2[c_diverged]["app_uuid"], diverged_aid)

        # Preserved title, starred, custom tag, and brain file
        ann_new = self.mock_ls.annotations_store[new_normal_aid]
        self.assertEqual(ann_new["title"], "User Renamed Title")
        self.assertTrue(ann_new["starred"])
        self.assertIn("custom-tag", ann_new["tags"])
        self.assertIn("cli-sync", ann_new["tags"])
        self.assertEqual(
            (self.app_dir / "brain" / new_normal_aid / "notes.md").read_text(encoding="utf-8"),
            "hello",
        )

        # Verify shifted timestamp
        shifted_info = _extract_db_timestamps(self.app_dir / "conversations" / f"{new_normal_aid}.db")
        self.assertEqual(shifted_info["traj_created"][0], orig_ts - 10 * sync_mod.SECONDS_PER_YEAR)

        # Now restore_timestamps -> back to exact original timestamp via Hot-Replace
        res_restore = sync_mod.run_batch_action(
            action="restore_timestamps", gemini_dir=self.gemini_dir, cfg=cfg
        )
        self.assertEqual(res_restore["stats"]["updated"], 1)
        self.assertEqual(res_restore["stats"]["hot_replaced"], 1)
        imap3 = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        restored_aid = imap3[c_normal]["app_uuid"]
        restored_info = _extract_db_timestamps(self.app_dir / "conversations" / f"{restored_aid}.db")
        self.assertEqual(restored_info["traj_created"][0], orig_ts)

    def test_hot_replace_failure_rolls_back_cleanly(self) -> None:
        self._enable_mock_ls_env()
        cid, cli_db = _create_synthetic_cli_conv(self.gemini_dir, step_count=2)
        cfg = sync_mod.default_config()
        sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)

        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        orig_app_uuid = imap[cid]["app_uuid"]

        # Append a step to CLI DB and simulate LS UpdateConversation outage
        con = sqlite3.connect(str(cli_db))
        sm = _build_step_metadata(1_796_000_100)
        con.execute("INSERT INTO steps VALUES (2, 15, 2, ?, ?, 0)", (sm, _build_step_payload(15, sm)))
        con.commit()
        con.close()

        self.mock_ls.fail_methods.add("UpdateConversation")
        stats = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats["errors"], 1)

        # Old DB untouched, no duplicate .db left behind
        db_files = list((self.app_dir / "conversations").glob("*.db"))
        self.assertEqual([p.stem for p in db_files], [orig_app_uuid])

    def test_disabled_config_and_active_wal_guard(self) -> None:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini_dir, step_count=2)
        cfg = sync_mod.default_config()
        cfg["enabled"] = False
        stats = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats["created"], 0)

        # Enable, but simulate active CLI session with -wal file
        cfg["enabled"] = True
        wal_path = Path(str(cli_db) + "-wal")
        wal_path.write_bytes(b"active-wal")
        stats2 = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats2["created"], 0)
        self.assertEqual(stats2["skipped_active"], 1)
        wal_path.unlink()

        stats3 = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats3["created"], 1)

    def test_status_reporter_and_action_queue_helpers(self) -> None:
        status_path = self.app_dir / sync_mod.STATUS_FILENAME
        reporter = sync_mod.StatusReporter(status_path)
        payload = {"watching": True, "enabled": True}
        reporter.write(payload)
        st1 = status_path.stat()
        time.sleep(0.02)
        # Identical payload must NOT rewrite file (SSD write guard)
        reporter.write(payload)
        st2 = status_path.stat()
        self.assertEqual(st1.st_mtime_ns, st2.st_mtime_ns)

        # Changed payload DOES rewrite
        reporter.write({"watching": True, "enabled": False})
        data = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertFalse(data["enabled"])

        # Action queue consumption removes file immediately
        req_path = self.app_dir / sync_mod.ACTION_REQUEST_FILENAME
        req_path.write_text(json.dumps({"request_id": "r1", "action": "hide_imported"}), encoding="utf-8")
        consumed = sync_mod.consume_action_request(req_path)
        self.assertIsNotNone(consumed)
        assert consumed is not None
        self.assertEqual(consumed[0]["action"], "hide_imported")
        self.assertIsNone(consumed[1])
        self.assertFalse(req_path.exists())

    def test_continued_cli_hot_replace_preserves_unarchived_and_user_edits(self) -> None:
        self._enable_mock_ls_env()
        cid, cli_db = _create_synthetic_cli_conv(self.gemini_dir, step_count=2)
        cfg = sync_mod.default_config()
        cfg["archive_on_import"] = True
        sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)

        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        old_aid = imap[cid]["app_uuid"]
        self.assertTrue(self.mock_ls.annotations_store[old_aid]["archived"])

        # User unarchives & renames in App (protobuf3 JSON omits archived:false or sets False)
        self.mock_ls.annotations_store[old_aid]["archived"] = False
        self.mock_ls.annotations_store[old_aid]["title"] = "Kept Active In App"
        self.mock_ls.annotations_store[old_aid]["starred"] = True
        sync_mod.patch_pbtxt_file(
            self.app_dir / "annotations" / f"{old_aid}.pbtxt",
            title="Kept Active In App",
            archived=False,
        )

        # CLI resumes and adds a step
        con = sqlite3.connect(str(cli_db))
        sm = _build_step_metadata(1_796_000_200)
        con.execute("INSERT INTO steps VALUES (2, 15, 2, ?, ?, 0)", (sm, _build_step_payload(15, sm)))
        con.commit()
        con.close()

        stats = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats["updated"], 1)
        imap2 = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        new_aid = imap2[cid]["app_uuid"]
        self.assertNotEqual(new_aid, old_aid)
        self.assertEqual(self.mock_ls.annotations_store[new_aid]["title"], "Kept Active In App")
        self.assertTrue(self.mock_ls.annotations_store[new_aid]["starred"])
        self.assertFalse(self.mock_ls.annotations_store[new_aid].get("archived", False))

    def test_include_whitelists_and_interaction_modes_filter(self) -> None:
        _register_app_project(self.gemini_dir, "proj-a", "Project A", "file:///C:/work/proj-a")
        _register_app_project(self.gemini_dir, "proj-b", "Project B", "file:///C:/work/proj-b")

        c_ok, _ = _create_synthetic_cli_conv(
            self.gemini_dir, workspace_uri="file:///C:/work/proj-a/core", interaction_mode=1, step_count=4
        )
        _create_synthetic_cli_conv(
            self.gemini_dir, workspace_uri="file:///C:/work/proj-a/core", interaction_mode=2, step_count=4
        )
        _create_synthetic_cli_conv(
            self.gemini_dir, workspace_uri="file:///C:/work/proj-b/core", interaction_mode=1, step_count=4
        )
        _create_synthetic_cli_conv(
            self.gemini_dir, workspace_uri="file:///C:/work/proj-a/other", interaction_mode=1, step_count=4
        )
        _create_synthetic_cli_conv(
            self.gemini_dir, workspace_uri="file:///C:/work/proj-a/core", interaction_mode=1, step_count=2
        )

        cfg = sync_mod.default_config()
        cfg["filters"]["min_steps"] = 4
        cfg["filters"]["interaction_modes"] = [1]
        cfg["filters"]["include_projects"] = ["Project A"]
        cfg["filters"]["include_workspace_patterns"] = ["*/core"]

        stats = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats["created"], 1)
        self.assertEqual(stats["skipped_min_steps"], 1)
        self.assertEqual(stats["skipped_filtered"], 3)
        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertEqual(list(imap.keys()), [c_ok])

    def test_cli_init_config_show_config_and_batch_flags(self) -> None:
        self._enable_mock_ls_env()
        cid, _ = _create_synthetic_cli_conv(self.gemini_dir, step_count=2)

        rc = sync_mod.main(["--gemini-dir", str(self.gemini_dir), "--init-config"])
        self.assertEqual(rc, 0)
        cfg_path = self.app_dir / sync_mod.CONFIG_FILENAME
        self.assertTrue(cfg_path.exists())

        rc2 = sync_mod.main(["--gemini-dir", str(self.gemini_dir), "--show-config"])
        self.assertEqual(rc2, 0)

        rc3 = sync_mod.main(
            ["--gemini-dir", str(self.gemini_dir), "--apply", "--auto-mark-read", "--hot-reload"]
        )
        self.assertEqual(rc3, 0)

        rc4 = sync_mod.main(["--gemini-dir", str(self.gemini_dir), "--hide-imported"])
        self.assertEqual(rc4, 0)
        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        aid = imap[cid]["app_uuid"]
        self.assertTrue(self.mock_ls.annotations_store[aid]["archived"])

        rc5 = sync_mod.main(["--gemini-dir", str(self.gemini_dir), "--show-imported"])
        self.assertEqual(rc5, 0)
        self.assertFalse(self.mock_ls.annotations_store[aid]["archived"])

        # Apply sort-to-bottom via CLI, then restore via --restore-timestamps
        rc6 = sync_mod.main(
            ["--gemini-dir", str(self.gemini_dir), "--apply-sort-to-bottom", "--sort-to-bottom", "--sort-to-bottom-years", "12"]
        )
        self.assertEqual(rc6, 0)
        imap_b = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertTrue(imap_b[cid]["sort_to_bottom"])
        self.assertEqual(imap_b[cid]["sort_to_bottom_years"], 12)

        rc7 = sync_mod.main(["--gemini-dir", str(self.gemini_dir), "--restore-timestamps"])
        self.assertEqual(rc7, 0)
        imap_r = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertFalse(imap_r[cid]["sort_to_bottom"])

        # --apply-existing --sync-archive respects --archive-on-import
        rc8 = sync_mod.main(
            ["--gemini-dir", str(self.gemini_dir), "--apply-existing", "--sync-archive", "--archive-on-import"]
        )
        self.assertEqual(rc8, 0)
        aid_final = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)[cid]["app_uuid"]
        self.assertTrue(self.mock_ls.annotations_store[aid_final]["archived"])

    def test_single_instance_lock_waits_for_handoff_and_times_out(self) -> None:
        lock_path = self.app_dir / "handoff.lock"
        lock1 = sync_mod.SingleInstanceLock(lock_path)
        self.assertTrue(lock1.acquire())
        try:
            # Without waiting, second lock fails immediately
            lock_fast = sync_mod.SingleInstanceLock(lock_path)
            self.assertFalse(lock_fast.acquire(wait_seconds=0.0))

            # Short wait still held -> times out cleanly
            lock_timeout = sync_mod.SingleInstanceLock(lock_path)
            self.assertFalse(lock_timeout.acquire(wait_seconds=0.15, poll_interval=0.04))

            # Release first lock asynchronously while second waits -> smooth handoff
            def _release_soon() -> None:
                time.sleep(0.18)
                lock1.release()

            t = threading.Thread(target=_release_soon, daemon=True)
            t.start()
            lock2 = sync_mod.SingleInstanceLock(lock_path)
            try:
                self.assertTrue(lock2.acquire(wait_seconds=2.0, poll_interval=0.05))
            finally:
                lock2.release()
                t.join(timeout=2.0)
        finally:
            lock1.release()

    def test_new_import_with_cli_pbtxt_title_preserves_cli_prefix(self) -> None:
        self._enable_mock_ls_env()
        cid, cli_db = _create_synthetic_cli_conv(
            self.gemini_dir,
            step_count=2,
            pbtxt_title="My CLI Chat",
        )
        cfg = sync_mod.default_config()
        stats = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats["created"], 1)

        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        aid = imap[cid]["app_uuid"]
        self.assertEqual(imap[cid]["title"], "[CLI] My CLI Chat")
        self.assertEqual(
            sync_mod.read_title_from_pbtxt(self.app_dir / "annotations" / f"{aid}.pbtxt"),
            "[CLI] My CLI Chat",
        )
        self.assertEqual(self.mock_ls.annotations_store[aid]["title"], "[CLI] My CLI Chat")

        # If user renames in App and offline in-place update runs, keep the App title
        sync_mod.patch_pbtxt_file(
            self.app_dir / "annotations" / f"{aid}.pbtxt",
            title="Renamed In App",
        )
        con = sqlite3.connect(str(cli_db))
        sm = _build_step_metadata(1_796_000_300)
        con.execute("INSERT INTO steps VALUES (2, 15, 2, ?, ?, 0)", (sm, _build_step_payload(15, sm)))
        con.commit()
        con.close()

        cfg_offline = sync_mod.default_config()
        cfg_offline["hot_reload"] = False
        stats2 = sync_mod.run_sync_pass(
            gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg_offline
        )
        self.assertEqual(stats2["updated"], 1)
        self.assertEqual(
            sync_mod.read_title_from_pbtxt(self.app_dir / "annotations" / f"{aid}.pbtxt"),
            "Renamed In App",
        )

    def test_watch_daemon_hot_reloads_config_and_executes_action_queue(self) -> None:
        cid, _ = _create_synthetic_cli_conv(self.gemini_dir, created_sec=1_796_700_000, step_count=2)
        env = os.environ.copy()
        env["ANTIGRAVITY_LS_ADDRESS"] = self.ls_addr
        env["ANTIGRAVITY_CSRF_TOKEN"] = self.mock_ls.csrf

        proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(SCRIPTS_DIR / "cli_to_app_sync.py"),
                "--gemini-dir",
                str(self.gemini_dir),
                "--watch",
                "--interval",
                "60",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            status_path = self.app_dir / sync_mod.STATUS_FILENAME
            cfg_path = self.app_dir / sync_mod.CONFIG_FILENAME
            req_path = self.app_dir / sync_mod.ACTION_REQUEST_FILENAME

            # Wait for initial sync + status file
            deadline = time.monotonic() + 60.0
            status_obj: Dict[str, Any] = {}
            while time.monotonic() < deadline:
                if status_path.exists():
                    try:
                        status_obj = json.loads(status_path.read_text(encoding="utf-8"))
                        if status_obj.get("watching") and status_obj.get("last_sync_at"):
                            break
                    except Exception:
                        pass
                time.sleep(0.1)
            self.assertTrue(status_obj.get("watching"))
            imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
            self.assertIn(cid, imap)

            # Hot-reload config promptly (well inside the 60s interval; the generous deadline only absorbs a loaded machine)
            cfg_obj = sync_mod.default_config()
            cfg_obj["auto_mark_read"] = True
            cfg_obj["sort_to_bottom"] = True
            cfg_path.write_text(json.dumps(cfg_obj), encoding="utf-8")

            deadline = time.monotonic() + 30.0
            reloaded = False
            while time.monotonic() < deadline:
                try:
                    st = json.loads(status_path.read_text(encoding="utf-8"))
                    if st.get("active_config", {}).get("auto_mark_read") is True:
                        reloaded = True
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            self.assertTrue(reloaded, "Daemon did not hot-reload config promptly")

            # Write malformed JSON -> daemon must stay alive and keep last valid config
            time.sleep(0.05)
            cfg_path.write_text("{not-valid-json", encoding="utf-8")
            deadline = time.monotonic() + 30.0
            saw_err = False
            while time.monotonic() < deadline:
                try:
                    st = json.loads(status_path.read_text(encoding="utf-8"))
                    if st.get("config_error") and st.get("active_config", {}).get("auto_mark_read") is True:
                        saw_err = True
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            self.assertTrue(saw_err, "Daemon did not report config_error while preserving valid config")
            self.assertIsNone(proc.poll(), "Daemon crashed on malformed JSON")

            # Queue mark_imported_read action -> must execute promptly
            req_id = str(uuid.uuid4())
            req_path.write_text(
                json.dumps({"request_id": req_id, "action": "mark_imported_read", "params": {}}),
                encoding="utf-8",
            )
            deadline = time.monotonic() + 30.0
            act_done: Optional[Dict[str, Any]] = None
            while time.monotonic() < deadline:
                try:
                    st = json.loads(status_path.read_text(encoding="utf-8"))
                    la = st.get("last_action")
                    if isinstance(la, dict) and la.get("request_id") == req_id:
                        act_done = la
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            self.assertIsNotNone(act_done)
            assert act_done is not None
            self.assertEqual(act_done["status"], "ok")
            self.assertEqual(act_done["stats"]["updated"], 1)

            # Fix config with enabled=false, add two new CLI convs, and run sync_now with ids=[c_only]
            cfg_paused = sync_mod.default_config()
            cfg_paused["enabled"] = False
            cfg_path.write_text(json.dumps(cfg_paused), encoding="utf-8")
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    st = json.loads(status_path.read_text(encoding="utf-8"))
                    if st.get("enabled") is False and st.get("config_error") is None:
                        break
                except Exception:
                    pass
                time.sleep(0.1)

            c_only, _ = _create_synthetic_cli_conv(self.gemini_dir, created_sec=1_796_700_100, step_count=2)
            c_skip, _ = _create_synthetic_cli_conv(self.gemini_dir, created_sec=1_796_700_200, step_count=2)
            req_id2 = str(uuid.uuid4())
            req_path.write_text(
                json.dumps(
                    {"request_id": req_id2, "action": "sync_now", "params": {"ids": [c_only], "force": True}}
                ),
                encoding="utf-8",
            )
            deadline = time.monotonic() + 30.0
            act_done2: Optional[Dict[str, Any]] = None
            while time.monotonic() < deadline:
                try:
                    st = json.loads(status_path.read_text(encoding="utf-8"))
                    la = st.get("last_action")
                    if isinstance(la, dict) and la.get("request_id") == req_id2:
                        act_done2 = la
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            self.assertIsNotNone(act_done2)
            assert act_done2 is not None
            self.assertEqual(act_done2["status"], "ok")
            imap_after = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
            self.assertIn(c_only, imap_after)
            self.assertNotIn(c_skip, imap_after)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()

    def test_v12_max_age_days_and_max_imported_total_and_source_ts_recorded(self) -> None:
        self._enable_mock_ls_env()
        now = int(time.time())
        c_recent1, _ = _create_synthetic_cli_conv(self.gemini_dir, created_sec=now - 3600, step_count=2)
        c_recent2, _ = _create_synthetic_cli_conv(self.gemini_dir, created_sec=now - 7200, step_count=2)
        c_mid, _ = _create_synthetic_cli_conv(self.gemini_dir, created_sec=now - 86400 * 5, step_count=2)
        c_old, _ = _create_synthetic_cli_conv(self.gemini_dir, created_sec=now - 86400 * 40, step_count=2)

        # Ensure mtime order matches logical timestamps so newest are scanned first
        for offset_idx, cid in enumerate((c_recent1, c_recent2, c_mid, c_old)):
            p = self.cli_dir / "conversations" / f"{cid}.db"
            t_val = now - offset_idx * 1000
            os.utime(p, (t_val, t_val))

        cfg = sync_mod.default_config()
        cfg["sort_to_bottom"] = True
        cfg["sort_to_bottom_years"] = 10
        cfg["filters"]["max_age_days"] = 14
        cfg["filters"]["max_imported_total"] = 2

        stats = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats["created"], 2)
        self.assertEqual(stats["skipped_filtered"], 2)

        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertEqual(set(imap.keys()), {c_recent1, c_recent2})
        # source_last_modified_sec must store true unshifted CLI timestamp, not the -10y shifted one
        self.assertGreater(imap[c_recent1]["source_last_modified_sec"], now - 4000)
        self.assertLessEqual(imap[c_recent1]["source_last_modified_sec"], now + 100)
        self.assertTrue(imap[c_recent1]["sort_to_bottom"])

    def test_v12_preview_prune_and_prune_filtered_protects_important_and_preserves_cli_source(self) -> None:
        self._enable_mock_ls_env()
        now = int(time.time())
        c_keep, db_keep = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=now - 600, interaction_mode=1, step_count=2
        )
        c_drop, db_drop = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=now - 500, interaction_mode=2, step_count=2
        )
        c_pin, db_pin = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=now - 400, interaction_mode=2, step_count=2
        )
        c_star, db_star = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=now - 300, interaction_mode=2, step_count=2
        )
        c_div, db_div = _create_synthetic_cli_conv(
            self.gemini_dir, created_sec=now - 200, interaction_mode=2, step_count=2
        )
        src_hashes = {
            cid: hashlib.sha256(p.read_bytes()).hexdigest()
            for cid, p in (
                (c_keep, db_keep),
                (c_drop, db_drop),
                (c_pin, db_pin),
                (c_star, db_star),
                (c_div, db_div),
            )
        }

        cfg = sync_mod.default_config()
        sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertEqual(len(imap), 5)

        # Mark pinned, starred, and diverged on App clones
        pin_ann = self.app_dir / "annotations" / f"{imap[c_pin]['app_uuid']}.pbtxt"
        with open(pin_ann, "a", encoding="utf-8") as fh:
            fh.write("pinned: true\n")
        star_ann = self.app_dir / "annotations" / f"{imap[c_star]['app_uuid']}.pbtxt"
        with open(star_ann, "a", encoding="utf-8") as fh:
            fh.write("starred: true\n")
        div_db = self.app_dir / "conversations" / f"{imap[c_div]['app_uuid']}.db"
        con = sqlite3.connect(str(div_db))
        con.execute("INSERT INTO steps VALUES (2, 14, 2, ?, ?, 0)", (b"", b""))
        con.commit()
        con.close()

        # Enable exclude_non_interactive filter -> preview first (read-only)
        cfg["filters"]["exclude_non_interactive"] = True
        prev = sync_mod.run_batch_action(action="preview_prune", gemini_dir=self.gemini_dir, cfg=cfg)
        self.assertEqual(prev["status"], "ok")
        self.assertEqual(prev["stats"]["total_alive"], 5)
        self.assertEqual(prev["stats"]["would_prune"], 1)
        self.assertEqual(prev["stats"]["would_keep"], 4)
        self.assertEqual(prev["stats"]["protected"], 3)
        self.assertEqual(prev["stats"]["protected_reasons"], {"pinned": 1, "starred": 1, "diverged": 1})
        self.assertEqual(prev["prune_ids"], [c_drop])
        # Preview must not delete anything
        self.assertTrue((self.app_dir / "conversations" / f"{imap[c_drop]['app_uuid']}.db").exists())

        # Execute prune_filtered (default protects pinned/starred/diverged)
        res = sync_mod.run_batch_action(action="prune_filtered", gemini_dir=self.gemini_dir, cfg=cfg)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["stats"]["removed"], 1)
        self.assertEqual(res["stats"]["hot_deleted"], 1)
        self.assertEqual(res["stats"]["protected"], 3)
        self.assertFalse((self.app_dir / "conversations" / f"{imap[c_drop]['app_uuid']}.db").exists())
        self.assertTrue((self.app_dir / "conversations" / f"{imap[c_keep]['app_uuid']}.db").exists())
        self.assertTrue((self.app_dir / "conversations" / f"{imap[c_pin]['app_uuid']}.db").exists())
        self.assertTrue((self.app_dir / "conversations" / f"{imap[c_star]['app_uuid']}.db").exists())
        self.assertTrue((self.app_dir / "conversations" / f"{imap[c_div]['app_uuid']}.db").exists())

        # Dropped item removed from import_map; next sync pass must NOT re-import it (filtered out)
        imap2 = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertNotIn(c_drop, imap2)
        st_after = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(st_after["created"], 0)
        self.assertEqual(st_after["skipped_filtered"], 1)

        # Explicitly include_protected=True prunes the 3 protected non-interactive clones too
        res_all = sync_mod.run_batch_action(
            action="prune_filtered",
            gemini_dir=self.gemini_dir,
            cfg=cfg,
            params={"include_protected": True},
        )
        self.assertEqual(res_all["stats"]["removed"], 3)
        imap3 = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertEqual(list(imap3.keys()), [c_keep])

        # CRITICAL SAFETY INVARIANT: every CLI source DB must remain 100% byte-identical
        for cid, expected_sha in src_hashes.items():
            p = self.cli_dir / "conversations" / f"{cid}.db"
            self.assertTrue(p.exists(), f"CLI source DB missing for {cid}")
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), expected_sha)

    def test_v12_remove_imported_tombstone_prevents_reimport_and_cli_flags(self) -> None:
        self._enable_mock_ls_env()
        now = int(time.time())
        c1, db1 = _create_synthetic_cli_conv(self.gemini_dir, created_sec=now - 300, interaction_mode=1)
        c2, db2 = _create_synthetic_cli_conv(self.gemini_dir, created_sec=now - 200, interaction_mode=1)
        sha1 = hashlib.sha256(db1.read_bytes()).hexdigest()
        sha2 = hashlib.sha256(db2.read_bytes()).hexdigest()

        cfg = sync_mod.default_config()
        sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        imap = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)

        # Star c2 so it is protected
        with open(self.app_dir / "annotations" / f"{imap[c2]['app_uuid']}.pbtxt", "a", encoding="utf-8") as fh:
            fh.write("starred: true\n")

        # Preview remove_all
        prev = sync_mod.run_batch_action(
            action="preview_prune",
            gemini_dir=self.gemini_dir,
            cfg=cfg,
            params={"remove_all": True},
        )
        self.assertEqual(prev["stats"]["would_prune"], 1)
        self.assertEqual(prev["stats"]["protected"], 1)

        # Execute remove_imported via CLI flag
        rc = sync_mod.main(["--gemini-dir", str(self.gemini_dir), "--remove-imported"])
        self.assertEqual(rc, 0)
        self.assertFalse((self.app_dir / "conversations" / f"{imap[c1]['app_uuid']}.db").exists())
        self.assertTrue((self.app_dir / "conversations" / f"{imap[c2]['app_uuid']}.db").exists())

        # Tombstone kept in import_map so watch daemon will NOT re-import c1
        imap2 = sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)
        self.assertIn(c1, imap2)
        self.assertTrue(bool(imap2[c1].get("removed_at")))

        st_next = sync_mod.run_sync_pass(gemini_dir=self.gemini_dir, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(st_next["created"], 0)
        self.assertEqual(st_next["skipped_deleted"], 1)

        # CLI source DBs strictly untouched
        self.assertEqual(hashlib.sha256(db1.read_bytes()).hexdigest(), sha1)
        self.assertEqual(hashlib.sha256(db2.read_bytes()).hexdigest(), sha2)

        # CLI flag smoke test for --preview-prune and v1.2 filter flags
        rc_prev = sync_mod.main(
            [
                "--gemini-dir",
                str(self.gemini_dir),
                "--preview-prune",
                "--max-age-days",
                "30",
                "--max-imported-total",
                "50",
                "--no-restore-display-timestamps",
            ]
        )
        self.assertEqual(rc_prev, 0)

    def test_sqlite_temp_cleanup_on_missing_tables_no_handle_leak(self) -> None:
        (self.cli_dir / "conversations").mkdir(parents=True, exist_ok=True)
        empty_db = self.cli_dir / "conversations" / f"{uuid.uuid4()}.db"
        con = sqlite3.connect(str(empty_db))
        con.execute("CREATE TABLE unrelated (id INTEGER)")
        con.commit()
        con.close()

        empty_summary = self.cli_dir / "conversation_summaries.db"
        con2 = sqlite3.connect(str(empty_summary))
        con2.execute("CREATE TABLE unrelated (id INTEGER)")
        con2.commit()
        con2.close()

        scratch_tmp = self.gemini_dir / "_isolated_tmp"
        scratch_tmp.mkdir(parents=True, exist_ok=True)
        old_tempdir = tempfile.tempdir
        tempfile.tempdir = str(scratch_tmp)
        try:
            # Must raise sqlite3.OperationalError, NOT PermissionError [WinError 32]
            with self.assertRaises(sqlite3.OperationalError):
                sync_mod.inspect_conv_db(empty_db)

            self.assertIsNone(sync_mod.count_steps_readonly(empty_db))
            self.assertEqual(sync_mod.load_cli_previews(empty_summary), {})
            self.assertEqual(sync_mod.read_db_max_timestamp(empty_db), 0)

            leaked = list(scratch_tmp.glob("agy_*"))
            self.assertEqual(leaked, [], f"Leaked temporary directories: {leaked}")
        finally:
            tempfile.tempdir = old_tempdir

    def test_cli_utf8_stdio_survives_cp932_subprocess_with_traditional_chinese(self) -> None:
        # Write a config containing Traditional Chinese chars unencodable in cp932 (e.g. '檔' \u6a94)
        cfg = sync_mod.default_config()
        cfg["import_tags"] = ["cli-sync", "檔案測試_繁體中文"]
        cfg_path = self.app_dir / sync_mod.CONFIG_FILENAME
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        # Also plant a tableless DB so run_sync_pass exercises its [WARN] print path
        (self.cli_dir / "conversations").mkdir(parents=True, exist_ok=True)
        bad_id = str(uuid.uuid4())
        bad_db = self.cli_dir / "conversations" / f"{bad_id}.db"
        con = sqlite3.connect(str(bad_db))
        con.close()

        env = os.environ.copy()
        env["PYTHONUTF8"] = "0"
        env["PYTHONIOENCODING"] = "cp932"

        proc_cfg = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "cli_to_app_sync.py"),
                "--gemini-dir",
                str(self.gemini_dir),
                "--show-config",
            ],
            env=env,
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc_cfg.returncode, 0, proc_cfg.stderr.decode("utf-8", errors="replace"))
        self.assertIn("檔案測試_繁體中文", proc_cfg.stdout.decode("utf-8"))

        proc_apply = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "cli_to_app_sync.py"),
                "--gemini-dir",
                str(self.gemini_dir),
                "--apply",
            ],
            env=env,
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc_apply.returncode, 0, proc_apply.stderr.decode("utf-8", errors="replace"))
        out_text = proc_apply.stdout.decode("utf-8", errors="replace")
        self.assertIn("no such table: steps", out_text)
        self.assertNotIn("UnicodeEncodeError", proc_apply.stderr.decode("utf-8", errors="replace"))

    def test_single_instance_lock_respects_stop_check_immediately(self) -> None:
        lock_path = self.app_dir / "stop_check.lock"
        lock1 = sync_mod.SingleInstanceLock(lock_path)
        self.assertTrue(lock1.acquire())
        try:
            stop_requested = False

            def _trigger_stop() -> None:
                nonlocal stop_requested
                time.sleep(0.12)
                stop_requested = True

            t = threading.Thread(target=_trigger_stop, daemon=True)
            t.start()
            t0 = time.monotonic()
            lock2 = sync_mod.SingleInstanceLock(lock_path)
            acquired = lock2.acquire(
                wait_seconds=10.0,
                poll_interval=0.04,
                stop_check=lambda: stop_requested,
            )
            elapsed = time.monotonic() - t0
            t.join(timeout=2.0)
            self.assertFalse(acquired)
            self.assertLess(elapsed, 2.0, f"Lock wait ignored stop_check (elapsed={elapsed:.2f}s)")
        finally:
            lock1.release()

    def test_sidecar_templates_enable_utf8_mode(self) -> None:
        for rel in ("sidecars/sync/sidecar.json.template", "sidecars/settings/sidecar.json.template"):
            data = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
            args = data.get("args", [])
            self.assertIn("-X", args, f"Missing -X flag in {rel}")
            idx = args.index("-X")
            self.assertLess(idx + 1, len(args))
            self.assertEqual(args[idx + 1], "utf8", f"Expected '-X utf8' in {rel}")


if __name__ == "__main__":
    unittest.main()
