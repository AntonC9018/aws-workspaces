# Windows workers bootstrap through EC2Launch. The user data limit is 16 KiB before encoding, so it
# carries only what a worker needs before its first connect; the controller installs the rest.
locals {
  windows_git_config = <<-GIT
    [user]
    	name = ${var.agent_name}
    	email = ${var.agent_email}
    [core]
    	autocrlf = false
    	eol = lf
    	longpaths = true
    [credential "https://github.com"]
    	helper =
    	helper = !C:/coder/python/python.exe C:/coder/bin/github_credential.py
    	useHttpPath = true
    [pull]
    	rebase = true
    [push]
    	autoSetupRemote = true
  GIT
  # Coder's script leaves the agent, which it names sshd.exe, in the background. Waiting for it keeps
  # the scheduled task running, so the task restarts the agent only after it exits.
  windows_agent_wait = "Get-Process sshd | Where-Object Path -like '*\\Temp\\sshd.exe' | Wait-Process"
  windows_bootstrap = {
    bootstrap      = file("${path.module}/windows-bootstrap.ps1")
    ssh_public_key = var.ssh_public_key
    files = {
      "C:/coder/bin/workspace_windows.py" = file("${path.module}/workspace_windows.py")
      "C:/coder/bin/workspace_lease.py"   = file("${path.module}/workspace_lease.py")
      "C:/coder/coder-agent.ps1"          = "${replace(coder_agent.dev.init_script, var.coder_url, "http://127.0.0.1:7080")}\n${local.windows_agent_wait}\n"
      "C:/Users/Administrator/.gitconfig" = local.windows_git_config
    }
  }
  windows_user_data = <<-USERDATA
    <powershell>
    $bytes = [Convert]::FromBase64String('${base64gzip(jsonencode(local.windows_bootstrap))}')
    $stream = New-Object IO.Compression.GZipStream((New-Object IO.MemoryStream(, $bytes)), [IO.Compression.CompressionMode]::Decompress)
    $json = (New-Object IO.StreamReader($stream)).ReadToEnd()
    New-Item -ItemType Directory -Force C:\coder | Out-Null
    [IO.File]::WriteAllText('C:\coder\bootstrap.json', $json)
    & ([scriptblock]::Create(($json | ConvertFrom-Json).bootstrap))
    </powershell>
  USERDATA
}
