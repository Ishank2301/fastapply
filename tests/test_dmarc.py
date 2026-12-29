from __future__ import annotations

import gzip
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fastapply.db import Database
from fastapply.notify.router import evaluate_health
from fastapply.referral.dmarc import MAX_DMARC_XML_BYTES, parse_dmarc_report

_VALID_DMARC_XML = """<?xml version="1.0" encoding="UTF-8" ?>
<feedback>
  <report_metadata>
    <org_name>google.com</org_name>
    <report_id>rep-1</report_id>
  </report_metadata>
  <policy_published>
    <domain>me.dev</domain>
    <p>none</p>
  </policy_published>
  <record>
    <row>
      <source_ip>209.85.220.41</source_ip>
      <count>12</count>
      <policy_evaluated>
        <disposition>none</disposition>
        <dkim>pass</dkim>
        <spf>pass</spf>
      </policy_evaluated>
    </row>
  </record>
  <record>
    <row>
      <source_ip>198.51.100.7</source_ip>
      <count>3</count>
      <policy_evaluated>
        <disposition>none</disposition>
        <dkim>fail</dkim>
        <spf>fail</spf>
      </policy_evaluated>
    </row>
  </record>
</feedback>
""".encode("utf-8")


def test_parse_dmarc_xml_and_gzip_report(tmp_path: Path):
    xml_path = tmp_path / "report.xml"
    xml_path.write_bytes(_VALID_DMARC_XML)
    rep = parse_dmarc_report(xml_path)
    assert rep["org_name"] == "google.com"
    assert rep["domain"] == "me.dev"
    assert rep["current_policy"] == "none"
    assert rep["total_messages"] == 15
    assert rep["dkim_pass"] == 12
    assert rep["spf_pass"] == 12
    assert rep["aligned_pass"] == 12
    assert rep["fail_count"] == 3
    assert rep["fail_rate_pct"] == 20.0
    assert rep["fail_sources"][0]["source_ip"] == "198.51.100.7"
    assert rep["recommended_policy"] == "investigate_before_enforcement"

    gz_path = tmp_path / "report.xml.gz"
    clean_xml = _VALID_DMARC_XML.replace(b"<dkim>fail</dkim>", b"<dkim>pass</dkim>")
    gz_path.write_bytes(gzip.compress(clean_xml))
    rep_gz = parse_dmarc_report(gz_path)
    assert rep_gz["aligned_pass"] == 15
    assert rep_gz["fail_rate_pct"] == 0.0
    assert rep_gz["recommended_policy"] == "quarantine"


def test_dmarc_rejects_xxe_and_utf16_doctype():
    xxe = b"""<?xml version="1.0"?>
    <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
    <feedback><record>&xxe;</record></feedback>"""
    with pytest.raises(ValueError, match="DOCTYPE|ENTITY|Unsafe XML"):
        parse_dmarc_report(xxe)

    xxe_u16 = '<!DOCTYPE foo><feedback/>'.encode("utf-16")
    with pytest.raises(ValueError, match="DOCTYPE|ENTITY|Unsafe XML"):
        parse_dmarc_report(xxe_u16)


def test_dmarc_rejects_gzip_bomb_over_2mb(tmp_path: Path):
    bomb_path = tmp_path / "bomb.xml.gz"
    oversized = b"<feedback>" + (b"A" * (MAX_DMARC_XML_BYTES + 1024)) + b"</feedback>"
    bomb_path.write_bytes(gzip.compress(oversized))
    with pytest.raises(ValueError, match="2 MB|limit|exceeded"):
        parse_dmarc_report(bomb_path)


def test_health_alerts_on_high_dmarc_fail_rate(tmp_path: Path):
    db = Database(tmp_path / "dm.db")
    db.migrate()
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    db.set_bot_state("last_inbox_sync_utc", now.isoformat())
    st = evaluate_health(db, now_utc=now, oauth_ok=True, dmarc_fail_rate_pct=12.5)
    assert st.healthy is False
    assert any("dmarc" in a.lower() for a in st.alerts)
    db.close()
