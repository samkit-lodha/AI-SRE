"""Settings, read from environment variables or .env. The defaults suit local development."""

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# On-demand prices in ap-southeast-2, in US dollars per million input and output tokens, from the AWS
# Price List API on 18 Dec 2026. Each investigation is costed at the prices of the model it used.
TOKEN_PRICES = {
    "openai.gpt-oss-120b-1:0": (0.1545, 0.618),
    "openai.gpt-oss-20b-1:0": (0.0721, 0.309),
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="SRE_", extra="ignore")

    # The only namespace the agent can investigate, in every cluster.
    namespace: str = "shop"

    # The cluster this program runs in, or for the commands and the test tools, the cluster they act on
    # (docs/scale.md, step 10). The agent registers it, with the team that runs it, when it starts.
    cluster: str = "ai-sre"
    team: str = "payments"
    # How the agent reaches other clusters: for each, files <name>.server, <name>.ca.crt and <name>.token
    # mounted from a Secret, with the token of a read-only account in that cluster (sre_agent/clusters.py).
    clusters_dir: str = "/etc/sre/clusters"
    # Prometheus and Alertmanager in other clusters, read through each cluster's own API (its service
    # proxy), as namespace/name:port. The same chart runs in every cluster.
    remote_prometheus: str = "monitoring/monitoring-kube-prometheus-prometheus:9090"
    remote_alertmanager: str = "monitoring/monitoring-kube-prometheus-alertmanager:9093"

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

    model_id: str = "openai.gpt-oss-120b-1:0"
    # US dollars per million tokens. Left out, they are the model's prices in TOKEN_PRICES; a model not
    # listed there must be given both.
    input_price: float | None = None
    output_price: float | None = None
    # Describes each incident as numbers, to find similar past ones. AWS lists $0.02 per million tokens;
    # its Sydney price wasn't published separately when this was set.
    embedding_model_id: str = "amazon.titan-embed-text-v2:0"
    embedding_price: float = 0.02

    # An investigation that reaches a limit must give its best supported answer or say it has none.
    max_tool_calls: int = 12
    max_seconds: int = 180
    # Caps model spending if alerts come in a flood. The rest wait in the queue. At about 0.2 US cents an
    # investigation, 100 an hour costs at most about 20 cents an hour (decision 35). Each cluster also has
    # a cap of its own, inside this one, in the clusters table.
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

    @model_validator(mode="after")
    def _price_the_model(self) -> "Settings":
        known = TOKEN_PRICES.get(self.model_id)
        if known is None and (self.input_price is None or self.output_price is None):
            raise ValueError(
                f"No prices are known for {self.model_id}: set SRE_INPUT_PRICE and SRE_OUTPUT_PRICE"
            )
        if self.input_price is None:
            self.input_price = known[0]
        if self.output_price is None:
            self.output_price = known[1]
        return self

    def prices(self, model_id: str | None) -> tuple[float, float]:
        """Dollars per million input and output tokens for a model. A model without known prices, such
        as the stand-in 'none' of an investigation planted by the test suite, gets this model's."""
        if model_id != self.model_id and model_id in TOKEN_PRICES:
            return TOKEN_PRICES[model_id]
        return self.input_price, self.output_price

    def dollars(
        self,
        model_id: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        embedding_tokens: int | None,
    ) -> float:
        """What a model's tokens cost, in US dollars."""
        input_price, output_price = self.prices(model_id)
        return (
            (input_tokens or 0) * input_price
            + (output_tokens or 0) * output_price
            + (embedding_tokens or 0) * self.embedding_price
        ) / 1_000_000
