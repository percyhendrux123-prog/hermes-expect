import io
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import conftest  # supply Hermes home for unittest
from expect import probes
from expect.engine import Engine, load_config


def answer(ip, port=80):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    address = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)


class GuardedHttp(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = load_config(root / "no-settings.json", {"store": str(root / "expect.db"),
                                                           "events": str(root / "events.jsonl")})
        self.eng = Engine(self.cfg, surfacer=lambda *_: None)
        self.addCleanup(self.eng.store.con.close)
        self.dns = self.enterContext(patch.object(socket, "getaddrinfo", return_value=[answer("8.8.8.8")]))
        self.socket = self.enterContext(patch.object(socket, "socket"))
        self.legacy = self.enterContext(patch.object(probes.urllib.request, "urlopen", side_effect=OSError("not used")))

    def check(self, url="http://example.test/", **fields):
        self.eng.record_stated("synthetic probe", [dict(type="http", url=url, **fields)], 0, now=1)
        self.eng.check_due(now=2)
        row = self.eng.store.con.execute("select results from expectations").fetchone()[0]
        return json.loads(row)[0]

    def refuse_address(self, *ips):
        self.dns.return_value = [answer(ip) for ip in ips]
        self.assertIn("refused", self.check()["error"])
        self.socket.assert_not_called()
        self.legacy.assert_not_called()

    def test_non_http_scheme_is_refused_before_dns(self):
        self.assertIn("refused", self.check("ftp://example.test/")["error"])
        self.dns.assert_not_called()
        self.socket.assert_not_called()
        self.legacy.assert_not_called()

    def test_loopback(self):
        self.refuse_address("127.0.0.1")

    def test_link_local(self):
        self.refuse_address("fe80::1")

    def test_private(self):
        self.refuse_address("10.0.0.1")

    def test_multicast(self):
        self.refuse_address("224.0.0.1")

    def test_reserved(self):
        self.refuse_address("240.0.0.1")

    def test_new_ipv6_documentation_range_is_refused_on_older_pythons(self):
        self.refuse_address("3fff::1")

    def test_metadata_v4(self):
        self.refuse_address("169.254.169.254")

    def test_metadata_v6(self):
        self.refuse_address("fd00:ec2::254")

    def test_mapped_ipv6(self):
        self.refuse_address("::ffff:8.8.8.8")

    def test_all_answers_must_be_public(self):
        self.refuse_address("8.8.8.8", "::1")

    def respond(self, status="200 OK", location=None):
        headers = f"Location: {location}\r\n" if location else ""
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(
            f"HTTP/1.1 {status}\r\nConnection: close\r\n{headers}Content-Length: 2\r\n\r\nok".encode())
        return sock

    def test_public_host_uses_validated_address_without_proxy_or_second_dns_lookup(self):
        sock = self.socket.return_value = self.respond()
        with patch.dict(os.environ, {"http_proxy": "http://proxy.example.test:9999"}):
            self.assertTrue(self.check(contains="ok")["ok"])
        self.assertEqual(self.dns.call_count, 1)
        sock.connect.assert_called_once_with(("8.8.8.8", 80))
        self.assertIn(b"Host: example.test\r\n", sock.sendall.call_args.args[0])
        self.legacy.assert_not_called()

    def test_cross_host_redirect_is_refused_before_second_dns_lookup(self):
        self.socket.return_value = self.respond("302 Found", "http://other.example.test/")
        self.assertIn("cross-host", self.check()["error"])
        self.assertEqual(self.dns.call_count, 1)
        self.assertEqual(self.socket.call_count, 1)

    def test_same_host_redirect_is_followed(self):
        self.socket.side_effect = [self.respond("302 Found", "/next"), self.respond()]
        self.assertTrue(self.check(contains="ok")["ok"])
        self.assertEqual(self.socket.call_count, 2)

    def test_public_ipv6_https_keeps_tls_hostname(self):
        self.dns.return_value = [answer("2606:4700:4700::1111", 443)]
        sock = self.socket.return_value = self.respond()
        context = Mock()
        context.wrap_socket.return_value = sock
        with patch("ssl._create_default_https_context", return_value=context):
            self.assertTrue(self.check("https://example.test/")["ok"])
        context.wrap_socket.assert_called_once_with(sock, server_hostname="example.test")
        sock.connect.assert_called_once_with(("2606:4700:4700::1111", 443, 0, 0))
        self.assertEqual(self.dns.call_count, 1)

    def test_one_failed_socket_does_not_skip_other_validated_addresses(self):
        self.dns.return_value = [answer("2606:4700:4700::1111"), answer("8.8.8.8")]
        sock = self.respond()
        self.socket.side_effect = [OSError("IPv6 unavailable on this checker"), sock]
        self.assertTrue(self.check()["ok"])
        sock.connect.assert_called_once_with(("8.8.8.8", 80))

    def test_owner_set_exact_host_can_allow_an_internal_address(self):
        self.cfg["http_host_allowlist"] = ["EXAMPLE.TEST"]
        self.dns.return_value = [answer("10.0.0.1")]
        self.socket.return_value = self.respond()
        self.assertTrue(self.check()["ok"])

    def test_model_cannot_set_the_http_allowlist(self):
        self.dns.return_value = [answer("10.0.0.1")]
        self.assertIn("refused", self.check(_http_host_allowlist=["example.test"])["error"])
        self.socket.assert_not_called()

    def test_non_stated_http_keeps_legacy_transport(self):
        self.legacy.side_effect = None
        response = self.legacy.return_value.__enter__.return_value
        response.status, response.read.return_value = 200, b"ok"
        self.eng.store.add("owner:1", "cron_run", "owner probe", [dict(type="http", url="http://example.test/")],
                           0, source="template:cron_run", now=1)
        self.assertEqual(self.eng.check_due(now=2)["match"], 1)
        self.legacy.assert_called_once()
        self.dns.assert_not_called()