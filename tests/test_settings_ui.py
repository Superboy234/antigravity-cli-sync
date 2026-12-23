#!/usr/bin/env python3
"""Automated tests for scripts/settings_ui.py and ui/* assets."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
UI_DIR = REPO_ROOT / "ui"
for _p in (SCRIPTS_DIR, REPO_ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync  # noqa: E402
import settings_ui  # noqa: E402
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        hdrs = dict(headers or {})
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


class ConfigValidationTests(unittest.TestCase):
    def test_defaults_and_valid_config(self) -> None:
        cfg = settings_ui.default_config()
        norm, errs = settings_ui.validate_and_normalize_config(cfg)
        self.assertEqual(errs, [])
        self.assertEqual(norm["schema_version"], 1)
        self.assertEqual(norm["project_routing"], "match")
        self.assertEqual(norm["sort_to_bottom_years"], 10)
        self.assertEqual(norm["import_tags"], ["cli-sync"])

    def test_rejects_invalid_fields(self) -> None:
        bad = {
            "enabled": "yes",
            "interval": 0.1,
            "sort_to_bottom_years": 99,
            "project_routing": "dedicated",
            "dedicated_project_id": "",
            "import_tags": ['ok', 'bad"quote', "bad\\slash", "bad\nline"],
            "filters": {
                "min_steps": -5,
                "interaction_modes": [1, 3],
                "exclude_title_regex": ["[unclosed"],
            },
        }
        _, errs = settings_ui.validate_and_normalize_config(bad)
        joined = "\n".join(errs)
        self.assertIn("enabled must be a boolean", joined)
        self.assertIn("interval must be between", joined)
        self.assertIn("sort_to_bottom_years must be between", joined)
        self.assertIn("dedicated_project_id is required", joined)
        self.assertIn("tag cannot contain", joined)
        self.assertIn("filters.min_steps", joined)
        self.assertIn("filters.interaction_modes", joined)
        self.assertIn("invalid regex", joined)

    def test_atomic_write_and_corrupt_json_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cli_sync_config.json"
            payload = settings_ui.default_config()
            payload["auto_mark_read"] = True
            settings_ui.atomic_write_json(cfg_path, payload)

            raw_bytes = cfg_path.read_bytes()
            self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertEqual([p.name for p in Path(td).iterdir()], ["cli_sync_config.json"])

            loaded, exists, err = settings_ui.load_config_safe(cfg_path)
            self.assertTrue(exists)
            self.assertIsNone(err)
            self.assertTrue(loaded["auto_mark_read"])

            cfg_path.write_text("{broken json", encoding="utf-8")
            fallback, exists2, err2 = settings_ui.load_config_safe(cfg_path)
            self.assertTrue(exists2)
            self.assertIsNotNone(err2)
            self.assertEqual(fallback["schema_version"], 1)

    def test_pbtxt_single_line_and_multiline_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ann.pbtxt"
            # Title intentionally contains "archived:true" to ensure string tokens do not spoof booleans.
            p.write_text(
                'title:"hello \\"archived:true\\" \\346\\270\\254\\350\\251\\246" '
                'tags:"cli-sync" tags:"custom" '
                'last_user_view_time:{seconds:1730000000 nanos:0}\n'
                'archived:false\n',
                encoding="utf-8",
            )
            meta = settings_ui.parse_annotation_pbtxt(p)
            self.assertEqual(meta["title"], 'hello "archived:true" 測試')
            self.assertEqual(meta["tags"], ["cli-sync", "custom"])
            self.assertFalse(meta["archived"])
            self.assertEqual(meta["last_user_view_time"], 1730000000)


class SettingsUIHttpAndSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.gemini_dir = Path(self._tmpdir.name) / ".gemini"
        self.app_dir = self.gemini_dir / "antigravity"
        self.cli_dir = self.gemini_dir / "antigravity-cli"
        (self.app_dir / "conversations").mkdir(parents=True)
        (self.app_dir / "annotations").mkdir(parents=True)
        (self.cli_dir / "conversations").mkdir(parents=True)
        (self.gemini_dir / "config" / "projects").mkdir(parents=True)

        # Seed sample projects
        (self.gemini_dir / "config" / "projects" / "proj-alpha.json").write_text(
            json.dumps({"id": "proj-alpha", "name": "Alpha Workspace", "projectResources": {"resources": [{}]}}),
            encoding="utf-8",
        )
        (self.gemini_dir / "config" / "projects" / "default-cli-project.json").write_text(
            json.dumps({"id": "default-cli-project", "name": "Default CLI"}),
            encoding="utf-8",
        )

        # Seed sample synced conversations including an XSS probe title
        app_uuid_1 = "11111111-1111-1111-1111-111111111111"
        app_uuid_2 = "22222222-2222-2222-2222-222222222222"
        cli_uuid_1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        cli_uuid_2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

        (self.app_dir / "conversations" / f"{app_uuid_1}.db").write_bytes(b"sqlite-stub")
        (self.app_dir / "annotations" / f"{app_uuid_1}.pbtxt").write_text(
            'title:"<script>alert(1)</script> Safe Title"\n'
            'archived:false\n'
            'tags:"cli-sync"\n'
            'last_user_view_time:{seconds:1730000000 nanos:0}\n',
            encoding="utf-8",
        )
        (self.app_dir / "conversations" / f"{app_uuid_2}.db").write_bytes(b"sqlite-stub")
        (self.app_dir / "annotations" / f"{app_uuid_2}.pbtxt").write_text(
            'title:"Archived Session"\narchived:true\n',
            encoding="utf-8",
        )
        (self.cli_dir / "conversations" / f"{cli_uuid_1}.db").write_bytes(b"cli-stub")

        (self.app_dir / "cli_import_map.json").write_text(
            json.dumps(
                {
                    cli_uuid_1: {
                        "app_uuid": app_uuid_1,
                        "steps": 12,
                        "orig_project_id": "default-cli-project",
                        "target_project_id": "proj-alpha",
                        "imported_at": "2026-01-01T00:00:00+00:00",
                        "updated_at": "2026-01-02T00:00:00+00:00",
                    },
                    cli_uuid_2: {
                        "app_uuid": app_uuid_2,
                        "steps": 5,
                        "orig_project_id": "default-cli-project",
                        "target_project_id": "outside-of-project",
                        "imported_at": "2026-01-01T00:00:00+00:00",
                        "updated_at": "2026-01-01T12:00:00+00:00",
                    },
                }
            ),
            encoding="utf-8",
        )

        self.server = settings_ui.create_server(
            gemini_dir=self.gemini_dir,
            ui_dir=UI_DIR,
            port=0,
            allow_cli_fallback=False,
            sidecar_wait_seconds=0.4,
            sidecar_exec_wait_seconds=1.5,
        )
        self.port = self.server.bound_port
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmpdir.cleanup()

    def _extract_csrf_token(self) -> str:
        status, headers, body = _http_request(self.port, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("content-security-policy", headers)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("referrer-policy"), "no-referrer")
        self.assertNotIn("access-control-allow-origin", headers)
        html = body.decode("utf-8")
        m = re.search(r'<meta\s+name="sidecar-csrf"\s+content="([^"]+)"', html)
        self.assertIsNotNone(m, "Expected non-empty CSRF meta token in standalone HTML")
        return m.group(1)

    def test_rejects_non_loopback_bind(self) -> None:
        store = settings_ui.SettingsStore(self.gemini_dir, self.app_dir)
        with self.assertRaises(ValueError):
            settings_ui.SettingsUIServer(
                "0.0.0.0",
                0,
                store,
                ui_dir=UI_DIR,
                mode="standalone",
                auth_token="tok",
                embed_csrf_meta=True,
            )

    def test_static_assets_and_path_traversal_blocked(self) -> None:
        for asset in ("/", "/styles.css", "/app.js", "/preload.js", "/api/health"):
            status, _, _ = _http_request(self.port, "GET", asset)
            self.assertEqual(status, 200, f"GET {asset} failed")

        for bad_path in ("/../scripts/settings_ui.py", "/%2e%2e/scripts/settings_ui.py", "/api/unknown"):
            status, _, _ = _http_request(self.port, "GET", bad_path)
            self.assertEqual(status, 404, f"Expected 404 for {bad_path}")

    def test_state_and_imported_filtering(self) -> None:
        status, _, body = _http_request(self.port, "GET", "/api/state")
        self.assertEqual(status, 200)
        state = json.loads(body.decode("utf-8"))
        plugin_manifest = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(state["version"], plugin_manifest["version"])
        self.assertEqual(state["mode"], "standalone")
        self.assertEqual(state["summary"]["total_synced"], 2)
        self.assertEqual(state["summary"]["active_in_app"], 1)
        self.assertEqual(state["summary"]["archived"], 1)
        self.assertEqual(state["summary"]["cli_source_dbs"], 1)
        self.assertEqual([p["id"] for p in state["projects"]], ["proj-alpha"])

        # Query imported list with state & text filters
        s1, _, b1 = _http_request(self.port, "GET", "/api/imported?state=archived")
        self.assertEqual(s1, 200)
        d1 = json.loads(b1.decode("utf-8"))
        self.assertEqual(d1["filtered"], 1)
        self.assertEqual(d1["items"][0]["title"], "Archived Session")

        s2, _, b2 = _http_request(self.port, "GET", "/api/imported?q=safe")
        self.assertEqual(s2, 200)
        d2 = json.loads(b2.decode("utf-8"))
        self.assertEqual(d2["filtered"], 1)
        self.assertEqual(d2["items"][0]["title"], "<script>alert(1)</script> Safe Title")
        self.assertTrue(d2["items"][0]["read_hint"])

        # Verify on-disk .pbtxt archived=false overrides stale import_map archived=true
        imap_path = self.app_dir / "cli_import_map.json"
        imap_data = json.loads(imap_path.read_text(encoding="utf-8"))
        imap_data["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]["archived"] = True
        imap_path.write_text(json.dumps(imap_data), encoding="utf-8")
        s3, _, b3 = _http_request(self.port, "GET", "/api/imported?state=visible")
        self.assertEqual(s3, 200)
        d3 = json.loads(b3.decode("utf-8"))
        self.assertEqual(d3["filtered"], 1)
        self.assertFalse(d3["items"][0]["archived"])

    def test_config_write_reset_and_csrf_cors_guards(self) -> None:
        token = self._extract_csrf_token()
        payload = settings_ui.default_config()
        payload["auto_mark_read"] = True
        payload["sort_to_bottom"] = True
        payload["sort_to_bottom_years"] = 12
        payload["filters"]["exclude_non_interactive"] = True
        raw = json.dumps(payload).encode("utf-8")

        # Missing token -> 401
        st, _, _ = _http_request(self.port, "PUT", "/api/config", body=raw)
        self.assertEqual(st, 401)

        # Wrong token -> 401
        st, _, _ = _http_request(
            self.port, "PUT", "/api/config", body=raw, headers={"X-Sidecar-Token": "wrong"}
        )
        self.assertEqual(st, 401)

        # Cross-origin even with valid token -> 403
        st, hdrs, _ = _http_request(
            self.port,
            "PUT",
            "/api/config",
            body=raw,
            headers={"X-Sidecar-Token": token, "Origin": "https://evil.example"},
        )
        self.assertEqual(st, 403)
        self.assertNotIn("access-control-allow-origin", hdrs)

        # Cross-site fetch metadata -> 403
        st, _, _ = _http_request(
            self.port,
            "PUT",
            "/api/config",
            body=raw,
            headers={"X-Sidecar-Token": token, "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(st, 403)

        # DNS rebinding Host header -> 403
        st, _, _ = _http_request(
            self.port,
            "GET",
            "/api/config",
            headers={"Host": "evil.example:8765"},
        )
        self.assertEqual(st, 403)

        # OPTIONS preflight blocked -> 405
        st, _, _ = _http_request(self.port, "OPTIONS", "/api/config")
        self.assertEqual(st, 405)

        # Oversized body -> 413
        huge = b"{" + b" " * (settings_ui.MAX_REQUEST_BODY_BYTES + 10) + b"}"
        st, _, _ = _http_request(
            self.port,
            "PUT",
            "/api/config",
            body=huge,
            headers={"X-Sidecar-Token": token},
        )
        self.assertEqual(st, 413)

        # Valid same-origin write -> 200
        st, _, body = _http_request(
            self.port,
            "PUT",
            "/api/config",
            body=raw,
            headers={
                "X-Sidecar-Token": token,
                "Origin": f"http://127.0.0.1:{self.port}",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(st, 200)
        resp = json.loads(body.decode("utf-8"))
        self.assertTrue(resp["ok"])
        self.assertTrue(resp["config"]["auto_mark_read"])
        self.assertEqual(resp["config"]["sort_to_bottom_years"], 12)
        self.assertTrue(resp["config"]["filters"]["exclude_non_interactive"])

        # Verify persisted on disk
        on_disk = json.loads((self.app_dir / "cli_sync_config.json").read_text(encoding="utf-8"))
        self.assertTrue(on_disk["sort_to_bottom"])
        self.assertEqual(on_disk["sort_to_bottom_years"], 12)

        # Reset -> 200
        st, _, body = _http_request(
            self.port,
            "POST",
            "/api/config/reset",
            body=b"{}",
            headers={"X-Sidecar-Token": token},
        )
        self.assertEqual(st, 200)
        reset_resp = json.loads(body.decode("utf-8"))
        self.assertFalse(reset_resp["config"]["sort_to_bottom"])
        self.assertEqual(reset_resp["config"]["sort_to_bottom_years"], 10)

    def test_action_queue_sidecar_roundtrip_and_validation(self) -> None:
        token = self._extract_csrf_token()

        # Invalid action -> 400
        st, _, _ = _http_request(
            self.port,
            "POST",
            "/api/action",
            body=json.dumps({"action": "rm_rf"}).encode("utf-8"),
            headers={"X-Sidecar-Token": token},
        )
        self.assertEqual(st, 400)

        # Invalid conversation ID (command flag injection attempt) -> 400
        st, _, _ = _http_request(
            self.port,
            "POST",
            "/api/action",
            body=json.dumps({"action": "hide_imported", "params": {"ids": ["--evil"]}}).encode("utf-8"),
            headers={"X-Sidecar-Token": token},
        )
        self.assertEqual(st, 400)

        # Timeout when sidecar is not running & fallback disabled -> 503 + request cleaned up
        st, _, body = _http_request(
            self.port,
            "POST",
            "/api/action",
            body=json.dumps({"action": "mark_imported_read"}).encode("utf-8"),
            headers={"X-Sidecar-Token": token},
        )
        self.assertEqual(st, 503)
        self.assertFalse((self.app_dir / "cli_sync_action_request.json").exists())

        # Simulate a running sidecar picking up the request and updating cli_sync_status.json
        seen_req: Dict[str, Any] = {}

        def _fake_sidecar() -> None:
            req_path = self.app_dir / "cli_sync_action_request.json"
            status_path = self.app_dir / "cli_sync_status.json"
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                taken = cli_to_app_sync.consume_action_request(req_path)  # as the daemon does it
                if taken is not None and taken[0] is not None:
                    req = taken[0]
                    seen_req.update(req)
                    settings_ui.atomic_write_json(
                        status_path,
                        {
                            "schema_version": 1,
                            "pid": os.getpid(),
                            "watching": True,
                            "enabled": True,
                            "has_ls_env": True,
                            "last_action": {
                                "request_id": req["request_id"],
                                "action": req["action"],
                                "status": "ok",
                                "message": "Marked 2 conversations read",
                                "stats": {"updated": 2},
                                "completed_at": "2026-01-03T00:00:00+00:00",
                            },
                        },
                    )
                    return
                time.sleep(0.03)

        worker = threading.Thread(target=_fake_sidecar, daemon=True)
        worker.start()

        st, _, body = _http_request(
            self.port,
            "POST",
            "/api/action",
            body=json.dumps(
                {
                    "action": "mark_imported_read",
                    "params": {"inbox_auto_resolve": True, "ids": ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]},
                }
            ).encode("utf-8"),
            headers={"X-Sidecar-Token": token},
        )
        worker.join(timeout=3)
        self.assertEqual(st, 200)
        resp = json.loads(body.decode("utf-8"))
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["via"], "sidecar")
        self.assertEqual(resp["result"]["stats"]["updated"], 2)
        self.assertEqual(seen_req["action"], "mark_imported_read")
        self.assertEqual(seen_req["params"]["ids"], ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"])


class ManagedSidecarModeAndFallbackTests(unittest.TestCase):
    def test_managed_sidecar_mode_env_token_and_null_origin(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gemini_dir = Path(td) / ".gemini"
            (gemini_dir / "antigravity").mkdir(parents=True)

            old_port = os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT")
            old_tok = os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN")
            try:
                os.environ["ANTIGRAVITY_SIDECAR_WEB_PORT"] = "0"
                os.environ["ANTIGRAVITY_SIDECAR_UI_TOKEN"] = "sidecar-secret-token-123"
                srv = settings_ui.create_server(gemini_dir=gemini_dir, ui_dir=UI_DIR, port=None)
            finally:
                if old_port is None:
                    os.environ.pop("ANTIGRAVITY_SIDECAR_WEB_PORT", None)
                else:
                    os.environ["ANTIGRAVITY_SIDECAR_WEB_PORT"] = old_port
                if old_tok is None:
                    os.environ.pop("ANTIGRAVITY_SIDECAR_UI_TOKEN", None)
                else:
                    os.environ["ANTIGRAVITY_SIDECAR_UI_TOKEN"] = old_tok

            th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                self.assertEqual(srv.mode, "sidecar")
                st, _, html_b = _http_request(srv.bound_port, "GET", "/")
                self.assertEqual(st, 200)
                # Managed mode must NOT embed the env token into HTML meta
                self.assertIn('<meta name="sidecar-csrf" content="">', html_b.decode("utf-8"))

                # Sandboxed iframe (Origin: null) with valid X-Sidecar-Token succeeds
                st2, _, _ = _http_request(
                    srv.bound_port,
                    "PUT",
                    "/api/config",
                    body=json.dumps(settings_ui.default_config()).encode("utf-8"),
                    headers={"Origin": "null", "X-Sidecar-Token": "sidecar-secret-token-123"},
                )
                self.assertEqual(st2, 200)

                # Sandboxed iframe without token -> 401
                st3, _, _ = _http_request(
                    srv.bound_port,
                    "PUT",
                    "/api/config",
                    body=json.dumps(settings_ui.default_config()).encode("utf-8"),
                    headers={"Origin": "null"},
                )
                self.assertEqual(st3, 401)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=3)

    def test_cli_fallback_executes_sync_script_with_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gemini_dir = Path(td) / ".gemini"
            app_dir = gemini_dir / "antigravity"
            app_dir.mkdir(parents=True)

            stub = Path(td) / "stub_sync.py"
            args_out = Path(td) / "args.json"
            stub.write_text(
                "import json, pathlib, sys\n"
                f"pathlib.Path({str(args_out)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
                "print('stub ok')\n",
                encoding="utf-8",
            )

            store = settings_ui.SettingsStore(
                gemini_dir,
                app_dir,
                sync_script=stub,
                allow_cli_fallback=True,
                sidecar_wait_seconds=0.25,
            )
            code, resp = store.dispatch_action(
                {
                    "action": "hide_imported",
                    "params": {"ids": ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]},
                }
            )
            self.assertEqual(code, 200)
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["via"], "cli_fallback")
            argv = json.loads(args_out.read_text(encoding="utf-8"))
            self.assertIn("--hide-imported", argv)
            self.assertIn("--id", argv)
            self.assertIn("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", argv)

            # apply_sort_to_bottom passes explicit --sort-to-bottom and --sort-to-bottom-years
            code2, _ = store.dispatch_action(
                {
                    "action": "apply_sort_to_bottom",
                    "params": {"sort_to_bottom": True, "sort_to_bottom_years": 15},
                }
            )
            self.assertEqual(code2, 200)
            argv2 = json.loads(args_out.read_text(encoding="utf-8"))
            self.assertIn("--apply-sort-to-bottom", argv2)
            self.assertIn("--sort-to-bottom", argv2)
            self.assertIn("--sort-to-bottom-years", argv2)
            self.assertIn("15", argv2)

            # restore_timestamps passes --restore-timestamps
            code3, _ = store.dispatch_action({"action": "restore_timestamps", "params": {}})
            self.assertEqual(code3, 200)
            argv3 = json.loads(args_out.read_text(encoding="utf-8"))
            self.assertIn("--restore-timestamps", argv3)

            # apply_existing passes --sync-archive and sync_now passes --force
            code4, _ = store.dispatch_action({"action": "apply_existing", "params": {"sync_archive": True}})
            self.assertEqual(code4, 200)
            argv4 = json.loads(args_out.read_text(encoding="utf-8"))
            self.assertIn("--apply-existing", argv4)
            self.assertIn("--sync-archive", argv4)

            code5, _ = store.dispatch_action({"action": "sync_now", "params": {"force": True}})
            self.assertEqual(code5, 200)
            argv5 = json.loads(args_out.read_text(encoding="utf-8"))
            self.assertIn("--apply", argv5)
            self.assertIn("--force", argv5)

            # v1.2 prune_filtered and remove_imported pass new CLI flags
            code6, _ = store.dispatch_action(
                {"action": "prune_filtered", "params": {"include_protected": True, "dry_run": True}}
            )
            self.assertEqual(code6, 200)
            argv6 = json.loads(args_out.read_text(encoding="utf-8"))
            self.assertIn("--prune-filtered", argv6)
            self.assertIn("--include-protected", argv6)
            self.assertIn("--dry-run", argv6)

            code7, _ = store.dispatch_action({"action": "remove_imported", "params": {}})
            self.assertEqual(code7, 200)
            argv7 = json.loads(args_out.read_text(encoding="utf-8"))
            self.assertIn("--remove-imported", argv7)
            self.assertNotIn("--include-protected", argv7)


class ByteOrderMarkTests(unittest.TestCase):
    def test_config_saved_with_a_byte_order_mark_is_read_like_the_daemon_does(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cli_sync_config.json"
            path.write_bytes(b'\xef\xbb\xbf{"enabled": false}')
            cfg, _exists, err = settings_ui.load_config_safe(path)
            self.assertIsNone(err)
            self.assertFalse(cfg["enabled"])
            self.assertFalse(cli_to_app_sync.HotConfigLoader(path).load_if_changed(quiet=True)[0]["enabled"])


class V12FeaturesTests(unittest.TestCase):
    def test_version_sync_and_v12_config_validation(self) -> None:
        plugin_json = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin_json["version"], "1.3.0")
        self.assertEqual(settings_ui.APP_VERSION, "1.3.0")

        cfg = settings_ui.default_config()
        self.assertTrue(cfg["restore_display_timestamps"])
        self.assertEqual(cfg["filters"]["max_age_days"], 0)
        self.assertEqual(cfg["filters"]["max_imported_total"], 0)

        valid_payload = settings_ui.default_config()
        valid_payload["restore_display_timestamps"] = False
        valid_payload["filters"]["max_age_days"] = 30
        valid_payload["filters"]["max_imported_total"] = 100
        norm, errs = settings_ui.validate_and_normalize_config(valid_payload)
        self.assertEqual(errs, [])
        self.assertFalse(norm["restore_display_timestamps"])
        self.assertEqual(norm["filters"]["max_age_days"], 30)
        self.assertEqual(norm["filters"]["max_imported_total"], 100)

        for bad in (
            {"restore_display_timestamps": "yes"},
            {"filters": {"max_age_days": -1}},
            {"filters": {"max_age_days": 3651}},
            {"filters": {"max_age_days": True}},
            {"filters": {"max_imported_total": -5}},
            {"filters": {"max_imported_total": 10001}},
            {"filters": {"max_imported_total": False}},
        ):
            _, bad_errs = settings_ui.validate_and_normalize_config(bad)
            self.assertTrue(len(bad_errs) > 0, f"Expected validation error for {bad}")

    def test_display_timestamps_endpoint_and_direct_preview_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gemini_dir = Path(td) / ".gemini"
            app_dir = gemini_dir / "antigravity"
            (app_dir / "conversations").mkdir(parents=True)
            (app_dir / "annotations").mkdir(parents=True)
            (gemini_dir / "antigravity-cli" / "conversations").mkdir(parents=True)

            # 3 real clones (2 shifted, 1 unshifted) with live CLI sources: a clone without a
            # readable source or database is protected from pruning
            for cli_id, app_id, last_sec in (
                ("cli-1", "app-shifted-new", 1796800123),
                ("cli-2", "app-shifted-legacy", 1796700000),
                ("cli-3", "app-normal", 1796600000),
            ):
                # The fixture's newest timestamp is 24 s after `created_sec` with 2 steps
                _cid, src = _create_synthetic_cli_conv(
                    gemini_dir, created_sec=last_sec - 24, step_count=2
                )
                src = src.rename(src.with_name(f"{cli_id}.db"))
                shutil.copy2(src, app_dir / "conversations" / f"{app_id}.db")

            map_path = app_dir / "cli_import_map.json"
            map_payload = {
                "cli-1": {
                    "app_uuid": "app-shifted-new",
                    "sort_to_bottom": True,
                    "source_last_modified_sec": 1796800123,
                    "interaction_mode": 2,
                    "steps": 2,
                },
                "cli-2": {
                    "app_uuid": "app-shifted-legacy",
                    "sort_to_bottom": True,
                    "source_mtime_ns": 1796700000 * 1_000_000_000,
                    "interaction_mode": 1,
                    "steps": 2,
                },
                "cli-3": {
                    "app_uuid": "app-normal",
                    "sort_to_bottom": False,
                    "interaction_mode": 1,
                    "steps": 2,
                },
            }
            map_path.write_text(json.dumps(map_payload), encoding="utf-8")
            map_before = map_path.read_text(encoding="utf-8")

            srv = settings_ui.create_server(
                gemini_dir=gemini_dir,
                ui_dir=UI_DIR,
                port=0,
                allow_cli_fallback=False,
            )
            th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                token = srv.auth_token
                st, _, body = _http_request(srv.bound_port, "GET", "/api/display-timestamps")
                self.assertEqual(st, 200)
                ts_resp = json.loads(body.decode("utf-8"))
                self.assertTrue(ts_resp["ok"])
                self.assertTrue(ts_resp["enabled"])
                self.assertTrue(ts_resp["active"])
                self.assertEqual(ts_resp["count"], 2)
                self.assertEqual(ts_resp["map"]["app-shifted-new"], 1796800123)
                self.assertEqual(ts_resp["map"]["app-shifted-legacy"], 1796700000)
                self.assertNotIn("app-normal", ts_resp["map"])
                # Must be strictly read-only on cli_import_map.json
                self.assertEqual(map_path.read_text(encoding="utf-8"), map_before)

                # Turning off restore_display_timestamps empties the map cleanly
                cfg = settings_ui.default_config()
                cfg["restore_display_timestamps"] = False
                cfg["filters"]["exclude_non_interactive"] = True
                st_cfg, _, _ = _http_request(
                    srv.bound_port,
                    "PUT",
                    "/api/config",
                    body=json.dumps(cfg).encode("utf-8"),
                    headers={"X-Sidecar-Token": token},
                )
                self.assertEqual(st_cfg, 200)

                st2, _, body2 = _http_request(srv.bound_port, "GET", "/api/display-timestamps")
                self.assertEqual(st2, 200)
                ts_off = json.loads(body2.decode("utf-8"))
                self.assertFalse(ts_off["enabled"])
                self.assertFalse(ts_off["active"])
                self.assertEqual(ts_off["map"], {})

                # Direct preview_prune works locally without a running sidecar or fallback
                st3, _, body3 = _http_request(
                    srv.bound_port,
                    "POST",
                    "/api/action",
                    body=json.dumps({"action": "preview_prune", "params": {}}).encode("utf-8"),
                    headers={"X-Sidecar-Token": token},
                )
                self.assertEqual(st3, 200)
                p_resp = json.loads(body3.decode("utf-8"))
                self.assertTrue(p_resp["ok"])
                self.assertEqual(p_resp["via"], "direct")
                self.assertEqual(p_resp["result"]["stats"]["total_alive"], 3)
                self.assertEqual(p_resp["result"]["stats"]["would_prune"], 1)
                self.assertEqual(p_resp["result"]["stats"]["would_keep"], 2)

                st4, _, body4 = _http_request(
                    srv.bound_port,
                    "POST",
                    "/api/action",
                    body=json.dumps({"action": "preview_prune", "params": {"remove_all": True}}).encode("utf-8"),
                    headers={"X-Sidecar-Token": token},
                )
                self.assertEqual(st4, 200)
                p_all = json.loads(body4.decode("utf-8"))
                self.assertEqual(p_all["result"]["stats"]["would_prune"], 3)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=3)

    def test_cli_fallback_limit_is_long_and_reported(self) -> None:
        """Killing the child after 30 s cut off large imports."""
        self.assertGreaterEqual(settings_ui.CLI_FALLBACK_TIMEOUT_SEC, 120)
        with tempfile.TemporaryDirectory(prefix="agy_ui_slow_") as tmp:
            script = Path(tmp) / "slow.py"
            script.write_text("import time; time.sleep(60)", encoding="utf-8")
            store = settings_ui.SettingsStore(Path(tmp), Path(tmp) / "antigravity", sync_script=script)
            old_limit = settings_ui.CLI_FALLBACK_TIMEOUT_SEC
            settings_ui.CLI_FALLBACK_TIMEOUT_SEC = 1
            try:
                result = store._run_cli_fallback("sync_now", {})
            finally:
                settings_ui.CLI_FALLBACK_TIMEOUT_SEC = old_limit
        self.assertFalse(result["ok"])
        self.assertIn("after 1s", result["error"])

    def test_cli_fallback_enforces_utf8_under_cp932_env(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy_ui_utf8_") as tmp:
            gemini_dir = Path(tmp) / ".gemini"
            (gemini_dir / "antigravity" / "conversations").mkdir(parents=True, exist_ok=True)
            (gemini_dir / "antigravity-cli" / "conversations").mkdir(parents=True, exist_ok=True)
            cfg = settings_ui.default_config()
            cfg["import_tags"] = ["cli-sync", "檔案測試"]
            (gemini_dir / "antigravity" / "cli_sync_config.json").write_text(
                json.dumps(cfg, ensure_ascii=False), encoding="utf-8"
            )
            store = settings_ui.SettingsStore(
                gemini_dir,
                gemini_dir / "antigravity",
                sync_script=SCRIPTS_DIR / "cli_to_app_sync.py",
                allow_cli_fallback=True,
                sidecar_wait_seconds=0.25,
            )

            old_utf8 = os.environ.get("PYTHONUTF8")
            old_io = os.environ.get("PYTHONIOENCODING")
            os.environ["PYTHONUTF8"] = "0"
            os.environ["PYTHONIOENCODING"] = "cp932"
            try:
                status_code, payload = store.dispatch_action({"action": "sync_now", "params": {"force": True}})
            finally:
                if old_utf8 is None:
                    os.environ.pop("PYTHONUTF8", None)
                else:
                    os.environ["PYTHONUTF8"] = old_utf8
                if old_io is None:
                    os.environ.pop("PYTHONIOENCODING", None)
                else:
                    os.environ["PYTHONIOENCODING"] = old_io

            self.assertEqual(status_code, 200, payload)
            self.assertTrue(payload.get("ok"), payload)
            self.assertEqual(payload.get("via"), "cli_fallback")


class FrontendStaticSafetyAuditTests(unittest.TestCase):
    def test_zero_external_cdn_and_zero_unsafe_dom_sinks(self) -> None:
        files = [
            UI_DIR / "index.html",
            UI_DIR / "styles.css",
            UI_DIR / "app.js",
            UI_DIR / "preload_fallback.js",
        ]
        for f in files:
            text = f.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"https?://", f"External URL found in {f.name}")
            if f.suffix == ".js":
                for forbidden in (
                    "innerHTML",
                    "outerHTML",
                    "insertAdjacentHTML",
                    "document.write",
                    "eval(",
                    "new Function",
                ):
                    self.assertNotIn(forbidden, text, f"Unsafe sink {forbidden} found in {f.name}")
            if f.suffix == ".html":
                self.assertNotRegex(text, r"\son[a-z]+\s*=", "Inline event handler found in index.html")
                self.assertNotIn("<style", text.lower(), "Inline <style> found in index.html")


if __name__ == "__main__":
    unittest.main()
