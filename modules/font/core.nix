{pkgs, ...}: {
  # Icon font for editors and status bars. Text fonts belong in the inventory.
  fonts.packages = [
    pkgs.nerd-fonts.symbols-only
  ];
}
