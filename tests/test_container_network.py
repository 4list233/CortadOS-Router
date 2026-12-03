"""Stage 2 must not trust a pre-existing network merely because its name matches."""
import json
import unittest

from cortados_router import isolation
from tests.test_isolation import FakeDockerBase


class ContainerNetworkTests(FakeDockerBase):
    def test_internal_network_and_matching_subnet_required(self):
        self.set_state(network={"Internal": True, "IPAM": {"Config": [{"Subnet": self.cfg.subnet}]}})
        self.assertTrue(isolation.network_ready(self.cfg))

    def test_external_network_refused(self):
        self.set_state(network={"Internal": False, "IPAM": {"Config": [{"Subnet": self.cfg.subnet}]}})
        with self.assertRaisesRegex(isolation.IsolationError, "egress_unavailable"):
            isolation.network_ready(self.cfg)

    def test_wrong_subnet_refused(self):
        self.set_state(network={"Internal": True, "IPAM": {"Config": [{"Subnet": "10.78.0.0/24"}]}})
        with self.assertRaisesRegex(isolation.IsolationError, "egress_unavailable"):
            isolation.network_ready(self.cfg)

    def test_malformed_network_refuses_with_fixed_reason(self):
        for network in (None, [], {"Internal": True, "IPAM": []}, {"Internal": True, "IPAM": {"Config": "bad"}}):
            self.set_state(network=network)
            with self.assertRaisesRegex(isolation.IsolationError, "egress_unavailable"):
                isolation.network_ready(self.cfg)

    def test_unavailable_network_refused(self):
        self.set_state(down=True)
        with self.assertRaises(isolation.IsolationError):
            isolation.network_ready(self.cfg)
