"""Signing in to the database: locally with the password in the URL, on AWS with an IAM token."""

from contextlib import nullcontext

import pytest

from sre_agent import db
from sre_agent.settings import Settings

HOST = "ai-sre.abc123.ap-southeast-2.rds.amazonaws.com"
AWS_URL = f"postgresql://sre_agent@{HOST}:5432/sre?sslmode=verify-full&sslrootcert=/certs/rds-ca.pem"
LOCAL_URL = "postgresql://sre:local-only@localhost:15432/sre"


class FakeRds:
    """Stands in for boto3's RDS client, which signs tokens locally without calling AWS."""

    def __init__(self):
        self.asked = []

    def generate_db_auth_token(self, **kwargs):
        self.asked.append(kwargs)
        return f"token-{len(self.asked)}"


@pytest.fixture
def opened(monkeypatch):
    """Records each connection instead of opening it."""
    calls = []

    def fake_connect(conninfo, **kwargs):
        calls.append((conninfo, kwargs))
        return nullcontext("connection")

    monkeypatch.setattr(db.psycopg, "connect", fake_connect)
    return calls


@pytest.fixture
def rds(monkeypatch):
    fake = FakeRds()
    monkeypatch.setattr(db, "_rds", lambda region: fake)
    monkeypatch.setenv("AWS_REGION", "ap-southeast-2")
    return fake


def test_locally_the_password_in_the_url_is_used(opened, rds):
    db.connect(Settings(database_url=LOCAL_URL))

    [(url, given)] = opened
    assert url == LOCAL_URL and "password" not in given
    assert given["connect_timeout"] == 5 and given["application_name"] == db.name()
    assert rds.asked == []


def test_every_connection_is_kept_alive_from_both_ends(opened, rds):
    """So the locks of a pod that vanished go within about 25 s (docs/scale.md, step 8)."""
    db.connect(Settings(database_url=LOCAL_URL), "decisions")
    [(_, given)] = opened
    assert given["application_name"] == db.name("decisions")
    assert (given["keepalives"], given["keepalives_idle"], given["keepalives_count"]) == (1, 10, 3)
    assert "-c tcp_keepalives_idle=10" in given["options"]


def test_on_aws_every_connection_gets_a_fresh_token(opened, rds):
    settings = Settings(database_url=AWS_URL, database_iam_auth=True)

    db.connect(settings)
    db.connect(settings)

    assert [kwargs["password"] for _, kwargs in opened] == ["token-1", "token-2"]
    assert rds.asked[0] == {
        "DBHostname": HOST,
        "Port": 5432,
        "DBUsername": "sre_agent",
        "Region": "ap-southeast-2",
    }
    assert all(conninfo == AWS_URL for conninfo, _ in opened)


def test_paused_investigations_sign_in_with_a_token_too(opened, rds, monkeypatch):
    monkeypatch.setattr(db, "PostgresSaver", lambda connection, serde: connection)

    with db.checkpoints(Settings(database_url=AWS_URL, database_iam_auth=True)) as saver:
        assert saver == "connection"

    assert opened[0][1]["password"] == "token-1"
    assert opened[0][1]["autocommit"] is True


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        (AWS_URL.replace("verify-full", "require"), "verify-full"),
        (AWS_URL.replace("&sslrootcert=/certs/rds-ca.pem", ""), "verify-full"),
        (AWS_URL.replace("sre_agent@", "sre_agent:secret@"), "must not contain a password"),
    ],
)
def test_a_token_is_never_sent_without_checking_the_server(opened, rds, url, problem):
    with pytest.raises(ValueError, match=problem):
        db.connect(Settings(database_url=url, database_iam_auth=True))

    assert opened == []
    assert rds.asked == []


def test_iam_sign_in_needs_a_region(opened, rds, monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)

    with pytest.raises(ValueError, match="AWS_REGION"):
        db.connect(Settings(database_url=AWS_URL, database_iam_auth=True))

    assert opened == []
