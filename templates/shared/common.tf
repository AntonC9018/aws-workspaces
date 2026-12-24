# Inputs and links that every provider template shares.
variable "managed_by" { type = string }
variable "coder_url" { type = string }
variable "ssh_public_key" { type = string }
variable "ssh_cidr" { type = string }
variable "agent_name" { type = string }
variable "agent_email" { type = string }

provider "coder" {}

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
  description  = "Set at creation; toggle later with the keep [--off] NAME command."
  type         = "string"
  default      = "false"
  mutable      = false
}

locals {
  workspace_url = "${var.coder_url}/@${data.coder_workspace_owner.me.name}/${data.coder_workspace.me.name}"
  origin_tags = merge({
    CreatedVia        = "Coder"
    CoderWorkspaceURL = local.workspace_url
    }, data.coder_parameter.t3_thread_id.value == "" ? {} : {
    T3ThreadId  = data.coder_parameter.t3_thread_id.value
    T3ThreadURL = data.coder_parameter.t3_thread_url.value
  })
}
