{ config, lib, pkgs, ... }:
let
  cfg = config.services.mudcrabRunner;
  instances = {
    main = { number = 1; uid = cfg.uidBase; subid = cfg.subidBase; };
    pr1 = { number = 2; uid = cfg.uidBase + 1; subid = cfg.subidBase + 65536; };
    pr2 = { number = 3; uid = cfg.uidBase + 2; subid = cfg.subidBase + 131072; };
  } // lib.optionalAttrs (cfg.prInstances == 3) {
    pr3 = { number = 4; uid = cfg.uidBase + 3; subid = cfg.subidBase + 196608; };
  };
  nameOf = name: "mudcrab-${name}";
  args = name: instance: action: lib.escapeShellArgs ([ action name (toString instance.number) cfg.uplink (toString instance.uid) (toString instance.subid) ] ++ cfg.extraBlockedPublic);
  script = "${pkgs.bash}/bin/bash ${../scripts/ci/mudcrab-netns.sh}";
in {
  options.services.mudcrabRunner = {
    enable = lib.mkEnableOption "Mudcrab network boundary (not production ready)";
    uplink = lib.mkOption { type = lib.types.str; default = ""; description = "Verified host egress interface."; };
    extraBlockedPublic = lib.mkOption { type = lib.types.listOf lib.types.str; default = []; description = "Additional denied IPv4 addresses or CIDRs, including the home public address."; };
    uidBase = lib.mkOption { type = lib.types.ints.positive; default = 4100; description = "First of four dedicated UIDs; check for collisions before use."; };
    subidBase = lib.mkOption { type = lib.types.ints.positive; default = 400000; description = "First subordinate UID and GID; reserve four consecutive 65536-ID ranges."; };
    prInstances = lib.mkOption { type = lib.types.enum [ 2 3 ]; default = 2; };
  };
  config = lib.mkIf cfg.enable {
    assertions = [
      { assertion = false; message = "Mudcrab runner is incomplete and cannot be enabled in production."; }
      { assertion = cfg.uplink != ""; message = "Set a verified Mudcrab egress interface."; }
      { assertion = cfg.extraBlockedPublic != []; message = "Block the home public IP before use."; }
    ];
    virtualisation.podman.enable = true;
    users.groups = lib.mapAttrs' (name: _: lib.nameValuePair (nameOf name) {}) instances;
    users.users = lib.mapAttrs' (name: instance: lib.nameValuePair (nameOf name) {
      isSystemUser = true;
      uid = instance.uid;
      group = nameOf name;
      home = "/var/lib/${nameOf name}";
      createHome = true;
      subUidRanges = [{ startUid = instance.subid; count = 65536; }];
      subGidRanges = [{ startGid = instance.subid; count = 65536; }];
    }) instances;
    systemd.services = (lib.mapAttrs' (name: instance: lib.nameValuePair "mudcrab-netns@${name}" {
      description = "Mudcrab ${name} isolated network namespace";
      path = [ pkgs.coreutils pkgs.gawk pkgs.iproute2 pkgs.iptables pkgs.procps ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${script} ${args name instance "start"}";
        ExecStopPost = "${script} ${args name instance "stop"}";
      };
    }) instances) // (lib.mapAttrs' (name: instance: lib.nameValuePair "mudcrab-probe@${name}" {
      description = "Non-production network probe stub for ${name}";
      requires = [ "mudcrab-netns@${name}.service" ];
      after = [ "mudcrab-netns@${name}.service" ];
      path = [ pkgs.coreutils pkgs.gawk pkgs.iproute2 pkgs.iptables pkgs.procps ];
      serviceConfig = {
        User = nameOf name;
        Group = nameOf name;
        NetworkNamespacePath = "/run/netns/mc-${name}";
        Delegate = true;
        RuntimeDirectory = nameOf name;
        Environment = "XDG_RUNTIME_DIR=/run/${nameOf name}";
        ExecStartPre = "+${pkgs.util-linux}/bin/nsenter --net=/proc/1/ns/net -- ${script} ${args name instance "verify"}";
        ExecStart = "${pkgs.coreutils}/bin/sleep infinity";
      };
    }) instances);
  };
}
