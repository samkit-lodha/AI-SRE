"""A stand-in for the Decision, Proposal and Fix objects in a cluster (deploy/local/agent/approvals.yaml),
kept in dictionaries. Like the real admission policy, it refuses a Decision whose spec.by isn't the
signed-in user, and like the Fix object's own rule, it refuses to change a finished Fix. If given the
agent's database connection, the agent answers each decision as soon as anyone reads one, as the real
agent would within a couple of seconds. A lock lets the agent's watch run in a thread of its own against
it."""

import copy
import itertools
import json
import threading
from datetime import UTC, datetime

from kubernetes.client import ApiException

from sre_agent import decisions
from sre_agent.alerts import FIRST_CLUSTER


class FakeCluster:
    def __init__(
        self, user: str | None = "sam", agent=None, refuse: int | None = None, name: str = FIRST_CLUSTER
    ):
        self.user, self.agent, self.refuse, self.name = user, agent, refuse, name
        self.objects: dict[str, dict[str, dict]] = {"decisions": {}, "proposals": {}, "fixes": {}}
        self.numbers = itertools.count(1)
        self.clock: datetime | None = None  # creation time for new objects; now if None
        self.lock = threading.RLock()

    def create_namespaced_custom_object(self, group, version, namespace, plural, body):
        assert (group, version, namespace) == (decisions.GROUP, decisions.VERSION, decisions.NAMESPACE)
        if self.refuse:
            raise ApiException(self.refuse, "Forbidden", body=json.dumps({"message": "you may not"}))
        if plural == "decisions" and self.user is not None and body["spec"]["by"] != self.user:
            raise ApiException(422, "Invalid", body=json.dumps({"message": "spec.by must be your own name"}))
        with self.lock:
            item = copy.deepcopy(body)
            meta = item["metadata"]
            meta["name"] = meta.get("name") or f"{meta['generateName']}{next(self.numbers)}"
            meta["uid"] = f"uid-{self.name}-{meta['name']}"
            meta["creationTimestamp"] = (self.clock or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if meta["name"] in self.objects[plural]:
                raise ApiException(409, "AlreadyExists")
            self.objects[plural][meta["name"]] = item
            return copy.deepcopy(item)

    def list_namespaced_custom_object(self, group, version, namespace, plural, label_selector=None):
        with self.lock:
            items = copy.deepcopy(list(self.objects[plural].values()))
        if label_selector:
            key, value = label_selector.split("=")
            items = [i for i in items if i["metadata"].get("labels", {}).get(key) == value]
        return {"items": items}

    def get_namespaced_custom_object(self, group, version, namespace, plural, name):
        if plural == "decisions" and self.agent is not None:
            decisions.handle_decisions(self.agent, self, self.name)
        with self.lock:
            if name not in self.objects[plural]:
                raise ApiException(404, "NotFound")
            return copy.deepcopy(self.objects[plural][name])

    def patch_namespaced_custom_object_status(self, group, version, namespace, plural, name, body):
        with self.lock:
            item = self.objects[plural][name]
            item["status"] = item.get("status", {}) | body["status"]

    def patch_namespaced_custom_object(self, group, version, namespace, plural, name, body):
        """A JSON merge patch, as the client sends for a dict: null removes a field."""
        with self.lock:
            if name not in self.objects[plural]:
                raise ApiException(404, "NotFound")
            before = self.objects[plural][name]["spec"]
            if plural == "fixes" and before.get("state") != "applying":
                raise ApiException(
                    422,
                    "Invalid",
                    body=json.dumps({"message": "a fix's record can't be changed once it's finished"}),
                )
            merged = before | body["spec"]
            self.objects[plural][name]["spec"] = {k: v for k, v in merged.items() if v is not None}

    def delete_namespaced_custom_object(self, group, version, namespace, plural, name):
        with self.lock:
            del self.objects[plural][name]
