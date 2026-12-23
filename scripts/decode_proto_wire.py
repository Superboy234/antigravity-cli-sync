#!/usr/bin/env python3
"""Zero-dependency Protobuf wire-format decoder and targeted field rewriter."""

from __future__ import annotations

import argparse
import datetime
import json
import struct
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

MIN_TIMESTAMP_EPOCH = 946_684_800  # 2000-01-01T00:00:00Z


def read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError(f"varint too long at offset {pos}")
    raise ValueError("truncated varint")


def encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def parse_wire_fields(buf: bytes) -> List[Tuple[int, int, Any]]:
    """Return list of (field_number, wire_type, raw_value)."""
    fields: List[Tuple[int, int, Any]] = []
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise ValueError(f"invalid field number 0 at offset {pos}")
        if wire_type == 0:  # varint
            val, pos = read_varint(buf, pos)
            fields.append((field_num, wire_type, val))
        elif wire_type == 1:  # 64-bit
            if pos + 8 > n:
                raise ValueError("truncated 64-bit field")
            val = buf[pos : pos + 8]
            pos += 8
            fields.append((field_num, wire_type, val))
        elif wire_type == 2:  # length-delimited
            length, pos = read_varint(buf, pos)
            if pos + length > n:
                raise ValueError("truncated length-delimited field")
            val = buf[pos : pos + length]
            pos += length
            fields.append((field_num, wire_type, val))
        elif wire_type == 5:  # 32-bit
            if pos + 4 > n:
                raise ValueError("truncated 32-bit field")
            val = buf[pos : pos + 4]
            pos += 4
            fields.append((field_num, wire_type, val))
        else:
            raise ValueError(f"unsupported wire type {wire_type} at offset {pos}")
    return fields


def encode_wire_fields(fields: List[Tuple[int, int, Any]]) -> bytes:
    """Re-serialize parsed (field_number, wire_type, raw_value) entries losslessly."""
    out = bytearray()
    for field_num, wire_type, val in fields:
        out.extend(encode_varint((field_num << 3) | wire_type))
        if wire_type == 0:
            out.extend(encode_varint(int(val)))
        elif wire_type == 1:
            assert isinstance(val, (bytes, bytearray)) and len(val) == 8
            out.extend(val)
        elif wire_type == 2:
            assert isinstance(val, (bytes, bytearray))
            out.extend(encode_varint(len(val)))
            out.extend(val)
        elif wire_type == 5:
            assert isinstance(val, (bytes, bytearray)) and len(val) == 4
            out.extend(val)
        else:
            raise ValueError(f"unsupported wire type {wire_type}")
    return bytes(out)


def rewrite_length_delimited_fields(
    buf: bytes,
    replacements: Dict[int, bytes],
    *,
    insert_missing: bool = False,
) -> bytes:
    """Replace specified top-level wire-type-2 fields while preserving all other bytes."""
    fields = parse_wire_fields(buf)
    seen = set()
    updated: List[Tuple[int, int, Any]] = []
    for field_num, wire_type, val in fields:
        if wire_type == 2 and field_num in replacements:
            if field_num not in seen:
                updated.append((field_num, 2, replacements[field_num]))
                seen.add(field_num)
            # drop duplicate occurrences of replaced scalar string/bytes field
        else:
            updated.append((field_num, wire_type, val))
    if insert_missing:
        for field_num, new_val in replacements.items():
            if field_num not in seen:
                updated.append((field_num, 2, new_val))
    return encode_wire_fields(updated)


def parse_protobuf_timestamp(raw: bytes) -> Optional[Tuple[int, int]]:
    """Parse a google.protobuf.Timestamp message into (seconds, nanos), or None."""
    if not raw:
        return None
    try:
        sub = parse_wire_fields(raw)
    except ValueError:
        return None
    if not sub or any(wt != 0 or fn not in (1, 2) for fn, wt, _ in sub):
        return None
    secs: Optional[int] = None
    nanos = 0
    for fn, _, val in sub:
        if fn == 1:
            secs = int(val)
        elif fn == 2:
            nanos = int(val)
    if secs is None or secs <= 0 or secs >= (1 << 63):
        return None
    if nanos < 0 or nanos >= 1_000_000_000:
        return None
    return secs, nanos


def shift_protobuf_timestamp(
    raw: bytes,
    shift_seconds: int,
    *,
    min_epoch: int = MIN_TIMESTAMP_EPOCH,
) -> Tuple[bytes, Optional[int]]:
    """Shift a google.protobuf.Timestamp backwards by `shift_seconds` while preserving nanos.

    When `shift_seconds == 0`, returns `(raw, orig_seconds)` without modifying bytes.
    """
    parsed = parse_protobuf_timestamp(raw)
    if parsed is None:
        return raw, None
    orig_sec, _ = parsed
    if shift_seconds <= 0 or orig_sec <= min_epoch:
        return raw, orig_sec
    new_sec = max(min_epoch, orig_sec - shift_seconds)
    if new_sec == orig_sec:
        return raw, orig_sec
    sub = parse_wire_fields(raw)
    updated: List[Tuple[int, int, Any]] = []
    for fn, wt, val in sub:
        if fn == 1 and wt == 0:
            updated.append((1, 0, new_sec))
        else:
            updated.append((fn, wt, val))
    return encode_wire_fields(updated), new_sec


def shift_nested_timestamp_fields(
    buf: bytes,
    target_fields: Set[int],
    shift_seconds: int,
    *,
    min_epoch: int = MIN_TIMESTAMP_EPOCH,
) -> Tuple[bytes, int]:
    """Shift specified top-level Timestamp submessage fields losslessly.

    Returns `(possibly_updated_bytes, max_effective_seconds)`.
    """
    if not buf:
        return buf, 0
    try:
        fields = parse_wire_fields(buf)
    except ValueError:
        return buf, 0
    max_sec = 0
    changed = False
    updated: List[Tuple[int, int, Any]] = []
    for fn, wt, val in fields:
        if wt == 2 and fn in target_fields:
            new_val, eff_sec = shift_protobuf_timestamp(val, shift_seconds, min_epoch=min_epoch)
            if eff_sec is not None and eff_sec > max_sec:
                max_sec = eff_sec
            if new_val != val:
                changed = True
            updated.append((fn, wt, new_val))
        else:
            updated.append((fn, wt, val))
    if not changed:
        return buf, max_sec
    return encode_wire_fields(updated), max_sec


def shift_step_payload_timestamps(
    buf: bytes,
    target_fields: Set[int],
    shift_seconds: int,
    *,
    metadata_field: int = 5,
    min_epoch: int = MIN_TIMESTAMP_EPOCH,
) -> Tuple[bytes, int]:
    """Shift Timestamp fields inside an embedded step metadata submessage (default field 5)."""
    if not buf:
        return buf, 0
    try:
        fields = parse_wire_fields(buf)
    except ValueError:
        return buf, 0
    max_sec = 0
    changed = False
    updated: List[Tuple[int, int, Any]] = []
    for fn, wt, val in fields:
        if wt == 2 and fn == metadata_field:
            new_sub, sub_max = shift_nested_timestamp_fields(
                val, target_fields, shift_seconds, min_epoch=min_epoch
            )
            if sub_max > max_sec:
                max_sec = sub_max
            if new_sub != val:
                changed = True
            updated.append((fn, wt, new_sub))
        else:
            updated.append((fn, wt, val))
    if not changed:
        return buf, max_sec
    return encode_wire_fields(updated), max_sec


def _try_decode_timestamp(raw: bytes) -> Optional[str]:
    try:
        sub = parse_wire_fields(raw)
    except ValueError:
        return None
    if not sub or any(wt != 0 or fn not in (1, 2) for fn, wt, _ in sub):
        return None
    secs = 0
    nanos = 0
    for fn, _, val in sub:
        if fn == 1:
            secs = val
        elif fn == 2:
            nanos = val
    if 1_500_000_000 <= secs <= 2_200_000_000 and 0 <= nanos < 1_000_000_000:
        dt = datetime.datetime.fromtimestamp(secs, tz=datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{nanos:09d}Z"
    return None


def _is_printable_utf8(raw: bytes) -> Optional[str]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text:
        return ""
    bad = sum(1 for ch in text if ord(ch) < 32 and ch not in "\r\n\t")
    if bad == 0:
        return text
    return None


def decode_tree(
    buf: bytes, *, depth: int = 0, max_depth: int = 4, max_str_len: int = 160
) -> List[Dict[str, Any]]:
    """Decode protobuf wire bytes into a JSON-friendly structured representation."""
    items: List[Dict[str, Any]] = []
    for fn, wt, val in parse_wire_fields(buf):
        entry: Dict[str, Any] = {"field": fn, "wire": wt}
        if wt == 0:
            entry["varint"] = val
        elif wt == 1:
            entry["fixed64_hex"] = val.hex()
            entry["double"] = struct.unpack("<d", val)[0]
        elif wt == 5:
            entry["fixed32_hex"] = val.hex()
            entry["float"] = struct.unpack("<f", val)[0]
        elif wt == 2:
            ts = _try_decode_timestamp(val)
            if ts is not None:
                entry["timestamp"] = ts
            else:
                text = _is_printable_utf8(val)
                parsed_sub = None
                if depth < max_depth and len(val) >= 2 and text is None:
                    try:
                        parsed_sub = decode_tree(
                            val,
                            depth=depth + 1,
                            max_depth=max_depth,
                            max_str_len=max_str_len,
                        )
                    except ValueError:
                        parsed_sub = None
                elif depth < max_depth and len(val) >= 2 and text is not None:
                    # Heuristic: embedded message bytes may coincidentally be valid ASCII
                    # if short; prefer string when clearly URL/UUID/prose.
                    if any(ch in text for ch in (" ", "/", ":", "-", "\n")):
                        parsed_sub = None
                    else:
                        try:
                            cand = parse_wire_fields(val)
                            if cand and all(1 <= f <= 200 for f, _, _ in cand):
                                parsed_sub = decode_tree(
                                    val,
                                    depth=depth + 1,
                                    max_depth=max_depth,
                                    max_str_len=max_str_len,
                                )
                        except ValueError:
                            parsed_sub = None
                if parsed_sub is not None:
                    entry["submsg"] = parsed_sub
                    entry["len"] = len(val)
                elif text is not None:
                    entry["str"] = (
                        text if len(text) <= max_str_len else text[:max_str_len] + "...(truncated)"
                    )
                    entry["len"] = len(val)
                else:
                    entry["bytes_hex"] = val[:32].hex() + ("..." if len(val) > 32 else "")
                    entry["len"] = len(val)
        items.append(entry)
    return items


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfig = getattr(stream, "reconfigure", None)
        if callable(reconfig):
            try:
                reconfig(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def main() -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Decode raw protobuf wire-format files.")
    parser.add_argument("path", type=Path, help="Path to .pb file")
    parser.add_argument("--max-depth", type=int, default=3)
    parser.add_argument("--limit", type=int, default=20, help="Max top-level entries to display")
    args = parser.parse_args()

    data = args.path.read_bytes()
    fields = parse_wire_fields(data)
    counts: Dict[int, int] = {}
    for fn, _, _ in fields:
        counts[fn] = counts.get(fn, 0) + 1
    print(f"File: {args.path} ({len(data)} bytes)")
    print(f"Top-level field counts: {counts}")
    preview = decode_tree(
        encode_wire_fields(fields[: args.limit]),
        max_depth=args.max_depth,
    )
    print(json.dumps(preview, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
