# SPDX-License-Identifier: MIT
"""weather#351: both restore drills start behind the policy-ready gate; no cluster is contacted."""

import ipaddress
import socket
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def pod(path: Path) -> dict:
    (cronjob,) = [o for o in yaml.safe_load_all(path.read_text()) if o["kind"] == "CronJob"]
    return cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]


PODS = {
    "weather-pg-restore-drill": pod(ROOT / "deploy/k8s/restore-drill/cronjob.yaml"),
    "weather-media-restore-drill": pod(ROOT / "deploy/acceptance/restore/media-drill.yaml"),
}


def gate(spec: dict) -> dict:
    return spec["initContainers"][0]


def run(script: str, host: str, port: int, window: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", script, host, str(port), window],
        capture_output=True,
        text=True,
        timeout=30,
    )


class PolicyReadyManifestTests(unittest.TestCase):
    def test_gate_is_the_first_init_container_of_both_drills(self):
        commands = []
        for name, spec in PODS.items():
            with self.subTest(drill=name):
                container = gate(spec)
                self.assertEqual(container["name"], "policy-ready")
                self.assertEqual(container["image"], "weather-app")
                self.assertNotIn("restartPolicy", container)
                self.assertNotIn("volumeMounts", container)
                self.assertNotIn("env", container)
                python, flag, _, host, port, window = container["command"]
                self.assertEqual((python, flag), ("python3", "-c"))
                # Open to every pod on ingress, denied by every drill's egress (DNS on 53 only).
                self.assertEqual(
                    (host, port, window), ("kube-dns.kube-system.svc.cluster.local", "9153", "30")
                )
                security = container["securityContext"]
                self.assertFalse(security["allowPrivilegeEscalation"])
                self.assertTrue(security["readOnlyRootFilesystem"])
                self.assertEqual(security["capabilities"], {"drop": ["ALL"]})
                self.assertTrue(spec["securityContext"]["runAsNonRoot"])
                commands.append(container["command"])
        self.assertEqual(commands[0], commands[1])


class PolicyReadyScriptTests(unittest.TestCase):
    script = gate(PODS["weather-pg-restore-drill"])["command"][2]

    def test_exits_zero_at_the_first_failed_connect(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        # Nothing listens on the port now: the connect is refused.
        result = run(self.script, "127.0.0.1", port, "30")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("attempt 1:", result.stdout)
        self.assertIn("egress policy in force", result.stdout)

    def test_fails_closed_while_every_connect_opens(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(64)
            result = run(self.script, "127.0.0.1", listener.getsockname()[1], "1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("opened", result.stdout)
        self.assertIn("failing closed", result.stdout)

    def test_refuses_a_lan_address(self):
        lan = str(ipaddress.ip_network("192.168.0.0/16")[-2])
        result = run(self.script, lan, 9, "5")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not an in-cluster address", result.stdout)


if __name__ == "__main__":
    unittest.main()
