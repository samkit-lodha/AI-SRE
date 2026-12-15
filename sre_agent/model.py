"""Calls to a language model through Amazon Bedrock's Converse API, which is the same for every model."""

import os
from dataclasses import dataclass

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv

MAX_OUTPUT_TOKENS = 3_000


class ModelError(Exception):
    """The model could not be called."""


@dataclass(frozen=True)
class Reply:
    message: dict
    stop_reason: str
    input_tokens: int
    output_tokens: int


class BedrockModel:
    def __init__(self, model_id: str):
        load_dotenv()  # boto3 reads the Bedrock key from the environment, not from .env
        region = os.environ.get("AWS_REGION")
        if not region:
            raise ModelError("AWS_REGION is not set. See .env.example")
        self.model_id = model_id
        self._client = boto3.client(
            "bedrock-runtime",
            region_name=region,
            config=Config(
                connect_timeout=10, read_timeout=60, retries={"mode": "standard", "total_max_attempts": 3}
            ),
        )

    def reply(
        self, system: str, messages: list[dict], tools: list[dict], must_use: str | None = None
    ) -> Reply:
        """Get the next message. `must_use` names a tool the model has to call."""
        choice = {"tool": {"name": must_use}} if must_use else {"auto": {}}
        try:
            response = self._client.converse(
                modelId=self.model_id,
                system=[{"text": system}],
                messages=messages,
                toolConfig={"tools": tools, "toolChoice": choice},
                inferenceConfig={"maxTokens": MAX_OUTPUT_TOKENS, "temperature": 0},
            )
        except (BotoCoreError, ClientError) as error:
            raise ModelError(str(error)) from error
        return Reply(
            message=response["output"]["message"],
            stop_reason=response["stopReason"],
            input_tokens=response["usage"]["inputTokens"],
            output_tokens=response["usage"]["outputTokens"],
        )


def tool_spec(name: str, description: str, schema: dict) -> dict:
    """Describe a tool to the model. Nova only accepts plain schemas, so references and optional types
    are written out."""
    definitions = schema.get("$defs", {})

    def simplify(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return simplify(definitions[node["$ref"].rsplit("/", 1)[-1]])
            # An optional field is shown as its own type. Leaving it out means none.
            options = [option for option in node.get("anyOf", []) if option.get("type") != "null"]
            if len(options) == 1 and len(node["anyOf"]) == 2:
                rest = {k: v for k, v in node.items() if k != "anyOf" and not (k == "default" and v is None)}
                return simplify(options[0] | rest)
            return {k: simplify(v) for k, v in node.items() if not (k == "title" and isinstance(v, str))}
        if isinstance(node, list):
            return [simplify(item) for item in node]
        return node

    plain = simplify({key: schema[key] for key in ("type", "properties", "required") if key in schema})
    return {"toolSpec": {"name": name, "description": description, "inputSchema": {"json": plain}}}
