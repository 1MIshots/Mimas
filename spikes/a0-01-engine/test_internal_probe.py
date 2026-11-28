import unittest

from internal_probe import shared_outbound, transport_filter, owned_lines


class InternalFixtureTests(unittest.TestCase):
    def test_fixture_uses_shared_outbound_without_os_marks_or_user_block_rules(self):
        config = {"api": {"services": ["HandlerService", "RoutingService"]}, "inbounds": [],
                  "outbounds": [{"tag": "user-alice", "protocol": "freedom", "settings": {"finalRules": []},
                                 "streamSettings": {"sockopt": {"mark": 123}}}, {"tag": "blocked", "protocol": "blackhole"}],
                  "routing": {"rules": [{"user": ["alice"], "outboundTag": "blocked"}]}}
        result = shared_outbound(config)
        self.assertEqual(len(result["outbounds"]), 1)
        self.assertEqual(result["outbounds"][0]["tag"], "direct")
        self.assertNotIn("streamSettings", result["outbounds"][0])
        self.assertEqual(result["routing"]["rules"], [])
        self.assertEqual(result["api"]["services"], ["HandlerService"])

    def test_transport_interruption_has_fixed_loopback_destination_and_exact_source_port(self):
        self.assertEqual(transport_filter(50001), ["src", "127.0.0.1", "sport", "=", "50001", "and",
                                                 "dst", "127.0.0.1", "dport", "=", "24545"])
        for port in (0, 22, 443, -1, 65536, "50001", True):
            with self.subTest(port=port), self.assertRaises(ValueError):
                transport_filter(port)

    def test_socket_attribution_refuses_other_unknown_and_shared_process_owners(self):
        line = 'ESTAB 0 0 127.0.0.1:50001 127.0.0.1:24545 users:(("stock-client",pid=123,fd=8))'
        other = line.replace("pid=123", "pid=321")
        self.assertEqual(owned_lines(line + '\n' + other, 123), [line])
        self.assertEqual(owned_lines("", 123), [])
        self.assertEqual(owned_lines(line.replace("pid=123", "unknown"), 123), [])
        self.assertEqual(owned_lines(line + ', ("other",pid=321,fd=8)', 123), [])
