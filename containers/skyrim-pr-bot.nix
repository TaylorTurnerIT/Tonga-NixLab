{ config, lib, ... }:

let
  cfg = config.services.skyrimPrBot;
in
{
  options.services.skyrimPrBot = {
    enable = lib.mkEnableOption "Skyrim research PR bot OCI container";

    image = lib.mkOption {
      type = lib.types.str;
      default = "localhost/skyrim-pr-bot:2026.12.25";
      description = "Pinned local OCI image reference for the Skyrim research PR bot.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/skyrim-pr-bot";
      description = "Host directory mounted read-write as /var/lib/skyrim-pr-bot inside the container.";
    };

    ghTokenSecretName = lib.mkOption {
      type = lib.types.str;
      default = "skyrim_pr_bot_gh_token";
      description = "Name of the SOPS secret containing the GitHub token for the PR bot.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = !(lib.hasSuffix ":latest" cfg.image);
        message = "services.skyrimPrBot.image must use a pinned tag or digest, not :latest.";
      }
    ];

    sops.secrets.${cfg.ghTokenSecretName} = {
      owner = "root";
      mode = "0400";
    };

    systemd.tmpfiles.rules = [
      "d ${cfg.stateDir} 0700 root root - -"
      "d ${cfg.stateDir}/home 0700 root root - -"
      "d ${cfg.stateDir}/gh-config 0700 root root - -"
      "d ${cfg.stateDir}/config 0700 root root - -"
      "d ${cfg.stateDir}/checkout 0700 root root - -"
      "d ${cfg.stateDir}/bot-source 0700 root root - -"
      "d ${cfg.stateDir}/inputs 0700 root root - -"
      "d ${cfg.stateDir}/ghidra-project 0700 root root - -"
      "d ${cfg.stateDir}/toolchains 0700 root root - -"
      "d ${cfg.stateDir}/verifier-work 0700 root root - -"
      "d ${cfg.stateDir}/wineprefix 0700 root root - -"
    ];

    virtualisation.oci-containers.containers.skyrim-pr-bot = {
      image = cfg.image;
      autoStart = true;
      extraOptions = [
        "--memory=16g"
        "--cpus=6"
        "--stop-timeout=30"
        "--init"
        "--security-opt=no-new-privileges:true"
        "--cap-drop=ALL"
      ];
      volumes = [
        "${cfg.stateDir}:/var/lib/skyrim-pr-bot"
        "${cfg.stateDir}/inputs:/var/lib/skyrim-pr-bot/inputs:ro"
        "${cfg.stateDir}/toolchains:/var/lib/skyrim-pr-bot/toolchains:ro"
        "${config.sops.secrets.${cfg.ghTokenSecretName}.path}:/run/secrets/skyrim-pr-bot-gh-token:ro"
      ];
      environment = {
        HOME = "/var/lib/skyrim-pr-bot/home";
        GH_CONFIG_DIR = "/var/lib/skyrim-pr-bot/gh-config";
        SKYRIM_PR_BOT_STATE_ROOT = "/var/lib/skyrim-pr-bot";
        SKYRIM_PR_BOT_CONFIG = "/var/lib/skyrim-pr-bot/config/service.toml";
        SKYRIM_PR_BOT_GH_TOKEN_FILE = "/run/secrets/skyrim-pr-bot-gh-token";
        SR_REVIEW_BACKEND = "agy";
        WINEDEBUG = "-all";
        WINEDLLOVERRIDES = "mscoree,mshtml=";
      };
    };

    systemd.services.podman-skyrim-pr-bot.serviceConfig = {
      Restart = lib.mkForce "always";
      RestartSec = lib.mkForce "30s";
    };
  };
}
