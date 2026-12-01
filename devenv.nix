{ pkgs, ... }:
{
  name = "browser-sessions";

  # Stacks come from devenv.stacks.nix, pulled in by devenv.yaml. Put
  # project-specific tools here; machine-only settings go in devenv.local.nix.

  # Install pyproject.toml (with the dev group) into the venv on shell entry.
  languages.python.uv.sync.enable = true;
  languages.python.uv.sync.allGroups = true;

  # What the container image gets from apt, so `run` works locally without Docker.
  packages = with pkgs; [
    xvfb
    x11vnc
    xdotool
    xclip
    novnc
  ];

  # Browsers from nixpkgs: the ones pip's Playwright downloads cannot run on NixOS.
  # pyproject.toml pins `playwright` to the version of this playwright-driver.
  env.PLAYWRIGHT_BROWSERS_PATH = "${pkgs.playwright-driver.browsers}";
  env.PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS = "true";
  # pip's Playwright bundles a Node binary that can't run on NixOS either.
  env.PLAYWRIGHT_NODEJS_PATH = "${pkgs.nodejs}/bin/node";
  env.BWS_NOVNC_DIR = "${pkgs.novnc}/share/webapps/novnc";
  env.BWS_DATA_DIR = "./.data";

  base.commands.run = [ "python -m browser_sessions" ];

  # `deploy patch|minor|major` tags main; .github/workflows/release.yaml publishes it.
  base.release.enable = true;
}
