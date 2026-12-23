"""The first key is shown once and stored only as a digest."""

import argparse
import hashlib
import json

from sqlalchemy import select

from ledgerflow.cli import main as cli
from ledgerflow.persistence.models import ApiKey


def test_bootstrap_prints_raw_key_once_and_stores_only_digest(db, monkeypatch, capsys):
    settings = db["settings"].model_copy(update={"ledgerflow_db_name": db["database"]})
    monkeypatch.setattr(cli, "get_settings", lambda process=None: settings)
    args = argparse.Namespace(org="Bootstrap Org", merchant="Bootstrap Shop", json=True)
    assert cli._bootstrap(args) == 0
    output = capsys.readouterr().out
    result = json.loads(output)
    raw = result["api_key"]
    assert output.count(raw) == 1
    assert raw.startswith("lfk_")
    with db["factory"]() as session:
        key = session.scalar(select(ApiKey).where(ApiKey.id == result.get("key_id", "")))
        assert key is None
        digest_rows = session.scalars(
            select(ApiKey).where(ApiKey.key_digest == hashlib.sha256(raw.encode()).digest())
        ).all()
        assert len(digest_rows) == 1
        assert raw.encode() not in digest_rows[0].key_digest
