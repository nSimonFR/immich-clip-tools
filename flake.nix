{
  description = "Tools for Immich built on the CLIP embeddings it already computes";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    let
      # The NixOS module is system-independent, so it lives outside eachSystem.
      # A consumer does `imports = [ inputs.immich-clip-filter.nixosModules.default ]`
      # and gets `services.immich-clip-filter.*` — the same shape sure-nix,
      # airtrail-nix and ryot-nix use.
      moduleOutputs = {
        nixosModules.default = import ./nix/module.nix self;
        overlays.default = final: prev: {
          immich-clip-filter = final.callPackage ./nix/package.nix { };
          immich-clip-plugin = final.callPackage ./nix/plugin.nix { src = ./plugin; };
        };
      };
    in
    moduleOutputs // flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs { inherit system; };
        immich-clip-filter = pkgs.callPackage ./nix/package.nix { };
        immich-clip-plugin = pkgs.callPackage ./nix/plugin.nix { src = ./plugin; };
      in
      {
        packages = {
          default = immich-clip-filter;
          immich-clip-tools = immich-clip-filter;
          # The name before the rename; nix/module.nix and consumers still use it.
          inherit immich-clip-filter immich-clip-plugin;
        };

        # `nix flake check` runs the unit suite. Only the unit suite: the
        # integration one needs a live Immich, which a Nix sandbox has no business
        # starting.
        checks = {
          unit = immich-clip-filter;
          plugin = immich-clip-plugin;
          # The file the module writes, read back by the program that uses it.
          module-config = pkgs.runCommand "module-config" {
            nativeBuildInputs = [ (pkgs.python3.withPackages (_: [ ])) ];
            # Not nixosSystem: with these stubs it also evaluates on a Mac.
            IMMICH_CLIP_CONFIG = (nixpkgs.lib.evalModules {
              specialArgs = { inherit pkgs; };
              modules = [
                self.nixosModules.default
                {
                  options =
                    let any = nixpkgs.lib.mkOption { type = nixpkgs.lib.types.anything; };
                    in {
                      systemd = any;
                      environment = any;
                      assertions = any;
                      services.immich.environment = any;
                    };
                }
                {
                  services.immich-clip-filter = {
                    enable = true;
                    keyFile = "/key";
                    clipModel = "m";
                    autoStack = {
                      enable = true;
                      mode = "review";
                      copies = true;
                      review.url = "https://h";
                      notify.command = [ "tell" ];
                      notify.webhookFile = "/hook";
                    };
                  };
                }
              ];
            }).config.systemd.services.immich-clip-filter.environment.IMMICH_CLIP_CONFIG;
          } ''
            grep -q 'webhook_file = "/hook"' "$IMMICH_CLIP_CONFIG"
            PYTHONPATH=${./src} python3 -c '
            from immich_clip.config import load
            c = load()
            got = (c.stack_copies, c.stack_mode, c.review_port, c.review_url, c.notify_command)
            assert got == (True, "review", 8352, "https://h", ("tell",)), got'
            touch $out
          '';
        };

        devShells.default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (ps: [ ps.pytest ps.psycopg2 ps.pillow ]))
            pkgs.extism-js
            pkgs.binaryen
          ];
          shellHook = ''
            export PYTHONPATH="$PWD/src:$PWD/tests:$PYTHONPATH"
            echo "pytest tests/unit            — offline, a second"
            echo "./plugin/build.sh            — builds dist/plugins/clip-filter"
            echo "see tests/integration/README.md for the rest"
          '';
        };
      });
}
