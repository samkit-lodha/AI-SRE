"""Inject known failures into the local cluster, and check that each one raises its alert."""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from faults.catalog import FAULTS, RED_HERRING_FLAG, Fault

# Every command names this context, so nothing here can touch another cluster.
CONTEXT = "kind-ai-sre"
MANIFESTS = Path(__file__).resolve().parent.parent / "deploy" / "local" / "shop"
ALERTMANAGER = (
    "/api/v1/namespaces/monitoring/services/monitoring-kube-prometheus-alertmanager:9093/proxy/api/v2/alerts"
)


def kubectl(*args: str, stdin: str | None = None) -> str:
    command = ["kubectl", "--context", CONTEXT, *args]
    result = subprocess.run(command, input=stdin, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"kubectl {' '.join(args[:3])} failed: {result.stderr.strip()}")
    return result.stdout


def firing_alerts() -> set[str]:
    alerts = json.loads(kubectl("get", "--raw", ALERTMANAGER))
    return {alert["labels"]["alertname"] for alert in alerts if alert["labels"].get("namespace") == "shop"}


def inject(fault: Fault) -> None:
    if fault.manifest:
        kubectl("apply", "-f", "-", stdin=fault.manifest)
    for command in fault.commands:
        kubectl(*command)


def reset() -> None:
    """Restore the healthy baseline, whatever was injected or changed since. Traffic goes back first:
    scaling the app down to its usual 2 pods while a surge is still running sets off a latency alert."""
    kubectl("apply", "-f", str(MANIFESTS / "loadgen.yaml"))
    kubectl("rollout", "status", "deployment/loadgen", "-n", "traffic", "--timeout=180s")
    kubectl("delete", "deployment", "poison", "-n", "traffic", "--ignore-not-found")
    # `apply` keeps variables it didn't set, so the red herring's flag is removed by name. Nothing
    # changes if it isn't there.
    kubectl("set", "env", "deployment/shop", "-c", "shop", f"{RED_HERRING_FLAG}-", "-n", "shop")
    kubectl("apply", "-f", str(MANIFESTS / "shop.yaml"))
    kubectl("rollout", "status", "deployment/shop", "-n", "shop", "--timeout=180s")
    kubectl("delete", "configmap", "shop-config-v2", "-n", "shop", "--ignore-not-found")


def wait_until(condition, timeout: int) -> float | None:
    """Return the seconds taken for condition() to become true, or None on timeout."""
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if condition():
            return time.monotonic() - started
        time.sleep(5)
    return None


def verify(faults: list[Fault], fire_timeout: int = 420, clear_timeout: int = 600) -> bool:
    """For each fault: start clean, inject, wait for its alert, reset, wait for all alerts to clear."""
    passed = True
    for fault in faults:
        reset()
        if wait_until(lambda: not firing_alerts(), clear_timeout) is None:
            print(f"FAIL  {fault.name}: alerts still firing before the test: {sorted(firing_alerts())}")
            return False

        inject(fault)
        fired = wait_until(lambda alert=fault.alert: alert in firing_alerts(), fire_timeout)
        seen = sorted(firing_alerts())
        reset()
        cleared = wait_until(lambda: not firing_alerts(), clear_timeout)

        ok = fired is not None and cleared is not None
        passed &= ok
        fired_text = f"fired in {fired:.0f}s" if fired is not None else f"did not fire in {fire_timeout}s"
        clear_text = f"cleared in {cleared:.0f}s" if cleared is not None else "did not clear"
        result = "PASS" if ok else "FAIL"
        print(
            f"{result}  {fault.name}: {fault.alert} {fired_text}, {clear_text} (firing: {seen})", flush=True
        )
    return passed


def main() -> None:
    parser = argparse.ArgumentParser(prog="faults", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list the failures that can be injected")
    commands.add_parser("inject", help="inject one failure").add_argument("fault", choices=FAULTS)
    commands.add_parser("reset", help="restore the healthy baseline")
    commands.add_parser("alerts", help="show the alerts firing now")
    check = commands.add_parser(
        "verify", help="inject each failure and check that its alert fires and clears"
    )
    check.add_argument("fault", nargs="*", help="failures to check (default: all)")
    args = parser.parse_args()

    if args.command == "list":
        for fault in FAULTS.values():
            print(f"{fault.name:<15} {fault.alert:<20} {fault.summary}")
    elif args.command == "inject":
        fault = FAULTS[args.fault]
        inject(fault)
        print(f"Injected {fault.name}. Expect {fault.alert} within a few minutes.")
    elif args.command == "reset":
        reset()
        print("Baseline restored. Alerts clear within a few minutes.")
    elif args.command == "alerts":
        print("\n".join(sorted(firing_alerts())) or "No alerts firing.")
    elif args.command == "verify":
        unknown = set(args.fault) - set(FAULTS)
        if unknown:
            parser.error(f"unknown failure: {', '.join(sorted(unknown))}")
        sys.exit(0 if verify([FAULTS[name] for name in args.fault or FAULTS]) else 1)


if __name__ == "__main__":
    main()
