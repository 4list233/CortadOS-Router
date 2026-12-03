# Stage 1 task image (offline artifacts)

Canonical pins and hash: `tables/container-images.json` and
`cortados_router.container_images.{load_table,pins_hash,expected_label}`.
The stage 2 runner imports that module; no Docker subprocess or host state is read by it.
Schema v1 allows only `cortados-task`; invalid tables raise
`ValueError("invalid_container_images")`; unknown images raise `image_missing: <image>`.
Tests: `python3 -B -m unittest tests.test_container_images tests.test_host_capacity_measure`.

## Build later, on the host

```sh
scripts/container_image.sh build cortados-task
scripts/container_image.sh verify cortados-task
```

No Docker has been run by this change. See
[owner setup](../../docs/runbooks/CONTAINER-HOST-SETUP.md) and
[spike report](../../docs/runbooks/CONTAINER-SPIKE-REPORT.md).
The first build resolves `debian:12-slim` with Docker, records its registry digest
in the table **before** computing the label, and builds from that digest.
Review/commit that table diff; other hosts must use the same committed table.
Subsequent builds never move that digest automatically. Verification refuses pending
digests and stale/missing labels. Labels attest configuration, not independent provenance.

The build context is only this directory (not the private checkout or host home).
Both arm64 and amd64 use the same Dockerfile. Build on the target host; Node's Docker
`TARGETARCH` mapping selects the checksum and maps amd64 to Node's x64 name.
On Windows use Linux amd64 containers under WSL2, not Windows containers; the
RTX3060 is not required by this CPU-only image. Architecture-specific image IDs
will differ. Both native builds remain unproven; see the recovery handback and
owner checklist in the spike report, including the base index/platform check.

## Provenance and package policy

- Base: [official Debian image](https://hub.docker.com/_/debian), `12-slim`;
  digest is deliberately `pending-first-build` until the first authorized build.
  An anonymous registry lookup could not be completed under the worker's shell policy.
- Node **22.23.5**: [official checksums](https://nodejs.org/dist/v22.23.5/SHASUMS256.txt).
  arm64: `2babb9eb5264860d540849f4b064a6fbdebcdc323657d9d382ce23d313fd5e09`;
  x64: `cdeb8670a0c81f51b4dc4ac61919f9b1ad917b304bf8221eb939570663d240f8`.
  Downloaded tarballs are checked before extraction.
- Claude Code **2.1.333**, confirmed with the host's `claude --version`.
  [Anthropic's official setup docs](https://code.claude.com/docs/en/setup#install-with-linux-package-managers)
  now document a **signed apt repository**. We use that, **not npm**.
  The signing key fingerprint is pinned and checked before apt trusts it:
  `31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE`.
  The exact Debian package revision is **2.1.333-1**, independently confirmed in
  both [arm64](https://downloads.claude.ai/claude-code/apt/latest/dists/latest/main/binary-arm64/Packages)
  and [amd64](https://downloads.claude.ai/claude-code/apt/latest/dists/latest/main/binary-amd64/Packages) catalogs.
  Apt verifies the repository and the exact version is required; an unavailable
  historical version fails the build, never falls back to latest.
- Direct Debian package versions came from the signed bookworm main catalog,
  [arm64 Packages](https://deb.debian.org/debian/dists/bookworm/main/binary-arm64/Packages.xz),
  read 2026-12-01. Apt verifies repository signatures. Direct packages are exact-pinned;
  transitive packages are resolved by Debian apt, **not a complete reproducible snapshot**.
  If repositories retire a version, make a reviewed pin update; do not drop the version.
  curl is needed by the spike, util-linux/coreutils provide setsid/nohup,
  gnupg verifies the Anthropic key, and xz-utils extracts Node.
  No GitHub CLI or GitHub credentials are present. GitHub access will require #76's broker;
  offline acceptance reads the mounted checkout.

Runtime is uid/gid 1000 `cortados`; no privileged entrypoint or writable rootfs
is required. The launcher must provide writable task/workspace and temporary mounts.
`CMD /bin/true` is intentionally inert: stage 2 replaces it with router
`--container-init` as PID 1. Updates are disabled; pin updates require review.

## Capacity measurement

`scripts/host_capacity_measure.py` is a read-only macOS sampler with pure parsers,
not an admission controller. It reads sysctl, ps and cwd via lsof, groups RSS
without exposing command arguments, and prints a proposal and uncertainty counts.
The owner's D5 host settings remain authoritative; sampled proposals do not change them.
No existing container implementation was present in the repository's code map;
these two modules are new canonical owners, not alternate launch/capacity policies.
