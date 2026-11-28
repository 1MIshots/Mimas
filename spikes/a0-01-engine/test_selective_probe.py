import unittest

from selective_probe import MARKS, ORIGIN_PORT, owned_sockets, socket_filter, udp_socket_filter, inbound_ports


class SocketSelectionTests(unittest.TestCase):
    def test_filter_is_exact_mark_and_fixture_destination(self):
        self.assertEqual(socket_filter(MARKS["alice"]),
                         ["src", "127.0.0.1", "and", "dst", "127.0.0.1", "and",
                          "dport", "=", str(ORIGIN_PORT), "and", "fwmark", "=", hex(MARKS["alice"])])
        self.assertNotEqual(socket_filter(MARKS["alice"]), socket_filter(MARKS["bob"]))

    def test_zero_unknown_mark_or_other_destination_is_refused(self):
        for mark, port in [(0, ORIGIN_PORT), (MARKS["alice"] + 5, ORIGIN_PORT),
                           (MARKS["alice"], 22), (MARKS["alice"], 443)]:
            with self.subTest(mark=mark, port=port), self.assertRaises(ValueError):
                socket_filter(mark, port)

    def test_every_selected_socket_must_belong_to_exact_xray_pid(self):
        line = 'ESTAB 0 0 127.0.0.1:50000 127.0.0.1:18182 users:(("xray",pid=123,fd=8)) ino:42'
        self.assertTrue(owned_sockets(line, 123))
        for output in ["", line.replace("pid=123", "pid=321"), line.replace("pid=123", "unknown"),
                       line + '\n' + line.replace("pid=123", "pid=321")]:
            with self.subTest(output=output):
                self.assertFalse(owned_sockets(output, 123))

    def test_udp_selector_binds_owned_unconnected_loopback_socket(self):
        line = 'UNCONN 0 0 127.0.0.1:50001 0.0.0.0:* users:(("xray",pid=123,fd=9)) fwmark:0x4d490101'
        self.assertEqual(udp_socket_filter(line, 123, MARKS["alice"]),
                         ["src", "127.0.0.1", "and", "sport", "=", "50001", "and", "dst", "0.0.0.0",
                          "and", "dport", "=", "0", "and", "fwmark", "=", hex(MARKS["alice"])])
        for changed in ["", line + '\n' + line, line.replace("pid=123", "pid=321"),
                        line.replace("127.0.0.1:50001", "0.0.0.0:50001"), line.replace("fwmark:0x4d490101", ""),
                        line.replace("0.0.0.0:*", "127.0.0.1:22")]:
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                udp_socket_filter(changed, 123, MARKS["alice"])

    def test_transport_attribution_ignores_other_process_and_destination(self):
        line = 'ESTAB 0 0 127.0.0.1:50002 127.0.0.1:24545 users:(("xray",pid=123,fd=9))'
        self.assertEqual(inbound_ports(line, 123), [50002])
        others = [line.replace("pid=123", "pid=321"), line.replace(":24545", ":22"),
                  line.replace("127.0.0.1:50002", "0.0.0.0:50002")]
        self.assertEqual(inbound_ports('\n'.join([line, *others]), 123), [50002])
        previous = line.replace(":50002", ":50001")
        self.assertEqual(inbound_ports(previous + '\n' + line, 123, previous=[50001]), [50002])


if __name__ == "__main__":
    unittest.main()
