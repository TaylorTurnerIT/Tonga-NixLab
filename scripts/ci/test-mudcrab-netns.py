#!/usr/bin/env python3
"""Check netns setup ordering and fail-closed behavior without altering networking."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent / "mudcrab-netns.sh"


class SetupTests(unittest.TestCase):
    def run_setup(self, failure=""):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = root / "stub"
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "${0##*/} $*" >> "$TRACE"\ncase "$*" in *"$FAIL_ON"*) [ -z "$FAIL_ON" ] || exit 1;; esac\nexit 0\n')
            stub.chmod(0o755)
            for name in ("ip", "iptables", "ip6tables", "mkdir", "touch"):
                (root / name).symlink_to(stub)
            trace = root / "trace"
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "TRACE": str(trace), "FAIL_ON": failure}
            result = subprocess.run(["bash", str(SCRIPT), "start", "main", "1", "eth0", "4100", "400000", "203.0.113.1/32"], env=env, capture_output=True)
            return result.returncode, trace.read_text().splitlines()

    def test_route_added_only_after_filters(self):
        status, trace = self.run_setup()
        self.assertEqual(status, 0)
        self.assertIn("ip netns exec mc-main ip route add default", trace[-1])
        self.assertTrue(any("raw -I PREROUTING" in line for line in trace))
        self.assertTrue(any("203.0.113.1/32" in line and "DROP" in line for line in trace))

    def test_firewall_failure_never_adds_route(self):
        status, trace = self.run_setup("-t raw -I PREROUTING")
        self.assertNotEqual(status, 0)
        self.assertFalse(any("route add default" in line for line in trace))


if __name__ == "__main__":
    unittest.main()
