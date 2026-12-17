"""The model's request counts, checked against botocore's own retry rules. A small local web server plays
Bedrock: it answers each request with the next of a list of replies. No request leaves this machine."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from sre_agent.model import BedrockModel, ModelBusy

THROTTLED = (429, {"x-amzn-ErrorType": "ThrottlingException"}, {"message": "Too many requests"})
ANSWER = (
    200,
    {},
    {
        "output": {"message": {"role": "assistant", "content": [{"text": "hello"}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 3, "outputTokens": 1, "totalTokens": 4},
        "metrics": {"latencyMs": 1},
    },
)


@pytest.fixture
def bedrock(monkeypatch):
    """Point the model at a local server, with made-up credentials. Returns the list of replies to give,
    in order, and the paths it was asked for."""
    replies, paths = [], []

    class Bedrock(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            paths.append(self.path)
            status, headers, body = replies.pop(0)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Bedrock)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # The real Bedrock key in .env is never read, so it can't be sent here. Without a key, botocore signs
    # with the made-up access key below.
    monkeypatch.setattr("sre_agent.model.load_dotenv", lambda: None)
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    monkeypatch.setenv("AWS_REGION", "ap-southeast-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "not-a-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "not-a-key")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_ENDPOINT_URL_BEDROCK_RUNTIME", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr("botocore.endpoint.time.sleep", lambda seconds: None)  # no waiting between tries
    yield replies, paths
    server.shutdown()


TOOL = {
    "toolSpec": {"name": "note", "description": "Take a note", "inputSchema": {"json": {"type": "object"}}}
}


def ask(model: BedrockModel):
    return model.reply("system", [{"role": "user", "content": [{"text": "hi"}]}], [TOOL])


def test_each_request_is_counted_and_a_throttled_one_is_retried(bedrock):
    replies, paths = bedrock
    replies += [THROTTLED, ANSWER, ANSWER]
    model = BedrockModel("openai.gpt-oss-120b-1:0")
    assert ask(model).output_tokens == 1
    assert (model.requests, model.throttled) == (2, 1)
    ask(model)
    assert (model.requests, model.throttled) == (3, 1)
    assert paths == ["/model/openai.gpt-oss-120b-1%3A0/converse"] * 3


def test_a_request_turned_away_every_time_counts_each_try(bedrock):
    replies, _ = bedrock
    replies += [THROTTLED] * 3
    model = BedrockModel("openai.gpt-oss-120b-1:0")
    with pytest.raises(ModelBusy, match="ThrottlingException"):  # goes back in the queue
        ask(model)
    assert (model.requests, model.throttled) == (3, 3)
