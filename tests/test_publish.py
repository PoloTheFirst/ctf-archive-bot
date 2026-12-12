"""R2 publishing against a loopback S3 stand-in; no test reaches the real network."""

import hashlib
import hmac
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, quote, urlsplit

from ctf_archive_bot.config import load
from ctf_archive_bot.publish import PublishError, R2Config, presign_get, publish_package, put_file

R2_NAMES = (
    "CTF_ARCHIVE_BOT_R2_ACCOUNT_ID",
    "CTF_ARCHIVE_BOT_R2_BUCKET",
    "CTF_ARCHIVE_BOT_R2_ACCESS_KEY_ID",
    "CTF_ARCHIVE_BOT_R2_SECRET_ACCESS_KEY",
    "CTF_ARCHIVE_BOT_R2_PREFIX",
)


class FakeS3(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), S3Handler)
        self.requests = []
        self.status = 200
        self.body = b""


class S3Handler(BaseHTTPRequestHandler):
    server: FakeS3
    protocol_version = "HTTP/1.1"

    def do_PUT(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": {name.lower(): value for name, value in self.headers.items()},
                "body": self.rfile.read(length),
            }
        )
        self.send_response(self.server.status)
        self.send_header("ETag", '"etag-of-the-upload"')
        self.send_header("Content-Length", str(len(self.server.body)))
        self.end_headers()
        self.wfile.write(self.server.body)

    def log_message(self, format, *args):
        pass


class _Settings:
    def __init__(self, r2, ttl=168):
        self.r2 = r2
        self.package_ttl_hours = ttl


class PublishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        server = FakeS3()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.server = server
        self.endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        self.config = R2Config(
            account_id="acct",
            bucket="bucket",
            access_key="AKIDEXAMPLE",
            secret_key="fixture-secret",  # noqa: S106  # Synthetic test value used by the local HTTP fixture.
            endpoint=self.endpoint,
        )
        previous = {name: os.environ.pop(name, None) for name in R2_NAMES}
        self.addCleanup(self._restore, previous)

    @staticmethod
    def _restore(previous):
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def source(self, payload=b"archive-package-bytes" * 4096):
        path = self.root / "package.tar.gz"
        path.write_bytes(payload)
        return path, payload

    def test_put_sends_the_file_with_a_signed_payload_hash(self):
        path, payload = self.source()
        result = put_file(self.config, path, "packages/package.tar.gz")
        digest = hashlib.sha256(payload).hexdigest()
        self.assertEqual(result["key"], "packages/package.tar.gz")
        self.assertEqual(result["bytes"], len(payload))
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(result["etag"], "etag-of-the-upload")
        request = self.server.requests[-1]
        self.assertEqual(request["method"], "PUT")
        self.assertEqual(request["path"], "/bucket/packages/package.tar.gz")
        self.assertEqual(request["body"], payload)
        self.assertEqual(request["headers"]["x-amz-content-sha256"], digest)
        self.assertRegex(
            request["headers"]["authorization"],
            r"^AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/\d{8}/auto/s3/aws4_request, "
            r"SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=[0-9a-f]{64}$",
        )

    def test_presign_signature_matches_an_independent_recomputation(self):
        url = presign_get(self.config, "packages/package.tar.gz", expires=7200)
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        self.assertEqual(parts.scheme, "http")
        self.assertEqual(parts.path, "/bucket/packages/package.tar.gz")
        self.assertEqual(query["X-Amz-Algorithm"], "AWS4-HMAC-SHA256")
        self.assertEqual(query["X-Amz-Expires"], "7200")
        self.assertEqual(query["X-Amz-SignedHeaders"], "host")
        self.assertEqual(
            query["X-Amz-Credential"], f"AKIDEXAMPLE/{query['X-Amz-Date'][:8]}/auto/s3/aws4_request"
        )
        self.assertEqual(query["X-Amz-Signature"], self._expected_presign(parts, query))

    def test_presign_clamps_the_lifetime_to_seven_days(self):
        self.assertIn("X-Amz-Expires=604800", presign_get(self.config, "packages/a.tar.gz", expires=10**9))
        self.assertIn("X-Amz-Expires=1", presign_get(self.config, "packages/a.tar.gz", expires=0))

    def test_a_server_error_names_the_status_and_hides_the_secret(self):
        path, _ = self.source()
        self.server.status = 500
        self.server.body = b'{"error":"boom"}'
        with self.assertRaises(PublishError) as caught:
            put_file(self.config, path, "packages/package.tar.gz")
        message = str(caught.exception)
        self.assertIn("HTTP 500", message)
        self.assertIn("boom", message)
        self.assertNotIn(self.config.secret_key, message)

    def test_a_closed_connection_names_the_likely_cause(self):
        path, payload = self.source()

        class Closed:
            def __init__(self, *args, **kwargs):
                self.sock = None

            def request(self, *args, **kwargs):
                raise BrokenPipeError(32, "Broken pipe")

            def close(self):
                pass

        with (
            patch("ctf_archive_bot.publish.http.client.HTTPConnection", Closed),
            self.assertRaises(PublishError) as caught,
        ):
            put_file(self.config, path, "packages/package.tar.gz")
        message = str(caught.exception)
        self.assertIn("closed the connection", message)
        self.assertIn(f"{len(payload)} byte", message)
        self.assertIn("bucket", message)
        self.assertNotIn("fixture-secret", message)

    def test_publish_package_stays_off_without_r2_settings(self):
        self.assertIsNone(publish_package(load(self.root, local=True), self.root / "absent.tar.gz"))

    def test_publish_package_uploads_under_the_prefix_and_presigns(self):
        path, payload = self.source()
        url = publish_package(_Settings(self.config, ttl=1), path)
        self.assertTrue(url.startswith(f"{self.endpoint}/bucket/packages/package.tar.gz?"))
        self.assertIn("X-Amz-Expires=3600", url)
        self.assertEqual(self.server.requests[-1]["body"], payload)

    def test_settings_expose_r2_only_when_every_field_is_present(self):
        self.assertIsNone(load(self.root, local=True).r2)
        (self.root / ".env").write_text(
            "CTF_ARCHIVE_BOT_R2_ACCOUNT_ID=acct\n"
            "CTF_ARCHIVE_BOT_R2_BUCKET=bucket\n"
            "CTF_ARCHIVE_BOT_R2_ACCESS_KEY_ID=AKIDEXAMPLE\n"
            "CTF_ARCHIVE_BOT_R2_SECRET_ACCESS_KEY=fixture-secret\n"
            "CTF_ARCHIVE_BOT_R2_PREFIX=archive/\n"
        )
        self.assertEqual(
            load(self.root, local=True).r2,
            R2Config(
                account_id="acct",
                bucket="bucket",
                access_key="AKIDEXAMPLE",
                secret_key="fixture-secret",  # noqa: S106  # Synthetic test value used by the local HTTP fixture.
                prefix="archive/",
            ),
        )

    def _expected_presign(self, parts, query):
        """A second SigV4 implementation written from the AWS presign documentation."""
        amz_date = query["X-Amz-Date"]
        date = amz_date[:8]
        scope = f"{date}/auto/s3/aws4_request"
        canonical_query = "&".join(
            f"{quote(name, safe='')}={quote(value, safe='')}"
            for name, value in sorted(query.items())
            if name != "X-Amz-Signature"
        )
        canonical_request = "\n".join(
            [
                "GET",
                parts.path,
                canonical_query,
                f"host:{parts.netloc}",
                "",
                "host",
                "UNSIGNED-PAYLOAD",
            ]
        )
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        key = b"AWS4" + self.config.secret_key.encode("utf-8")
        for part in (date, "auto", "s3", "aws4_request"):
            key = hmac.new(key, part.encode("utf-8"), hashlib.sha256).digest()
        return hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


if __name__ == "__main__":
    unittest.main()
