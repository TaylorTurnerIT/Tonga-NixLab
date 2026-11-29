# Mudcrab runner network boundary

Status: draft. Production enablement is blocked by an unconditional assertion. No runner registration or job execution is configured.

This slice creates separate system users and subordinate ID ranges for one main instance and two or three PR instances. Each instance has a root-created network namespace and veth pair. Namespace output and forwarding rules deny private, link-local, Tailscale, multicast, gateway and configured extra public destinations. Host raw-table rules provide a second filter; host output owner rules are a backstop. IPv6 is disabled and denied. The default route is added after rule setup.

The Linux VM test is intended to exercise rootless Podman with host, pasta, and slirp4netns network modes. Stub command-order tests do not prove packet filtering. The VM results and security review remain required before this PR can become ready.

Before any later deployment, verify that the chosen UIDs and subordinate ranges do not overlap existing accounts, identify the active egress interface, and include the home public IP in the denied public addresses. Repeat network probes on the actual host, including after a Tailscale restart and firewall reload. Check cgroup delegation, system limits, free disk, quota support, the live `zaneyos-ci` unit and its Nix store paths, and the diff from the running system. No live checks have been performed.

Resource limits, quota storage, trust-class caches, registration, image pins, job admission, labels and switch-on instructions belong to later slices. The requested caches total 136 GB, leaving 14 GB under the 150 GB cap for images, layers and temporary data. Host free space is unknown.

The boundary does not prevent kernel or user-namespace escapes, CPU side channels, internet abuse, access to unblocked public-IP services, or data leaks through DNS resolvers.
