{
  config,
  lib,
  options,
  pkgs,
  ...
}: let
  cfg = config.my.server.base;
in {
  options.my.server.base = {
    enable = lib.mkEnableOption "shared base configuration for hosts";

    enableRsync = lib.mkEnableOption "rsync for file synchronization";

    enableZsh = lib.mkEnableOption "zsh shell";

    enableNetTools = lib.mkEnableOption "network troubleshooting tools (mtr, bind.dnsutils, tcpdump)";

    packages = lib.mkOption {
      type = with lib.types; listOf package;
      default = with pkgs; [
        curl
        wget
        xz
        zstd
        gnugrep
        gnused
        gawk
        gnutar
        python3
        vim
        htop
        jq
        lsof
        sudo
      ];
      description = "Base packages installed on managed hosts.";
    };
  };

  config =
    lib.mkIf cfg.enable (lib.mkMerge [
      {
        environment.systemPackages =
          cfg.packages
          ++ lib.optional cfg.enableRsync pkgs.rsync
          ++ lib.optional cfg.enableZsh pkgs.zsh
          ++ lib.optionals cfg.enableNetTools [
            pkgs.tcpdump
            pkgs.mtr
            pkgs.bind.dnsutils
          ];

        nix.settings = {
          experimental-features = lib.mkDefault ["nix-command" "flakes"];
          builders-use-substitutes = lib.mkDefault true;
        };
      }
      (lib.mkIf cfg.enableZsh {
        programs.zsh.enable = lib.mkDefault true;
      })
      (lib.optionalAttrs (options ? nix.optimise) {
        nix.optimise.automatic = lib.mkDefault true;
      })
    ]);
}
