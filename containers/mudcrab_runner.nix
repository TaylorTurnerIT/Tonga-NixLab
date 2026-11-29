{ config, lib, pkgs, ... }:
let
  cfg = config.services.mudcrabRunner;
  netnsUnits = lib.mapAttrs' (name: number:
    let
      args = action: lib.escapeShellArgs ([ action name (toString number) cfg.networkUplink ] ++ cfg.extraBlockedPublic);
      script = "${pkgs.bash}/bin/bash ${../scripts/ci/mudcrab-netns.sh}";
    in lib.nameValuePair "mudcrab-netns@${name}" {
      description = "Mudcrab runner isolated network namespace ${name} (incomplete)";
      path = [ pkgs.iproute2 pkgs.iptables pkgs.procps ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${script} ${args "start"}";
        ExecStopPost = "${script} ${args "stop"}";
      };
    }) { main = 1; pr1 = 2; pr2 = 3; pr3 = 4; };
in {
  options.services.mudcrabRunner = {
    enable = lib.mkEnableOption "isolated ephemeral Mudcrab GitHub Actions runner";
    image = lib.mkOption { type = lib.types.str; default = "ghcr.io/mudcrab-team/ci-runner:ubuntu-24.04@sha256:REPLACE_WITH_VERIFIED_DIGEST"; };
    runnerVersion = lib.mkOption { type = lib.types.str; default = "2.330.0"; };
    hostCores = lib.mkOption { type = lib.types.ints.positive; default = 8; };
    hostMemoryGiB = lib.mkOption { type = lib.types.ints.positive; default = 48; };
    cpus = lib.mkOption { type = lib.types.ints.positive; default = 8; };
    memoryGiB = lib.mkOption { type = lib.types.ints.positive; default = 48; };
    processLimit = lib.mkOption { type = lib.types.ints.positive; default = 4096; };
    maxInstances = lib.mkOption { type = lib.types.enum [ 1 2 3 ]; default = 1; };
    diskDevice = lib.mkOption { type = lib.types.str; default = "/dev/disk/by-label/MUDBCRAB-CI"; };
    diskQuotaGiB = lib.mkOption { type = lib.types.ints.positive; default = 14; };
    cacheRoot = lib.mkOption { type = lib.types.str; default = "/var/lib/mudcrab-ci/cache"; };
    cacheSccacheGiB = lib.mkOption { type = lib.types.ints.positive; default = 3; };
    cacheCargoGiB = lib.mkOption { type = lib.types.ints.positive; default = 2; };
    networkName = lib.mkOption { type = lib.types.str; default = "mudcrab-ci-isolated"; };
    networkUplink = lib.mkOption { type = lib.types.str; default = ""; description = "Host egress interface, verified before use."; };
    extraBlockedPublic = lib.mkOption { type = lib.types.listOf lib.types.str; default = [ ]; description = "Public IP addresses and networks to deny, including the home public IP."; };
    proxyAddress = lib.mkOption { type = lib.types.str; default = "10.254.0.1"; };
    privateCidrs = lib.mkOption { type = lib.types.listOf lib.types.str; default = [ "10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" "100.64.0.0/10" ]; };
    lanCidrs = lib.mkOption { type = lib.types.listOf lib.types.str; default = [ ]; };
    hostAddresses = lib.mkOption { type = lib.types.listOf lib.types.str; default = [ ]; };
    networkIsolationVerified = lib.mkOption { type = lib.types.bool; default = false; };
    quotaFilesystemVerified = lib.mkOption { type = lib.types.bool; default = false; };
    subidsVerified = lib.mkOption { type = lib.types.bool; default = false; };
    cgroupDelegationVerified = lib.mkOption { type = lib.types.bool; default = false; };
    appKeyFile = lib.mkOption { type = lib.types.str; default = "/run/secrets/mudcrab_github_app_key"; };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      { assertion = false; message = "Mudcrab runner is incomplete; it cannot be enabled until isolation, registration, and storage are implemented and tested."; }
      { assertion = cfg.image != "ghcr.io/mudcrab-team/ci-runner:ubuntu-24.04@sha256:REPLACE_WITH_VERIFIED_DIGEST" && lib.hasInfix "@sha256:" cfg.image; message = "Mudcrab runner image must use a verified digest."; }
      { assertion = cfg.cpus <= cfg.hostCores && cfg.memoryGiB <= cfg.hostMemoryGiB && cfg.maxInstances == 1; message = "Runner resources exceed the verified shared budget; concurrency remains one until requalified."; }
      { assertion = cfg.cacheSccacheGiB + cfg.cacheCargoGiB + 2 <= cfg.diskQuotaGiB && cfg.diskQuotaGiB <= 150; message = "Runner caches, image, and temporary data exceed the disk quota."; }
      { assertion = cfg.networkIsolationVerified && cfg.quotaFilesystemVerified && cfg.subidsVerified && cfg.cgroupDelegationVerified; message = "Host qualification gates are incomplete; keep the Mudcrab runner disabled."; }
    ];

    sops.secrets.mudcrab_github_app_key = { owner = "root"; mode = "0400"; };
    systemd.services = netnsUnits // { mudcrab-ci-main = {
      description = "Ephemeral rootless Mudcrab CI runner (main)";
      wantedBy = [ ];
      after = [ "network-online.target" ];
      serviceConfig = {
        User = "mudcrab-ci"; Group = "mudcrab-ci"; WorkingDirectory = "/var/lib/mudcrab-ci";
        Slice = "mudcrab-ci.slice"; Type = "oneshot"; RemainAfterExit = false;
        CPUQuota = "${toString (cfg.cpus * 100)}%"; MemoryMax = "${toString cfg.memoryGiB}G";
        TasksMax = toString cfg.processLimit; NoNewPrivileges = true; PrivateTmp = true;
        ProtectSystem = "strict"; ProtectHome = true; RestrictSUIDSGID = true;
        ReadOnlyPaths = [ cfg.appKeyFile ]; ReadWritePaths = [ cfg.cacheRoot ];
        ExecStart = "${pkgs.coreutils}/bin/false";
      } // (lib.mkIf false { });
    }; };
    systemd.slices.mudcrab-ci = {
      description = "Aggregate resource budget for Mudcrab runner";
      sliceConfig = { CPUQuota = "${toString (cfg.cpus * 100)}%"; MemoryMax = "${toString cfg.memoryGiB}G"; TasksMax = toString cfg.processLimit; CPUWeight = 10; };
    };
    users.users.mudcrab-ci = { isSystemUser = true; group = "mudcrab-ci"; home = "/var/lib/mudcrab-ci"; createHome = true; };
    users.groups.mudcrab-ci = { };
    systemd.tmpfiles.rules = [ "d /var/lib/mudcrab-ci 0700 mudcrab-ci mudcrab-ci - -" "d ${cfg.cacheRoot} 0700 mudcrab-ci mudcrab-ci - -" ];
  };
}
