#!/usr/bin/env python3
"""Reconcile public Giant Swarm charts in gsoci with Artifact Hub registrations.

For every chart repository under gsoci.azurecr.io/charts/giantswarm that is not
yet registered under the `giantswarm` Artifact Hub organization, this script:

  1. registers it via the Artifact Hub API with `disabled: true`,
  2. pushes an `artifacthub-repo.yml` metadata artifact (repositoryID +
     dev-version ignore rules) to the chart's OCI path, tagged `artifacthub.io`,
  3. enables the repository.

The disabled->push->enable sequence guarantees Artifact Hub's first tracker
pass already sees the metadata artifact; later passes skip repositories whose
chart versions did not change, so pushing the artifact afterwards would leave
the repository unverified until its next chart release.

Artifact Hub repositories whose gsoci chart no longer exists are deleted,
guarded against transient/partial registry listings (see delete_orphans).

Everything after registration is Artifact Hub's own job: its tracker polls the
OCI registry for new chart versions, so releases need no involvement from us.

Environment:
  ARTIFACTHUB_API_KEY_ID / ARTIFACTHUB_API_KEY_SECRET  Artifact Hub API key
  ACR_GSOCI_USERNAME / ACR_GSOCI_PASSWORD  gsoci credentials (catalog list + oras push)
  DRY_RUN=true  print the plan without mutating anything
  LIMIT=<n>  register at most n charts this run (0 = unlimited); used for staged rollouts
"""

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

REGISTRY = "gsoci.azurecr.io"
CHART_PREFIX = "charts/giantswarm/"
AH_API = "https://artifacthub.io/api/v1"
AH_ORG = "giantswarm"
AH_REPO_PREFIX = "giantswarm-"
OCI_URL_PREFIX = f"oci://{REGISTRY}/{CHART_PREFIX}"
THROTTLE_SECONDS = 1
# Abort orphan deletion when more than max(ORPHAN_CAP_ABS, ORPHAN_CAP_FRACTION
# of registrations) would be deleted -- a partial registry listing must never
# wipe the org.
ORPHAN_CAP_ABS = 10
ORPHAN_CAP_FRACTION = 0.10

DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")

summary_lines = []


def summarize(line):
    print(line, flush=True)
    summary_lines.append(line)


def http(method, url, headers=None, data=None, ok=(200,)):
    req = urllib.request.Request(url, method=method, headers=headers or {})
    if data is not None:
        req.data = json.dumps(data).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode()
            return resp.status, body
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def acr_token(scope):
    """Registry access token; uses basic auth when creds are set, else anonymous."""
    url = f"https://{REGISTRY}/oauth2/token?service={REGISTRY}&scope={urllib.parse.quote(scope)}"
    headers = {}
    user, password = os.environ.get("ACR_GSOCI_USERNAME"), os.environ.get("ACR_GSOCI_PASSWORD")
    if user and password:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    status, body = http("GET", url, headers)
    if status != 200:
        raise RuntimeError(f"ACR token request failed ({status}) for scope {scope}: {body[:200]}")
    return json.loads(body)["access_token"]


def list_gsoci_charts():
    """All chart names under charts/giantswarm/, via lexicographic catalog paging."""
    token = acr_token("registry:catalog:*")
    charts = []
    # The catalog is sorted; starting just before the prefix and stopping at the
    # first non-matching entry avoids walking the whole registry.
    last = CHART_PREFIX.rstrip("/")
    while True:
        url = f"https://{REGISTRY}/acr/v1/_catalog?n=100&last={urllib.parse.quote(last)}"
        status, body = http("GET", url, {"Authorization": f"Bearer {token}"})
        if status != 200:
            raise RuntimeError(f"catalog listing failed ({status}): {body[:200]}")
        repos = json.loads(body).get("repositories") or []
        if not repos:
            break
        for repo in repos:
            if repo.startswith(CHART_PREFIX):
                charts.append(repo[len(CHART_PREFIX):])
            elif repo > CHART_PREFIX:
                return charts
        last = repos[-1]
    return charts


def ah_headers():
    key_id, secret = os.environ.get("ARTIFACTHUB_API_KEY_ID"), os.environ.get("ARTIFACTHUB_API_KEY_SECRET")
    if not key_id or not secret:
        raise RuntimeError("ARTIFACTHUB_API_KEY_ID/SECRET must be set")
    # Both headers are required; with only one, the API falls back to session
    # auth and rejects the request with a misleading CSRF error.
    return {"X-API-KEY-ID": key_id, "X-API-KEY-SECRET": secret}


def list_ah_repos():
    """All Helm repos of the org that point into our gsoci chart namespace."""
    repos, offset, limit = [], 0, 60
    # artifacthub.io sits behind CloudFront with a 1h TTL on API GETs; the
    # nonce busts the cache so the reconciler never acts on stale listings.
    nonce = int(time.time())
    while True:
        url = f"{AH_API}/repositories/search?org={AH_ORG}&kind=0&limit={limit}&offset={offset}&_={nonce}"
        status, body = http("GET", url, ah_headers())
        if status != 200:
            raise RuntimeError(f"AH repository listing failed ({status}): {body[:200]}")
        # strict=False: tracking-error messages can contain control characters
        page = json.loads(body, strict=False)
        repos += [r for r in page if r["url"].startswith(OCI_URL_PREFIX)]
        if len(page) < limit:
            return repos
        offset += limit


def repo_metadata_yaml(repository_id, chart):
    return (
        f"repositoryID: {repository_id}\n"
        "ignore:\n"
        f"  - name: {chart}\n"
        '    version: ".*-dev\\\\..*"\n'
    )


def oras_push_metadata(chart, repository_id):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "artifacthub-repo.yml")
        with open(path, "w") as f:
            f.write(repo_metadata_yaml(repository_id, chart))
        subprocess.run(
            [
                "oras", "push", f"{REGISTRY}/{CHART_PREFIX}{chart}:artifacthub.io",
                "--config", "/dev/null:application/vnd.cncf.artifacthub.config.v1+yaml",
                "artifacthub-repo.yml:application/vnd.cncf.artifacthub.repository-metadata.layer.v1.yaml",
            ],
            check=True, cwd=tmp, capture_output=True,
        )


def register_chart(chart):
    """POST disabled -> push metadata artifact -> enable. Returns False on name conflict."""
    name = AH_REPO_PREFIX + chart
    repo = {
        "name": name,
        "display_name": chart,
        "url": f"{OCI_URL_PREFIX}{chart}",
        "kind": 0,
        "disabled": True,
        "scanner_disabled": False,
    }
    status, body = http("POST", f"{AH_API}/repositories/org/{AH_ORG}", ah_headers(), repo, ok=(201,))
    if status != 201:
        summarize(f"  NEEDS REVIEW {chart}: registration failed ({status}): {body[:150]}")
        return False
    # The POST response body is empty; fetch the generated repositoryID.
    status, body = http(
        "GET",
        f"{AH_API}/repositories/search?org={AH_ORG}&kind=0&name={name}&_={int(time.time())}",
        ah_headers(),
    )
    matches = [r for r in json.loads(body, strict=False) if r["name"] == name] if status == 200 else []
    if not matches:
        summarize(f"  NEEDS REVIEW {chart}: registered but repositoryID not found")
        return False
    oras_push_metadata(chart, matches[0]["repository_id"])
    repo["disabled"] = False
    status, body = http("PUT", f"{AH_API}/repositories/org/{AH_ORG}/{name}", ah_headers(), repo, ok=(204,))
    if status not in (200, 204):
        summarize(f"  NEEDS REVIEW {chart}: enabling failed ({status}): {body[:150]}")
        return False
    return True


def delete_orphans(orphans, registered_count):
    cap = max(ORPHAN_CAP_ABS, int(registered_count * ORPHAN_CAP_FRACTION))
    if len(orphans) > cap:
        summarize(f"ABORT: {len(orphans)} orphans exceeds safety cap {cap} — refusing to delete; "
                  "check for a partial gsoci listing")
        sys.exit(1)
    for repo in orphans:
        if DRY_RUN:
            summarize(f"  would delete orphan {repo['name']} ({repo['url']})")
            continue
        status, body = http("DELETE", f"{AH_API}/repositories/org/{AH_ORG}/{repo['name']}", ah_headers(), ok=(204,))
        if status in (200, 204):
            summarize(f"  deleted orphan {repo['name']}")
        else:
            summarize(f"  NEEDS REVIEW: deleting {repo['name']} failed ({status}): {body[:150]}")
        time.sleep(THROTTLE_SECONDS)


def oras_login():
    user, password = os.environ.get("ACR_GSOCI_USERNAME"), os.environ.get("ACR_GSOCI_PASSWORD")
    if not user or not password:
        raise RuntimeError("ACR_GSOCI_USERNAME/PASSWORD must be set for the oras push")
    subprocess.run(
        ["oras", "login", REGISTRY, "--username", user, "--password-stdin"],
        input=password.encode(), check=True, capture_output=True,
    )


def main():
    charts = list_gsoci_charts()
    if not charts:
        summarize("ABORT: gsoci chart listing came back empty — refusing to reconcile")
        sys.exit(1)
    ah_repos = list_ah_repos()
    ah_by_chart = {r["url"][len(OCI_URL_PREFIX):]: r for r in ah_repos}

    missing = sorted(set(charts) - set(ah_by_chart))
    orphans = [ah_by_chart[c] for c in sorted(set(ah_by_chart) - set(charts))]
    limit = int(os.environ.get("LIMIT", "0"))
    if limit and len(missing) > limit:
        missing = missing[:limit]
    summarize(f"gsoci charts: {len(charts)} | registered on AH: {len(ah_repos)} | "
              f"to register: {len(missing)}{f' (limited to {limit})' if limit else ''} | "
              f"orphans: {len(orphans)}"
              + (" | DRY RUN" if DRY_RUN else ""))

    failures = 0
    if missing and not DRY_RUN:
        oras_login()
    for chart in missing:
        if DRY_RUN:
            summarize(f"  would register {chart}")
            continue
        if register_chart(chart):
            summarize(f"  registered {chart}")
        else:
            failures += 1
        time.sleep(THROTTLE_SECONDS)

    delete_orphans(orphans, len(ah_repos))

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a") as f:
            f.write("### artifacthub-sync\n```\n" + "\n".join(summary_lines) + "\n```\n")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
