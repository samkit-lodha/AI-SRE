"""Settings, read from environment variables or .env. The defaults suit local development."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="SRE_", extra="ignore")

    # The only namespace the agent can investigate.
    namespace: str = "shop"

    # `make connect` forwards these ports to the cluster.
    prometheus_url: str = "http://localhost:19090"
    alertmanager_url: str = "http://localhost:19093"
    database_url: str = "postgresql://sre:local-only@localhost:15432/sre"

    # Outside the cluster, the tools act as the agent's service account. This applies the same
    # read-only permissions as inside the cluster, instead of the developer's admin rights.
    kube_context: str = "kind-ai-sre"
    service_account: str = "system:serviceaccount:sre:investigator"

    # Prices are US dollars per million tokens in ap-southeast-2. Change them along with the model.
    model_id: str = "global.amazon.nova-2-lite-v1:0"
    input_price: float = 0.32
    output_price: float = 2.63

    # An investigation that reaches a limit must give its best supported answer or say it has none.
    max_tool_calls: int = 12
    max_seconds: int = 180
    # Caps model spending if alerts come in a flood. The rest wait in the queue.
    max_investigations_per_hour: int = 20
