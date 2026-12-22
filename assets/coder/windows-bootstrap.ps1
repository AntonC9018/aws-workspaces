# Idempotent Windows worker setup. EC2Launch runs it once on first boot, and the controller runs it
# again on every connect. Settings and files come from C:\coder\bootstrap.json.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = 'C:\coder'
$python = "$root\python\python.exe"
$git = 'C:\Program Files\Git'

$pythonUrl = 'https://api.nuget.org/v3-flatcontainer/python/3.13.17/python.3.13.17.nupkg'
$pythonHash = 'dce409744b088f94c6e37ba41f8100c384c27e029e843237364c602d30d475e5'
$gitUrl = 'https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/Git-2.56.1.2-64-bit.exe'
$gitHash = '4666c08263a3d9e2b2631cc27a4b4b4fac67ce9815470b8fe10219dc09bd8b1f'

function Get-Verified($url, $hash, $path) {
    for ($attempt = 1; ; $attempt++) {
        try {
            Invoke-WebRequest -UseBasicParsing $url -OutFile $path
            break
        } catch {
            if ($attempt -ge 5) { throw }
            Start-Sleep -Seconds (3 * $attempt)
        }
    }
    if ((Get-FileHash $path -Algorithm SHA256).Hash -ne $hash) { throw "Checksum mismatch: $url" }
}

function Invoke-Checked($file, $arguments) {
    & $file @arguments
    if ($LASTEXITCODE) { throw "$file $arguments exited with $LASTEXITCODE" }
}

function Write-Status($text) { [IO.File]::WriteAllText("$root\bootstrap-status.txt", $text) }

function Install-Python {
    if (Test-Path $python) { return }
    $stage = New-Item -ItemType Directory -Force "$root\python-stage"
    Get-Verified $pythonUrl $pythonHash "$stage\python.zip"
    Invoke-Checked "$env:SystemRoot\System32\tar.exe" @('-xf', "$stage\python.zip", '-C', "$stage", 'tools')
    Move-Item "$stage\tools" "$root\python"
    Remove-Item -Recurse -Force $stage
}

function Install-Git {
    if (Test-Path "$git\cmd\git.exe") { return }
    $installer = "$root\git-setup.exe"
    Get-Verified $gitUrl $gitHash $installer
    $setup = Start-Process $installer -Wait -PassThru -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-'
    if ($setup.ExitCode) { throw "Git setup exited with $($setup.ExitCode)" }
    Remove-Item $installer
}

function Set-MachineSettings {
    $path = [Environment]::GetEnvironmentVariable('Path', 'Machine').TrimEnd(';') -split ';'
    foreach ($entry in "$git\cmd", "$git\bin", "$root\python", "$root\python\Scripts") {
        if ($path -notcontains $entry) { $path += $entry }
    }
    [Environment]::SetEnvironmentVariable('Path', ($path -join ';'), 'Machine')
    [Environment]::SetEnvironmentVariable('AGENT', '1', 'Machine')
    # Python would otherwise read and print a legacy code page, unlike Git, Bash and most tools.
    [Environment]::SetEnvironmentVariable('PYTHONUTF8', '1', 'Machine')
    Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' LongPathsEnabled 1
    # An unattended update must not restart the worker during a job.
    $updates = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU'
    New-Item -Force $updates | Out-Null
    Set-ItemProperty $updates NoAutoUpdate 1
}

function Enable-Ssh($publicKey) {
    if (-not (Get-NetFirewallRule -Name coder-ssh -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name coder-ssh -DisplayName 'Coder SSH' -Direction Inbound -Protocol TCP `
            -LocalPort 22 -Action Allow -Profile Any | Out-Null
    }
    Set-Service sshd -StartupType Automatic
    Start-Service sshd  # First start creates the protected configuration directory.
    $keys = "$env:ProgramData\ssh\administrators_authorized_keys"
    [IO.File]::WriteAllText($keys, $publicKey.Trim() + "`n")
    Invoke-Checked icacls.exe @($keys, '/inheritance:r', '/grant', '*S-1-5-32-544:F', '*S-1-5-18:F', '/q')
    $sshdConfig = "$env:ProgramData\ssh\sshd_config"
    $current = [IO.File]::ReadAllText($sshdConfig)
    if (-not $current.StartsWith('PasswordAuthentication no')) {
        [IO.File]::WriteAllText($sshdConfig, "PasswordAuthentication no`r`n" + $current)
        Restart-Service sshd
    }
}

try {
    $config = [IO.File]::ReadAllText("$root\bootstrap.json") | ConvertFrom-Json
    foreach ($file in $config.files.PSObject.Properties) {
        New-Item -ItemType Directory -Force (Split-Path $file.Name) | Out-Null
        [IO.File]::WriteAllText($file.Name, $file.Value)
    }
    Set-MachineSettings
    Install-Python
    Invoke-Checked $python @("$root\bin\workspace_windows.py", 'install-service', 'coder-lease')
    Enable-Ssh $config.ssh_public_key
    Install-Git
    New-Item -ItemType Directory -Force "$env:USERPROFILE\projects" | Out-Null
    Invoke-Checked $python @("$root\bin\workspace_windows.py", 'install-service', 'coder-workspace')
    Write-Status 'ready'
} catch {
    Write-Status "failed: $_`n$($_.ScriptStackTrace)"
    throw
}
