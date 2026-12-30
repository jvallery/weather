# SPDX-License-Identifier: MIT
"""weather#351: both restore drills start behind the policy-ready gate; no cluster is contacted."""

import errno
import os
import socket
import struct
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
        env={
            **os.environ,
            "KUBERNETES_SERVICE_HOST": "127.0.0.1",
            "KUBERNETES_SERVICE_PORT_HTTPS": str(port),
        },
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
                expected = "kubernetes" if "media" in name else "one.one.one.one"
                self.assertEqual((host, port, window), (expected, "443", "30"))
                security = container["securityContext"]
                self.assertFalse(security["allowPrivilegeEscalation"])
                self.assertTrue(security["readOnlyRootFilesystem"])
                self.assertEqual(security["capabilities"], {"drop": ["ALL"]})
                self.assertTrue(spec["securityContext"]["runAsNonRoot"])
                commands.append(container["command"][2])
        self.assertEqual(commands[0], commands[1])


class PolicyReadyScriptTests(unittest.TestCase):
    script = gate(PODS["weather-pg-restore-drill"])["command"][2]

    def test_closed_listener_fails_instead_of_proving_policy(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        # Nothing listens on the port now: the connect is refused.
        result = run(self.script, "kubernetes", port, "0.6")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("rejections 0/2", result.stdout)
        self.assertNotIn("egress policy in force", result.stdout)

    def test_fails_closed_while_every_connect_opens(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(64)
            result = run(self.script, "kubernetes", listener.getsockname()[1], "0.6")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("rejections 0/2", result.stdout)
        self.assertIn("failing closed", result.stdout)

    def test_public_target_must_resolve_to_a_global_address(self):
        result = run(self.script, "127.0.0.1", 9, "0.6")
        self.assertEqual(result.returncode, 1)
        self.assertIn("failing closed", result.stdout)

    def mocked(
        self,
        events: list,
        messages: list,
        resolve_error: bool = False,
        public=False,
        window="0.65",
        setup="",
    ):
        # Execute the manifest itself, replacing only the network. No cluster access.
        setup += f"""
from unittest.mock import MagicMock, mock_open, patch
import socket
probe = MagicMock()
probe.__enter__.return_value = probe
events = iter({events!r})
def connect(_):
    event = next(events, 'timeout')
    if event == 'reject':
        raise ConnectionRefusedError(111, 'synthetic refusal')
    if event == 'timeout':
        raise TimeoutError()
probe.connect.side_effect = connect
probe.recvmsg.side_effect = iter({messages!r})
patch('socket.socket', return_value=probe).start()
if {resolve_error!r}:
    patch('socket.getaddrinfo', side_effect=socket.gaierror('synthetic DNS failure')).start()
if {public!r}:
    patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('1.1.1.1', 443))]).start()
    routes = ('Iface Destination Gateway Flags RefCnt Use Metric Mask\\n'
              'eth0 00000000 010200C0 0003 0 0 0 00000000\\n')
    patch('builtins.open', mock_open(read_data=routes)).start()
"""
        return run(setup + self.script, "one.one.one.one" if public else "kubernetes", 443, window)

    @staticmethod
    def message(error=errno.ECONNREFUSED, origin=2, icmp_type=3, code=3, offender="127.0.0.1"):
        data = struct.pack("=IBBBBII", error, origin, icmp_type, code, 0, 0, 0)
        data += struct.pack("=H", socket.AF_INET) + b"\0\0" + socket.inet_aton(offender) + b"\0" * 8
        return (b"", [(socket.SOL_IP, 11, data)], 0, None)

    def test_requires_two_consecutive_cni_icmp_rejections(self):
        result = self.mocked(["reject"] * 2, [self.message()] * 2, window="10")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("attempt 2: confirmed ICMP rejections 2/2", result.stdout)
        self.assertIn("egress policy in force", result.stdout)

    def test_success_disarms_the_alarm_before_a_slow_exit(self):
        # Python drops its signal handlers before it clears the modules. An alarm that is still
        # armed then kills the process (-14) although the policy is proven. The object below
        # makes that last part of the exit longer than the window.
        slow_exit = """
import time
class SlowExit:
    def __del__(self, sleep=time.sleep):
        sleep(5)
slow_exit = SlowExit()
"""
        result = self.mocked(["reject"] * 2, [self.message()] * 2, window="4", setup=slow_exit)
        self.assertIn("egress policy in force", result.stdout)
        self.assertNotIn("failing closed", result.stdout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_an_open_connect_resets_the_rejection_streak(self):
        result = self.mocked(["reject", "open", "reject"], [self.message(), self.message()])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("attempt 2: confirmed ICMP rejections 0/2", result.stdout)
        self.assertNotIn("egress policy in force", result.stdout)

    def test_public_rejection_must_come_from_the_pod_gateway(self):
        # Only the refused case has to use up its window.
        for offender, expected, window in [("192.0.2.1", 0, "10"), ("192.0.2.2", 1, "0.65")]:
            with self.subTest(offender=offender):
                message = self.message(offender=offender)
                result = self.mocked(["reject"] * 4, [message] * 4, public=True, window=window)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def test_api_rejection_requires_the_reverse_nat_offender(self):
        message = self.message(offender="192.0.2.2")
        result = self.mocked(["reject"] * 4, [message] * 4)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_ambiguous_errors_do_not_establish_readiness(self):
        empty = (b"", [], 0, None)
        malformed = (b"", [(socket.SOL_IP, 11, b"short")], 0, None)
        for message in [
            empty,
            malformed,
            self.message(origin=1),
            self.message(icmp_type=11),
            self.message(code=1),
            self.message(error=errno.EHOSTUNREACH),
        ]:
            with self.subTest(message=message):
                result = self.mocked(["reject"] * 4, [message] * 4)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("failing closed", result.stdout)
                self.assertNotIn("egress policy in force", result.stdout)

    def test_timeout_and_dns_failure_fail_closed(self):
        for resolve_error in [False, True]:
            result = self.mocked(["timeout"] * 4, [(b"", [], 0, None)] * 4, resolve_error)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("failing closed", result.stdout)


if __name__ == "__main__":
    unittest.main()
