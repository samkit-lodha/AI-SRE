"""Settings, read from environment variables or .env. The defaults suit local development."""

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="SRE_", extra="ignore")

    # The only namespace the agent can investigate.
    namespace: str = "shop"

    # `make connect` forwards these ports to the cluster.
    prometheus_url: str = "http://localhost:19090"
    alertmanager_url: str = "http://localhost:19093"
    database_url: str = "postgresql://sre:local-only@localhost:15432/sre"
    # On AWS: sign in to the database with a 15-minute token made from this program's AWS identity,
    # instead of a password. The URL then names the user but no password, and must check the server's
    # certificate (sslmode=verify-full). See docs/aws.md.
    database_iam_auth: bool = False
    # On AWS: the SQS queue that tells the worker there is work (sre_agent/outbox.py). Without it, the
    # worker checks the database for queued investigations every 2 seconds.
    queue_url: str | None = None
    # Whether the agent and the fixer bring the database's tables up to date when they start. On AWS
    # they can't: their database users may only read and write data, and a setup job run by the
    # administrator migrates instead (deploy/aws/database-setup.py).
    migrate_on_start: bool = True

    # Outside the cluster, the tools act as the agent's service account. This applies the same
    # read-only permissions as inside the cluster, instead of the developer's admin rights.
    kube_context: str = "kind-ai-sre"
    service_account: str = "system:serviceaccount:sre:investigator"
    # The fixer's own account: the only one that can change anything, and only deployments in `namespace`.
    fixer_account: str = "system:serviceaccount:sre:fixer"

    # Prices are US dollars per million tokens in ap-southeast-2. Change them along with the model.
    model_id: str = "openai.gpt-oss-120b-1:0"
    input_price: float = 0.1545
    output_price: float = 0.618
    # Describes each incident as numbers, to find similar past ones. AWS lists $0.02 per million tokens;
    # its Sydney price wasn't published separately when this was set.
    embedding_model_id: str = "amazon.titan-embed-text-v2:0"
    embedding_price: float = 0.02

    # An investigation that reaches a limit must give its best supported answer or say it has none.
    max_tool_calls: int = 12
    max_seconds: int = 180
    # Caps model spending if alerts come in a flood. The rest wait in the queue. At about 0.2 US cents an
    # investigation, 100 an hour costs at most about 20 cents an hour (decision 35).
    max_investigations_per_hour: int = 100
    # One incident, and one investigation, per broken service, whatever kinds of alert it sets off
    # (docs/scale.md, step 7). Off, each kind of alert on a service is an incident of its own, as before
    # step 7: the load test uses that to make one investigation per alert. Only the agent's pod reads it.
    group_by_service: bool = True
    # The name this worker records on the investigations it takes: its pod's name, given by Kubernetes
    # (worker.yaml). It shows which worker ran what, and lets the load test stop the one that is busy.
    worker_name: str | None = None

    # Alertmanager must send this as a bearer token. The service won't start without it.
    # `make webhook-token` creates one in the cluster; it's never needed on this machine.
    webhook_token: SecretStr | None = None
