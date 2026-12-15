param(
    [ValidateSet('start','stop','status','restart')][string]$Action = 'status',
    [ValidateSet('chat','snapshot')][string]$Mode = 'chat'
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $projectRoot
$runtime = Join-Path $projectRoot 'runs/remote_demo'
$statePath = Join-Path $runtime 'processes.json'
New-Item -ItemType Directory -Force -Path $runtime | Out-Null

function Read-State {
    if (Test-Path -LiteralPath $statePath) {
        $parsed = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
        foreach ($record in $parsed) { if ($record.pid) { Write-Output $record } }
    }
}
function Match-Process($record) {
    if (!$record -or !$record.pid) { return $null }
    $process = Get-Process -Id $record.pid -ErrorAction SilentlyContinue
    if ($process -and [Math]::Abs(($process.StartTime.ToUniversalTime() - ([datetime]$record.started).ToUniversalTime()).TotalSeconds) -lt 1) {
        return $process
    }
    return $null
}
function Stop-OwnedTree([int]$processId) {
    # Called only after the recorded root PID and creation time have matched.
    # Stop descendants too: Windows venv python.exe launches a second python.exe.
    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$processId")
    foreach ($child in $children) { Stop-OwnedTree $child.ProcessId }
    Stop-Process -Id $processId -Force -ErrorAction SilentlyContinue
}
function Stop-Demo {
    $records = @(Read-State)
    foreach ($role in @('tunnel','gateway','chat','demo')) {
        foreach ($record in @($records | Where-Object role -eq $role)) {
            $process = Match-Process $record
            if ($process) { Stop-OwnedTree $process.Id }
        }
    }
    $remaining = @($records | Where-Object { Match-Process $_ })
    if ($remaining.Count) { throw 'Some managed processes did not stop. State retained for inspection.' }
    '[]' | Set-Content -LiteralPath $statePath -Encoding UTF8
    if (Test-Path "$runtime/url.txt") { Remove-Item -LiteralPath "$runtime/url.txt" }
    Write-Output 'Remote demo processes stopped. Credentials and evidence retained.'
}
function Refresh-Url {
    $logPath = Join-Path $runtime 'tunnel.stdout.log'
    if (!(Test-Path $logPath)) { return $null }
    $latest = $null
    foreach ($line in Get-Content -LiteralPath $logPath) {
        if ($line -match 'https://[a-z0-9-]+\.run\.pinggy-free\.link') {
            $latest = $Matches[0]
        }
    }
    if ($latest) { $latest | Set-Content -LiteralPath "$runtime/url.txt" -Encoding ASCII }
    return $latest
}
function Show-Status {
    $records = @(Read-State)
    foreach ($record in $records) {
        $live = [bool](Match-Process $record)
        Write-Output ("{0}: PID {1}, running={2}" -f $record.role,$record.pid,$live)
    }
    $tunnel = $records | Where-Object role -eq 'tunnel' | Select-Object -First 1
    if ($tunnel -and (Match-Process $tunnel)) {
        $url = Refresh-Url
        if ($url) { Write-Output "Public URL: $url (verify before sharing)" }
        $chinaZone = [TimeZoneInfo]::FindSystemTimeZoneById('China Standard Time')
        $expires = [TimeZoneInfo]::ConvertTimeFromUtc(([datetime]$tunnel.started).ToUniversalTime().AddMinutes(60), $chinaZone)
        Write-Output ("Free tunnel expires approximately: {0:yyyy-MM-dd HH:mm:ss} (Asia/Shanghai)" -f $expires)
    }
    Write-Output "Local chat: http://127.0.0.1:8080"
    Write-Output "Report snapshot: http://127.0.0.1:8081"
    if (Test-Path "$runtime/mode.txt") { Write-Output ('Public mode: ' + (Get-Content "$runtime/mode.txt" -Raw).Trim()) }
    Write-Output "Credentials (local only): $runtime/credentials.json"
}
if ($Action -eq 'stop') { Stop-Demo; exit }
if ($Action -eq 'status') { Show-Status; exit }
if ($Action -eq 'restart') { Stop-Demo }
$existing = @(Read-State | Where-Object { Match-Process $_ })
if ($existing.Count) { throw 'Managed processes already running. Use status or restart.' }
foreach ($port in @(8080,8081,8090)) {
    if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
        throw "Port $port is occupied. Stop its existing service before starting this launcher."
    }
}
$python = Join-Path $projectRoot '.venv/Scripts/python.exe'
if (!(Test-Path $python)) { throw 'Missing .venv/Scripts/python.exe' }
if (!(Test-Path 'frontend/t3-map/dist/index.html') -and !(Test-Path 'frontend/t3-map/web/index.html')) {
    throw 'No map assets. Build the frontend before starting the demo.'
}
$ssh = (Get-Command ssh.exe -ErrorAction Stop).Source
$env:PYTHONUTF8 = '1'
& $python -c "import json,secrets; from pathlib import Path; p=Path('runs/remote_demo/credentials.json'); p.exists() or p.write_text(json.dumps({'username':'demo','password':secrets.token_urlsafe(24)},indent=2),encoding='utf-8')"
if ($LASTEXITCODE) { throw 'Credential initialization failed' }
& $python -c "import subprocess;from pathlib import Path;p=Path('runs/remote_demo/tunnel_ed25519');p.exists() or subprocess.run(['ssh-keygen','-t','ed25519','-f',str(p),'-N','','-C','skybound-demo-tunnel'],check=True,capture_output=True)"
if ($LASTEXITCODE) { throw 'Dedicated tunnel SSH key initialization failed' }
# Pin Pinggy's published RSA host-key fingerprint before exposing the service.
$knownHosts = Join-Path $runtime 'pinggy_known_hosts'
if (!(Test-Path $knownHosts)) {
    & $python -c "import subprocess;from pathlib import Path;r=subprocess.run(['ssh-keyscan','-T','15','-p','443','-t','rsa','free.pinggy.io'],capture_output=True);Path('runs/remote_demo/keyscan.stderr.log').write_bytes(r.stderr);Path('runs/remote_demo/pinggy_known_hosts').write_bytes(r.stdout)"
}
$fingerprint = & ssh-keygen -lf $knownHosts
if ($fingerprint -notmatch 'SHA256:nFd5rfJMGuZXvfeRzJ/BtT3TfksAxTWMajcrHRcI7AM') {
    throw 'Pinggy host key does not match the published fingerprint. Startup stopped.'
}
$script:records = @()
function Start-Owned([string]$role, [string]$exe, [string[]]$arguments) {
    $p = Start-Process -FilePath $exe -ArgumentList $arguments -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput "$runtime/$role.stdout.log" -RedirectStandardError "$runtime/$role.stderr.log"
    $script:records += [PSCustomObject]@{pid=$p.Id;started=$p.StartTime.ToUniversalTime().ToString('o');role=$role}
    $script:records | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $statePath -Encoding UTF8
}
function Wait-Local([int]$port,[int]$status) {
    $probeCode = @'
import http.client,sys,time
deadline=time.monotonic()+20
while time.monotonic()<deadline:
    connection=http.client.HTTPConnection('127.0.0.1',int(sys.argv[1]),timeout=1)
    try:
        connection.request('GET','/api/health')
        if connection.getresponse().status==int(sys.argv[2]): sys.exit(0)
    except OSError: pass
    finally: connection.close()
    time.sleep(.25)
sys.exit(1)
'@
    & $python -c $probeCode "$port" "$status"
    if ($LASTEXITCODE) { throw "Local service on $port failed readiness check. See $runtime logs." }
}
try {
    Start-Owned 'chat' $python @('-u','serve_chat.py','--host','127.0.0.1','--port','8080')
    Start-Owned 'demo' $python @('-u','serve_demo.py','--host','127.0.0.1','--data','demo/compare','--port','8081')
    Wait-Local 8080 200
    Wait-Local 8081 200
    $upstream = if ($Mode -eq 'snapshot') { '8081' } else { '8080' }
    Start-Owned 'gateway' $python @('-u','tools/remote_gateway.py','--credentials','runs/remote_demo/credentials.json','--upstream-port',$upstream)
    Wait-Local 8090 401
    # Only this dedicated key is used; no existing SSH keys/configuration are sent.
    Start-Owned 'tunnel' $ssh @('-F','NUL','-T','-p','443','-i','runs/remote_demo/tunnel_ed25519','-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile=runs/remote_demo/pinggy_known_hosts','-o','BatchMode=yes','-o','IdentityAgent=none','-o','IdentitiesOnly=yes','-o','ServerAliveInterval=30','-o','ServerAliveCountMax=3','-o','ConnectTimeout=20','-o','ExitOnForwardFailure=yes','-R','0:127.0.0.1:8090','free@free.pinggy.io','x:https')
    $deadline = (Get-Date).AddSeconds(40)
    do {
        $url = Refresh-Url
        if ($url) { break }
        $tunnel = $script:records | Where-Object role -eq 'tunnel'
        if (!(Match-Process $tunnel)) { throw 'SSH tunnel exited. See tunnel.stderr.log.' }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    if (!$url) { throw 'Tunnel did not return a URL within 40 seconds.' }
    $Mode | Set-Content -LiteralPath "$runtime/mode.txt" -Encoding ASCII
    Show-Status
    Write-Output "Public mode: $Mode. Keep the laptop powered, connected and awake."
} catch {
    # On partial startup failure do not leave an unnoticed public tunnel running.
    Stop-Demo
    throw
}
