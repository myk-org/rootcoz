"""Enforce the TLS trust boundary for rootcoz-mock-servers.

Fails when:
* Any of ``SSL_CERT_FILE``, ``REQUESTS_CA_BUNDLE``, ``NODE_EXTRA_CA_CERTS`` is set in
  the invoking host environment.
* Any generated TLS file (``key.pem``, ``cert.pem``, ``ca-bundle.crt``) exists on the
  host tree under ``e2e/mock-servers/tls/``.
* ``rootcoz-mock-servers`` is running with the ``/share/tls`` volume and any
  container-private secret (``/run/mock-servers-tls/key.pem``,
  ``/run/mock-servers-tls/http.keytab``, ``/run/mock-servers-tls/oidc-signing.pem``)
  is not ``0600`` or appears under ``/share/tls/``.
* A running ``rootcoz`` container can see ``/etc/rootcoz-mock-servers/key.pem``,
  ``/etc/rootcoz-mock-servers/http.keytab``,
  ``/etc/rootcoz-mock-servers/oidc-signing.pem``, or
  ``/etc/rootcoz-mock-servers/control.token``.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

MOCK_SERVERS_DIR = Path(__file__).resolve().parent.parent
HOST_TLS_DIR = MOCK_SERVERS_DIR / "tls"

CA_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
FORBIDDEN_HOST_TLS = ("key.pem", "cert.pem", "ca-bundle.crt")
MOCK_SERVERS_CONTAINER = "rootcoz-mock-servers"
PRIVATE_CONTAINER_SECRETS = (
    "/run/mock-servers-tls/key.pem",
    "/run/mock-servers-tls/http.keytab",
    "/run/mock-servers-tls/oidc-signing.pem",
)
SHARED_CLIENT_KEYS = (
    "/share/tls/mtls/client-key.pem",
    "/share/tls/krb5/client.keytab",
)
FORBIDDEN_SHARED_FILES = (
    "/share/tls/key.pem",
    "/share/tls/http.keytab",
    "/share/tls/oidc-signing.pem",
)
FORBIDDEN_IN_ROOTCOZ = (
    "/etc/rootcoz-mock-servers/key.pem",
    "/etc/rootcoz-mock-servers/http.keytab",
    "/etc/rootcoz-mock-servers/oidc-signing.pem",
    "/etc/rootcoz-mock-servers/control.token",
)


def _container_running(name: str) -> bool:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", name],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def _has_share_tls_mount(name: str) -> bool:
    result = subprocess.run(
        [
            "docker",
            "inspect",
            "--format",
            "{{range .Mounts}}{{.Destination}}\n{{end}}",
            name,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return False
    return "/share/tls" in {line.strip() for line in result.stdout.splitlines()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--require-live",
        action="store_true",
        default=os.environ.get("TRUST_BOUNDARY_REQUIRE_LIVE", "").strip() == "1",
        help="Fail instead of skipping when live containers or mounts are absent.",
    )
    args = parser.parse_args(argv)
    require_live: bool = args.require_live

    failures: list[str] = []
    notes: list[str] = []
    runtime_skipped = False

    for var in CA_VARS:
        if var in os.environ:
            failures.append(f"{var} is set in the invoking environment — unset it")

    for filename in FORBIDDEN_HOST_TLS:
        candidate = HOST_TLS_DIR / filename
        if candidate.exists() or candidate.is_symlink():
            failures.append(
                f"{candidate} exists on the host tree — TLS material must be generated inside the container"
            )

    if not _container_running(MOCK_SERVERS_CONTAINER):
        msg = f"container {MOCK_SERVERS_CONTAINER} is not running"
        if require_live:
            failures.append(f"{msg} (--require-live)")
        else:
            runtime_skipped = True
            notes.append(f"{msg} — skipped container TLS check")
    elif not _has_share_tls_mount(MOCK_SERVERS_CONTAINER):
        msg = f"container {MOCK_SERVERS_CONTAINER} has no /share/tls mount"
        if require_live:
            failures.append(f"{msg} (--require-live)")
        else:
            runtime_skipped = True
            notes.append(f"{msg} — skipped /run/mock-servers-tls check")
    else:
        for secret_path in PRIVATE_CONTAINER_SECRETS:
            mode = subprocess.run(
                [
                    "docker",
                    "exec",
                    MOCK_SERVERS_CONTAINER,
                    "stat",
                    "-c",
                    "%a",
                    secret_path,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if mode.returncode != 0:
                failures.append(
                    f"{secret_path} missing inside {MOCK_SERVERS_CONTAINER}"
                )
            elif mode.stdout.strip() != "600":
                failures.append(
                    f"{secret_path} mode is {mode.stdout.strip()}, expected 600"
                )

        for shared_key in SHARED_CLIENT_KEYS:
            mode = subprocess.run(
                [
                    "docker",
                    "exec",
                    MOCK_SERVERS_CONTAINER,
                    "stat",
                    "-c",
                    "%a",
                    shared_key,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if mode.returncode != 0:
                failures.append(f"{shared_key} missing inside {MOCK_SERVERS_CONTAINER}")
            elif mode.stdout.strip() != "640":
                failures.append(
                    f"{shared_key} mode is {mode.stdout.strip()}, expected 640 (group-readable root:0, never world-readable)"
                )

        for shared_path in FORBIDDEN_SHARED_FILES:
            probe = subprocess.run(
                [
                    "docker",
                    "exec",
                    MOCK_SERVERS_CONTAINER,
                    "test",
                    "!",
                    "-e",
                    shared_path,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if probe.returncode != 0:
                failures.append(
                    f"{shared_path} exists inside {MOCK_SERVERS_CONTAINER} — private material must never enter /share/tls"
                )

    rootcoz_name = os.environ.get("ROOTCOZ_CONTAINER_NAME") or "rootcoz"
    if not _container_running(rootcoz_name):
        msg = f"container {rootcoz_name} is not running"
        if require_live:
            failures.append(f"{msg} (--require-live)")
        else:
            runtime_skipped = True
            notes.append(f"{msg} — skipped rootcoz mount leak check")
    else:
        for path in FORBIDDEN_IN_ROOTCOZ:
            probe = subprocess.run(
                ["docker", "exec", rootcoz_name, "test", "!", "-e", path],
                text=True,
                check=False,
            )
            if probe.returncode != 0:
                failures.append(
                    f"{path} is visible inside {rootcoz_name} — must never be mounted"
                )

    for note in notes:
        print(f"[trust-boundary] note: {note}")
    for failure in failures:
        print(f"[trust-boundary] FAIL: {failure}", file=sys.stderr)
    if failures:
        return 1
    if runtime_skipped:
        print(
            "[trust-boundary] ok (static only — container checks skipped; pass --require-live to enforce)"
        )
    else:
        print(
            "[trust-boundary] ok: clean host env, zero host TLS files, live key isolation verified"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
