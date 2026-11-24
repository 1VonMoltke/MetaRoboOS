"""Confirmed lease expiry bounds recovery from lost renewal responses."""

import time
import unittest
from unittest.mock import patch

from metaos_contracts import SystemError
from metaos_runtime.client import LeaseKeeper


class ScriptedStop:
    def __init__(self, rounds):
        self.rounds = rounds

    def wait(self, delay):
        self.rounds -= 1
        return self.rounds < 0

    def set(self):
        self.rounds = -1


class InlineThread:
    def __init__(self, *, target, **kwargs):
        self.target = target

    def start(self):
        self.target()

    def join(self, timeout):
        pass


class FixtureClient:
    timeout_s = .01

    def __init__(self, effects):
        self.effects, self.renewals, self.acquires = list(effects), [], 0
        self.initial = {"lease_id": "same-id", "control_epoch": 4,
                        "expires_at_ns": time.monotonic_ns() + 10**10}

    def acquire(self, resource, ttl):
        self.acquires += 1
        return self.initial

    def renew(self, lease, ttl):
        self.renewals.append(lease["lease_id"])
        effect = self.effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect() if callable(effect) else effect

    def release(self, lease):
        pass


class LeaseKeeperTests(unittest.TestCase):
    def run_keeper(self, client, rounds):
        keeper = LeaseKeeper(client, "fixture")
        keeper.stopping = ScriptedStop(rounds)
        with patch("metaos_runtime.client.Thread", InlineThread):
            keeper.__enter__()
        return keeper

    def test_transient_timeout_retries_same_identity_without_acquiring_again(self):
        client = FixtureClient([])
        renewed = {**client.initial, "expires_at_ns": client.initial["expires_at_ns"] + 10**9}
        client.effects = [TimeoutError("lost reply"), renewed]
        keeper = self.run_keeper(client, 2)
        self.assertEqual(keeper.check(), renewed)
        self.assertEqual(client.renewals, ["same-id", "same-id"])
        self.assertEqual(client.acquires, 1)

    def test_authoritative_rejection_is_fatal(self):
        client = FixtureClient([SystemError("stale_lease", "revoked", 409)])
        keeper = self.run_keeper(client, 3)
        with self.assertRaises(SystemError):
            keeper.check()
        self.assertEqual(len(client.renewals), 1)

    def test_no_renewal_after_confirmed_expiry(self):
        client = FixtureClient([])
        client.initial["expires_at_ns"] = time.monotonic_ns() - 1
        keeper = self.run_keeper(client, 2)
        with self.assertRaises(SystemError):
            keeper.check()
        self.assertEqual(client.renewals, [])

    def test_late_success_does_not_revive_expired_authority(self):
        client = FixtureClient([])
        renewed = {**client.initial}

        def late():
            client.initial["expires_at_ns"] = time.monotonic_ns() - 1
            return renewed

        client.effects = [late]
        keeper = self.run_keeper(client, 2)
        with self.assertRaises(SystemError):
            keeper.check()
        self.assertIs(keeper.lease, client.initial)


if __name__ == "__main__":
    unittest.main()
