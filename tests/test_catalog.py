from pathlib import Path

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
