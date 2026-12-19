"""The clusters the central service works for (docs/scale.md, step 10).

Each cluster is run by a team, and listed in the clusters table: its name, its team, its own hourly cap,
and the SHA-256 of the token its Alertmanager sends with every alert. The token says which cluster an
alert came from, so an alert's own labels can't claim to be from another cluster.

The cluster the agent runs in registers itself when the agent starts, from SRE_CLUSTER, SRE_TEAM and
SRE_WEBHOOK_TOKEN. Another cluster is added with `sre add-cluster`, which keeps only its token's SHA-256.

Reading another cluster takes a read-only account there. For each other cluster, a Secret mounted at
SRE_CLUSTERS_DIR holds three files: <name>.server, the address of its Kubernetes API; <name>.ca.crt,
the certificate that API presents; and <name>.token, the token of an account there that may only read.
The agent's pods and the workers' pods get different Secrets, with different accounts, so each keeps
exactly the rights it has in its own cluster. Prometheus and Alertmanager there are read through that
cluster's own API (its service proxy), so they need no address of their own, and the account may only
read from those two services.
"""

import hashlib
import re
import ssl
import threading
from dataclasses import dataclass
from pathlib import Path

import httpx
from kubernetes import client
from psycopg import Connection

from sre_agent import kube
from sre_agent.settings import Settings
from sre_agent.tools.base import Sources

NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
TIMEOUT_SECONDS = 10


class Unreachable(Exception):
    """There is no way into this cluster from here."""


@dataclass(frozen=True)
class Registered:
    name: str
    team: str
    max_per_hour: int


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_name(name: str) -> str:
    if not NAME.fullmatch(name):
        raise ValueError(f"{name!r} isn't a cluster name: lowercase letters, digits and dashes, up to 63")
    return name


def register_home(connection: Connection, settings: Settings) -> None:
    """List the cluster the agent runs in, with its team and its token. Its hourly cap starts as the
    overall cap, and stays as it was set if it was. Without a token no Alertmanager can send to it, so
    there is nothing to list."""
    token = settings.webhook_token.get_secret_value() if settings.webhook_token else ""
    if not token:
        return
    connection.execute(
        "INSERT INTO clusters (name, team, max_per_hour, token_sha256) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (name) DO UPDATE SET team = EXCLUDED.team, token_sha256 = EXCLUDED.token_sha256",
        (
            check_name(settings.cluster),
            settings.team,
            settings.max_investigations_per_hour,
            token_sha256(token),
        ),
    )


def add(connection: Connection, name: str, team: str, max_per_hour: int, token: str) -> None:
    """List another cluster, or change one listed. Only the token's SHA-256 is kept."""
    if not token or len(token) < 32:
        raise ValueError("The token is missing or too short: at least 32 characters")
    connection.execute(
        "INSERT INTO clusters (name, team, max_per_hour, token_sha256) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (name) DO UPDATE SET team = EXCLUDED.team, max_per_hour = EXCLUDED.max_per_hour,"
        " token_sha256 = EXCLUDED.token_sha256",
        (check_name(name), team, max_per_hour, token_sha256(token)),
    )


def by_token(connection: Connection, token: str) -> str | None:
    """The cluster whose Alertmanager sends this token, or None."""
    row = connection.execute(
        "SELECT name FROM clusters WHERE token_sha256 = %s", (token_sha256(token),)
    ).fetchone()
    return row[0] if row else None


def registered(connection: Connection) -> list[Registered]:
    return [
        Registered(*row)
        for row in connection.execute("SELECT name, team, max_per_hour FROM clusters ORDER BY name")
    ]


def names(connection: Connection, settings: Settings) -> list[str]:
    """Every cluster to work for: those listed, and always the one this program runs in, even before it
    has listed itself."""
    return sorted({cluster.name for cluster in registered(connection)} | {settings.cluster})


def team_of(connection: Connection, name: str) -> str | None:
    row = connection.execute("SELECT team FROM clusters WHERE name = %s", (name,)).fetchone()
    return row[0] if row else None


@dataclass(frozen=True)
class Cluster:
    """One cluster, as one program may read it."""

    name: str
    kube: kube.Kube
    prometheus: httpx.Client
    alertmanager: httpx.Client

    def sources(self, namespace: str) -> Sources:
        return Sources(namespace, self.kube, self.prometheus)


def proxy(server: str, service: str) -> str:
    """The address of a service through the cluster's own API: namespace/name:port."""
    namespace, _, name = service.partition("/")
    return f"{server.rstrip('/')}/api/v1/namespaces/{namespace}/services/http:{name}/proxy"


def connect(settings: Settings, name: str, account: str | None = None) -> Cluster:
    """The cluster this program runs in, as its own account (or `account` outside the cluster), or
    another cluster, as the account whose token is mounted for this program."""
    if name == settings.cluster:
        return Cluster(
            name,
            kube.connect(settings, account),
            httpx.Client(base_url=settings.prometheus_url, timeout=TIMEOUT_SECONDS),
            httpx.Client(base_url=settings.alertmanager_url, timeout=TIMEOUT_SECONDS),
        )
    folder = Path(settings.clusters_dir)
    files = {part: folder / f"{check_name(name)}.{part}" for part in ("server", "ca.crt", "token")}
    if missing := [str(path) for path in files.values() if not path.is_file()]:
        raise Unreachable(f"There is no way into cluster {name} from here: {', '.join(missing)} not found")
    server = files["server"].read_text().strip()
    token = files["token"].read_text().strip()
    configuration = client.Configuration()
    configuration.host = server
    configuration.ssl_ca_cert = str(files["ca.crt"])
    configuration.api_key = {"authorization": token}
    configuration.api_key_prefix = {"authorization": "Bearer"}
    api = client.ApiClient(configuration)
    tls = ssl.create_default_context(cafile=str(files["ca.crt"]))
    headers = {"Authorization": f"Bearer {token}"}

    def through_api(service: str) -> httpx.Client:
        return httpx.Client(
            base_url=proxy(server, service), headers=headers, verify=tls, timeout=TIMEOUT_SECONDS
        )

    return Cluster(
        name,
        kube.from_api(api),
        through_api(settings.remote_prometheus),
        through_api(settings.remote_alertmanager),
    )


class Connections:
    """Each cluster connected once, and again after `drop`, as after a failure: a token mounted from a
    Secret may have been replaced since."""

    def __init__(self, settings: Settings, account: str | None = None):
        self.settings, self.account = settings, account
        self.connected: dict[str, Cluster] = {}
        self.lock = threading.Lock()

    def get(self, name: str) -> Cluster:
        with self.lock:
            if name not in self.connected:
                self.connected[name] = connect(self.settings, name, self.account)
            return self.connected[name]

    def drop(self, name: str) -> None:
        with self.lock:
            self.connected.pop(name, None)
