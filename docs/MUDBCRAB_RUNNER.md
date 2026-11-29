# Mudcrab runner proposal

Status: disabled and not qualified. The host facts below are parameters because the live host was not inspected.

`containers/mudcrab_runner.nix` declares a disabled-by-default resource envelope and explicit qualification inputs. Its placeholder image digest and false launch command prevent accidental activation. This file is a scaffold, not a runnable GitHub runner implementation.

## Current parameters

The defaults reserve up to 8 host cores, 48 GiB memory, one job, and a 14 GiB dedicated quota. Cache defaults are 3 GiB for sccache and 2 GiB for Cargo, leaving 2 GiB for image and temporary data. These are provisional values. The requested two cache budgets total 136 GB, leaving 14 GB under the 150 GB total limit. Actual host free space is unverified.

Set `hostCores`, `hostMemoryGiB`, `diskDevice`, `diskQuotaGiB`, `maxInstances`, `networkName`, `proxyAddress`, `privateCidrs`, `lanCidrs`, and `hostAddresses` from measured host values. The current module does not provision a quota filesystem or enforce firewall rules. It refuses enablement unless verification flags are set, but those flags are operator assertions, not live checks.

## Admission and credentials

The standalone admission program accepts `push` to `main` for `Mudcrab-Team/mudcrab` and same-repository `pull_request` events authored by `TaylorTurnerIT`. It denies forks, other authors, manual dispatch, and other repositories. Tests execute the program directly. It is not yet installed or connected to a runner, so it does not currently enforce admission. The runner needs separate `mudcrab-main` and `mudcrab-pr` labels, profiles, and cache ownership. Do not share caches across trust classes.

Use a root-owned SOPS GitHub App private key with mode `0400`. Current GitHub documentation says repository runner registration with an App requires repository Administration permission. Organization-level registration requires organization self-hosted runners permission. The team must confirm the intended scope and least-privilege permission before provisioning. GitHub documents ephemeral registration as one job followed by automatic de-registration. It does not itself delete local data or guarantee cleanup after host failure.

GitHub documents `JOB_STARTED` as a synchronous hook that runs as the runner service account before a job. It receives `GITHUB_EVENT_PATH`, and a nonzero exit fails the job. This can provide event admission only after the runner has accepted a job; it is not equivalent to scheduler-side admission or a runner-group policy. The hook must live outside the runner application directory. It still needs adversarial tests for missing or malformed payloads, unexpected event types, actor and head repository mismatch, and failure behavior. Runner-group repository policies should also limit the runner to the Mudcrab repository.

References checked on 2026-11-28:

- [Self-hosted runner authentication and ephemeral runners](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)
- [Runner scripts and hooks](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/run-scripts)
- [Runner group repository access policy](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access)
- [REST API runner registration permissions](https://docs.github.com/en/rest/actions/self-hosted-runners)

## Host-enforced network boundary

The requested denial set includes loopback, link-local and metadata addresses, private IPv4, actual LAN ranges, host addresses, Tailscale `100.64.0.0/10`, and IPv6. A container proxy environment variable is not an enforcement boundary because job code can ignore it. Rootless Podman networking can involve host-side helpers, so a container-local firewall alone is not sufficient evidence. The plan requires a host-controlled gateway, trusted-side DNS resolution, redirect checks, and negative tests from inside a job. This repository has no qualified gateway implementation or measured LAN/host address inventory. Therefore, the secure network policy cannot be implemented from current evidence without inventing an unverified control.

The selected design uses one root-created network namespace and veth pair per instance. `scripts/ci/mudcrab-netns.sh` and the corresponding units are an incomplete setup draft. Its stub tests verify command ordering and failure before route creation; they do not test kernel packet filtering. The draft still needs startup rule verification, an owner backstop, restart and cleanup qualification, and Linux VM tests. The module cannot be enabled while these controls are incomplete.

## Pre-deploy gates

Keep the service disabled until all gates pass:

1. Read active host generation, user management mode, cgroup v2 delegation, subuid/subgid ranges, and free space. Check that the service identity has unique ranges and no unrelated access.
2. Provision a dedicated quota-backed filesystem or logical volume. Bound runner storage, images, writable layers, temporary files, and both trust-class caches under a total maximum of 150 GB. Do not mount host sockets or service directories.
3. Build the exact Ubuntu 24.04 x86_64 image and runner release from verified digests and checksums. Confirm tools needed by the current CI workflow. The current image reference is intentionally a placeholder.
4. Qualify a host-enforced egress gateway. From an actual job, prove public required endpoints work and host, LAN, Tailscale, metadata, private, link-local, loopback, and IPv6 targets fail. Confirm DNS and redirect handling cannot bypass the policy.
5. Measure effective service and container CPU, memory, process, disk, and cache limits. Keep concurrency at one. Raise it only after proving aggregate limits remain 8 CPU and 48 GiB.
6. Read the live `zaneyos-ci` systemd unit with `systemctl cat zaneyos-ci.service` and `systemctl show zaneyos-ci.service -p FragmentPath -p ExecStart -p Environment`. Record every `/nix/store/...` path from that output and inspect its references with `nix-store -q --references <store-path>`. Compare those unit fields and reference sets before and after the proposed build. Compare `nix eval --raw .#nixosConfigurations.homelab.config.system.build.toplevel.drvPath` on this tree and `master`, then inspect each derivation's references. These checks are read-only. Do not switch or operate a live service.
7. Inspect the live-system diff and confirm the disabled module creates no user, unit, filesystem, firewall, or secret deployment change. Register only after the above checks, with an organization-scoped App and an approved test window.

The repository's present CI workflow uses GitHub-hosted `ubuntu-24.04` runners. The offline test checks that routing contract and does not edit the Mudcrab repository. Workflow routing changes require a separate authorized change there.
