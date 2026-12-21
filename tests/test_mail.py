import asyncio
import os
import shutil
import socketserver
import ssl
import subprocess
from base64 import b64encode
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from threading import Thread

import pytest

from wireloom.config import ConfigError, default_registry, parse_config
from wireloom.engine import run_once
from wireloom.interfaces import FetchResult
from wireloom.models import NewsItem
from wireloom.registry import AdapterOptions


def _create_test_certificate(directory):
    certificate = directory / "cert.pem"
    key = directory / "key.pem"
    openssl = shutil.which("openssl")
    if openssl:
        command = [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=Wireloom loopback test", "-addext", "subjectAltName=IP:127.0.0.1",
            "-out", certificate.name, "-keyout", key.name,
        ]
    elif os.name == "nt" and (pwsh := shutil.which("pwsh")):
        command = [pwsh, "-NoProfile", "-NonInteractive", "-Command", """
$ErrorActionPreference = 'Stop'
$rsa = [System.Security.Cryptography.RSA]::Create(2048)
$request = [System.Security.Cryptography.X509Certificates.CertificateRequest]::new(
    'CN=Wireloom loopback test', $rsa, [System.Security.Cryptography.HashAlgorithmName]::SHA256,
    [System.Security.Cryptography.RSASignaturePadding]::Pkcs1)
$san = [System.Security.Cryptography.X509Certificates.SubjectAlternativeNameBuilder]::new()
$san.AddIpAddress([System.Net.IPAddress]::Loopback)
$request.CertificateExtensions.Add($san.Build())
$now = [DateTimeOffset]::UtcNow
$cert = $request.CreateSelfSigned($now.AddMinutes(-5), $now.AddDays(1))
$cert.ExportCertificatePem() | Set-Content cert.pem -Encoding ascii
$rsa.ExportPkcs8PrivateKeyPem() | Set-Content key.pem -Encoding ascii
"""]
    else:
        pytest.skip("Generating the local STARTTLS certificate requires OpenSSL or PowerShell 7 on Windows")
    subprocess.run(command, cwd=directory, check=True, capture_output=True, timeout=30)
    return certificate, key


@pytest.fixture(params=["none", "starttls"], ids=["plain", "starttls-auth"])
def smtp_server(request, monkeypatch, tmp_path):
    messages = []
    security = request.param
    tls_context = None
    if security == "starttls":
        certificate, key = _create_test_certificate(tmp_path)
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.load_cert_chain(certificate, key)
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        monkeypatch.setenv("WIRELOOM_TEST_SMTP_PASSWORD", "test-password")

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(5)
            self.wfile.write(b"220 localhost test SMTP\r\n")
            encrypted = False
            authenticated = tls_context is None
            while line := self.rfile.readline():
                command, *args = line.split()
                command = command.upper()
                if command in (b"EHLO", b"HELO"):
                    if tls_context is None:
                        self.wfile.write(b"250 localhost\r\n")
                    elif encrypted:
                        self.wfile.write(b"250-localhost\r\n250 AUTH PLAIN\r\n")
                    else:
                        self.wfile.write(b"250-localhost\r\n250 STARTTLS\r\n")
                    continue
                if command == b"STARTTLS" and tls_context is not None and not encrypted:
                    self.wfile.write(b"220 ready for TLS\r\n")
                    self.rfile.close()
                    self.wfile.close()
                    self.connection = tls_context.wrap_socket(self.connection, server_side=True)
                    self.rfile = self.connection.makefile("rb")
                    self.wfile = self.connection.makefile("wb", buffering=0)
                    encrypted = True
                    continue
                if command == b"AUTH" and encrypted:
                    authenticated = args == [b"PLAIN", b64encode(b"\0test-user\0test-password")]
                    self.wfile.write(b"235 authenticated\r\n" if authenticated else b"535 invalid credentials\r\n")
                    continue
                if not authenticated:
                    self.wfile.write(b"530 STARTTLS and authentication required\r\n")
                    continue
                if command == b"DATA":
                    self.wfile.write(b"354 end with a dot\r\n")
                    data = bytearray()
                    for part in self.rfile:
                        if part == b".\r\n":
                            break
                        data.extend(part[1:] if part.startswith(b"..") else part)
                    messages.append(BytesParser(policy=policy.default).parsebytes(data))
                elif command not in (b"MAIL", b"RCPT"):
                    self.wfile.write(b"500 unrecognized command\r\n")
                    continue
                self.wfile.write(b"250 OK\r\n")

        def finish(self):
            try:
                super().finish()
            finally:
                self.connection.close()

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_address[1], security, messages
        finally:
            server.shutdown()
            thread.join()


def _config(database, port, security="none"):
    smtp_options = f"""host: 127.0.0.1
      port: {port}
      security: {security}"""
    if security == "starttls":
        smtp_options += "\n      username: test-user\n      password_env: WIRELOOM_TEST_SMTP_PASSWORD"
    return f"""
version: 1
storage:
  path: "{database.as_posix()}"
sources:
  stories: {{type: fixture, interval_seconds: 1}}
publishers:
  alerts:
    type: mail
    options:
      {smtp_options}
      from_address: news@example.test
      to_addresses: [reader@example.test, another@example.test]
  summary:
    type: mail-digest
    options:
      {smtp_options}
      from_address: news@example.test
      to_addresses: [reader@example.test]
    delivery:
      mode: digest
      interval_seconds: 10
feeds:
  news:
    sources: [{{source: stories}}]
    publishers: [alerts, summary]
"""


def test_mail_and_digest_send_over_local_smtp(tmp_path, now, smtp_server):
    port, security, messages = smtp_server
    titles = ["First story"]

    class Source:
        async def fetch(self, context):
            return FetchResult(items=tuple(
                NewsItem(source_id=context.source_id, provider="fixture", provider_item_id=str(index),
                         title=title, url=f"https://example.test/{index}", item_type="story",
                         retrieved_at=context.now, summary="A short summary.")
                for index, title in enumerate(titles)
            ))

    registry = default_registry()
    registry.sources.register("fixture", AdapterOptions, lambda _: Source())
    config = parse_config(_config(tmp_path / "mail.sqlite3", port, security), registry=registry)

    def run(seconds):
        asyncio.run(run_once(config, registry, now=now + timedelta(seconds=seconds)))

    run(0)
    assert [str(message["Subject"]) for message in messages] == ["First story"]
    assert str(messages[0]["To"]) == "reader@example.test, another@example.test"
    assert "A short summary." in messages[0].get_content()
    titles.append("Second story with café news")
    run(5)
    assert len(messages) == 2
    titles.append("Next window")
    run(10)
    assert [str(message["Subject"]) for message in messages] == [
        "First story", "Second story with café news", "Next window", "Wireloom digest (2 items)",
    ]
    body = messages[-1].get_content()
    assert "First story" in body and "https://example.test/0" in body
    assert "Second story with café news" in body and "https://example.test/1" in body
    assert "Next window" not in body
    run(19)
    assert len(messages) == 4
    run(20)
    assert str(messages[-1]["Subject"]) == "Wireloom digest (1 item)"
    assert "Next window" in messages[-1].get_content()
    run(30)
    assert len(messages) == 5


@pytest.mark.parametrize(("old", "new", "field"), [
    ("mode: digest", "mode: individual", "delivery.mode"),
    ("interval_seconds: 10", "batch_size: 10", "delivery.interval_seconds"),
    ("interval_seconds: 10", "interval_seconds: 10\n      batch_size: 10", "delivery.batch_size"),
    ("news@example.test", "invalid@@example.test", "options.from_address"),
])
def test_invalid_mail_config(tmp_path, old, new, field):
    registry = default_registry()
    registry.sources.declare("fixture")
    document = _config(tmp_path / "mail.sqlite3", 2525).replace(old, new)
    with pytest.raises(ConfigError, match=field):
        parse_config(document, registry=registry)
