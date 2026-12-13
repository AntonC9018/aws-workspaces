{ coder, fetchurl, stdenvNoCC }:
# Track the latest upstream Coder release; nixpkgs lags several minors behind.
let
  version = "2.40.1";
  releases = {
    x86_64-linux = { arch = "linux_amd64"; hash = "sha256-kE7U/9mCIYunM+BvKmKvltHWZ1+7j1dYzCTRXbHFO14="; };
    aarch64-linux = { arch = "linux_arm64"; hash = "sha256-uC4cVPvWLEjDacKs0jxbbp3kCAxYEoTspY6Ef0Jdaqg="; };
  };
  release = releases.${stdenvNoCC.hostPlatform.system};
in
coder.overrideAttrs {
  inherit version;
  src = fetchurl {
    url = "https://github.com/coder/coder/releases/download/v${version}/coder_${version}_${release.arch}.tar.gz";
    inherit (release) hash;
  };
}
