# Fixture Provenance

All fixtures under `e2e/mock-servers/fixtures/` are 100% synthetic, generic test data modelled
on each upstream service's API contract. Every file is baked into the container image at
build time (`Dockerfile`), and Jenkins `testReport.json` files are derived deterministically
during `docker build` by `derive-testreport.py` so no generated files touch the git tree.

| Directory | Modelled contract | Contents |
|---|---|---|
| `jenkins-failed-tests/` | Jenkins WorkflowRun + JUnit | `demo-app-e2e-failed` `#5` (`FAILURE`): 3 failing + 2 passing pytest cases in `junit.xml`, compact `consoleText.txt`, artifact `test-results.xml`. |
| `jenkins-passing-tests/` | Jenkins WorkflowRun + JUnit | `demo-team/demo-app-passing` `#9` (`SUCCESS`): 5 passing pytest cases in `junit.xml`, compact `consoleText.txt`, artifact `test-results.xml`. |
| `jenkins-console-only/` | Jenkins WorkflowRun (no JUnit) | `demo-app-console-only` `#12` (`FAILURE`): console log only; omits `junit.xml` so `testReport/api/json` returns `404` and exercises console-only fallback. |
| `jenkins-gating/` | Jenkins gating build + metadata artifacts | `demo-app-gating` `#11` (`UNSTABLE`): 5 passing + 1 failing + 1 skipped cases in `junit.xml`, `ParametersAction` (`DATA_BUNDLE_VERSION`, `TEST_CASE_NAME`, `VERSION`, `JOB_METADATA`), `build-info.json` (`artifact.nvr=demo-bundle-container-v1.2.0-11`), `run-info.json`, `consoleText.txt`. |
| `jenkins-pipeline/` | Jenkins WorkflowRun pipeline with `subBuilds` | `demo-app-pipeline` `#7` (`FAILURE`): triggers `demo-app-child` `#3` in both `subBuilds` and `consoleText.txt` (`Build demo-app-child #3 completed: FAILURE`); omits `junit.xml` so parent `testReport/api/json` returns `404`. |
| `jenkins-child/` | Jenkins downstream child job + JUnit | `demo-app-child` `#3` (`FAILURE`): 2 failing + 2 passing pytest cases in `junit.xml` (derived `testReport.json`), `consoleText.txt`, artifact `test-results.xml`. |
| `greenwave/` | WaiverDB REST v1.0 | `about.json`, `config.json`, and 2 `product-build` seed waivers (`waivers.json`) using `username: "ci-automation"` and `{data, prev, next, first, last}` pagination. |
| `jira/` | Jira REST v2 / v3 + ADF | 3 `DEMO` project tickets (`DEMO-101`, `DEMO-102`, `DEMO-103`) whose summaries match failure keywords from `jenkins-failed-tests/junit.xml`. |
| `reportportal/` | Report Portal REST v1 | Project `DEMO`: `settings.json` defect locators, `launches.json` (description carrying the `demo-app-e2e-failed/5/` URL), and `items.json` matching the 3 failing test names. |
| `prow/` | Prow Deck `/api/jobs` | One presubmit job entry for `acme-org/demo-repo`. |
| `gcs/rootcoz-e2e-prow/` | GCS JSON listing + object layout | Presubmit build `1876543210987654321` for PR `#411` on `acme-org/demo-repo`: pointer `.txt`, `prowjob.json`, `finished.json`, `build-log.txt`, `artifacts/e2e-tests/junit_01.xml`, `artifacts/e2e-tests/build-info.txt`. |
| `github/` | GitHub REST v3 (opt-in mount) | Repo `acme-org/demo-repo`: `issues.json`, `releases.json`, and `contents/.rootcoz/ROOTCOZ_ISSUE_PROMPT.md`. |
| `sidecar/` | Sidecar model/provider catalog | Generic public providers only (`anthropic`, `google`, `openai`) and representative model entries for `/models`, `/providers`, and `/models/for-api-key`. |
