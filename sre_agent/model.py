"""Calls to models on Amazon Bedrock: a language model through the Converse API, which is the same for
every model, and an embedding model, which turns text into numbers that can be compared by meaning."""

import json
import os
from dataclasses import dataclass
from typing import NoReturn

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv

MAX_OUTPUT_TOKENS = 3_000
# The error codes with which Bedrock turns a request away for being over the account's limits.
THROTTLED = {"ThrottlingException", "TooManyRequestsException"}


class ModelError(Exception):
    """The model could not be called."""


class ModelBusy(ModelError):
    """Bedrock kept turning the request away for being over the account's limit, retries included. The
    work isn't wrong, only early: it should go back in the queue (docs/scale.md)."""


def _raise(error: BotoCoreError | ClientError) -> NoReturn:
    if isinstance(error, ClientError) and error.response.get("Error", {}).get("Code") in THROTTLED:
        raise ModelBusy(str(error)) from error
    raise ModelError(str(error)) from error


@dataclass(frozen=True)
class Reply:
    message: dict
    stop_reason: str
    input_tokens: int
    output_tokens: int


def _bedrock(read_timeout: int):
    load_dotenv()  # boto3 reads the Bedrock key from the environment, not from .env
    region = os.environ.get("AWS_REGION")
    if not region:
        raise ModelError("AWS_REGION is not set. See .env.example")
    return boto3.client(
        "bedrock-runtime",
        region_name=region,
        config=Config(
            connect_timeout=10,
            read_timeout=read_timeout,
            # Adaptive: as well as retrying, the client slows its own requests down once Bedrock says
            # the account is over its limit, instead of adding to the crowd.
            retries={"mode": "adaptive", "total_max_attempts": 3},
        ),
    )


class BedrockModel:
    """The language model. It counts every request it sends, retries included, and those Bedrock turns
    away for being over the account's limit: the model's requests a minute cap how many investigations
    can run at once (docs/scale.md). The counts only grow; whoever wants them for one investigation
    reads them before and after. Each worker thread makes its own model."""

    def __init__(self, model_id: str):
        self.model_id = model_id
        self.requests = 0
        self.throttled = 0
        self._client = _bedrock(read_timeout=60)
        # botocore asks this after every attempt, the last one too, whether to try again. Answering
        # None leaves the decision to its own retry rules.
        self._client.meta.events.register("needs-retry.bedrock-runtime.Converse", self._count)

    def _count(self, response=None, **_) -> None:
        self.requests += 1
        if response is not None and response[1].get("Error", {}).get("Code") in THROTTLED:
            self.throttled += 1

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
            _raise(error)
        return Reply(
            message=response["output"]["message"],
            stop_reason=response["stopReason"],
            input_tokens=response["usage"]["inputTokens"],
            output_tokens=response["usage"]["outputTokens"],
        )


@dataclass(frozen=True)
class Embedding:
    vector: list[float]
    tokens: int  # input tokens, which is what an embedding costs


class TitanEmbedder:
    """Amazon Titan Text Embeddings V2. Texts with a similar meaning get vectors that point the same way."""

    DIMENSIONS = 1024  # the most detailed of the sizes it offers: 256, 512 or 1024
    MAX_CHARACTERS = 20_000  # well under its limit of 8,192 tokens

    def __init__(self, model_id: str):
        self.model_id = model_id
        self._client = _bedrock(read_timeout=20)

    def embed(self, text: str) -> Embedding:
        body = {"inputText": text[: self.MAX_CHARACTERS], "dimensions": self.DIMENSIONS, "normalize": True}
        try:
            response = self._client.invoke_model(modelId=self.model_id, body=json.dumps(body))
            answer = json.loads(response["body"].read())
        except (BotoCoreError, ClientError) as error:
            _raise(error)
        return Embedding(answer["embedding"], answer["inputTextTokenCount"])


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
