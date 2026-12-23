#!/usr/bin/env python3
"""Hardening tests for the sync script's file, SQLite-preview and RPC input handling."""

from __future__ import annotations

import http.server
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402

_LS_ENV_KEYS = ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_CSRF_TOKEN")


class _TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_sync_io_")
        self.root = Path(self._tmp.name)
        self._saved_env = {k: os.environ.pop(k, None) for k in _LS_ENV_KEYS}

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()


class BoundedTextReadTest(_TempDirCase):
    def test_reads_small_file_and_strips_utf8_bom(self) -> None:
        path = self.root / "a.json"
        path.write_bytes(b"\xef\xbb\xbf" + '{"名稱": "值"}'.encode("utf-8"))
        text = sync_mod._read_text_bounded(path, max_bytes=1024)
        self.assertEqual(json.loads(text), {"名稱": "值"})

    def test_rejects_file_above_limit_without_reading_it_all(self) -> None:
        path = self.root / "big.txt"
        path.write_bytes(b"x" * 2049)
        with self.assertRaises(ValueError):
            sync_mod._read_text_bounded(path, max_bytes=2048)
        path.write_bytes(b"x" * 2048)
        self.assertEqual(len(sync_mod._read_text_bounded(path, max_bytes=2048)), 2048)

    def test_does_not_translate_newlines(self) -> None:
        path = self.root / "crlf.txt"
        path.write_bytes(b"a\r\nb\n")
        self.assertEqual(sync_mod._read_text_bounded(path, max_bytes=64), "a\r\nb\n")

    @unittest.skipIf(os.name == "nt", "on Windows PermissionError can be a passing sharing violation")
    def test_permission_error_is_final_on_posix(self) -> None:
        path = self.root / "denied.txt"
        path.write_text("payload", encoding="utf-8")
        with mock.patch("builtins.open", side_effect=PermissionError(13, "denied")) as opened:
            with self.assertRaises(PermissionError):
                sync_mod._read_text_bounded(path, max_bytes=64)
        self.assertEqual(opened.call_count, 1)

    @unittest.skipUnless(os.name == "nt", "sharing violations only exist on Windows")
    def test_retries_transient_permission_errors(self) -> None:
        path = self.root / "locked.txt"
        path.write_text("payload", encoding="utf-8")
        real_open = open
        calls = {"n": 0}

        def flaky_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if Path(file) == path:
                calls["n"] += 1
                if calls["n"] <= 3:
                    raise PermissionError(13, "sharing violation")
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", flaky_open), mock.patch.object(sync_mod.time, "sleep", lambda _s: None):
            self.assertEqual(sync_mod._read_text_bounded(path, max_bytes=64), "payload")
        self.assertEqual(calls["n"], 4)

    def test_gives_up_after_bounded_permission_retries(self) -> None:
        path = self.root / "locked.txt"
        path.write_text("payload", encoding="utf-8")

        def denied(file: Any, *args: Any, **kwargs: Any) -> Any:
            raise PermissionError(13, "access denied")

        with mock.patch("builtins.open", denied), mock.patch.object(sync_mod.time, "sleep", lambda _s: None):
            with self.assertRaises(PermissionError):
                sync_mod._read_text_bounded(path, max_bytes=64)


class ConfigReadHardeningTest(_TempDirCase):
    def test_bom_prefixed_config_is_accepted(self) -> None:
        """Windows PowerShell 5 / old Notepad save UTF-8 with a BOM; the edit must not be ignored."""
        cfg_path = self.root / sync_mod.CONFIG_FILENAME
        cfg = sync_mod.default_config()
        cfg["auto_mark_read"] = True
        cfg_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(cfg).encode("utf-8"))
        loader = sync_mod.HotConfigLoader(cfg_path)
        loaded, _changed, err = loader.load_if_changed(quiet=True)
        self.assertIsNone(err)
        self.assertTrue(loaded["auto_mark_read"])

    def test_oversized_config_is_rejected_and_last_good_config_kept(self) -> None:
        cfg_path = self.root / sync_mod.CONFIG_FILENAME
        good = sync_mod.default_config()
        good["auto_mark_read"] = True
        cfg_path.write_text(json.dumps(good), encoding="utf-8")
        loader = sync_mod.HotConfigLoader(cfg_path)
        loaded, _changed, err = loader.load_if_changed(quiet=True)
        self.assertIsNone(err)

        with mock.patch.object(sync_mod, "MAX_CONFIG_BYTES", 4096):
            cfg_path.write_bytes(b" " * 5000 + b"{}")
            loaded2, changed2, err2 = loader.load_if_changed(quiet=True)
        self.assertIsNotNone(err2)
        self.assertFalse(changed2)
        self.assertTrue(loaded2["auto_mark_read"])


    def test_transient_read_failure_is_retried_even_when_stat_is_unchanged(self) -> None:
        """A locked file (AV scan, mid-replace) must not pin the daemon to the old config forever."""
        cfg_path = self.root / sync_mod.CONFIG_FILENAME
        cfg = sync_mod.default_config()
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        loader = sync_mod.HotConfigLoader(cfg_path)
        loader.load_if_changed(quiet=True)

        cfg["auto_mark_read"] = True
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        real_read = sync_mod._read_text_bounded
        with mock.patch.object(sync_mod, "_read_text_bounded", side_effect=PermissionError(13, "locked")):
            loaded, changed, err = loader.load_if_changed(quiet=True)
        self.assertIsNotNone(err)
        self.assertFalse(changed)
        self.assertFalse(loaded["auto_mark_read"])
        # No busy loop: the watcher's cheap stat probe must not report a change while we wait to retry.
        self.assertFalse(loader.has_stat_changed())

        self.assertIs(sync_mod._read_text_bounded, real_read)
        loaded2, changed2, err2 = loader.load_if_changed(quiet=True)
        self.assertIsNone(err2)
        self.assertTrue(changed2)
        self.assertTrue(loaded2["auto_mark_read"])

    def test_malformed_json_is_not_reparsed_until_the_file_changes(self) -> None:
        cfg_path = self.root / sync_mod.CONFIG_FILENAME
        cfg_path.write_text("{not json", encoding="utf-8")
        loader = sync_mod.HotConfigLoader(cfg_path)
        _cfg, _changed, err = loader.load_if_changed(quiet=True)
        self.assertIsNotNone(err)
        with mock.patch.object(sync_mod, "_read_text_bounded", side_effect=AssertionError("must not re-read")):
            _cfg2, changed2, err2 = loader.load_if_changed(quiet=True)
        self.assertFalse(changed2)
        self.assertEqual(err2, err)


class ProjectRegistryHardeningTest(_TempDirCase):
    def _projects_dir(self) -> Path:
        pdir = self.root / "config" / "projects"
        pdir.mkdir(parents=True, exist_ok=True)
        return pdir

    def test_malformed_project_files_are_skipped_not_fatal(self) -> None:
        pdir = self._projects_dir()
        (pdir / "list-root.json").write_text("[1, 2, 3]", encoding="utf-8")
        (pdir / "string-root.json").write_text('"just a string"', encoding="utf-8")
        (pdir / "null-root.json").write_text("null", encoding="utf-8")
        (pdir / "bad-resources.json").write_text(
            json.dumps({"id": "p-bad", "name": "Bad", "projectResources": [1, 2]}), encoding="utf-8"
        )
        (pdir / "bad-resources2.json").write_text(
            json.dumps({"id": "p-bad2", "name": 7, "projectResources": {"resources": 5}}), encoding="utf-8"
        )
        (pdir / "bad-uri.json").write_text(
            json.dumps(
                {
                    "id": "p-bad3",
                    "projectResources": {"resources": [{"localFolder": {"folderUri": 12345}}, {"folderUri": ["x"]}]},
                }
            ),
            encoding="utf-8",
        )
        (pdir / "good.json").write_text(
            json.dumps(
                {
                    "id": "p-good",
                    "name": "Good Project",
                    "projectResources": {"resources": [{"localFolder": {"folderUri": "file:///C:/work/good"}}]},
                }
            ),
            encoding="utf-8",
        )
        entries = sync_mod.load_app_projects(pdir)
        self.assertEqual([(pid, name) for _path, pid, name in entries], [("p-good", "Good Project")])
        names = sync_mod.load_project_name_map(pdir)
        self.assertEqual(names.get("p-good"), "Good Project")
        self.assertTrue(all(isinstance(k, str) and isinstance(v, str) for k, v in names.items()))

    def test_oversized_project_file_is_skipped(self) -> None:
        pdir = self._projects_dir()
        with mock.patch.object(sync_mod, "MAX_CONFIG_BYTES", 1024):
            (pdir / "huge.json").write_text(
                json.dumps({"id": "p-huge", "name": "H" * 4096}), encoding="utf-8"
            )
            self.assertEqual(sync_mod.load_app_projects(pdir), [])
            self.assertNotIn("p-huge", sync_mod.load_project_name_map(pdir))


class PreviewBoundTest(_TempDirCase):
    def test_summary_title_and_preview_are_truncated_in_sql(self) -> None:
        db = self.root / "conversation_summaries.db"
        con = sqlite3.connect(str(db))
        try:
            con.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT)"
            )
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                ("c1", "標" * 300_000, "p" * 2_000_000),
            )
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?)", ("c2", None, "short"))
            con.commit()
        finally:
            con.close()
        previews = sync_mod.load_cli_previews(db)
        self.assertEqual(len(previews["c1"][0]), sync_mod.MAX_PREVIEW_CHARS)
        self.assertEqual(len(previews["c1"][1]), sync_mod.MAX_PREVIEW_CHARS)
        self.assertEqual(previews["c2"], ("", "short"))


class PbtxtReadFailureTest(_TempDirCase):
    ORIGINAL = (
        'title:"Kept title"\n'
        "pinned:true\n"
        'conversation_group_id:"group-1"\n'
        "unknown_app_field:{nested:1}\n"
    )

    def test_patch_refuses_to_rewrite_an_undecodable_file(self) -> None:
        """A file we could not read in full must never be replaced by a stub with only our fields."""
        path = self.root / "ann.pbtxt"
        raw = self.ORIGINAL.encode("utf-8") + b'broken:"\xff\xfe"\n'
        path.write_bytes(raw)
        with self.assertRaises((OSError, ValueError)):
            sync_mod.patch_pbtxt_file(path, archived=True)
        self.assertEqual(path.read_bytes(), raw)

    def test_patch_refuses_to_rewrite_an_oversized_file(self) -> None:
        path = self.root / "ann.pbtxt"
        raw = (self.ORIGINAL + 'tags:"' + "t" * 4096 + '"\n').encode("utf-8")
        path.write_bytes(raw)
        with mock.patch.object(sync_mod, "MAX_PBTXT_BYTES", 1024):
            with self.assertRaises((OSError, ValueError)):
                sync_mod.patch_pbtxt_file(path, archived=True)
        self.assertEqual(path.read_bytes(), raw)

    def test_patch_refuses_to_rewrite_when_the_read_fails(self) -> None:
        path = self.root / "ann.pbtxt"
        raw = self.ORIGINAL.encode("utf-8")
        path.write_bytes(raw)
        with mock.patch.object(sync_mod, "_read_text_bounded", side_effect=PermissionError(13, "denied")):
            with self.assertRaises(OSError):
                sync_mod.patch_pbtxt_file(path, archived=True)
        self.assertEqual(path.read_bytes(), raw)

    def test_patch_still_creates_missing_file_and_preserves_unknown_fields(self) -> None:
        path = self.root / "new.pbtxt"
        sync_mod.patch_pbtxt_file(path, title="Fresh", archived=True)
        self.assertIn('title:"Fresh"', path.read_text(encoding="utf-8"))

        path2 = self.root / "ann.pbtxt"
        path2.write_bytes(self.ORIGINAL.replace("\n", "\r\n").encode("utf-8"))
        sync_mod.patch_pbtxt_file(path2, archived=True)
        text = path2.read_bytes().decode("utf-8").replace("\r\n", "\n")
        self.assertNotIn("\r", text)
        for needle in ('title:"Kept title"', "pinned:true", 'conversation_group_id:"group-1"', "unknown_app_field:{nested:1}", "archived:true"):
            self.assertIn(needle, text)

    def test_metadata_reader_stays_best_effort_on_oversized_file(self) -> None:
        """Protection flags near the top must still be seen when the file exceeds the read bound."""
        path = self.root / "ann.pbtxt"
        path.write_bytes((self.ORIGINAL + 'tags:"' + "t" * 8192 + '"\n').encode("utf-8"))
        with mock.patch.object(sync_mod, "MAX_PBTXT_BYTES", 1024):
            meta = sync_mod.read_pbtxt_metadata(path)
        self.assertEqual(meta.get("title"), "Kept title")
        self.assertTrue(meta.get("pinned"))


class AtomicWriteTest(_TempDirCase):
    def _temp_leftovers(self) -> List[str]:
        return sorted(q.name for q in self.root.iterdir() if q.name.endswith(".tmp"))

    def test_writes_lf_only_utf8_without_bom(self) -> None:
        path = self.root / "out.json"
        sync_mod._atomic_write_text(path, "第一行\n第二行\n")
        self.assertEqual(path.read_bytes(), "第一行\n第二行\n".encode("utf-8"))
        sync_mod._atomic_write_json(path, {"k": "值", "n": [1, 2]})
        raw = path.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(json.loads(raw.decode("utf-8")), {"k": "值", "n": [1, 2]})
        self.assertEqual(self._temp_leftovers(), [])

    def test_patched_pbtxt_is_written_with_lf_only(self) -> None:
        path = self.root / "ann.pbtxt"
        path.write_bytes(b'title:"T"\r\npinned:true\r\n')
        sync_mod.patch_pbtxt_file(path, archived=True)
        self.assertEqual(path.read_bytes(), b'title:"T"\npinned:true\narchived:true\n')

    def test_concurrent_writers_in_one_process_do_not_collide(self) -> None:
        """Threads share a pid; a pid-only temp name let one writer rename away another's file."""
        path = self.root / "shared.json"
        payloads = [json.dumps({"writer": w, "pad": "x" * 2000}) for w in range(6)]
        errors: List[BaseException] = []
        start = threading.Barrier(len(payloads))

        def worker(text: str) -> None:
            try:
                start.wait(timeout=10)
                for _ in range(25):
                    try:
                        sync_mod._atomic_write_text(path, text)
                    except PermissionError:
                        # Windows may still refuse a replace under extreme contention; that is a
                        # clean, reported failure and not what this test is about.
                        pass
            except BaseException as exc:  # noqa: BLE001 - surfaced through the assertion below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in payloads]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertIn(path.read_text(encoding="utf-8"), payloads)
        self.assertEqual(self._temp_leftovers(), [])

    def test_durable_flag_controls_fsync(self) -> None:
        path = self.root / "f.txt"
        real_fsync = os.fsync
        calls: List[int] = []

        def counting_fsync(fd: int) -> None:
            calls.append(fd)
            real_fsync(fd)

        with mock.patch.object(sync_mod.os, "fsync", counting_fsync):
            sync_mod._atomic_write_text(path, "durable")
            self.assertEqual(len(calls), 1)
            sync_mod._atomic_write_text(path, "fast", durable=False)
            self.assertEqual(len(calls), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), "fast")

            sync_mod.save_import_map(self.root / sync_mod.IMPORT_MAP_FILENAME, {"a": {"app_uuid": "b"}})
            self.assertEqual(len(calls), 2)
            reporter = sync_mod.StatusReporter(self.root / sync_mod.STATUS_FILENAME)
            reporter.write({"watching": True}, force=True)
            self.assertEqual(len(calls), 2)

    def test_failed_replace_keeps_old_content_and_removes_temp(self) -> None:
        path = self.root / "keep.txt"
        path.write_text("old", encoding="utf-8")
        with mock.patch.object(sync_mod.os, "replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                sync_mod._atomic_write_text(path, "new")
        self.assertEqual(path.read_text(encoding="utf-8"), "old")
        self.assertEqual(self._temp_leftovers(), [])

        attempts: List[int] = []

        def always_denied(_src: Any, _dst: Any) -> None:
            attempts.append(1)
            raise PermissionError(13, "sharing violation")

        with mock.patch.object(sync_mod.os, "replace", always_denied), mock.patch.object(
            sync_mod.time, "sleep", lambda _s: None
        ):
            with self.assertRaises(PermissionError):
                sync_mod._atomic_write_text(path, "new")
        self.assertGreaterEqual(len(attempts), 5)
        self.assertEqual(path.read_text(encoding="utf-8"), "old")
        self.assertEqual(self._temp_leftovers(), [])

    def test_transient_replace_denial_is_retried(self) -> None:
        path = self.root / "retry.txt"
        real_replace = os.replace
        state = {"n": 0}

        def flaky(src: Any, dst: Any) -> None:
            state["n"] += 1
            if state["n"] <= 2:
                raise PermissionError(13, "sharing violation")
            real_replace(src, dst)

        with mock.patch.object(sync_mod.os, "replace", flaky), mock.patch.object(
            sync_mod.time, "sleep", lambda _s: None
        ):
            sync_mod._atomic_write_text(path, "ok")
        self.assertEqual(path.read_text(encoding="utf-8"), "ok")
        self.assertEqual(self._temp_leftovers(), [])

    @unittest.skipIf(os.name == "nt", "POSIX permission bits only")
    def test_new_file_keeps_umask_default_permissions(self) -> None:
        path = self.root / "perm.txt"
        old_umask = os.umask(0o022)
        try:
            sync_mod._atomic_write_text(path, "x")
        finally:
            os.umask(old_umask)
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)


class _BigBodyLS:
    def __init__(self, body_bytes: int) -> None:
        self.body_bytes = body_bytes
        self.server: Optional[http.server.ThreadingHTTPServer] = None
        self.sent_full_body = threading.Event()

    def start(self) -> str:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                payload = b'{"pad":"' + b"a" * parent.body_bytes + b'"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                    parent.sent_full_body.set()
                except OSError:
                    pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"127.0.0.1:{self.server.server_address[1]}"

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


class RpcResponseBoundTest(_TempDirCase):
    def test_oversized_rpc_response_body_is_dropped_but_success_is_kept(self) -> None:
        """The LS already applied a 2xx call; an oversized echo must not turn it into a failure."""
        ls = _BigBodyLS(body_bytes=300_000)
        addr = ls.start()
        try:
            os.environ["ANTIGRAVITY_LS_ADDRESS"] = addr
            os.environ["ANTIGRAVITY_CSRF_TOKEN"] = "tok"
            with mock.patch.object(sync_mod, "MAX_RPC_RESPONSE_BYTES", 64 * 1024):
                ok, data, reason = sync_mod.call_conversation_rpc("GetConversation", {"conversationId": "x"})
            self.assertTrue(ok)
            self.assertEqual(data, {})
            self.assertEqual(reason, "ok_response_truncated")

            ok2, data2, reason2 = sync_mod.call_conversation_rpc("GetConversation", {"conversationId": "x"})
            self.assertTrue(ok2)
            self.assertEqual(reason2, "ok")
            self.assertEqual(len(data2["pad"]), 300_000)
        finally:
            ls.stop()


if __name__ == "__main__":
    unittest.main()
