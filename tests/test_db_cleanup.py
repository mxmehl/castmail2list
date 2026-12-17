# SPDX-FileCopyrightText: 2026 Max Mehl <https://mehl.mx>
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for DB retention helpers and the --cleanup db-* CLI targets."""

import argparse
from datetime import UTC, datetime, timedelta

from castmail2list.app import create_app, run_one_off_commands
from castmail2list.db_cleanup import purge_logs, purge_raw, vacuum_db
from castmail2list.models import EmailIn, EmailOut, Logs, db

OLD = datetime.now(UTC) - timedelta(days=200)
NEW = datetime.now(UTC) - timedelta(days=1)


def _add_mail(mid: str, when: datetime) -> None:
    """Add one EmailIn and one EmailOut, both with raw content."""
    db.session.add(
        EmailIn(
            message_id=mid,
            list_id="test",
            subject="s",
            from_addr="a@example.com",
            headers="{}",
            raw="RAW" * 100,
            received_at=when,
            status="ok",
        )
    )
    db.session.add(
        EmailOut(
            message_id=f"out-{mid}",
            email_in_mid=mid,
            list_id="test",
            subject="s",
            raw="RAW" * 100,
            sent_at=when,
        )
    )
    db.session.commit()


def _add_log(when: datetime) -> None:
    """Add a log entry."""
    db.session.add(Logs(level="info", event="e", message="m", timestamp=when))
    db.session.commit()


def _raws() -> dict[str, tuple[str | None, str | None]]:
    """Return {mid: (email_in.raw, email_out.raw)}."""
    return {
        i.message_id: (i.raw, EmailOut.query.filter_by(email_in_mid=i.message_id).one().raw)
        for i in EmailIn.query.all()
    }


def test_purge_raw_only_old(client):
    """Only old rows lose raw; metadata stays and counts are correct."""
    _add_mail("old", OLD)
    _add_mail("new", NEW)

    assert purge_raw("90days") == (1, 1)

    raws = _raws()
    assert raws["old"] == (None, None)
    assert raws["new"][0]
    assert raws["new"][1]
    assert EmailIn.query.filter_by(message_id="old").one().subject == "s"


def test_purge_raw_dry(client):
    """Dry mode counts but changes nothing."""
    _add_mail("old", OLD)
    assert purge_raw("90days", dry=True) == (1, 1)
    assert all(_raws()["old"])


def test_purge_logs(client):
    """Old logs are deleted, recent ones stay, dry mode changes nothing."""
    _add_log(OLD)
    _add_log(NEW)

    assert purge_logs("90days", dry=True) == 1
    assert Logs.query.count() == 2
    assert purge_logs("90days") == 1
    assert Logs.query.count() == 1


def test_vacuum_in_memory_db_does_not_fail(client):
    """VACUUM on an in-memory database is a harmless no-op."""
    vacuum_db()


def test_vacuum_shrinks_file_db(tmp_path):
    """VACUUM after nulling large rows reduces the file size."""
    db_file = tmp_path / "t.db"
    app = create_app(
        config_overrides={
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE_URI": f"sqlite:///{db_file}",
        },
        one_off_call=True,
    )
    with app.app_context():
        db.create_all()
        db.session.add(
            EmailIn(
                message_id="m",
                list_id="x",
                headers="{}",
                raw="A" * 2_000_000,
                received_at=OLD,
            )
        )
        db.session.commit()
        grown = db_file.stat().st_size
        db.session.execute(db.update(EmailIn).values(raw=None))
        db.session.commit()
        vacuum_db()
        assert db_file.stat().st_size < grown
        db.session.remove()
        db.engine.dispose()


def _args(target: str | None, older_than: str | None) -> argparse.Namespace:
    """Build a Namespace as parsed by main() with only cleanup args set."""
    return argparse.Namespace(
        create_admin=None,
        db=None,
        db_migrate=None,
        db_seed=None,
        cleanup=target,
        older_than=older_than,
    )


def test_cli_db_all(client):
    """db-all purges raw and logs; --dry leaves everything untouched."""
    app = client.application
    _add_mail("old", OLD)
    _add_log(OLD)

    app.config["DRY"] = True
    run_one_off_commands(app, _args("db-all", "90days"))
    assert all(_raws()["old"])
    assert Logs.query.count() == 1

    app.config["DRY"] = False
    run_one_off_commands(app, _args("db-all", "90days"))
    assert _raws()["old"] == (None, None)
    assert Logs.query.count() == 0


def test_cli_single_targets(client):
    """db-raw leaves logs alone; db-logs leaves raw alone."""
    app = client.application
    app.config["DRY"] = False
    _add_mail("old", OLD)
    _add_log(OLD)

    run_one_off_commands(app, _args("db-logs", "90days"))
    assert Logs.query.count() == 0
    assert all(_raws()["old"])

    _add_log(OLD)
    run_one_off_commands(app, _args("db-raw", "90days"))
    assert _raws()["old"] == (None, None)
    assert Logs.query.count() == 1


def test_cli_requires_older_than(client):
    """Without --older-than nothing happens."""
    app = client.application
    app.config["DRY"] = False
    _add_mail("old", OLD)
    run_one_off_commands(app, _args("db-all", None))
    assert all(_raws()["old"])


def test_detail_shows_hint_when_raw_removed(client):
    """A message without raw shows the cleanup hint."""
    _add_mail("old", OLD)
    purge_raw("90days")
    resp = client.get("/messages/old/test")
    assert resp.status_code == 200
    assert b"Raw content removed by cleanup" in resp.data
