#!/usr/bin/env python3
"""Bounds and malformed-input hardening tests for the zero-dependency protobuf wire codec."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import decode_proto_wire as wire_mod  # noqa: E402


def _nest(levels: int) -> bytes:
    blob = wire_mod.encode_wire_fields([(1, 0, 42)])
    for _ in range(levels):
        blob = wire_mod.encode_wire_fields([(1, 2, blob)])
    return blob


def _tree_depth(items: List[Dict[str, Any]]) -> int:
    depth = 0
    cursor = items
    while cursor:
        nxt = None
        for entry in cursor:
            if isinstance(entry.get("submsg"), list):
                nxt = entry["submsg"]
                break
        if nxt is None:
            break
        depth += 1
        cursor = nxt
    return depth


class VarintBoundsTest(unittest.TestCase):
    def test_rejects_ten_byte_varint_wider_than_64_bits(self) -> None:
        with self.assertRaises(ValueError):
            wire_mod.read_varint(b"\x80" * 9 + b"\x02", 0)

    def test_rejects_eleven_byte_varint(self) -> None:
        with self.assertRaises(ValueError):
            wire_mod.read_varint(b"\xff" * 10 + b"\x01", 0)

    def test_accepts_full_uint64_range_and_negative_roundtrip(self) -> None:
        encoded = wire_mod.encode_varint(-1)
        self.assertEqual(len(encoded), 10)
        value, pos = wire_mod.read_varint(encoded, 0)
        self.assertEqual(value, (1 << 64) - 1)
        self.assertEqual(pos, 10)
        for sample in (0, 1, 127, 128, (1 << 32) - 1, (1 << 63), (1 << 64) - 1):
            decoded, _ = wire_mod.read_varint(wire_mod.encode_varint(sample), 0)
            self.assertEqual(decoded, sample)

    def test_truncated_varint_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            wire_mod.read_varint(b"\x80\x80", 0)


class WireFieldBoundsTest(unittest.TestCase):
    def test_huge_declared_length_on_tiny_buffer_is_rejected(self) -> None:
        blob = (
            wire_mod.encode_varint((1 << 3) | 2)
            + wire_mod.encode_varint(1024 * 1024 * 1024)
            + b"abc"
        )
        with self.assertRaises(ValueError):
            wire_mod.parse_wire_fields(blob)

    def test_field_count_flood_is_rejected(self) -> None:
        flood = b"\x08\x01" * (wire_mod.DEFAULT_MAX_WIRE_FIELDS + 5)
        with self.assertRaises(ValueError):
            wire_mod.parse_wire_fields(flood)

    def test_field_count_limit_is_adjustable(self) -> None:
        blob = b"\x08\x01" * 50
        self.assertEqual(len(wire_mod.parse_wire_fields(blob, max_fields=50)), 50)
        with self.assertRaises(ValueError):
            wire_mod.parse_wire_fields(blob, max_fields=49)
        self.assertEqual(len(wire_mod.parse_wire_fields(blob, max_fields=None)), 50)

    def test_field_number_range_follows_protobuf_limit(self) -> None:
        max_field = 0x1FFFFFFF
        ok = wire_mod.encode_varint((max_field << 3) | 0) + b"\x01"
        self.assertEqual(wire_mod.parse_wire_fields(ok), [(max_field, 0, 1)])
        too_big = wire_mod.encode_varint(((max_field + 1) << 3) | 0) + b"\x01"
        with self.assertRaises(ValueError):
            wire_mod.parse_wire_fields(too_big)
        with self.assertRaises(ValueError):
            wire_mod.parse_wire_fields(b"\x00\x01")

    def test_truncated_fixed_width_fields_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            wire_mod.parse_wire_fields(b"\x09" + b"\x00" * 7)
        with self.assertRaises(ValueError):
            wire_mod.parse_wire_fields(b"\x0d" + b"\x00" * 3)

    def test_rewriters_leave_malformed_blobs_untouched(self) -> None:
        """Timestamp shifters must fail closed (return the input) instead of raising or mangling."""
        flood = b"\x08\x01" * (wire_mod.DEFAULT_MAX_WIRE_FIELDS + 5)
        overflow = b"\x08" + b"\x80" * 9 + b"\x02"
        for bad in (flood, overflow, b"\x0a\xff\xff\xff\xff\x0f"):
            out, max_sec = wire_mod.shift_nested_timestamp_fields(bad, {1, 6}, 315_360_000)
            self.assertIs(out, bad)
            self.assertEqual(max_sec, 0)
            out, max_sec = wire_mod.shift_step_payload_timestamps(bad, {1, 6}, 315_360_000)
            self.assertIs(out, bad)
            self.assertEqual(max_sec, 0)
        self.assertIsNone(wire_mod.parse_protobuf_timestamp(overflow))

    def test_valid_message_still_roundtrips_losslessly(self) -> None:
        fields = [
            (1, 0, 1),
            (2, 2, b"hello"),
            (3, 1, b"\x01" * 8),
            (4, 5, b"\x02" * 4),
            (18, 2, "專案".encode("utf-8")),
            (25, 0, (1 << 64) - 1),
        ]
        blob = wire_mod.encode_wire_fields(fields)
        self.assertEqual(wire_mod.parse_wire_fields(blob), fields)
        self.assertEqual(wire_mod.encode_wire_fields(wire_mod.parse_wire_fields(blob)), blob)


class DecodeTreeBoundsTest(unittest.TestCase):
    def test_absurd_max_depth_is_clamped_and_never_overflows_the_stack(self) -> None:
        nested = _nest(2000)
        tree = wire_mod.decode_tree(nested, max_depth=5000)
        self.assertEqual(len(tree), 1)
        self.assertLessEqual(_tree_depth(tree), wire_mod.MAX_DECODE_DEPTH)

    def test_negative_max_depth_is_treated_as_zero(self) -> None:
        tree = wire_mod.decode_tree(_nest(3), max_depth=-7)
        self.assertEqual(len(tree), 1)
        self.assertNotIn("submsg", tree[0])

    def test_node_budget_truncates_cleanly(self) -> None:
        wide = b"\x08\x01" * 200
        tree = wire_mod.decode_tree(wide, max_nodes=25)
        self.assertEqual(len(tree), 26)
        self.assertTrue(tree[-1].get("truncated"))
        self.assertTrue(all("field" in entry for entry in tree[:-1]))

    def test_node_budget_is_shared_across_nested_messages(self) -> None:
        inner = b"\x08\x01" * 40
        blob = wire_mod.encode_wire_fields([(1, 2, inner), (2, 2, inner), (3, 2, inner)])
        tree = wire_mod.decode_tree(blob, max_nodes=30)

        def count(items: List[Dict[str, Any]]) -> int:
            total = 0
            for entry in items:
                if "field" in entry:
                    total += 1
                if isinstance(entry.get("submsg"), list):
                    total += count(entry["submsg"])
            return total

        self.assertLessEqual(count(tree), 30)

    def test_default_decode_is_unchanged_for_small_messages(self) -> None:
        blob = wire_mod.encode_wire_fields(
            [(1, 0, 7), (2, 2, b"plain text value"), (3, 2, wire_mod.encode_wire_fields([(1, 0, 9)]))]
        )
        tree = wire_mod.decode_tree(blob)
        self.assertEqual([entry["field"] for entry in tree], [1, 2, 3])
        self.assertEqual(tree[0]["varint"], 7)
        self.assertEqual(tree[1]["str"], "plain text value")


class DecodeCliBoundsTest(unittest.TestCase):
    def _run_cli(self, argv: List[str]) -> "tuple[int, str, str]":
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["decode_proto_wire.py", *argv]):
            with redirect_stdout(out), redirect_stderr(err):
                code = wire_mod.main()
        return code, out.getvalue(), err.getvalue()

    def test_cli_refuses_files_above_the_size_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "big.pb"
            path.write_bytes(b"\x08\x01" * 64)
            with mock.patch.object(wire_mod, "MAX_CLI_FILE_BYTES", 100):
                code, out, err = self._run_cli([str(path)])
            self.assertEqual(code, 1)
            self.assertIn("safety limit", err)
            self.assertEqual(out, "")

    def test_cli_tolerates_hostile_limit_and_depth_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested.pb"
            path.write_bytes(_nest(1500))
            code, out, _ = self._run_cli([str(path), "--max-depth", "999999", "--limit", "-5"])
            self.assertEqual(code, 0)
            self.assertIn("Top-level field counts", out)
            code, out, _ = self._run_cli([str(path), "--max-depth", "999999", "--limit", "999999999"])
            self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
