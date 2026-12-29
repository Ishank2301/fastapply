from __future__ import annotations

import gzip
import io
import os
import re
import stat
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any

MAX_DMARC_XML_BYTES = 2 * 1024 * 1024  # 2 MB decompressed safety cap
_MAX_GZIP_HEADER_BYTES = 16 * 1024
_COUNT_RE = re.compile(r"[0-9]{1,12}")


def _decompress_capped(raw_stream: io.BufferedIOBase | io.RawIOBase | gzip.GzipFile, max_bytes: int) -> bytes:
    try:
        data = raw_stream.read(max_bytes + 1)
    except (EOFError, zlib.error, OSError) as exc:
        raise ValueError(f"Corrupted or truncated gzip DMARC report: {type(exc).__name__}") from None
    if len(data) > max_bytes:
        raise ValueError(f"DMARC XML exceeded {max(1, max_bytes // (1024 * 1024))} MB decompressed safety limit.")
    return data


def _validate_gzip_header_bounded(raw_bytes: bytes, max_header: int = _MAX_GZIP_HEADER_BYTES) -> None:
    if len(raw_bytes) < 10 or raw_bytes[:2] != b"\x1f\x8b":
        raise ValueError("Invalid gzip header in DMARC report.")
    flags = raw_bytes[3]
    pos = 10
    if flags & 0x04:  # FEXTRA
        if pos + 2 > len(raw_bytes):
            raise ValueError("Truncated gzip FEXTRA header.")
        xlen = int.from_bytes(raw_bytes[pos : pos + 2], "little")
        pos += 2 + xlen
    if flags & 0x08:  # FNAME
        end = raw_bytes.find(b"\x00", pos, min(len(raw_bytes), max_header + 1))
        if end == -1:
            raise ValueError("DMARC gzip FNAME header exceeded safety limit or truncated.")
        pos = end + 1
    if flags & 0x10:  # FCOMMENT
        end = raw_bytes.find(b"\x00", pos, min(len(raw_bytes), max_header + 1))
        if end == -1:
            raise ValueError("DMARC gzip FCOMMENT header exceeded safety limit or truncated.")
        pos = end + 1
    if flags & 0x02:  # FHCRC
        pos += 2
    if pos > max_header or pos > len(raw_bytes):
        raise ValueError("DMARC gzip header exceeded safety limit or truncated.")


def _reject_unsafe_xml(data: bytes) -> None:
    # Strip null bytes to catch UTF-16/UTF-32 encoded DTD/ENTITY declarations.
    collapsed = data.replace(b"\x00", b"").lower()
    if b"<!doctype" in collapsed or b"<!entity" in collapsed:
        raise ValueError("Unsafe XML declaration (DOCTYPE/ENTITY) rejected.")


def load_dmarc_xml_bytes(source: bytes | Path, *, max_bytes: int = MAX_DMARC_XML_BYTES) -> bytes:
    """Safely load raw or gzipped DMARC XML bytes with O_NOFOLLOW, header bounds, and byte cap."""
    if isinstance(source, Path):
        fd = os.open(str(source), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("Refusing non-regular file for DMARC report.")
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                raw_source = _decompress_capped(fh, max_bytes)
        finally:
            if fd >= 0:
                os.close(fd)
        is_gz = source.suffix.lower() == ".gz" or raw_source[:2] == b"\x1f\x8b"
    else:
        if len(source) > max_bytes:
            raise ValueError(f"DMARC XML exceeded {max(1, max_bytes // (1024 * 1024))} MB decompressed safety limit.")
        raw_source = source
        is_gz = raw_source[:2] == b"\x1f\x8b"

    if is_gz:
        _validate_gzip_header_bounded(raw_source)
        with gzip.GzipFile(fileobj=io.BytesIO(raw_source), mode="rb") as gz:
            data = _decompress_capped(gz, max_bytes)
    else:
        data = raw_source
    _reject_unsafe_xml(data)
    return data


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _find_text(elem: ET.Element | None, *path: str) -> str:
    cur = elem
    for step in path:
        if cur is None:
            return ""
        nxt = None
        for child in cur:
            if _local_tag(child.tag) == step:
                nxt = child
                break
        cur = nxt
    return (cur.text or "").strip() if cur is not None else ""


def _recommend_policy(current_policy: str, total: int, fail_rate_pct: float) -> str:
    if total < 10:
        return "stay_p_none"
    if fail_rate_pct > 1.0:
        return "investigate_before_enforcement"
    pol = current_policy.lower()
    if pol == "none":
        return "quarantine"
    if pol == "quarantine":
        return "reject"
    if pol == "reject":
        return "maintain_reject"
    return "stay_p_none"


def parse_dmarc_report(source: bytes | Path) -> dict[str, Any]:
    """Parse a DMARC rua aggregate XML (or .xml.gz) report safely without external entity expansion."""
    data = load_dmarc_xml_bytes(source)
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"Malformed DMARC XML report: {exc}") from None

    org_name = _find_text(root, "report_metadata", "org_name")
    domain = _find_text(root, "policy_published", "domain")
    current_policy = _find_text(root, "policy_published", "p") or "none"

    total_messages = 0
    dkim_pass = 0
    spf_pass = 0
    aligned_pass = 0
    fail_sources: list[dict[str, Any]] = []

    for child in root:
        if _local_tag(child.tag) != "record":
            continue
        count_raw = _find_text(child, "row", "count")
        count = int(count_raw) if _COUNT_RE.fullmatch(count_raw) else 0
        if count <= 0:
            continue
        src_ip = _find_text(child, "row", "source_ip")
        dkim_res = _find_text(child, "row", "policy_evaluated", "dkim").lower()
        spf_res = _find_text(child, "row", "policy_evaluated", "spf").lower()
        total_messages += count
        if dkim_res == "pass":
            dkim_pass += count
        if spf_res == "pass":
            spf_pass += count
        if dkim_res == "pass" or spf_res == "pass":
            aligned_pass += count
        else:
            fail_sources.append(
                {
                    "source_ip": src_ip,
                    "count": count,
                    "dkim": dkim_res or "unknown",
                    "spf": spf_res or "unknown",
                }
            )

    fail_count = max(0, total_messages - aligned_pass)
    fail_rate_pct = round((fail_count / total_messages) * 100.0, 2) if total_messages > 0 else 0.0
    fail_sources.sort(key=lambda r: r["count"], reverse=True)

    return {
        "org_name": org_name,
        "domain": domain,
        "current_policy": current_policy,
        "total_messages": total_messages,
        "dkim_pass": dkim_pass,
        "spf_pass": spf_pass,
        "aligned_pass": aligned_pass,
        "fail_count": fail_count,
        "fail_rate_pct": fail_rate_pct,
        "fail_sources": fail_sources,
        "recommended_policy": _recommend_policy(current_policy, total_messages, fail_rate_pct),
    }
