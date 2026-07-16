# artifacthub-sync

Keeps [Artifact Hub](https://artifacthub.io/packages/search?org=giantswarm) in
sync with the public Giant Swarm charts in the `gsoci.azurecr.io` OCI registry.
Owned by [Team Honey Badger](https://github.com/orgs/giantswarm/teams/team-honeybadger);
context and history in [roadmap#3940](https://github.com/giantswarm/roadmap/issues/3940).

## How chart publishing to Artifact Hub works

Artifact Hub needs **one repository registration per chart** for OCI-based
Helm repositories, and once registered it **tracks new chart versions on its
own** by polling the registry (roughly every 30 minutes). Release pipelines
therefore need no Artifact Hub integration at all. The only recurring work is
registering charts that are new since the last run — which is what this
repository's scheduled [reconcile workflow](.github/workflows/reconcile.yaml)
does, daily:

1. List all chart repositories under `gsoci.azurecr.io/charts/giantswarm/`.
2. List all Helm repositories of the `giantswarm` Artifact Hub organization
   that point into that namespace.
3. Register the delta. Per chart, atomically:
   - `POST` the repository with `disabled: true`,
   - push an `artifacthub-repo.yml` metadata artifact to the chart's OCI path
     (tag `artifacthub.io`) containing the `repositoryID` — this yields the
     *Verified Publisher* badge — and an `ignore` rule hiding `-dev.*`
     pre-release versions,
   - `PUT` the repository to `disabled: false`.

   The disabled→push→enable sequence matters: Artifact Hub reads the metadata
   artifact during a repository's *first* tracker pass and skips repositories
   whose chart versions haven't changed, so a late artifact would leave the
   chart unverified until its next release.
4. Delete registrations whose chart no longer exists in gsoci. Guarded: only
   after a complete, non-empty registry listing, and never more than
   max(10, 10% of registrations) at once — a partial listing must not wipe
   the organization. Failures and name conflicts are reported in the job
   summary as `NEEDS REVIEW`, never retried blindly.

Charts built from private source repositories are pushed to
`gsociprivate.azurecr.io` by the release pipeline and can never appear here.

Chart *metadata quality* (chart-dir README, `artifacthub.io/license`,
`artifacthub.io/links`) is handled elsewhere: injected at package time by
[app-build-suite](https://github.com/giantswarm/app-build-suite) and scaffolded
for new charts by [template-app](https://github.com/giantswarm/template-app).

## Running manually

Use the workflow's *Run workflow* button (`dry_run` prints the plan without
changing anything), or locally:

```sh
export ARTIFACTHUB_API_KEY_ID=… ARTIFACTHUB_API_KEY_SECRET=…
export ACR_GSOCI_USERNAME=… ACR_GSOCI_PASSWORD=…
DRY_RUN=true python3 reconcile.py
```

## Secrets

Configured as repository Actions secrets — deliberately *not* in an org-wide
context, to keep the blast radius small:

| Secret | Purpose |
|---|---|
| `ARTIFACTHUB_API_KEY_ID` / `ARTIFACTHUB_API_KEY_SECRET` | API key of the Artifact Hub bot account (member of the `giantswarm` AH org); both headers must be sent on every call |
| `ACR_GSOCI_USERNAME` / `ACR_GSOCI_PASSWORD` | gsoci credentials for the registry catalog listing and the `oras push` of metadata artifacts |
