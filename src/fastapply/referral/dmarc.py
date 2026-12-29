from __future__ import annotations

import gzip
import io
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

MAX_DMARC_XML_BYTES = 2 * 1024 * 1024  # 2 MB decompressed safety cap


def _decompress_capped(raw_stream: io.BufferedIOBase | io.RawIOBase | gzip.GzipFile, max_bytes: int) -> bytes:
    data = raw_stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"DMARC XML exceeded {max_bytes // (1024 * 1024)} MB decompressed safety limit.")
    return data


def _reject_unsafe_xml(data: bytes) -> None:
    # Strip null bytes to catch UTF-16/UTF-32 encoded DTD/ENTITY declarations.
    collapsed = data.replace(b"\x00", b"").lower()
    if b"<!doctype" in collapsed or b"<!entity" in collapsed:
        raise ValueError("Unsafe XML declaration (DOCTYPE/ENTITY) rejected.")


def load_dmarc_xml_bytes(source: bytes | Path, *, max_bytes: int = MAX_DMARC_XML_BYTES) -> bytes:
    """Safely load raw or gzipped DMARC XML bytes with a strict decompressed byte cap."""
    if isinstance(source, Path):
        with source.open("rb") as fh:
            prefix = fh.read(2)
            fh.seek(0)
            is_gz = source.suffix.lower() == ".gz" or prefix == b"\x1f\x8b"
            if is_gz:
                with gzip.GzipFile(fileobj=fh, mode="rb") as gz:
                    data = _decompress_capped(gz, max_bytes)
            else:
                data = _decompress_capped(fh, max_bytes)
    else:
        if source[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(source), mode="rb") as gz:
                data = _decompress_capped(gz, max_bytes)
        else:
            if len(source) > max_bytes:
                raise ValueError(f"DMARC XML exceeded {max_bytes // (1024 * 1024)} MB decompressed safety limit.")
            data = source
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
        count = int(count_raw) if count_raw.isdigit() else 0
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
