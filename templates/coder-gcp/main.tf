terraform {
  required_providers {
    google = { source = "hashicorp/google", version = "8.12.0" }
    coder  = { source = "coder/coder", version = "2.18.0" }
  }
}

# Credentials come from Application Default Credentials of the user running Coder.
provider "google" {
  project = var.project
  region  = var.region
  zone    = var.zone
}
provider "coder" {}

variable "project" { type = string }
variable "region" { type = string }
variable "zone" { type = string }
variable "network" { type = string }
variable "subnetwork" { type = string }
variable "base_image" { type = string }
variable "max_run_hours" { type = string }
variable "managed_by" { type = string }
variable "managed_by_label" { type = string }
variable "coder_url" { type = string }

variable "ssh_public_key" { type = string }
variable "ssh_cidr" { type = string }
variable "agent_name" { type = string }
variable "agent_email" { type = string }

data "coder_workspace" "me" {}
data "coder_workspace_owner" "me" {}

data "coder_parameter" "t3_thread_id" {
  name         = "t3_thread_id"
  display_name = "Creating T3 thread ID"
  description  = "The T3 app thread ID, not the provider's native session ID. Leave blank for manual workspaces."
  type         = "string"
  default      = ""
  mutable      = true
}

data "coder_parameter" "t3_thread_url" {
  name         = "t3_thread_url"
  display_name = "Creating T3 thread link"
  type         = "string"
  default      = ""
  mutable      = true
}

data "coder_parameter" "keep_workspace" {
  name         = "keep_workspace"
  display_name = "Exempt from automatic stopped-workspace deletion"
  description  = "Set at creation; toggle later with coder-gcp keep [--off] NAME."
  type         = "string"
  default      = "false"
  mutable      = false
}

data "coder_parameter" "disk_gb" {
  name         = "disk_gb"
  display_name = "Boot disk size (GiB)"
  description  = "Balanced persistent disk size (30–100 GiB)."
  type         = "number"
  default      = "30"
  mutable      = false
  validation {
    min = 30
    max = 100
  }
}

data "coder_parameter" "image_id" {
  name         = "image_id"
  display_name = "Custom private image"
  description  = "Optional projects/PROJECT/global/images/NAME (blank uses the base Ubuntu 24.04 image)."
  type         = "string"
  default      = ""
  mutable      = false
}

data "coder_parameter" "instance_type" {
  name         = "instance_type"
  display_name = "Machine size"
  description  = "Choose for actual RAM needs; usage draws down the monthly Google Cloud credit."
  default      = "e2-small"
  mutable      = false
  option {
    name  = "Smoke check — 2 shared vCPU / 2 GiB (e2-small)"
    value = "e2-small"
  }
  option {
    name  = "Build — 2 shared vCPU / 4 GiB (e2-medium)"
    value = "e2-medium"
  }
  option {
    name  = "Build — 2 vCPU / 8 GiB (e2-standard-2)"
    value = "e2-standard-2"
  }
  option {
    name  = "Heavy build — 4 vCPU / 16 GiB (e2-standard-4)"
    value = "e2-standard-4"
  }
  option {
    name  = "Heavy build — 8 vCPU / 32 GiB (e2-standard-8)"
    value = "e2-standard-8"
  }
}

locals {
  workspace_id  = data.coder_workspace.me.id
  network_tag   = "coder-${local.workspace_id}"
  workspace_url = "${var.coder_url}/@${data.coder_workspace_owner.me.name}/${data.coder_workspace.me.name}"
  # Labels only accept lowercase [a-z0-9_-]; free-form controller tags live in metadata.
  labels = {
    managed_by     = var.managed_by_label
    created_via    = "coder"
    workspace_id   = local.workspace_id
    owner_id       = data.coder_workspace_owner.me.id
    instance_size  = data.coder_parameter.instance_type.value
    keep_workspace = data.coder_parameter.keep_workspace.value
  }
  origin_metadata = merge({
    CreatedVia        = "Coder"
    CoderWorkspaceURL = local.workspace_url
    }, data.coder_parameter.t3_thread_id.value == "" ? {} : {
    T3ThreadId  = data.coder_parameter.t3_thread_id.value
    T3ThreadURL = data.coder_parameter.t3_thread_url.value
  })
}

resource "google_compute_firewall" "ssh" {
  name          = "${local.network_tag}-ssh"
  network       = var.network
  description   = "ManagedBy=${var.managed_by}: SSH from the controller only"
  direction     = "INGRESS"
  source_ranges = [var.ssh_cidr]
  target_tags   = [local.network_tag]
  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
  lifecycle {
    # The controller retargets this rule when its public IPv4 changes.
    ignore_changes = [source_ranges]
  }
}

resource "coder_agent" "dev" {
  arch = "amd64"
  os   = "linux"
  auth = "token"
  metadata {
    key          = "memory"
    display_name = "RAM"
    script       = "coder stat mem"
    interval     = 10
    timeout      = 2
  }
  metadata {
    key          = "disk"
    display_name = "Disk"
    script       = "coder stat disk --path /home/ubuntu"
    interval     = 60
    timeout      = 2
  }
}

resource "google_compute_instance" "workspace" {
  name                      = local.network_tag
  machine_type              = data.coder_parameter.instance_type.value
  zone                      = var.zone
  desired_status            = data.coder_workspace.me.transition == "start" ? "RUNNING" : "TERMINATED"
  allow_stopping_for_update = true
  tags                      = [local.network_tag]
  labels                    = local.labels

  boot_disk {
    auto_delete = true
    initialize_params {
      image  = data.coder_parameter.image_id.value != "" ? data.coder_parameter.image_id.value : var.base_image
      size   = tonumber(data.coder_parameter.disk_gb.value)
      type   = "pd-balanced"
      labels = { managed_by = var.managed_by_label, workspace_id = local.workspace_id }
    }
  }

  network_interface {
    subnetwork = var.subnetwork
    access_config {}
  }

  scheduling {
    # Backstop independent of the laptop and the guest lease: stop after a bounded run.
    instance_termination_action = "STOP"
    max_run_duration {
      seconds = tonumber(var.max_run_hours) * 3600
    }
  }

  metadata = merge(local.origin_metadata, {
    "enable-oslogin"         = "FALSE"
    "block-project-ssh-keys" = "TRUE"
    "ssh-keys"               = "ubuntu:${trimspace(var.ssh_public_key)}"
    "user-data-encoding"     = "base64"
    "user-data" = base64gzip("#cloud-config\n${jsonencode({
      users = [{
        name                = "ubuntu"
        groups              = ["adm", "sudo"]
        sudo                = "ALL=(ALL) NOPASSWD:ALL"
        shell               = "/bin/bash"
        lock_passwd         = true
        ssh_authorized_keys = [trimspace(var.ssh_public_key)]
      }]
      package_update = true
      packages       = ["git", "rsync", "curl", "python3", "zsh"]
      write_files = [
        { path = "/usr/local/bin/workspace-lease", permissions = "0755", content = file("${path.module}/workspace_lease.py") },
        { path = "/usr/local/bin/workspace-job", permissions = "0755", content = file("${path.module}/workspace_job.py") },
        { path = "/usr/local/bin/workspace-transfer", permissions = "0755", content = file("${path.module}/workspace_transfer.py") },
        { path = "/usr/local/bin/workspace-github-credential", permissions = "0755", content = file("${path.module}/github_credential.py") },
        { path = "/etc/profile.d/agent-git.sh", content = file("${path.module}/agent-env.sh") },
        { path = "/home/ubuntu/.gitconfig", owner = "ubuntu:ubuntu", defer = true, content = "[user]\n\tname = ${var.agent_name}\n\temail = ${var.agent_email}\n[credential \"https://github.com\"]\n\thelper = /usr/local/bin/workspace-github-credential\n\tuseHttpPath = true\n[pull]\n\trebase = true\n[push]\n\tautoSetupRemote = true\n" },
        { path = "/etc/systemd/system/coder-workspace.service", permissions = "0600", content = <<-UNIT
          [Unit]
          Description=Coder workspace agent
          After=network-online.target cloud-final.service
          [Service]
          User=ubuntu
          Environment=HOME=/home/ubuntu AGENT=1 BASH_ENV=/etc/profile.d/agent-git.sh CODER_AGENT_TOKEN=${coder_agent.dev.token}
          ExecStart=/bin/bash /opt/coder-agent.sh
          Restart=always
          RestartSec=5
          [Install]
          WantedBy=multi-user.target
          UNIT
        },
        { path = "/opt/coder-agent.sh", permissions = "0755", content = replace(coder_agent.dev.init_script, var.coder_url, "http://127.0.0.1:7080") },
        { path = "/etc/systemd/system/coder-lease-boot.service", content = "[Unit]\nDescription=Grant startup workspace lease before lease timer ticks\nBefore=coder-lease.timer\n[Service]\nType=oneshot\nExecStart=/usr/local/bin/workspace-lease hold 600 --owner boot\n[Install]\nWantedBy=multi-user.target\n" },
        { path = "/etc/systemd/system/coder-lease.service", content = "[Service]\nType=oneshot\nExecStart=/usr/local/bin/workspace-lease tick\n" },
        { path = "/etc/systemd/system/coder-lease.timer", content = "[Timer]\nOnBootSec=30\nOnUnitActiveSec=15\n[Install]\nWantedBy=timers.target\n" },
        { path = "/var/lib/cloud/scripts/per-boot/coder-lease", permissions = "0755", content = "#!/bin/sh\n/usr/local/bin/workspace-lease hold 600 --owner boot\n" },
      ]
      runcmd = [
        "mkdir -p /home/ubuntu/projects; chown ubuntu:ubuntu /home/ubuntu/projects",
        "/usr/local/bin/workspace-lease hold 600 --owner boot",
        "systemctl daemon-reload",
        "systemctl enable coder-lease-boot.service",
        "systemctl enable --now coder-lease.timer",
        "systemctl enable coder-workspace.service; systemctl start --no-block coder-workspace.service",
      ]
    })}")
    ManagedBy      = var.managed_by
    WorkspaceId    = local.workspace_id
    WorkspaceName  = data.coder_workspace.me.name
    OwnerId        = data.coder_workspace_owner.me.id
    InstanceSize   = data.coder_parameter.instance_type.value
    KeepWorkspace  = data.coder_parameter.keep_workspace.value
    LeaseExpiresAt = timeadd(timestamp(), "15m")
  })

  lifecycle {
    # Explicit start/stop reconciliations refresh LeaseExpiresAt; controller-owned keys survive builds,
    # and a newer image in the base family must not replace an existing disk.
    ignore_changes = [
      boot_disk[0].initialize_params[0].image,
      metadata["user-data"],
      metadata["SourceSnapshot"],
      metadata["SourceProjects"],
      metadata["StoppedSince"],
      metadata["KeepWorkspace"],
      labels["keep_workspace"],
    ]
  }
}

resource "coder_metadata" "workspace" {
  resource_id = google_compute_instance.workspace.id
  item {
    key   = "created_via"
    value = "Coder"
  }
  item {
    key   = "provider"
    value = "gcp"
  }
  item {
    key   = "creating_thread_id"
    value = data.coder_parameter.t3_thread_id.value == "" ? "Manual / not associated" : data.coder_parameter.t3_thread_id.value
  }
  item {
    key   = "creating_thread"
    value = data.coder_parameter.t3_thread_url.value == "" ? "Not associated" : "[Open creating T3 thread](${data.coder_parameter.t3_thread_url.value})"
  }
  item {
    key   = "instance"
    value = google_compute_instance.workspace.name
  }
  item {
    key   = "zone"
    value = var.zone
  }
  item {
    key   = "machine_type"
    value = data.coder_parameter.instance_type.value
  }
  item {
    key   = "ssh"
    value = "Private SSH bridge; use coder-gcp connect ${data.coder_workspace.me.name}"
  }
}
