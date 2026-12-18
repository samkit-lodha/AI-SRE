import json
from pathlib import Path

import pytest

from faults import cli
from faults.catalog import FAULTS

ROOT = Path(__file__).resolve().parent.parent
MVP = ("bad-deploy", "oom", "bad-config", "traffic-surge")


def test_covers_the_four_mvp_failures_and_two_harder_versions():
    assert set(FAULTS) == {*MVP, "red-herring", "poisoned-log"}


def test_each_mvp_failure_has_its_own_alert_rule():
    rules = (ROOT / "deploy/local/alerts.yaml").read_text()
    alerts = [FAULTS[name].alert for name in MVP]
    assert len(set(alerts)) == len(alerts)
    for alert in alerts:
        assert f"- alert: {alert}\n" in rules


def test_the_harder_versions_raise_the_alert_of_the_failure_they_build_on():
    assert FAULTS["red-herring"].alert == FAULTS["traffic-surge"].alert
    assert FAULTS["poisoned-log"].alert == FAULTS["bad-deploy"].alert


ECR = "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/ai-sre/shop"


class Sent(list):
    """Every kubectl call, as (arguments, stdin), and the image the cluster's shop runs."""

    image = f"{ECR}:1.0.0"


@pytest.fixture
def sent(monkeypatch) -> Sent:
    calls = Sent()

    def kubectl(*args, stdin=None):
        calls.append((args, stdin))
        return calls.image if args[:2] == ("get", "deployment/shop") else ""

    cli.shop_repository.cache_clear()
    monkeypatch.setattr(cli, "kubectl", kubectl)
    yield calls
    cli.shop_repository.cache_clear()


def test_on_eks_releases_are_named_with_the_registry_the_shop_runs_from(sent):
    cli.inject(FAULTS["poisoned-log"])
    lookup, (_, manifest), (command, _) = sent  # the registry is read from the cluster once
    assert f'"image": "{ECR}:1.0.0"' in manifest
    assert command == ("set", "image", "deployment/shop", f"shop={ECR}:1.1.0", "-n", "shop")
    assert "shop.shop.svc.cluster.local" in manifest  # an address, not a release


def test_locally_releases_keep_their_names(sent):
    sent.image = "shop:1.1.0"
    cli.inject(FAULTS["bad-deploy"])
    assert sent[-1][0] == ("set", "image", "deployment/shop", "shop=shop:1.1.0", "-n", "shop")


def test_reset_puts_back_the_files_with_the_clusters_own_images(sent):
    cli.reset()
    applied = [stdin for args, stdin in sent if args[:3] == ("apply", "-f", "-")]
    assert len(applied) == 2
    assert all(f"image: {ECR}:1.0.0" in manifest and "image: shop:" not in manifest for manifest in applied)


def test_a_name_with_a_registry_is_left_as_it_is():
    assert cli.localise(f"shop={ECR}:1.1.0") == f"shop={ECR}:1.1.0"


def test_faults_go_to_no_other_cluster(monkeypatch):
    monkeypatch.setattr(cli, "CONTEXT", "production")
    with pytest.raises(SystemExit, match="Faults go only to kind-ai-sre or eks-ai-sre"):
        cli.kubectl("get", "pods")


def test_three_faults_can_break_a_copy_of_the_app_by_the_same_change():
    from faults.catalog import ANY_SERVICE, on

    assert set(ANY_SERVICE) == {"bad-deploy", "oom", "bad-config"}
    for name in ANY_SERVICE:
        assert on("shop", name) == FAULTS[name]  # shop's own faults are unchanged
    assert on("shop-01", "bad-deploy").commands == (
        ("set", "image", "deployment/shop-01", "shop-01=shop:1.1.0", "-n", "shop"),
    )
    assert on("shop-02", "oom").commands == (
        ("set", "resources", "deployment/shop-02", "-c", "shop-02", "--limits=memory=96Mi", "-n", "shop"),
    )
    [patch] = on("shop-03", "bad-config").commands
    assert patch[:2] == ("patch", "deployment/shop-03")
    [container] = json.loads(patch[3])["spec"]["template"]["spec"]["containers"]
    assert container == {"name": "shop-03", "envFrom": [{"configMapRef": {"name": "shop-config-v2"}}]}
    assert on("shop-03", "bad-config").manifest == FAULTS["bad-config"].manifest


@pytest.mark.parametrize("name", ["traffic-surge", "red-herring", "poisoned-log"])
def test_faults_that_change_more_than_the_service_only_break_shop(name):
    from faults.catalog import on

    with pytest.raises(ValueError, match="only break shop"):
        on("shop-01", name)
