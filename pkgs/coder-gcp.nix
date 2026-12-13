{ callPackage }:
callPackage ./coder-aws.nix {
  name = "coder-gcp";
  entrypoint = "coder-gcp.py";
}
