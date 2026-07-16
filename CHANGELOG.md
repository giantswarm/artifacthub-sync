# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- fixed: cache-bust Artifact Hub API listings (CloudFront caches API GETs for 1h) and tolerate control characters in tracking-error messages.
- added: `LIMIT` env var to cap registrations per run, for staged rollouts.

- added: Initial reconciler — registers public gsoci charts on Artifact Hub (disabled→metadata artifact→enable), deletes orphaned registrations with guardrails, daily schedule + manual dispatch with dry-run. ([roadmap#3940](https://github.com/giantswarm/roadmap/issues/3940))
