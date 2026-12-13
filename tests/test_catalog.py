from pathlib import Path

from faults.catalog import FAULTS

ROOT = Path(__file__).resolve().parent.parent


def test_covers_the_four_mvp_failures():
    assert set(FAULTS) == {"bad-deploy", "oom", "bad-config", "traffic-surge"}


def test_each_fault_has_its_own_alert_rule():
    rules = (ROOT / "deploy/local/alerts.yaml").read_text()
    alerts = [fault.alert for fault in FAULTS.values()]
    assert len(set(alerts)) == len(alerts)
    for alert in alerts:
        assert f"- alert: {alert}\n" in rules
