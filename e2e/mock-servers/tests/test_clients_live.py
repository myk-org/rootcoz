"""Live end-to-end verification suite for the shared rootcoz-mock-servers container.

Executed via ``./e2e/mock-servers/run.sh test`` inside an ephemeral container attached to
``rootcoz-mock-servers-net`` with ``rootcoz-mock-servers-tls`` mounted read-only.
Exercises all 12 mounts, fault injection, auth failures, and multi-client namespace
isolation against the single shared ``rootcoz-mock-servers`` instance.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import smtplib
import socket
import ssl
import uuid
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import httpx
import pytest
import spnego
import spnego.exceptions
from joserfc import jwt as jose_jwt
from joserfc.jwk import KeySet

MOCK_SERVERS = "https://rootcoz-mock-servers:9911"
MOCK_SERVERS_MTLS = "https://rootcoz-mock-servers:9912"
MOCK_SERVERS_OIDC = "http://rootcoz-mock-servers:18085/oidc"
MOCK_SERVERS_OPENSHIFT = "http://rootcoz-mock-servers:18085"
MOCK_SERVERS_GH_OAUTH = "http://rootcoz-mock-servers:18085/github-oauth"
CA_BUNDLE = os.environ.get(
    "REQUESTS_CA_BUNDLE", "/etc/rootcoz-mock-servers/ca-bundle.crt"
)
MTLS_CLIENT_CERT = "/etc/rootcoz-mock-servers/mtls/client-cert.pem"
MTLS_CLIENT_KEY = "/etc/rootcoz-mock-servers/mtls/client-key.pem"
KRB5_CLIENT_KEYTAB = "/etc/rootcoz-mock-servers/krb5/client.keytab"
CA_CONTEXT = ssl.create_default_context(cafile=CA_BUNDLE)

BUCKET = "rootcoz-e2e-prow"
PROW_JOB = "pull-ci-acme-org-demo-repo-main-e2e-prow"
PROW_BUILD = "1876543210987654321"
PROW_PREFIX = f"pr-logs/pull/acme-org_demo-repo/411/{PROW_JOB}/{PROW_BUILD}"


def _host_aliased_to_mock_servers(host: str) -> bool:
    try:
        return socket.gethostbyname(host) == socket.gethostbyname(
            "rootcoz-mock-servers"
        )
    except OSError:
        return False


github_only = pytest.mark.skipif(
    not _host_aliased_to_mock_servers("api.github.com"),
    reason="api.github.com is not aliased to rootcoz-mock-servers (pass --with-github to run.sh up)",
)


async def _reset(client: httpx.AsyncClient, ns: str) -> dict:
    resp = await client.post(f"{MOCK_SERVERS}/__meta/reset", params={"ns": ns})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _fail(
    client: httpx.AsyncClient,
    ns: str,
    route: str,
    mode: str = "",
    body: dict | None = None,
) -> dict:
    params = {"ns": ns, "route": route}
    if mode:
        params["mode"] = mode
    resp = await client.post(f"{MOCK_SERVERS}/__meta/fail", params=params, json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _requests(client: httpx.AsyncClient, ns: str) -> dict:
    resp = await client.get(f"{MOCK_SERVERS}/__meta/requests", params={"ns": ns})
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture
async def ns() -> AsyncIterator[str]:
    run_ns = f"e2e-live-{uuid.uuid4().hex[:8]}"
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        data = await _reset(client, run_ns)
        assert data["ns"] == run_ns
    try:
        yield run_ns
    finally:
        async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
            await client.delete(f"{MOCK_SERVERS}/__meta/ns", params={"ns": run_ns})


# ---------------------------------------------------------------------------
# Control plane
# ---------------------------------------------------------------------------


async def test_control_plane_health_routes_and_guards(ns: str) -> None:
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        health = await client.get(f"{MOCK_SERVERS}/__meta/health")
        assert health.status_code == 200
        hdata = health.json()
        assert hdata["status"] == "ok"
        assert hdata["mounts"] == 18

        routes = await client.get(f"{MOCK_SERVERS}/__meta/routes")
        assert routes.status_code == 200
        mounts = {r["mount"] for r in routes.json()["routes"] if r["mount"]}
        assert {
            "control",
            "jenkins",
            "jira-basic-pat",
            "jira-gateway",
            "jira-token-mint",
            "reportportal",
            "greenwave",
            "oidc",
            "github-oauth",
            "openshift",
            "git",
            "slack",
            "prow",
            "gcs",
            "datadog-series",
            "datadog-events",
            "github",
            "gitlab",
            "sidecar-fault",
        }.issubset(mounts)

        bad_ns = await client.post(
            f"{MOCK_SERVERS}/__meta/reset", params={"ns": "invalid"}
        )
        assert bad_ns.status_code == 400

        unknown = await client.get(
            f"{MOCK_SERVERS}/__meta/requests", params={"ns": "e2e-does-not-exist"}
        )
        assert unknown.status_code == 404

        # Control plane must be blocked on the browser-facing :18085 HTTP listener
        for method, path in (
            ("GET", "/__meta/health"),
            ("GET", "/__meta/emails"),
            ("POST", "/__meta/reset"),
        ):
            blocked = await client.request(
                method, f"{MOCK_SERVERS_OPENSHIFT}{path}", params={"ns": ns}
            )
            assert blocked.status_code == 403

        # Unscoped emails/reset must be rejected (400) so runs cannot leak/wipe peers
        assert (await client.get(f"{MOCK_SERVERS}/__meta/emails")).status_code == 400
        assert (await client.post(f"{MOCK_SERVERS}/__meta/reset")).status_code == 400


# ---------------------------------------------------------------------------
# 1. Jenkins (all 4 builds, artifacts, testReport 404 fallback, auth & faults)
# ---------------------------------------------------------------------------


async def test_jenkins_all_builds_and_faults(ns: str) -> None:
    base = f"{MOCK_SERVERS}/jenkins"
    auth = ("e2e", ns)
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        assert (
            await client.get(f"{base}/crumbIssuer/api/json", auth=auth)
        ).status_code == 200
        whoami = await client.get(f"{base}/whoAmI/api/json", auth=auth)
        assert whoami.status_code == 200
        whoami_body = whoami.json()
        assert whoami_body["authenticated"] is True
        assert whoami_body["anonymous"] is False
        assert (await client.get(f"{base}/me/api/json", auth=auth)).json()[
            "anonymous"
        ] is False

        # Failed build (#5): 3 failed, 2 passed + test-results.xml artifact
        failed = (
            await client.get(f"{base}/job/demo-app-e2e-failed/5/api/json", auth=auth)
        ).json()
        assert failed["result"] == "FAILURE"
        assert failed["testResult"]["failCount"] == 3
        assert failed["testResult"]["passCount"] == 2
        report = (
            await client.get(
                f"{base}/job/demo-app-e2e-failed/5/testReport/api/json", auth=auth
            )
        ).json()
        assert report["failCount"] == 3 and report["totalCount"] == 5
        art = await client.get(
            f"{base}/job/demo-app-e2e-failed/5/artifact/test-results.xml", auth=auth
        )
        assert (
            art.status_code == 200 and "test_create_storage_pool[fast-tier]" in art.text
        )

        # Passing build (#9): folder path, 5 passed
        passing = (
            await client.get(
                f"{base}/job/demo-team/job/demo-app-passing/9/api/json", auth=auth
            )
        ).json()
        assert passing["result"] == "SUCCESS"
        assert passing["testResult"]["failCount"] == 0
        assert passing["testResult"]["passCount"] == 5

        # Console-only build (#12): testReport 404, consoleText 200
        console_build = (
            await client.get(f"{base}/job/demo-app-console-only/12/api/json", auth=auth)
        ).json()
        assert "testResult" not in console_build
        tr404 = await client.get(
            f"{base}/job/demo-app-console-only/12/testReport/api/json", auth=auth
        )
        assert tr404.status_code == 404
        console = await client.get(
            f"{base}/job/demo-app-console-only/12/consoleText", auth=auth
        )
        assert console.status_code == 200 and "bootstrap stage failed" in console.text

        # Gating build (#11): UNSTABLE, 5 passed / 1 failed / 1 skipped, build-info & run-info
        gating = (
            await client.get(f"{base}/job/demo-app-gating/11/api/json", auth=auth)
        ).json()
        assert gating["result"] == "UNSTABLE"
        assert gating["testResult"]["failCount"] == 1
        assert gating["testResult"]["passCount"] == 5
        assert gating["testResult"]["skipCount"] == 1
        binfo = (
            await client.get(
                f"{base}/job/demo-app-gating/11/artifact/build-info.json", auth=auth
            )
        ).json()
        assert binfo["artifact"]["nvr"] == "demo-bundle-container-v1.2.0-11"
        rinfo = (
            await client.get(
                f"{base}/job/demo-app-gating/11/artifact/run-info.json", auth=auth
            )
        ).json()
        assert rinfo["bundleVersion"] == "v1.2.0-11"
        xunit = await client.get(
            f"{base}/job/demo-app-gating/11/artifact/tests/xunit_results.xml", auth=auth
        )
        assert (
            xunit.status_code == 200 and "test_egress_policy_convergence" in xunit.text
        )

        # Auth failure -> 401
        denied = await client.get(
            f"{base}/job/demo-app-e2e-failed/5/api/json", auth=("e2e", f"{ns}-denied")
        )
        assert denied.status_code == 401
        assert denied.headers.get("www-authenticate", "").startswith("Basic")

        # Forced 500 fault
        await _fail(client, ns, "/job/demo-app-e2e-failed/5/api/json", mode="500")
        faulted = await client.get(
            f"{base}/job/demo-app-e2e-failed/5/api/json", auth=auth
        )
        assert faulted.status_code == 500


# ---------------------------------------------------------------------------
# 2 & 3. Prow + GCS (host mount on storage.googleapis.com)
# ---------------------------------------------------------------------------


async def test_prow_and_gcs_mounts(ns: str) -> None:
    async with httpx.AsyncClient(
        verify=CA_CONTEXT, timeout=15.0, follow_redirects=False
    ) as client:
        jobs = await client.get(f"{MOCK_SERVERS}/prow/api/jobs", params={"ns": ns})
        assert jobs.status_code == 200
        jlist = jobs.json()
        assert isinstance(jlist, list) and jlist[0]["repo"] == "acme-org/demo-repo"

        # Path-scoped Prow URL and bucket-scoped GCS name carry ns without query params
        scoped_jobs = await client.get(f"{MOCK_SERVERS}/prow/{ns}/api/jobs")
        assert scoped_jobs.status_code == 200

        gcs = "https://storage.googleapis.com"
        scoped_listing = await client.get(
            f"{gcs}/storage/v1/b/{BUCKET}--{ns}/o",
            params={"prefix": f"{PROW_PREFIX}/artifacts/", "maxResults": 1},
        )
        assert scoped_listing.status_code == 200
        assert len(scoped_listing.json()["items"]) == 1

        req_log = await _requests(client, ns)
        routes_hit = {r["route"] for r in req_log["requests"]}
        assert "/prow/api/jobs" in routes_hit
        assert "/storage/v1/b/{bucket}/o" in routes_hit
        ptr = await client.get(
            f"{gcs}/{BUCKET}/pr-logs/directory/{PROW_JOB}/{PROW_BUILD}.txt",
            params={"ns": ns},
        )
        assert ptr.status_code == 200
        assert ptr.text.strip() == f"gs://{BUCKET}/{PROW_PREFIX}"

        # Namespaced bucket presubmit pointer must rewrite gs:// URI to the namespaced bucket
        scoped_ptr = await client.get(
            f"{gcs}/{BUCKET}--{ns}/pr-logs/directory/{PROW_JOB}/{PROW_BUILD}.txt",
        )
        assert scoped_ptr.status_code == 200
        assert scoped_ptr.text.strip() == f"gs://{BUCKET}--{ns}/{PROW_PREFIX}"
        scoped_finished = (
            await client.get(f"{gcs}/{BUCKET}--{ns}/{PROW_PREFIX}/finished.json")
        ).json()
        assert scoped_finished["result"] == "FAILURE"

        prowjob = (
            await client.get(f"{gcs}/{BUCKET}/{PROW_PREFIX}/prowjob.json")
        ).json()
        assert prowjob["spec"]["refs"]["org"] == "acme-org"
        assert prowjob["spec"]["refs"]["repo"] == "demo-repo"

        finished = (
            await client.get(f"{gcs}/{BUCKET}/{PROW_PREFIX}/finished.json")
        ).json()
        assert finished["result"] == "FAILURE"

        log = await client.get(f"{gcs}/{BUCKET}/{PROW_PREFIX}/build-log.txt")
        assert log.status_code == 200 and "InvalidVersion" in log.text

        listing = (
            await client.get(
                f"{gcs}/storage/v1/b/{BUCKET}/o",
                params={
                    "prefix": f"{PROW_PREFIX}/artifacts/",
                    "maxResults": 1,
                    "ns": ns,
                },
            )
        ).json()
        assert len(listing["items"]) == 1 and listing.get("nextPageToken") == "1"

        await _fail(client, ns, "/gcs/listing", mode="503")
        faulted = await client.get(
            f"{gcs}/storage/v1/b/{BUCKET}/o", params={"prefix": PROW_PREFIX, "ns": ns}
        )
        assert faulted.status_code == 503


# ---------------------------------------------------------------------------
# 4, 5, 6. Jira (Basic, PAT, OAuth token mint, Atlassian gateway, attachments)
# ---------------------------------------------------------------------------


async def test_jira_all_auth_modes_and_attachments(ns: str) -> None:
    base = f"{MOCK_SERVERS}/jira"
    basic_auth = ("e2e@example.invalid", ns)
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        # Anonymous tenant info
        tenant = (await client.get(f"{base}/_edge/tenant_info")).json()
        assert tenant["productType"] == "jira"

        # Basic auth: search v3, search v2, issue lookup, 404, myself, projects
        v3 = (
            await client.get(
                f"{base}/rest/api/3/search/jql",
                params={"jql": 'project = "DEMO" AND summary ~ "syncctl"'},
                auth=basic_auth,
            )
        ).json()
        assert [i["key"] for i in v3["issues"]] == ["DEMO-102"]

        v2 = (
            await client.get(
                f"{base}/rest/api/2/search",
                params={"jql": 'key = "DEMO-101"'},
                auth=basic_auth,
            )
        ).json()
        assert v2["total"] == 1 and v2["issues"][0]["key"] == "DEMO-101"

        assert (
            await client.get(f"{base}/rest/api/3/issue/DEMO-0000", auth=basic_auth)
        ).status_code == 404
        assert (await client.get(f"{base}/rest/api/3/myself", auth=basic_auth)).json()[
            "active"
        ]
        projects = (
            await client.get(f"{base}/rest/api/3/project", auth=basic_auth)
        ).json()
        assert projects == [{"key": "DEMO", "name": "Demo Project"}]

        # Project security levels (v3 Basic, v2 PAT, and Atlassian gateway)
        sec_v3 = await client.get(
            f"{base}/rest/api/3/project/DEMO/securitylevel", auth=basic_auth
        )
        assert sec_v3.status_code == 200
        levels = sec_v3.json()["levels"]
        assert [lv["name"] for lv in levels] == ["Internal", "Confidential"]
        assert levels[0]["id"] == "10000" and levels[1]["id"] == "10001"

        sec_v2 = await client.get(
            f"{base}/rest/api/2/project/DEMO/securitylevel",
            headers={"Authorization": f"Bearer {ns}"},
        )
        assert sec_v2.status_code == 200 and len(sec_v2.json()["levels"]) == 2

        # PAT Bearer auth
        pat_issue = await client.get(
            f"{base}/rest/api/2/issue/DEMO-103",
            headers={"Authorization": f"Bearer {ns}"},
        )
        assert (
            pat_issue.status_code == 200
            and pat_issue.json()["fields"]["status"]["name"] == "Closed"
        )

        # OAuth token mint on auth.atlassian.com + gateway on api.atlassian.com
        await _fail(client, ns, "/oauth/token", body={"status": 503, "remaining": 1})
        mint_fail = await client.post(
            "https://auth.atlassian.com/oauth/token",
            json={
                "grant_type": "client_credentials",
                "client_id": "demo-client",
                "client_secret": f"ATOA-{ns}",
            },
        )
        assert mint_fail.status_code == 503

        minted = await client.post(
            "https://auth.atlassian.com/oauth/token",
            json={
                "grant_type": "client_credentials",
                "client_id": "demo-client",
                "client_secret": f"ATOA-{ns}",
            },
        )
        assert minted.status_code == 200
        access_token = minted.json()["access_token"]
        assert access_token == ns

        gw = await client.get(
            "https://api.atlassian.com/ex/jira/e2e-cloud/rest/api/3/issue/DEMO-102",
            headers={"Authorization": f"Bearer ATST-{access_token}"},
        )
        assert gw.status_code == 200 and gw.json()["key"] == "DEMO-102"

        gw_sec = await client.get(
            "https://api.atlassian.com/ex/jira/e2e-cloud/rest/api/3/project/DEMO/securitylevel",
            headers={"Authorization": f"Bearer ATST-{access_token}"},
        )
        assert gw_sec.status_code == 200 and len(gw_sec.json()["levels"]) == 2

        # Issue creation + wire credential fingerprint check
        created = await client.post(
            f"{base}/rest/api/2/issue",
            auth=basic_auth,
            json={
                "fields": {
                    "project": {"key": "DEMO"},
                    "summary": "Storage pool version failure",
                    "description": "Pre-release cluster version parsing failure.",
                    "issuetype": {"name": "Bug"},
                }
            },
        )
        assert created.status_code == 201
        assert created.json()["key"] == "DEMO-9001"

        # Attachment upload: requires X-Atlassian-Token: no-check
        content = b"sample log attachment bytes\n"
        no_xsrf = await client.post(
            f"{base}/rest/api/3/issue/DEMO-101/attachments",
            auth=basic_auth,
            files={"file": ("failure.log", content, "text/plain")},
        )
        assert no_xsrf.status_code == 403

        attached = await client.post(
            f"{base}/rest/api/3/issue/DEMO-101/attachments",
            auth=basic_auth,
            headers={"X-Atlassian-Token": "no-check"},
            files={"file": ("failure.log", content, "text/plain")},
        )
        assert attached.status_code == 200
        att_list = attached.json()
        assert att_list[0]["filename"] == "failure.log"
        assert att_list[0]["size"] == len(content)

        # Verify credential fingerprinting & sha256 attachment ledger
        req_log = await _requests(client, ns)
        raw_basic = base64.b64encode(f"e2e@example.invalid:{ns}".encode()).decode()
        expected_fp = (
            "sha256:" + hashlib.sha256(f"Basic {raw_basic}".encode()).hexdigest()[:12]
        )
        assert any(
            r["route"] == "/jira/rest/api/2/issue"
            and r.get("credentials", {}).get("authorization") == expected_fp
            for r in req_log["requests"]
        )
        assert any(
            r.get("files")
            and r["files"][0]["sha256"] == hashlib.sha256(content).hexdigest()
            for r in req_log["requests"]
        )


# ---------------------------------------------------------------------------
# 7. Report Portal
# ---------------------------------------------------------------------------


async def test_reportportal_mount(ns: str) -> None:
    base = f"{MOCK_SERVERS}/reportportal/api/v1/DEMO"
    headers = {"Authorization": f"Bearer {ns}"}
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        project = await client.get(
            f"{MOCK_SERVERS}/reportportal/api/v1/project/DEMO", headers=headers
        )
        assert project.status_code == 200
        assert project.json()["projectName"] == "DEMO"

        settings = (await client.get(f"{base}/settings", headers=headers)).json()
        assert "PRODUCT_BUG" in settings["subTypes"]

        launches = (
            await client.get(
                f"{base}/launch",
                params={"filter.cnt.description": "demo-app-e2e-failed/5/"},
                headers=headers,
            )
        ).json()
        assert len(launches["content"]) == 1 and launches["content"][0]["id"] == 41

        items = (
            await client.get(
                f"{base}/item",
                params={
                    "filter.eq.launchId": 41,
                    "filter.eq.status": "FAILED",
                    "filter.eq.type": "STEP",
                },
                headers=headers,
            )
        ).json()
        assert len(items["content"]) == 3
        assert all(item["type"] == "STEP" for item in items["content"])

        suite_items = (
            await client.get(
                f"{base}/item",
                params={"filter.eq.launchId": 41, "filter.eq.type": "SUITE"},
                headers=headers,
            )
        ).json()
        assert suite_items["content"] == []

        updated = await client.put(
            f"{base}/item",
            headers=headers,
            json={"issues": [{"testItemId": 3001, "issue": {"issueType": "pb001"}}]},
        )
        assert updated.status_code == 200

        denied = await client.get(
            f"{base}/settings", headers={"Authorization": f"Bearer {ns}-denied"}
        )
        assert denied.status_code == 401

        await _fail(client, ns, "/rp/item-batch", mode="500")
        broken = await client.put(
            f"{base}/item",
            headers=headers,
            json={"issues": [{"testItemId": 3001, "issue": {"issueType": "pb001"}}]},
        )
        assert broken.status_code == 500


# ---------------------------------------------------------------------------
# 8 & 9. Datadog (series + events host mounts)
# ---------------------------------------------------------------------------


async def test_datadog_series_and_events(ns: str) -> None:
    headers = {"DD-API-KEY": ns, "DD-APPLICATION-KEY": ns}
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        val = await client.get(
            "https://api.datadoghq.eu/api/v1/validate", headers=headers
        )
        assert val.status_code == 200 and val.json() == {"valid": True}

        sresp = await client.post(
            "https://api.datadoghq.eu/api/v2/series",
            headers=headers,
            json={
                "series": [{"metric": "demo.e2e.failures", "points": [{"value": 3}]}]
            },
        )
        assert sresp.status_code == 202

        eresp = await client.post(
            "https://event-management-intake.datadoghq.eu/api/v2/events",
            headers=headers,
            json={"data": {"type": "event", "attributes": {"title": "demo failure"}}},
        )
        assert eresp.status_code == 202

        log = await _requests(client, ns)
        routes = [p["route"] for p in log["payloads"]]
        assert "/api/v2/series" in routes and "/api/v2/events" in routes

        denied = await client.get(
            "https://api.datadoghq.eu/api/v1/validate",
            headers={"DD-API-KEY": f"{ns}-denied"},
        )
        assert denied.status_code == 403

        await _fail(client, ns, "/dd/events", mode="429")
        limited = await client.post(
            "https://event-management-intake.datadoghq.eu/api/v2/events",
            headers=headers,
            json={"data": {"type": "event"}},
        )
        assert limited.status_code == 429


# ---------------------------------------------------------------------------
# 10. GitHub (opt-in host mount)
# ---------------------------------------------------------------------------


@github_only
async def test_github_opt_in_mount(ns: str) -> None:
    headers = {"Authorization": f"Bearer {ns}"}
    async with httpx.AsyncClient(
        verify=CA_CONTEXT, timeout=15.0, follow_redirects=False
    ) as client:
        user = await client.get("https://api.github.com/user", headers=headers)
        assert user.status_code == 200 and user.json()["login"] == f"e2e-{ns}"

        emails = await client.get("https://api.github.com/user/emails", headers=headers)
        assert emails.status_code == 200
        email_rows = emails.json()
        assert isinstance(email_rows, list)
        assert any(
            row["email"] == "alice@example.test" and row["primary"] and row["verified"]
            for row in email_rows
        )

        # GitHub OAuth SSO flow via /github-oauth -> api.github.com /user & /user/emails
        gh_redirect = "http://localhost:18700/api/auth/sso/github/callback"
        gh_auth = await client.get(
            f"{MOCK_SERVERS_GH_OAUTH}/login/oauth/authorize",
            params={
                "client_id": "gh-e2e-client",
                "redirect_uri": gh_redirect,
                "state": "gh-state-1",
                "user": "alice",
            },
        )
        assert gh_auth.status_code == 302
        gh_qs = parse_qs(urlparse(gh_auth.headers["location"]).query)
        assert gh_qs["state"] == ["gh-state-1"]
        gh_tok = await client.post(
            f"{MOCK_SERVERS_GH_OAUTH}/login/oauth/access_token",
            data={
                "client_id": "gh-e2e-client",
                "client_secret": ns,
                "code": gh_qs["code"][0],
                "redirect_uri": gh_redirect,
            },
            headers={"Accept": "application/json"},
        )
        assert gh_tok.status_code == 200, gh_tok.text
        oauth_headers = {"Authorization": f"Bearer {gh_tok.json()['access_token']}"}
        oauth_user = await client.get(
            "https://api.github.com/user", headers=oauth_headers
        )
        assert oauth_user.status_code == 200 and oauth_user.json()["login"] == "alice"
        oauth_emails = await client.get(
            "https://api.github.com/user/emails", headers=oauth_headers
        )
        assert oauth_emails.status_code == 200
        assert oauth_emails.json()[0] == {
            "email": "alice@example.test",
            "primary": True,
            "verified": True,
        }

        # Search issues with X-RateLimit-* headers + exhaustion fault
        search = await client.get(
            "https://api.github.com/search/issues",
            params={"q": "storage"},
            headers=headers,
        )
        assert search.status_code == 200 and search.json()["items"][0]["number"] == 12
        assert search.headers.get("x-ratelimit-limit") == "30"
        assert search.headers.get("x-ratelimit-remaining") == "29"
        assert int(search.headers["x-ratelimit-reset"]) > 0

        await _fail(
            client, ns, "/github/search-ratelimit", body={"status": 200, "remaining": 1}
        )
        exhausted = await client.get(
            "https://api.github.com/search/issues",
            params={"q": "storage"},
            headers=headers,
        )
        assert exhausted.status_code == 200
        assert exhausted.headers.get("x-ratelimit-remaining") == "0"

        # Pull request JSON vs unified diff (Accept: application/vnd.github.v3.diff)
        pr_json = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo/pulls/42", headers=headers
        )
        assert pr_json.status_code == 200 and pr_json.json()["number"] == 42

        pr_diff = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo/pulls/42",
            headers={**headers, "Accept": "application/vnd.github.v3.diff"},
        )
        assert pr_diff.status_code == 200
        assert pr_diff.text.startswith("diff --git ")

        created = await client.post(
            "https://api.github.com/repos/acme-org/demo-repo/issues",
            headers=headers,
            json={"title": "e2e demo issue", "body": "created by live test"},
        )
        assert created.status_code == 201 and created.json()["number"] >= 9001

        prompt = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo/contents/.rootcoz/ROOTCOZ_ISSUE_PROMPT.md",
            headers=headers,
        )
        assert prompt.status_code == 200 and "Issue prompt" in prompt.text

        # .rootcoz/ROOTCOZ_PR_PROMPT.md raw + base64 JSON fetch
        pr_prompt_raw = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo/contents/.rootcoz/ROOTCOZ_PR_PROMPT.md",
            headers={**headers, "Accept": "application/vnd.github.v3.raw"},
        )
        assert pr_prompt_raw.status_code == 200 and "PR prompt" in pr_prompt_raw.text

        pr_prompt_json = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo/contents/.rootcoz/ROOTCOZ_PR_PROMPT.md",
            headers={**headers, "Accept": "application/vnd.github+json"},
        )
        assert pr_prompt_json.status_code == 200
        pj = pr_prompt_json.json()
        assert pj["type"] == "file" and pj["encoding"] == "base64"
        assert "PR prompt" in base64.b64decode(pj["content"]).decode("utf-8")

        # Direct GitHub PR flow (acme-org/demo-repo, push=true)
        repo_meta = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo", headers=headers
        )
        assert repo_meta.status_code == 200
        assert repo_meta.json()["default_branch"] == "main"
        assert repo_meta.json()["permissions"]["push"] is True

        ref_resp = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo/git/ref/heads/main",
            headers=headers,
        )
        assert ref_resp.status_code == 200
        base_sha = ref_resp.json()["object"]["sha"]

        app_file = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo/contents/app.py",
            params={"ref": base_sha},
            headers={**headers, "Accept": "application/vnd.github+json"},
        )
        assert app_file.status_code == 200
        assert "get_cluster_version" in base64.b64decode(
            app_file.json()["content"]
        ).decode("utf-8")

        open_prs = await client.get(
            "https://api.github.com/repos/acme-org/demo-repo/pulls",
            params={"state": "open", "per_page": 10},
            headers=headers,
        )
        assert open_prs.status_code == 200 and len(open_prs.json()) >= 1

        base_commit = await client.get(
            f"https://api.github.com/repos/acme-org/demo-repo/git/commits/{base_sha}",
            headers=headers,
        )
        assert base_commit.status_code == 200
        base_tree_sha = base_commit.json()["tree"]["sha"]

        tree_get = await client.get(
            f"https://api.github.com/repos/acme-org/demo-repo/git/trees/{base_sha}",
            params={"recursive": "1"},
            headers=headers,
        )
        assert tree_get.status_code == 200
        assert any(e["path"] == "app.py" for e in tree_get.json()["tree"])

        tree_resp = await client.post(
            "https://api.github.com/repos/acme-org/demo-repo/git/trees",
            headers=headers,
            json={
                "base_tree": base_tree_sha,
                "tree": [
                    {
                        "path": "app.py",
                        "mode": "100644",
                        "type": "blob",
                        "content": "def get_cluster_version(raw: str) -> str:\n    return raw.strip()\n",
                    }
                ],
            },
        )
        assert tree_resp.status_code == 201
        commit_resp = await client.post(
            "https://api.github.com/repos/acme-org/demo-repo/git/commits",
            headers=headers,
            json={
                "message": "fix: strip version string",
                "tree": tree_resp.json()["sha"],
                "parents": [base_sha],
            },
        )
        assert commit_resp.status_code == 201
        commit_sha = commit_resp.json()["sha"]

        ref_create = await client.post(
            "https://api.github.com/repos/acme-org/demo-repo/git/refs",
            headers=headers,
            json={"ref": "refs/heads/fix/direct-pr", "sha": commit_sha},
        )
        assert ref_create.status_code == 201
        dup_ref = await client.post(
            "https://api.github.com/repos/acme-org/demo-repo/git/refs",
            headers=headers,
            json={"ref": "refs/heads/fix/direct-pr", "sha": commit_sha},
        )
        assert dup_ref.status_code == 422

        direct_pr = await client.post(
            "https://api.github.com/repos/acme-org/demo-repo/pulls",
            headers=headers,
            json={
                "title": "Fix cluster version parsing",
                "body": "Direct branch PR body",
                "base": "main",
                "head": "fix/direct-pr",
                "draft": True,
            },
        )
        assert direct_pr.status_code == 201
        dpr = direct_pr.json()
        assert dpr["draft"] is True and dpr["number"] >= 101
        assert "/pull/" in dpr["html_url"]

        # Fork GitHub PR flow (acme-org/readonly-repo, push=false)
        ro_meta = await client.get(
            "https://api.github.com/repos/acme-org/readonly-repo", headers=headers
        )
        assert ro_meta.status_code == 200
        assert ro_meta.json()["permissions"]["push"] is False

        fork_owner = f"e2e-{ns}"
        assert (
            await client.get(
                f"https://api.github.com/repos/{fork_owner}/readonly-repo",
                headers=headers,
            )
        ).status_code == 404

        fork_created = await client.post(
            "https://api.github.com/repos/acme-org/readonly-repo/forks",
            headers=headers,
        )
        assert fork_created.status_code == 201
        assert fork_created.json()["full_name"] == f"{fork_owner}/readonly-repo"
        assert fork_created.json()["parent"]["full_name"] == "acme-org/readonly-repo"

        merged_up = await client.post(
            f"https://api.github.com/repos/{fork_owner}/readonly-repo/merge-upstream",
            headers=headers,
            json={"branch": "main"},
        )
        assert merged_up.status_code == 200

        fork_ref = await client.get(
            f"https://api.github.com/repos/{fork_owner}/readonly-repo/git/ref/heads/main",
            headers=headers,
        )
        assert fork_ref.status_code == 200
        fork_sha = fork_ref.json()["object"]["sha"]
        fork_base_commit = await client.get(
            f"https://api.github.com/repos/{fork_owner}/readonly-repo/git/commits/{fork_sha}",
            headers=headers,
        )
        assert fork_base_commit.status_code == 200
        fork_tree = await client.post(
            f"https://api.github.com/repos/{fork_owner}/readonly-repo/git/trees",
            headers=headers,
            json={
                "base_tree": fork_base_commit.json()["tree"]["sha"],
                "tree": [
                    {
                        "path": "app.py",
                        "mode": "100644",
                        "type": "blob",
                        "content": "def get_cluster_version(raw: str) -> str:\n    return raw.split('-', 1)[0]\n",
                    }
                ],
            },
        )
        assert fork_tree.status_code == 201
        fork_commit = await client.post(
            f"https://api.github.com/repos/{fork_owner}/readonly-repo/git/commits",
            headers=headers,
            json={
                "message": "fix: fork version fix",
                "tree": fork_tree.json()["sha"],
                "parents": [fork_sha],
            },
        )
        assert fork_commit.status_code == 201
        fork_ref_post = await client.post(
            f"https://api.github.com/repos/{fork_owner}/readonly-repo/git/refs",
            headers=headers,
            json={"ref": "refs/heads/fix/fork-pr", "sha": fork_commit.json()["sha"]},
        )
        assert fork_ref_post.status_code == 201
        fork_pr = await client.post(
            "https://api.github.com/repos/acme-org/readonly-repo/pulls",
            headers=headers,
            json={
                "title": "Fix via fork",
                "body": "Fork PR body",
                "base": "main",
                "head": f"{fork_owner}:fix/fork-pr",
                "draft": False,
            },
        )
        assert fork_pr.status_code == 201
        assert fork_pr.json()["draft"] is False
        assert "acme-org/readonly-repo/pull/" in fork_pr.json()["html_url"]

        # Releases for both acme-org/demo-repo and myk-org/rootcoz (including anonymous)
        rootcoz_releases = await client.get(
            "https://api.github.com/repos/myk-org/rootcoz/releases"
        )
        assert rootcoz_releases.status_code == 200
        assert rootcoz_releases.json()[0]["tag_name"] == "v0.1.0-e2e"

        latest_rel = await client.get(
            "https://api.github.com/repos/myk-org/rootcoz/releases/latest",
            headers=headers,
        )
        assert latest_rel.status_code == 200
        assert latest_rel.json()["tag_name"] == "v0.1.0-e2e"

        other_repo = await client.get(
            "https://api.github.com/repos/other-org/unknown/releases", headers=headers
        )
        assert other_repo.status_code == 404

        denied = await client.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {ns}-denied"},
        )
        assert denied.status_code == 403


# ---------------------------------------------------------------------------
# 11. Sidecar fault mount
# ---------------------------------------------------------------------------


async def test_sidecar_fault_mount(ns: str) -> None:
    base = f"{MOCK_SERVERS}/sidecar-fault/{ns}"
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        assert (await client.get(f"{base}/health")).json() == {
            "status": "ok",
            "sessions": 0,
        }

        providers = {
            p["provider"]
            for p in (await client.get(f"{base}/providers")).json()["providers"]
        }
        assert providers == {"anthropic", "google", "openai"}

        # Keyless and unknown-provider model discovery must be rejected (400),
        # and valid requests return source
        keyless = await client.post(
            f"{base}/models/for-api-key", json={"provider": "anthropic"}
        )
        assert keyless.status_code == 400
        unknown_key_models = await client.post(
            f"{base}/models/for-api-key",
            json={
                "provider": "unknown-provider",
                "api_key": "e2e-test-key",  # pragma: allowlist secret
            },
        )
        assert unknown_key_models.status_code == 400
        key_models = await client.post(
            f"{base}/models/for-api-key",
            json={
                "provider": "anthropic",
                "api_key": "e2e-test-key",  # pragma: allowlist secret
            },
        )
        assert key_models.status_code == 200
        assert all(
            m["provider"] == "anthropic" and m["source"] == "listing"
            for m in key_models.json()["models"]
        )

        # Empty session request must be rejected (400); valid request returns 201
        empty_sess = await client.post(f"{base}/sessions", json={})
        assert empty_sess.status_code == 400

        sess_resp = await client.post(
            f"{base}/sessions",
            json={
                "provider": "anthropic",
                "model": "claude-sonnet-4-5",
                "system_prompt": "You are an E2E test assistant.",
            },
        )
        assert sess_resp.status_code == 201
        sid = sess_resp.json()["session_id"]
        assert (await client.get(f"{base}/health")).json() == {
            "status": "ok",
            "sessions": 1,
        }
        # GET /sessions/{id} is not part of pi-sidecar's API
        assert (await client.get(f"{base}/sessions/{sid}")).status_code in (404, 405)

        # SSE streaming: GET /events receives session, turn_start, text_delta, turn_end during POST /prompt
        received: list[dict] = []
        session_ready = asyncio.Event()

        async def consume_sse() -> None:
            async with client.stream("GET", f"{base}/sessions/{sid}/events") as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    frame = json.loads(line.removeprefix("data: "))
                    received.append(frame)
                    if frame.get("type") == "session":
                        session_ready.set()
                    elif frame.get("type") == "turn_end":
                        break

        sse_task = asyncio.create_task(consume_sse())
        await asyncio.wait_for(session_ready.wait(), timeout=5.0)
        prompt_resp = await client.post(
            f"{base}/sessions/{sid}/prompt", json={"message": "hello"}
        )
        assert prompt_resp.status_code == 200
        prompt_data = prompt_resp.json()
        assert prompt_data == {"text": "OK", "usage": {}, "stop_reason": "stop"}
        assert "turnId" not in prompt_data
        assert "aborted" not in prompt_data
        await asyncio.wait_for(sse_task, timeout=5.0)

        types = [f["type"] for f in received]
        assert types[0] == "session"
        assert "turn_start" in types
        assert "text_delta" in types
        assert types[-1] == "turn_end"
        turn_frames = [f for f in received if f["type"] != "session"]
        assert turn_frames[0]["turnId"] == 1
        assert all(f["turnId"] == 1 for f in turn_frames)
        deltas = "".join(f["delta"] for f in turn_frames if f["type"] == "text_delta")
        assert deltas == "OK"
        assert turn_frames[-1]["text"] == "OK"
        assert turn_frames[-1]["aborted"] is False

        # Sidecar admin & lifecycle endpoints
        refreshed = await client.post(f"{base}/models/refresh")
        assert refreshed.status_code == 200
        assert len(refreshed.json()["models"]) >= 3

        pstatus = await client.get(f"{base}/models/anthropic/status")
        assert pstatus.status_code == 200
        ps = pstatus.json()
        assert ps["provider"] == "anthropic"
        assert ps["supportsSessionApiKey"] is True
        assert ps["authStatus"]["configured"] is True
        assert ps["authCheck"] is None or (
            isinstance(ps["authCheck"], dict)
            and set(ps["authCheck"].keys()) <= {"type", "source"}
            and isinstance(ps["authCheck"].get("type"), str)
        )

        unknown_provider = await client.get(f"{base}/models/unknown-provider/status")
        assert unknown_provider.status_code == 404

        rec0 = await client.get(f"{base}/transcripts/recording")
        assert rec0.status_code == 200 and rec0.json()["enabled"] is False
        rec1 = await client.post(
            f"{base}/transcripts/recording", json={"enabled": True}
        )
        assert rec1.status_code == 200 and rec1.json() == {
            "enabled": True,
            "source": "override",
        }
        rec2 = await client.get(f"{base}/transcripts/recording")
        assert rec2.status_code == 200 and rec2.json()["enabled"] is True
        rec_reset = await client.post(f"{base}/transcripts/recording/reset")
        assert rec_reset.status_code == 200 and rec_reset.json() == {
            "enabled": False,
            "source": "env",
        }

        # Idle abort must be a no-op and MUST NOT cancel the next prompt
        idle_abort = await client.post(f"{base}/sessions/{sid}/abort")
        assert idle_abort.status_code == 200
        assert idle_abort.json() == {"aborted": True, "session_id": sid}

        after_idle_events: list[dict] = []
        after_idle_ready = asyncio.Event()

        async def consume_after_idle_sse() -> None:
            async with client.stream("GET", f"{base}/sessions/{sid}/events") as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    frame = json.loads(line.removeprefix("data: "))
                    after_idle_events.append(frame)
                    if frame.get("type") == "session":
                        after_idle_ready.set()
                    elif frame.get("type") == "turn_end":
                        break

        after_idle_sse_task = asyncio.create_task(consume_after_idle_sse())
        await asyncio.wait_for(after_idle_ready.wait(), timeout=5.0)
        after_idle_prompt = await client.post(
            f"{base}/sessions/{sid}/prompt", json={"message": "after-idle-abort"}
        )
        assert after_idle_prompt.status_code == 200
        assert after_idle_prompt.json() == {
            "text": "OK",
            "usage": {},
            "stop_reason": "stop",
        }
        await asyncio.wait_for(after_idle_sse_task, timeout=2.0)
        assert after_idle_events[-1] == {
            "type": "turn_end",
            "turnId": 2,
            "text": "OK",
            "aborted": False,
        }

        # Live in-flight abort waits for turn_start on SSE, then ends the turn with
        # stop_reason=None on HTTP (no turnId/aborted fields) and aborted=True on SSE
        await _fail(
            client,
            ns,
            "prompt",
            body={"status": 200, "delay_seconds": 5.0, "remaining": 1},
        )
        abort_events: list[dict] = []
        abort_ready = asyncio.Event()
        abort_turn_started = asyncio.Event()

        async def consume_abort_sse() -> None:
            async with client.stream("GET", f"{base}/sessions/{sid}/events") as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    frame = json.loads(line.removeprefix("data: "))
                    abort_events.append(frame)
                    if frame.get("type") == "session":
                        abort_ready.set()
                    elif frame.get("type") == "turn_start":
                        abort_turn_started.set()
                    elif frame.get("type") == "turn_end":
                        break

        abort_sse_task = asyncio.create_task(consume_abort_sse())
        await asyncio.wait_for(abort_ready.wait(), timeout=5.0)
        prompt_task = asyncio.create_task(
            client.post(f"{base}/sessions/{sid}/prompt", json={"message": "cancel-me"})
        )
        await asyncio.wait_for(abort_turn_started.wait(), timeout=2.0)

        # While a turn is in flight: malformed/empty prompts fail validation
        # with 400 (matching pi-sidecar's parse-before-store order), and a valid
        # overlapping prompt fails with 409; none may open a turn or clobber
        # the active turn's abort token
        overlap_bad = await client.post(
            f"{base}/sessions/{sid}/prompt",
            content=b"{not-json",
            headers={"content-type": "application/json"},
        )
        assert overlap_bad.status_code == 400
        assert "json" in overlap_bad.json().get("error", "").lower()
        overlap_empty = await client.post(f"{base}/sessions/{sid}/prompt", json={})
        assert overlap_empty.status_code == 400
        assert "message" in overlap_empty.json().get("error", "").lower()
        overlap = await client.post(
            f"{base}/sessions/{sid}/prompt", json={"message": "overlapping"}
        )
        assert overlap.status_code == 409
        assert "busy" in overlap.json().get("error", "").lower()

        aborted = await client.post(f"{base}/sessions/{sid}/abort")
        assert aborted.status_code == 200
        assert aborted.json() == {"aborted": True, "session_id": sid}

        aborted_prompt = await asyncio.wait_for(prompt_task, timeout=2.0)
        assert aborted_prompt.status_code == 200
        aborted_data = aborted_prompt.json()
        assert aborted_data == {"text": "", "usage": {}, "stop_reason": None}
        assert "aborted" not in aborted_data
        assert "turnId" not in aborted_data
        await asyncio.wait_for(abort_sse_task, timeout=2.0)
        assert [e for e in abort_events if e.get("type") == "turn_start"] == [
            {"type": "turn_start", "turnId": 3}
        ]
        assert abort_events[-1] == {
            "type": "turn_end",
            "turnId": 3,
            "text": "",
            "aborted": True,
        }

        # Abort racing with a delayed injected fault must not poison the next prompt
        before_prompts = sum(
            1
            for r in (await _requests(client, ns))["requests"]
            if r["route"] == "sidecar:prompt"
        )
        await _fail(
            client,
            ns,
            "prompt",
            body={
                "status": 503,
                "detail": "delayed fault",
                "delay_seconds": 5.0,
                "remaining": 1,
            },
        )
        fault_prompt_task = asyncio.create_task(
            client.post(f"{base}/sessions/{sid}/prompt", json={"message": "fault-race"})
        )
        for _ in range(100):
            prompt_count = sum(
                1
                for r in (await _requests(client, ns))["requests"]
                if r["route"] == "sidecar:prompt"
            )
            if prompt_count > before_prompts:
                break
            await asyncio.sleep(0.02)
        await client.post(f"{base}/sessions/{sid}/abort")
        fault_raced = await asyncio.wait_for(fault_prompt_task, timeout=2.0)
        assert fault_raced.status_code == 503 and fault_raced.text == "delayed fault"

        post_race = await client.post(
            f"{base}/sessions/{sid}/prompt", json={"message": "after-fault-race"}
        )
        assert post_race.status_code == 200
        assert post_race.json() == {"text": "OK", "usage": {}, "stop_reason": "stop"}

        # Fault injection on /sidecar/events and /sidecar/health
        await _fail(client, ns, "/sidecar/events", body={"status": 503, "remaining": 1})
        ev_fault = await client.get(f"{base}/sessions/{sid}/events")
        assert ev_fault.status_code == 503

        await _fail(client, ns, "/sidecar/health", body={"status": 503, "remaining": 1})
        health_fault = await client.get(f"{base}/health")
        assert health_fault.status_code == 503
        assert (await client.get(f"{base}/health")).status_code == 200

        # Ordered sequence responses
        await _fail(client, ns, "prompt", body={"sequence": ["turn-1", "turn-2"]})
        assert (
            await client.post(
                f"{base}/sessions/{sid}/prompt", json={"message": "seq-1"}
            )
        ).text == "turn-1"
        assert (
            await client.post(
                f"{base}/sessions/{sid}/prompt", json={"message": "seq-2"}
            )
        ).text == "turn-2"

        # One-shot forced HTTP status + custom detail must clear after remaining=1
        await _fail(
            client,
            ns,
            "prompt",
            body={"status": 503, "detail": "upstream overloaded", "remaining": 1},
        )
        faulted = await client.post(
            f"{base}/sessions/{sid}/prompt", json={"message": "will-503"}
        )
        assert faulted.status_code == 503 and faulted.text == "upstream overloaded"
        recovered_events: list[dict] = []
        recovered_ready = asyncio.Event()

        async def consume_recovered_sse() -> None:
            async with client.stream("GET", f"{base}/sessions/{sid}/events") as resp:
                assert resp.status_code == 200
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    frame = json.loads(line.removeprefix("data: "))
                    recovered_events.append(frame)
                    if frame.get("type") == "session":
                        recovered_ready.set()
                    elif frame.get("type") == "turn_end":
                        break

        recovered_sse_task = asyncio.create_task(consume_recovered_sse())
        await asyncio.wait_for(recovered_ready.wait(), timeout=5.0)
        recovered = await client.post(
            f"{base}/sessions/{sid}/prompt", json={"message": "retry"}
        )
        assert recovered.status_code == 200
        recovered_data = recovered.json()
        assert recovered_data == {"text": "OK", "usage": {}, "stop_reason": "stop"}
        assert "turnId" not in recovered_data
        assert "aborted" not in recovered_data
        await asyncio.wait_for(recovered_sse_task, timeout=2.0)
        assert recovered_events[-1] == {
            "type": "turn_end",
            "turnId": 5,
            "text": "OK",
            "aborted": False,
        }

        # DELETE /sessions/{id} is idempotent with existed=True then existed=False
        first_del = await client.delete(f"{base}/sessions/{sid}")
        assert first_del.status_code == 200
        assert first_del.json() == {"deleted": True, "existed": True}
        repeat_del = await client.delete(f"{base}/sessions/{sid}")
        assert repeat_del.status_code == 200
        assert repeat_del.json() == {"deleted": True, "existed": False}
        assert (await client.get(f"{base}/health")).json() == {
            "status": "ok",
            "sessions": 0,
        }

        # Deleted session must return 404 across live-session endpoints
        assert (await client.get(f"{base}/sessions/{sid}/events")).status_code == 404
        assert (
            await client.post(
                f"{base}/sessions/{sid}/prompt", json={"message": "after-delete"}
            )
        ).status_code == 404
        assert (await client.post(f"{base}/sessions/{sid}/abort")).status_code == 404


# ---------------------------------------------------------------------------
# 12. Greenwave / WaiverDB (about, config, waivers CRUD, OIDC/SSO, 401, 502)
# ---------------------------------------------------------------------------


async def test_greenwave_waiverdb_and_oidc(ns: str) -> None:
    gw = f"{MOCK_SERVERS}/greenwave"
    waiver_body = {
        "subject_type": "product-build",
        "subject_identifier": "demo-bundle-container-v1.2.0-11",
        "testcase": "demo-qe.product-build.tier-2.demo-app-gating",
        "waived": True,
        "product_version": "demo-bundle-container-v1.2.0",
        "comment": "Approved transient gating environment flake.",
    }
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        about = await client.get(f"{gw}/api/v1.0/about")
        assert about.status_code == 200
        assert about.json() == {"version": "1.4.0", "auth_method": "Kerberos"}

        cfg = await client.get(f"{gw}/api/v1.0/config")
        assert cfg.status_code == 200 and cfg.json()["superusers"] == ["ci-bot"]

        probe = await client.get(
            f"{gw}/api/v1.0/waivers/?limit=1",
            headers={"Authorization": f"Bearer {ns}"},
        )
        assert probe.status_code == 200
        pdata = probe.json()
        assert len(pdata["data"]) == 1
        assert pdata["data"][0]["username"] == "ci-automation"
        assert {"data", "prev", "next", "first", "last"} == set(pdata)

        # Bearer create + readback by id + filter query
        created = await client.post(
            f"{gw}/api/v1.0/waivers/",
            headers={"Authorization": f"Bearer {ns}"},
            json=waiver_body,
        )
        assert created.status_code == 201
        w = created.json()
        assert w["id"] == 314001
        assert w["username"] == "ci-automation"
        assert w["subject"] == {
            "type": "product-build",
            "item": "demo-bundle-container-v1.2.0-11",
        }

        by_id = await client.get(
            f"{gw}/api/v1.0/waivers/{w['id']}",
            headers={"Authorization": f"Bearer {ns}"},
        )
        assert by_id.status_code == 200 and by_id.json()["id"] == w["id"]

        filtered = await client.get(
            f"{gw}/api/v1.0/waivers/",
            params={"subject_identifier": "demo-bundle-container-v1.2.0-11"},
            headers={"Authorization": f"Bearer {ns}"},
        )
        assert (
            filtered.status_code == 200 and filtered.json()["data"][0]["id"] == w["id"]
        )

        # Basic auth create
        basic = await client.post(
            f"{gw}/api/v1.0/waivers/", auth=("e2e", ns), json=waiver_body
        )
        assert basic.status_code == 201 and basic.json()["id"] == w["id"] + 1

        # OIDC discovery + client_credentials + RFC 8693 token-exchange
        disc = (await client.get(f"{gw}/oidc/.well-known/openid-configuration")).json()
        token_url = disc["token_endpoint"]

        cc = await client.post(
            token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": "demo",
                "client_secret": ns,
            },
        )
        assert cc.status_code == 200 and cc.json()["access_token"] == ns

        ex = await client.post(
            token_url,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": ns,
                "audience": "waiverdb",
            },
        )
        assert ex.status_code == 200 and ex.json()["access_token"] == ns

        via_oidc = await client.post(
            f"{gw}/api/v1.0/waivers/",
            headers={"Authorization": f"Bearer {ex.json()['access_token']}"},
            json=waiver_body,
        )
        assert via_oidc.status_code == 201

        # Denied credential -> 401
        denied = await client.post(
            f"{gw}/api/v1.0/waivers/",
            headers={"Authorization": f"Bearer {ns}-denied"},
            json=waiver_body,
        )
        assert denied.status_code == 401 and set(denied.json()) == {"message"}

        # A refused waiver explains itself in WaiverDB's own error shape
        refusal = "user is not authorized to submit a waiver for this testcase"
        for route, method in (
            ("/greenwave/waivers-create", "POST"),
            ("/greenwave/waivers-list", "GET"),
        ):
            await _fail(
                client,
                ns,
                route,
                body={"status": 403, "detail": refusal, "remaining": 1},
            )
            refused = await client.request(
                method,
                f"{gw}/api/v1.0/waivers/",
                headers={"Authorization": f"Bearer {ns}"},
                json=waiver_body if method == "POST" else None,
            )
            assert refused.status_code == 403
            assert refused.json() == {"message": refusal}

        # Forced 502 fault
        await _fail(client, ns, "/greenwave/waivers-create", mode="502")
        faulted = await client.post(
            f"{gw}/api/v1.0/waivers/",
            headers={"Authorization": f"Bearer {ns}"},
            json=waiver_body,
        )
        assert faulted.status_code == 502


# ---------------------------------------------------------------------------
# Multi-client namespace isolation on the single shared container
# ---------------------------------------------------------------------------


async def test_multi_client_namespace_isolation() -> None:
    """Two concurrent clients sharing rootcoz-mock-servers never leak faults, waivers, or logs."""
    ns_a = f"e2e-client-a-{uuid.uuid4().hex[:8]}"
    ns_b = f"e2e-client-b-{uuid.uuid4().hex[:8]}"
    gw = f"{MOCK_SERVERS}/greenwave"

    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        await asyncio.gather(_reset(client, ns_a), _reset(client, ns_b))

        # Client A arms a 502 fault on Greenwave waiver creation.
        await _fail(client, ns_a, "/greenwave/waivers-create", mode="502")

        waiver_b = {
            "subject_type": "product-build",
            "subject_identifier": "demo-bundle-container-v1.9.9-b",
            "testcase": "demo-qe.product-build.tier-2.client-b-only",
            "waived": True,
            "product_version": "demo-bundle-container-v1.9.9",
            "comment": "Client B isolated waiver",
        }

        async def client_a_flow() -> tuple[int, int]:
            faulted = await client.post(
                f"{gw}/api/v1.0/waivers/",
                headers={"Authorization": f"Bearer {ns_a}"},
                json={
                    **waiver_b,
                    "subject_identifier": "demo-bundle-container-v1.9.9-a",
                },
            )
            jira_resp = await client.post(
                f"{MOCK_SERVERS}/jira/rest/api/2/issue",
                auth=("a@example.invalid", ns_a),
                json={
                    "fields": {
                        "project": {"key": "DEMO"},
                        "summary": "Client A issue",
                        "description": "Isolated to client A",
                        "issuetype": {"name": "Bug"},
                    }
                },
            )
            return faulted.status_code, jira_resp.status_code

        async def client_b_flow() -> tuple[int, int]:
            # Client B MUST succeed (201) despite Client A's active 502 fault.
            created = await client.post(
                f"{gw}/api/v1.0/waivers/",
                headers={"Authorization": f"Bearer {ns_b}"},
                json=waiver_b,
            )
            dd_resp = await client.post(
                "https://event-management-intake.datadoghq.eu/api/v2/events",
                headers={"DD-API-KEY": ns_b},
                json={
                    "data": {"type": "event", "attributes": {"title": "client-b-only"}}
                },
            )
            return created.status_code, dd_resp.status_code

        (a_gw_status, a_jira_status), (b_gw_status, b_dd_status) = await asyncio.gather(
            client_a_flow(), client_b_flow()
        )

        assert a_gw_status == 502
        assert a_jira_status == 201
        assert b_gw_status == 201
        assert b_dd_status == 202

        # Client B sees its waiver; Client A does NOT see Client B's waiver.
        list_b = (
            await client.get(
                f"{gw}/api/v1.0/waivers/",
                params={"subject_identifier": "demo-bundle-container-v1.9.9-b"},
                headers={"Authorization": f"Bearer {ns_b}"},
            )
        ).json()["data"]
        list_a = (
            await client.get(
                f"{gw}/api/v1.0/waivers/",
                params={"subject_identifier": "demo-bundle-container-v1.9.9-b"},
                headers={"Authorization": f"Bearer {ns_a}"},
            )
        ).json()["data"]
        assert len(list_b) == 1
        assert list_a == []

        # Request & payload logs are strictly separated per namespace.
        log_a, log_b = await asyncio.gather(
            _requests(client, ns_a), _requests(client, ns_b)
        )
        assert any(r["route"] == "/jira/rest/api/2/issue" for r in log_a["requests"])
        assert not any(r["route"] == "/api/v2/events" for r in log_a["requests"])
        assert any(r["route"] == "/api/v2/events" for r in log_b["requests"])
        assert not any(
            r["route"] == "/jira/rest/api/2/issue" for r in log_b["requests"]
        )


# ---------------------------------------------------------------------------
# 13. Real mTLS listener (:9912, ssl.CERT_REQUIRED)
# ---------------------------------------------------------------------------


async def test_mtls_listener_enforces_client_cert(ns: str) -> None:
    waiver_body = {
        "subject_type": "product-build",
        "subject_identifier": "demo-bundle-container-v1.3.0-mtls",
        "testcase": "demo-qe.product-build.tier-2.mtls-gate",
        "waived": True,
        "product_version": "demo-bundle-container-v1.3.0",
        "comment": "Created over real mTLS on port 9912.",
    }

    mtls_ctx = ssl.create_default_context(cafile=CA_BUNDLE)
    mtls_ctx.load_cert_chain(certfile=MTLS_CLIENT_CERT, keyfile=MTLS_CLIENT_KEY)

    async with httpx.AsyncClient(verify=mtls_ctx, timeout=15.0) as mtls_client:
        # Works with NO Authorization header and NO ?ns= (defaults to e2e-mtls) and persists on readback.
        default_resp = await mtls_client.post(
            f"{MOCK_SERVERS_MTLS}/greenwave/api/v1.0/waivers/",
            json=waiver_body,
        )
        assert default_resp.status_code == 201, default_resp.text
        default_id = default_resp.json()["id"]
        readback = await mtls_client.get(
            f"{MOCK_SERVERS_MTLS}/greenwave/api/v1.0/waivers/{default_id}"
        )
        assert readback.status_code == 200, readback.text
        assert readback.json()["id"] == default_id

        # Also records into caller's namespace when ?ns= is passed.
        scoped_resp = await mtls_client.post(
            f"{MOCK_SERVERS_MTLS}/greenwave/api/v1.0/waivers/",
            params={"ns": ns},
            json=waiver_body,
        )
        assert scoped_resp.status_code == 201, scoped_resp.text
        assert scoped_resp.json()["id"] == 314001

    # Without a client certificate, port 9912 rejects at the TLS handshake layer.
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as plain_client:
        with pytest.raises((httpx.HTTPError, ssl.SSLError)):
            await plain_client.get(f"{MOCK_SERVERS_MTLS}/greenwave/api/v1.0/waivers/")


# ---------------------------------------------------------------------------
# 14. Real MIT Kerberos KDC (EXAMPLE.TEST :88) + SPNEGO Negotiate verification
# ---------------------------------------------------------------------------


async def test_kerberos_spnego_negotiate_and_malformed_hostname(ns: str) -> None:
    krb_gw = f"{MOCK_SERVERS}/greenwave/kerberos/api/v1.0/waivers/"
    waiver_body = {
        "subject_type": "product-build",
        "subject_identifier": "demo-bundle-container-v1.3.0-krb",
        "testcase": "demo-qe.product-build.tier-2.krb-gate",
        "waived": True,
        "product_version": "demo-bundle-container-v1.3.0",
        "comment": "Created via real MIT Kerberos SPNEGO Negotiate.",
    }

    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        # Unauthenticated request receives 401 with WWW-Authenticate: Negotiate.
        challenge = await client.get(krb_gw, params={"ns": ns})
        assert challenge.status_code == 401
        assert challenge.headers.get("www-authenticate") == "Negotiate"

        # Real Kerberos SPNEGO handshake using shared client keytab against KDC :88.
        cred = spnego.KerberosKeytab(
            keytab=KRB5_CLIENT_KEYTAB,
            principal="e2e-client@EXAMPLE.TEST",
        )
        spnego_ctx = spnego.client(
            username=cred,
            hostname="rootcoz-mock-servers",
            service="HTTP",
            protocol="negotiate",
        )
        token = spnego_ctx.step()
        assert token is not None
        auth_header = f"Negotiate {base64.b64encode(token).decode('ascii')}"

        created = await client.post(
            krb_gw,
            params={"ns": ns},
            headers={"Authorization": auth_header},
            json=waiver_body,
        )
        assert created.status_code == 201, created.text
        w = created.json()
        assert w["username"] == "e2e-client@EXAMPLE.TEST"

        # Fresh ticket for GET readback.
        list_ctx = spnego.client(
            username=cred,
            hostname="rootcoz-mock-servers",
            service="HTTP",
            protocol="negotiate",
        )
        list_token = list_ctx.step()
        assert list_token is not None
        listed = await client.get(
            krb_gw,
            params={"ns": ns, "username": "e2e-client@EXAMPLE.TEST"},
            headers={
                "Authorization": f"Negotiate {base64.b64encode(list_token).decode('ascii')}"
            },
        )
        assert listed.status_code == 200
        assert any(item["id"] == w["id"] for item in listed.json()["data"])

        # Malformed hostname containing @REALM must fail with GSSAPI/SpnegoError.
        bad_ctx = spnego.client(
            username=cred,
            hostname="rootcoz-mock-servers@EXAMPLE.TEST",
            service="HTTP",
            protocol="negotiate",
        )
        with pytest.raises(spnego.exceptions.SpnegoError):
            bad_ctx.step()


# ---------------------------------------------------------------------------
# 15. Real RS256 OIDC / SSO IdP (http://rootcoz-mock-servers:18085/oidc)
# ---------------------------------------------------------------------------


async def test_oidc_rs256_sso_and_token_exchange(ns: str) -> None:
    redirect_uri = "http://localhost:18700/api/auth/sso/callback"
    client_id = "rootcoz-e2e-client"
    client_secret = ns

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        disc_resp = await client.get(
            f"{MOCK_SERVERS_OIDC}/.well-known/openid-configuration"
        )
        assert disc_resp.status_code == 200
        disc = disc_resp.json()
        assert disc["issuer"] == MOCK_SERVERS_OIDC
        assert disc["id_token_signing_alg_values_supported"] == ["RS256"]
        assert disc["code_challenge_methods_supported"] == ["S256"]

        jwks_doc = (await client.get(disc["jwks_uri"])).json()
        key_set = KeySet.import_key_set(jwks_doc)
        assert len(jwks_doc["keys"]) == 1
        assert jwks_doc["keys"][0]["alg"] == "RS256"

        # Interactive HTML login page offers alice, bob, unverified.
        form_page = await client.get(
            disc["authorization_endpoint"],
            params={"client_id": client_id, "redirect_uri": redirect_uri},
        )
        assert form_page.status_code == 200
        assert "alice" in form_page.text and "unverified" in form_page.text

        # Full PKCE + nonce authorization_code flow for alice.
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        state = secrets.token_urlsafe(16)
        nonce = secrets.token_urlsafe(16)

        auth_resp = await client.get(
            disc["authorization_endpoint"],
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "user": "alice",
            },
        )
        assert auth_resp.status_code == 302
        redir_qs = parse_qs(urlparse(auth_resp.headers["location"]).query)
        assert redir_qs["state"] == [state]
        code = redir_qs["code"][0]

        tok_resp = await client.post(
            disc["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier,
            },
        )
        assert tok_resp.status_code == 200, tok_resp.text
        tok = tok_resp.json()
        assert tok["token_type"] == "Bearer"
        assert tok["access_token"] and tok["refresh_token"] and tok["id_token"]

        decoded = jose_jwt.decode(tok["id_token"], key_set, algorithms=["RS256"])
        claims = decoded.claims
        assert claims["iss"] == MOCK_SERVERS_OIDC
        assert claims["aud"] == client_id
        assert claims["azp"] == client_id
        assert claims["nonce"] == nonce
        assert claims["preferred_username"] == "alice"
        assert claims["email"] == "alice@example.test"
        assert claims["email_verified"] is True
        assert claims["exp"] > claims["iat"]

        # Unverified user produces email_verified == False.
        unv_auth = await client.get(
            disc["authorization_endpoint"],
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "nonce": "unv-nonce",
                "user": "unverified",
            },
        )
        unv_code = parse_qs(urlparse(unv_auth.headers["location"]).query)["code"][0]
        unv_tok = (
            await client.post(
                disc["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": unv_code,
                    "redirect_uri": redirect_uri,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
        ).json()
        unv_claims = jose_jwt.decode(
            unv_tok["id_token"], key_set, algorithms=["RS256"]
        ).claims
        assert unv_claims["email_verified"] is False

        # RFC 8693 token-exchange and refresh_token grants.
        exchanged = await client.post(
            disc["token_endpoint"],
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": tok["access_token"],
                "audience": "waiverdb",
            },
        )
        assert exchanged.status_code == 200
        assert exchanged.json()["access_token"] != tok["access_token"]

        refreshed = await client.post(
            disc["token_endpoint"],
            data={
                "grant_type": "refresh_token",
                "refresh_token": tok["refresh_token"],
            },
        )
        assert refreshed.status_code == 200 and refreshed.json()["access_token"]

        # End-session logout redirect (both localhost and non-localhost https, rejecting bad schemes).
        logout = await client.get(
            disc["end_session_endpoint"],
            params={"post_logout_redirect_uri": "http://localhost:15173/login"},
        )
        assert logout.status_code == 302
        assert logout.headers["location"] == "http://localhost:15173/login"

        ext_logout = await client.get(
            disc["end_session_endpoint"],
            params={"post_logout_redirect_uri": "https://rootcoz.example.test/login"},
        )
        assert ext_logout.status_code == 302
        assert ext_logout.headers["location"] == "https://rootcoz.example.test/login"

        bad_logout = await client.get(
            disc["end_session_endpoint"],
            params={"post_logout_redirect_uri": "javascript:alert(1)"},
        )
        assert bad_logout.status_code == 400


# ---------------------------------------------------------------------------
# 16. Jenkins pipeline + child-job discovery fixture
# ---------------------------------------------------------------------------


async def test_jenkins_pipeline_and_child_job(ns: str) -> None:
    base = f"{MOCK_SERVERS}/jenkins"
    auth = ("e2e", ns)
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        parent = (
            await client.get(f"{base}/job/demo-app-pipeline/7/api/json", auth=auth)
        ).json()
        assert parent["result"] == "FAILURE"
        assert parent["subBuilds"] == [
            {
                "buildNumber": 3,
                "jobName": "demo-app-child",
                "result": "FAILURE",
                "url": "job/demo-app-child/3/",
            }
        ]
        parent_console = await client.get(
            f"{base}/job/demo-app-pipeline/7/consoleText", auth=auth
        )
        assert (
            parent_console.status_code == 200
            and "Build demo-app-child #3 completed: FAILURE" in parent_console.text
        )
        parent_tr = await client.get(
            f"{base}/job/demo-app-pipeline/7/testReport/api/json", auth=auth
        )
        assert parent_tr.status_code == 404

        child = (
            await client.get(f"{base}/job/demo-app-child/3/api/json", auth=auth)
        ).json()
        assert child["result"] == "FAILURE"
        assert child["testResult"]["failCount"] == 2
        assert child["testResult"]["passCount"] == 2
        assert child["testResult"]["totalCount"] == 4

        child_report = (
            await client.get(
                f"{base}/job/demo-app-child/3/testReport/api/json", auth=auth
            )
        ).json()
        assert child_report["failCount"] == 2 and child_report["passCount"] == 2

        child_art = await client.get(
            f"{base}/job/demo-app-child/3/artifact/test-results.xml", auth=auth
        )
        assert (
            child_art.status_code == 200
            and "test_schema_migration_rollback" in child_art.text
        )


# ---------------------------------------------------------------------------
# 17. Offline Git Smart-HTTP (/git/demo-repo.git & /git/private-demo-repo.git)
# ---------------------------------------------------------------------------


async def _run_git(*args: str, env: dict[str, str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    return proc.returncode or 0, stderr.decode("utf-8", "replace")


async def test_git_smart_http_public_and_private_clones(
    ns: str, tmp_path: Path
) -> None:
    env = {**os.environ, "GIT_SSL_CAINFO": CA_BUNDLE, "GIT_TERMINAL_PROMPT": "0"}

    # Public repo: shallow filtered clone (--filter=blob:none --depth 1) + full clone
    shallow_dir = tmp_path / "demo-shallow"
    rc, stderr = await _run_git(
        "clone",
        "--filter=blob:none",
        "--depth",
        "1",
        f"{MOCK_SERVERS}/git/demo-repo.git",
        str(shallow_dir),
        env=env,
    )
    assert rc == 0, stderr
    settings_file = shallow_dir / ".rootcoz" / "settings.json"
    assert settings_file.is_file()
    settings_data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert settings_data["ai_call_timeout"] == 120
    assert (shallow_dir / ".rootcoz" / "ROOTCOZ_PROMPT.md").is_file()
    assert (shallow_dir / ".rootcoz" / "ROOTCOZ_HISTORY_PROMPT.md").is_file()
    assert (shallow_dir / "tests" / "test_sample.py").is_file()

    full_dir = tmp_path / "demo-full"
    rc_full, stderr_full = await _run_git(
        "clone", f"{MOCK_SERVERS}/git/demo-repo.git", str(full_dir), env=env
    )
    assert rc_full == 0, stderr_full

    # Private repo: 401 without creds or with -denied, 200 + clone with valid creds
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        unauth = await client.get(
            f"{MOCK_SERVERS}/git/private-demo-repo.git/info/refs",
            params={"service": "git-upload-pack"},
        )
        assert unauth.status_code == 401
        assert unauth.headers.get("www-authenticate") == 'Basic realm="Git"'

        denied = await client.get(
            f"{MOCK_SERVERS}/git/private-demo-repo.git/info/refs",
            params={"service": "git-upload-pack"},
            auth=("e2e", f"{ns}-denied"),
        )
        assert denied.status_code == 401

    priv_dir = tmp_path / "private-demo"
    rc_priv, stderr_priv = await _run_git(
        "clone",
        f"https://e2e:{ns}@rootcoz-mock-servers:9911/git/private-demo-repo.git",
        str(priv_dir),
        env=env,
    )
    assert rc_priv == 0, stderr_priv
    assert (priv_dir / ".rootcoz" / "settings.json").is_file()


# ---------------------------------------------------------------------------
# 18. OpenShift OAuth SSO (bare-origin http://rootcoz-mock-servers:18085)
# ---------------------------------------------------------------------------


async def test_openshift_oauth_sso_flow(ns: str) -> None:
    redirect_uri = "http://localhost:18700/api/auth/sso/openshift/callback"
    client_id = "rootcoz-openshift-client"
    client_secret = ns

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        disc_resp = await client.get(
            f"{MOCK_SERVERS_OPENSHIFT}/.well-known/oauth-authorization-server"
        )
        assert disc_resp.status_code == 200
        disc = disc_resp.json()
        assert disc["issuer"] == MOCK_SERVERS_OPENSHIFT
        assert (
            disc["authorization_endpoint"]
            == f"{MOCK_SERVERS_OPENSHIFT}/oauth/authorize"
        )
        assert disc["token_endpoint"] == f"{MOCK_SERVERS_OPENSHIFT}/oauth/token"
        assert "code" in disc["response_types_supported"]
        assert "S256" in disc["code_challenge_methods_supported"]

        # Login form uses bare-origin /oauth/authorize action
        form_resp = await client.get(
            disc["authorization_endpoint"],
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "user:info",
                "state": "form-check",
            },
        )
        assert form_resp.status_code == 200
        assert "action='/oauth/authorize'" in form_resp.text

        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        state = secrets.token_urlsafe(12)

        auth_resp = await client.get(
            disc["authorization_endpoint"],
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "user:info",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "user": "alice",
            },
        )
        assert auth_resp.status_code == 302
        qs = parse_qs(urlparse(auth_resp.headers["location"]).query)
        assert qs["state"] == [state]

        tok_resp = await client.post(
            disc["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "client_secret": client_secret,
                "code": qs["code"][0],
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
            headers={"Accept": "application/json"},
        )
        assert tok_resp.status_code == 200, tok_resp.text
        tok = tok_resp.json()
        assert tok["token_type"] == "Bearer"
        headers = {"Authorization": f"Bearer {tok['access_token']}"}

        user_resp = await client.get(
            f"{MOCK_SERVERS_OPENSHIFT}/apis/user.openshift.io/v1/users/~",
            headers=headers,
        )
        assert user_resp.status_code == 200
        user_obj = user_resp.json()
        assert user_obj["metadata"]["name"] == "alice"
        assert user_obj["metadata"]["uid"] == "e2e-oc-uid-alice"
        assert user_obj["fullName"] == "Alice Example"
        assert user_obj["identities"] == ["mock-idp:alice"]

        ident_name = quote(user_obj["identities"][0], safe="")
        ident_resp = await client.get(
            f"{MOCK_SERVERS_OPENSHIFT}/apis/user.openshift.io/v1/identities/{ident_name}",
            headers=headers,
        )
        assert ident_resp.status_code == 200
        ident_obj = ident_resp.json()
        assert ident_obj["extra"]["email"] == "alice@example.test"
        assert ident_obj["user"]["name"] == "alice"


# ---------------------------------------------------------------------------
# 19. Alerting Sinks: Slack Webhook (/slack) & SMTP (:1025 -> /__meta/emails)
# ---------------------------------------------------------------------------


async def test_alerting_slack_webhook_and_smtp_sink(ns: str) -> None:
    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        resp = await client.post(
            f"{MOCK_SERVERS}/slack/webhook/{ns}",
            json={"text": "RootCoz E2E alert: build #5 failed"},
        )
        assert resp.status_code == 200 and resp.text == "ok"

        bad = await client.post(f"{MOCK_SERVERS}/slack/webhook/{ns}", json={})
        assert bad.status_code == 400

        req_log = await _requests(client, ns)
        assert any(
            p["route"] == "/slack/webhook"
            and p["payload"]["text"] == "RootCoz E2E alert: build #5 failed"
            for p in req_log["payloads"]
        )

        await _fail(client, ns, "/slack/webhook", mode="500")
        faulted = await client.post(
            f"{MOCK_SERVERS}/slack/webhook/{ns}",
            json={"text": "should fail"},
        )
        assert faulted.status_code == 500

        # Real smtplib SMTP delivery to port 1025 (including prefix-collision isolation & scoped reset)
        other_ns = f"{ns}-2"
        await _reset(client, other_ns)
        try:
            msg = EmailMessage()
            msg["Subject"] = f"RootCoz Alert [{ns}]"
            msg["From"] = "alerts@example.test"
            msg["To"] = "oncall@example.test"
            msg.set_content("Three tests failed in demo-app-e2e-failed #5.")

            other_msg = EmailMessage()
            other_msg["Subject"] = f"RootCoz Alert [{other_ns}]"
            other_msg["From"] = "alerts@example.test"
            other_msg["To"] = "oncall@example.test"
            other_msg.set_content("Isolated alert for prefix-colliding namespace.")

            def _send_smtp() -> None:
                with smtplib.SMTP("rootcoz-mock-servers", 1025, timeout=10) as smtp:
                    smtp.login("e2e-user", ns)
                    smtp.send_message(msg)
                    smtp.send_message(other_msg)

            await asyncio.to_thread(_send_smtp)

            emails_resp = await client.get(
                f"{MOCK_SERVERS}/__meta/emails", params={"ns": ns}
            )
            assert emails_resp.status_code == 200
            scoped_emails = emails_resp.json()["emails"]
            assert len(scoped_emails) == 1
            assert (
                scoped_emails[0]["mail_from"] == "alerts@example.test"
                and scoped_emails[0]["rcpt_to"] == ["oncall@example.test"]
                and scoped_emails[0]["subject"] == f"RootCoz Alert [{ns}]"
                and "demo-app-e2e-failed #5" in scoped_emails[0]["body"]
            )

            # Reset with ns clears only ns's emails, leaving prefix-colliding other_ns intact
            await _reset(client, ns)
            cleared_ns = await client.get(
                f"{MOCK_SERVERS}/__meta/emails", params={"ns": ns}
            )
            assert cleared_ns.status_code == 200 and cleared_ns.json()["emails"] == []

            remaining_other = await client.get(
                f"{MOCK_SERVERS}/__meta/emails", params={"ns": other_ns}
            )
            assert (
                remaining_other.status_code == 200
                and len(remaining_other.json()["emails"]) == 1
            )

            # Scoped reset clears other_ns without affecting any concurrent peer runs
            await _reset(client, other_ns)
            cleared_other = await client.get(
                f"{MOCK_SERVERS}/__meta/emails", params={"ns": other_ns}
            )
            assert (
                cleared_other.status_code == 200
                and cleared_other.json()["emails"] == []
            )
        finally:
            await client.delete(f"{MOCK_SERVERS}/__meta/ns", params={"ns": other_ns})


# ---------------------------------------------------------------------------
# 20. GitLab (/gitlab/api/v4/user & /projects/:id/issues — auth & fault injection)
# ---------------------------------------------------------------------------


async def test_gitlab_mount(ns: str) -> None:
    user_url = f"{MOCK_SERVERS}/gitlab/api/v4/user"
    issues_url = f"{MOCK_SERVERS}/gitlab/api/v4/projects/org%2Ftests-repo/issues"
    nested_issues_url = (
        f"{MOCK_SERVERS}/gitlab/api/v4/projects/org%2Fsub%2Ftests-repo/issues"
    )
    headers = {"PRIVATE-TOKEN": ns}
    expected_fp = f"sha256:{hashlib.sha256(ns.encode()).hexdigest()[:12]}"

    async with httpx.AsyncClient(verify=CA_CONTEXT, timeout=15.0) as client:
        ok = await client.get(user_url, headers=headers)
        assert ok.status_code == 200
        assert ok.json() == {
            "id": 1,
            "username": "mock-gitlab-user",
            "name": "Mock GitLab User",
        }

        # Seeded default issue is returned before any creation
        seeded = await client.get(issues_url, headers=headers)
        assert seeded.status_code == 200
        seeded_items = seeded.json()
        assert len(seeded_items) == 1
        assert seeded_items[0]["iid"] == 1
        assert seeded_items[0]["web_url"] == (
            f"{MOCK_SERVERS}/gitlab/org/tests-repo/-/issues/1"
        )

        # Create issues under single-level and nested URL-encoded project paths
        created_1 = await client.post(
            issues_url,
            headers=headers,
            json={
                "title": "Flaky network timeout in test_storage_mount",
                "description": "Investigated by automated failure analysis",
                "labels": "bug,ci",
            },
        )
        assert created_1.status_code == 201
        c1 = created_1.json()
        assert c1["iid"] == 2
        assert c1["state"] == "opened"
        assert c1["labels"] == ["bug", "ci"]
        assert c1["web_url"] == f"{MOCK_SERVERS}/gitlab/org/tests-repo/-/issues/2"

        created_2 = await client.post(
            issues_url,
            headers=headers,
            json={"title": "Second issue in tests-repo", "description": "Details"},
        )
        assert created_2.status_code == 201
        assert created_2.json()["iid"] == 3

        created_nested = await client.post(
            nested_issues_url,
            headers=headers,
            json={
                "title": "Nested group repo failure",
                "description": "Subgroup project issue",
                "labels": ["flaky"],
            },
        )
        assert created_nested.status_code == 201
        cn = created_nested.json()
        assert cn["iid"] == 2
        assert cn["web_url"] == f"{MOCK_SERVERS}/gitlab/org/sub/tests-repo/-/issues/2"

        # Search + per_page filtering scoped to the requested project
        found = await client.get(
            issues_url,
            headers=headers,
            params={"search": "test_storage_mount", "per_page": 5},
        )
        assert found.status_code == 200
        found_items = found.json()
        assert [item["iid"] for item in found_items] == [2]
        assert found_items[0]["title"] == "Flaky network timeout in test_storage_mount"

        limited = await client.get(issues_url, headers=headers, params={"per_page": 1})
        assert limited.status_code == 200
        assert len(limited.json()) == 1

        nested_found = await client.get(
            nested_issues_url,
            headers=headers,
            params={"search": "Nested group repo"},
        )
        assert nested_found.status_code == 200
        assert [item["iid"] for item in nested_found.json()] == [2]

        # Raw .rootcoz/ROOTCOZ_PR_PROMPT.md fetch
        pr_prompt_url = (
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/org%2Ftests-repo"
            "/repository/files/.rootcoz%2FROOTCOZ_PR_PROMPT.md/raw"
        )
        pr_prompt_resp = await client.get(pr_prompt_url, headers=headers)
        assert pr_prompt_resp.status_code == 200
        assert "PR prompt" in pr_prompt_resp.text

        # Direct GitLab MR flow (org/tests-repo, access_level=40)
        proj_resp = await client.get(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/org%2Ftests-repo",
            headers=headers,
        )
        assert proj_resp.status_code == 200
        proj = proj_resp.json()
        assert proj["default_branch"] == "main"
        assert proj["permissions"]["project_access"]["access_level"] == 40
        proj_id = proj["id"]

        branch_resp = await client.get(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{proj_id}/repository/branches/main",
            headers=headers,
        )
        assert branch_resp.status_code == 200
        base_sha = branch_resp.json()["commit"]["id"]

        tree_resp = await client.get(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{proj_id}/repository/tree",
            params={"ref": base_sha},
            headers=headers,
        )
        assert tree_resp.status_code == 200
        assert any(
            e["path"] == "app.py" and e["mode"] == "100644" for e in tree_resp.json()
        )

        raw_app = await client.get(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{proj_id}/repository/files/app.py/raw",
            params={"ref": base_sha},
            headers=headers,
        )
        assert raw_app.status_code == 200
        assert "get_cluster_version" in raw_app.text

        open_mrs = await client.get(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{proj_id}/merge_requests",
            params={"state": "opened", "per_page": 10},
            headers=headers,
        )
        assert open_mrs.status_code == 200 and len(open_mrs.json()) >= 1

        gl_commit = await client.post(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{proj_id}/repository/commits",
            headers=headers,
            json={
                "branch": "fix/direct-mr",
                "start_sha": base_sha,
                "commit_message": "fix: update app",
                "actions": [
                    {
                        "action": "update",
                        "file_path": "app.py",
                        "content": "def get_cluster_version(raw: str) -> str:\n    return raw.strip()\n",
                    }
                ],
            },
        )
        assert gl_commit.status_code == 201 and gl_commit.json()["id"]

        direct_mr = await client.post(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{proj_id}/merge_requests",
            headers=headers,
            json={
                "source_branch": "fix/direct-mr",
                "target_branch": "main",
                "title": "Draft: Fix version parsing",
                "description": "Direct MR body",
            },
        )
        assert direct_mr.status_code == 201
        dmr = direct_mr.json()
        assert dmr["iid"] >= 2 and dmr["draft"] is True
        assert dmr["web_url"].endswith(
            f"/gitlab/org/tests-repo/-/merge_requests/{dmr['iid']}"
        )

        # Fork GitLab MR flow (org/readonly-repo, access_level=20)
        ro_resp = await client.get(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/org%2Freadonly-repo",
            headers=headers,
        )
        assert ro_resp.status_code == 200
        ro_proj = ro_resp.json()
        assert ro_proj["permissions"]["project_access"]["access_level"] == 20
        ro_id = ro_proj["id"]

        forks_before = await client.get(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{ro_id}/forks",
            params={"owned": "true"},
            headers=headers,
        )
        assert forks_before.status_code == 200 and forks_before.json() == []

        fork_resp = await client.post(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{ro_id}/fork",
            headers=headers,
        )
        assert fork_resp.status_code == 201
        fork_proj = fork_resp.json()
        fork_id = fork_proj["id"]
        assert fork_proj["path_with_namespace"] == "mock-gitlab-user/readonly-repo"
        assert fork_proj["forked_from_project"] == {"id": ro_id}
        assert fork_proj["import_status"] == "finished"

        forks_after = await client.get(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{ro_id}/forks",
            params={"owned": "true"},
            headers=headers,
        )
        assert forks_after.status_code == 200
        assert [f["id"] for f in forks_after.json()] == [fork_id]

        fork_commit = await client.post(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{fork_id}/repository/commits",
            headers=headers,
            json={
                "branch": "fix/fork-mr",
                "start_branch": "main",
                "start_project": ro_id,
                "commit_message": "fix: fork update",
                "actions": [
                    {
                        "action": "update",
                        "file_path": "app.py",
                        "content": "def get_cluster_version(raw: str) -> str:\n    return raw.split('-', 1)[0]\n",
                    }
                ],
            },
        )
        assert fork_commit.status_code == 201

        fork_mr = await client.post(
            f"{MOCK_SERVERS}/gitlab/api/v4/projects/{fork_id}/merge_requests",
            headers=headers,
            json={
                "source_branch": "fix/fork-mr",
                "target_branch": "main",
                "target_project_id": ro_id,
                "title": "Fix via GitLab fork",
                "description": "Cross-project fork MR body",
            },
        )
        assert fork_mr.status_code == 201
        fmr = fork_mr.json()
        assert fmr["web_url"].endswith(
            f"/gitlab/org/readonly-repo/-/merge_requests/{fmr['iid']}"
        )

        # Request log records hashed PRIVATE-TOKEN across user + issues routes
        req_log = await _requests(client, ns)
        matching_user = [
            r for r in req_log["requests"] if r["route"] == "/gitlab/api/v4/user"
        ]
        assert matching_user
        assert matching_user[-1]["credentials"]["private-token"] == expected_fp
        matching_issues = [
            r
            for r in req_log["requests"]
            if r["route"] == "/gitlab/api/v4/projects/org/tests-repo/issues"
        ]
        assert matching_issues
        assert matching_issues[-1]["credentials"]["private-token"] == expected_fp

        # Missing / invalid / *-denied PRIVATE-TOKEN returns 401 on all routes
        for bad_headers in (
            {},
            {"PRIVATE-TOKEN": "invalid-token"},
            {"PRIVATE-TOKEN": f"{ns}-denied"},
        ):
            for method, target, kwargs in (
                ("GET", user_url, {}),
                ("GET", issues_url, {}),
                ("POST", issues_url, {"json": {"title": "denied"}}),
            ):
                denied = await client.request(
                    method, target, headers=bad_headers, **kwargs
                )
                assert denied.status_code == 401
                assert denied.json() == {"message": "401 Unauthorized"}

        # Fault injection on "gitlab" faults user + issues GET/POST and recovers
        await _fail(client, ns, "gitlab", mode="500")
        assert (await client.get(user_url, headers=headers)).status_code == 500
        assert (await client.get(issues_url, headers=headers)).status_code == 500
        assert (
            await client.post(
                issues_url, headers=headers, json={"title": "should-fail"}
            )
        ).status_code == 500

        await _fail(client, ns, "gitlab", mode="")
        assert (await client.get(user_url, headers=headers)).status_code == 200
        assert (await client.get(issues_url, headers=headers)).status_code == 200
        assert (
            await client.post(
                issues_url, headers=headers, json={"title": "recovered-issue"}
            )
        ).status_code == 201
