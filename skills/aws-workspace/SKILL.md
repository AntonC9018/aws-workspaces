---
name: aws-workspace
description: Offload builds and commands to Coder-managed AWS or Google Cloud workers with bounded jobs, persistent disks, explicit source/result transfer, and cleanup.
---

# Cloud workspaces (`coder-aws` / `coder-gcp`)

Default to `coder-aws`; use `coder-gcp` (same commands) only when asked. OCI (`coder-oci`) is
disabled and only lists or deletes leftovers. If not on PATH, `realpath` this skill dir, go two dirs
up, and run `nix run <dir>#coder-aws --` (`#coder-gcp`). If local Coder refuses connection, run
`coder-trial start`.

## Sizes (smallest RAM-fitting; never expose publicly)

- AWS (`x86_64`, `--disk-gb` 30–100, default 30): `t3.small` (2v/2G, default),
  `c7i-flex.large` (2v/4G), `m7i-flex.large` (2v/8G), `c7i-flex.xlarge` (4v/8G),
  `m7i-flex.xlarge` (4v/16G).
- GCP (`x86_64`, `--disk-gb` 30–100, default 30): `e2-small` (2v/2G, default), `e2-medium`
  (2v/4G), `e2-standard-2` (2v/8G), `e2-standard-4` (4v/16G), `e2-standard-8` (8v/32G).
  `coder-gcp usage` shows spend; past `gcp_spend_cap_usd` it refuses work (ask before raising it).

## Lifecycle and rules

```sh
coder-aws list --all
coder-aws create NAME [--instance-type SIZE] [--disk-gb N] [--image IMG] [--manifest FILE] [--thread-id ID] [--keep]
coder-aws run NAME [--project KEY] [--timeout 3600] [--wait] -- bash -c 'make build'
coder-aws fetch NAME && coder-aws delete NAME
```

Also: `status`, `wait`, `logs`, `extend`, `hold`, `stop`, `resume`, `connect`,
`keep [--off]`, `gc`, `links`.

- **Always `delete NAME`** after fetching/verifying unless asked to keep (`stop` bills disks;
  unkept stopped workers auto-delete after 24h).
- Default timeout **300s**; pass finite `--timeout`. One detached job/worker; wrap shell syntax in
  `bash -c '...'`; use `--wait`/`wait`/`logs` (not SSH polling). Finished jobs drop to a 5m lease.
- `extend --timeout SEC` needs an active job; use `hold --timeout SEC` for idle/previews; `resume`
  takes no `--timeout` (follow with `hold`). SSH/editors do not renew leases.
- T3 tasks: pass `--thread-id` from `t3_thread_configure` (never `CODEX_THREAD_ID`); include
  printed Coder link in reply; never use PR-linking tools; never overwrite a reused worker's thread.
- Keep AWS/GCP/GitHub/Unity keys local.

## References (load only when needed)

- `references/manifests-and-transfer.md`: manifest JSON, `plan`/`sync`/`fetch`, submodules, binary
  SSH transfer, GitHub `authorize`/push.
- `references/images-and-unity.md`: custom images (`images`, `bake-image`, `delete-image`,
  `.coder-images/*.json`) and Unity Personal (`authorize-unity [--login|--return]`).
