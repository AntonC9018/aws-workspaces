# Ubuntu workers bootstrap through cloud-init. Each provider sets local.agent_environment, which holds
# the agent token unless the agent authenticates with its instance identity.
locals {
  linux_user_data = base64gzip("#cloud-config\n${jsonencode({
    package_update = true
    packages       = ["git", "rsync", "curl", "python3", "zsh"]
    write_files = [
      { path = "/usr/local/bin/workspace-lease", permissions = "0755", content = file("${path.module}/workspace_lease.py") },
      { path = "/usr/local/bin/workspace-job", permissions = "0755", content = file("${path.module}/workspace_job.py") },
      { path = "/usr/local/bin/workspace-transfer", permissions = "0755", content = file("${path.module}/workspace_transfer.py") },
      { path = "/usr/local/bin/workspace-github-credential", permissions = "0755", content = file("${path.module}/github_credential.py") },
      { path = "/etc/profile.d/agent-git.sh", content = file("${path.module}/agent-env.sh") },
      { path = "/home/ubuntu/.gitconfig", owner = "ubuntu:ubuntu", defer = true, content = "[user]\n\tname = ${var.agent_name}\n\temail = ${var.agent_email}\n[credential \"https://github.com\"]\n\thelper = /usr/local/bin/workspace-github-credential\n\tuseHttpPath = true\n[pull]\n\trebase = true\n[push]\n\tautoSetupRemote = true\n" },
      merge(local.agent_environment == "" ? {} : { permissions = "0600" }, { path = "/etc/systemd/system/coder-workspace.service", content = <<-UNIT
        [Unit]
        Description=Coder workspace agent
        After=network-online.target cloud-final.service
        [Service]
        User=ubuntu
        Environment=HOME=/home/ubuntu AGENT=1 BASH_ENV=/etc/profile.d/agent-git.sh${local.agent_environment}
        ExecStart=/bin/bash /opt/coder-agent.sh
        Restart=always
        RestartSec=5
        [Install]
        WantedBy=multi-user.target
        UNIT
      }),
      { path = "/opt/coder-agent.sh", permissions = "0755", content = replace(coder_agent.dev.init_script, var.coder_url, "http://127.0.0.1:7080") },
      { path = "/etc/systemd/system/coder-lease-boot.service", content = "[Unit]\nDescription=Grant startup workspace lease before lease timer ticks\nBefore=coder-lease.timer\n[Service]\nType=oneshot\nExecStart=/usr/local/bin/workspace-lease hold 600 --owner boot\n[Install]\nWantedBy=multi-user.target\n" },
      { path = "/etc/systemd/system/coder-lease.service", content = "[Service]\nType=oneshot\nExecStart=/usr/local/bin/workspace-lease tick\n" },
      { path = "/etc/systemd/system/coder-lease.timer", content = "[Timer]\nOnBootSec=30\nOnUnitActiveSec=15\n[Install]\nWantedBy=timers.target\n" },
      { path = "/var/lib/cloud/scripts/per-boot/coder-lease", permissions = "0755", content = "#!/bin/sh\n/usr/local/bin/workspace-lease hold 600 --owner boot\n" },
      { path = "/etc/needrestart/conf.d/90-coder-workspace.conf", permissions = "0644", content = "# Keep apt/needrestart from restarting detached Coder jobs or dropping active Coder sessions.\n$nrconf{override_rc}{qr(^coder-job-)} = 0;\n$nrconf{override_rc}{qr(^coder-workspace(\\.service)?$)} = 0;\n" },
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
}
