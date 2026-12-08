"""One FastAPI app, five listeners (9911, 443, 9912 mTLS, 18085 HTTP, 1025 SMTP), one process.

* Port ``9911`` (HTTPS): path-prefix mounts (``https://rootcoz-mock-servers:9911/<prefix>``)
  and the ``/__meta/*`` control plane.
* Port ``443`` (HTTPS): ``Host:``-routed mounts whose client URLs hard-code vendor default
  HTTPS ports (``https://storage.googleapis.com/...``, ``https://api.datadoghq.eu/...``).
* Port ``9912`` (HTTPS + ``ssl.CERT_REQUIRED``): real mTLS listener verifying client
  certificates signed by ``/share/tls/cert.pem``.
* Port ``18085`` (plain HTTP): local OIDC / OAuth SSO issuers (``http://localhost:18085/oidc``,
  bare-origin OpenShift OAuth on ``http://localhost:18085``, and ``/github-oauth``) so browser
  SSO logins avoid self-signed TLS interstitials.
* Port ``1025`` (plain TCP SMTP): lightweight in-memory alerting sink recorded under
  ``GET /__meta/emails[?ns=<ns>]`` and cleared by ``POST /__meta/reset[?ns=<ns>]``.

Running all listeners in one process keeps the in-memory namespace table (fault switches,
request log, waivers, OIDC/OAuth auth codes, SMTP messages) shared across every port.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import ssl

import uvicorn
from app import app, record_smtp_email

LOG = logging.getLogger("rootcoz-mock-servers")

TLS_LISTENERS = (9911, 443)
MTLS_PORT = 9912
OIDC_HTTP_PORT = 18085
SMTP_PORT = 1025
MAX_SMTP_DATA_BYTES = 1024 * 1024  # 1 MiB cap per message
TLS_CERT_FILE = os.environ.get("TLS_CERT_FILE", "/share/tls/cert.pem")
TLS_KEY_FILE = os.environ.get("TLS_KEY_FILE", "/run/mock-servers-tls/key.pem")
_SMTP_ADDR_RE = re.compile(r"<([^>]*)>")


def _extract_smtp_addr(arg: str) -> str:
    match = _SMTP_ADDR_RE.search(arg)
    if match:
        return match.group(1).strip()
    return arg.split(":", 1)[-1].strip()


async def _handle_smtp_client(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Minimal RFC 5321 SMTP sink for smtplib alerting tests."""

    async def send(line: str) -> None:
        writer.write(f"{line}\r\n".encode("ascii"))
        await writer.drain()

    mail_from = ""
    rcpt_to: list[str] = []
    try:
        await send("220 rootcoz-mock-servers ESMTP ready")
        while True:
            raw_line = await reader.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            verb, _, rest = line.partition(" ")
            cmd = verb.upper()
            if cmd == "EHLO":
                writer.write(
                    b"250-rootcoz-mock-servers\r\n250-AUTH PLAIN LOGIN\r\n250 OK\r\n"
                )
                await writer.drain()
            elif cmd == "HELO":
                await send("250 rootcoz-mock-servers")
            elif cmd == "AUTH":
                mech, _, arg = rest.strip().partition(" ")
                mech_upper = mech.upper()
                if mech_upper == "PLAIN":
                    if not arg.strip():
                        await send("334 ")
                        await reader.readline()
                    await send("235 Authentication successful")
                elif mech_upper == "LOGIN":
                    await send("334 VXNlcm5hbWU6")
                    await reader.readline()
                    await send("334 UGFzc3dvcmQ6")
                    await reader.readline()
                    await send("235 Authentication successful")
                else:
                    await send("504 Unrecognized authentication type")
            elif cmd == "MAIL" and rest.upper().startswith("FROM:"):
                mail_from = _extract_smtp_addr(rest)
                rcpt_to = []
                await send("250 OK")
            elif cmd == "RCPT" and rest.upper().startswith("TO:"):
                rcpt_to.append(_extract_smtp_addr(rest))
                await send("250 OK")
            elif cmd == "DATA":
                await send("354 End data with <CR><LF>.<CR><LF>")
                chunks: list[bytes] = []
                total_bytes = 0
                oversized = False
                while True:
                    data_line = await reader.readline()
                    if not data_line:
                        break
                    stripped = data_line.rstrip(b"\r\n")
                    if stripped == b".":
                        break
                    if data_line.startswith(b".."):
                        data_line = data_line[1:]
                    if not oversized:
                        total_bytes += len(data_line)
                        if total_bytes > MAX_SMTP_DATA_BYTES:
                            oversized = True
                            chunks.clear()
                        else:
                            chunks.append(data_line)
                mail_from_cur, rcpt_to_cur = mail_from, list(rcpt_to)
                mail_from = ""
                rcpt_to = []
                if oversized:
                    LOG.warning(
                        "smtp: rejected oversized message (>%d bytes) from=%s",
                        MAX_SMTP_DATA_BYTES,
                        mail_from_cur,
                    )
                    await send("552 Message size exceeds fixed maximum message size")
                else:
                    record_smtp_email(mail_from_cur, rcpt_to_cur, b"".join(chunks))
                    await send("250 OK")
            elif cmd == "RSET":
                mail_from = ""
                rcpt_to = []
                await send("250 OK")
            elif cmd == "NOOP":
                await send("250 OK")
            elif cmd == "QUIT":
                await send("221 Bye")
                break
            else:
                await send("502 Command not implemented")
    except ConnectionError, OSError, asyncio.CancelledError:
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def _serve_smtp() -> None:
    server = await asyncio.start_server(_handle_smtp_client, "0.0.0.0", SMTP_PORT)
    LOG.info("smtp: listening on 0.0.0.0:%d", SMTP_PORT)
    async with server:
        await server.serve_forever()


async def main() -> None:
    configs = [
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=port,
            ssl_certfile=TLS_CERT_FILE,
            ssl_keyfile=TLS_KEY_FILE,
            access_log=True,
        )
        for port in TLS_LISTENERS
    ]
    configs.append(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=MTLS_PORT,
            ssl_certfile=TLS_CERT_FILE,
            ssl_keyfile=TLS_KEY_FILE,
            ssl_ca_certs=TLS_CERT_FILE,
            ssl_cert_reqs=ssl.CERT_REQUIRED,
            access_log=True,
        )
    )
    configs.append(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=OIDC_HTTP_PORT,
            access_log=True,
        )
    )
    servers = [uvicorn.Server(cfg) for cfg in configs]
    await asyncio.gather(*(server.serve() for server in servers), _serve_smtp())


if __name__ == "__main__":
    asyncio.run(main())
