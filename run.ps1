<#
LLM gateway runner (Windows PowerShell 5.1+ / PowerShell 7). Same commands as run.sh.

  .\run.ps1              build + run end to end: validate config, fill .env, pull images, build
                         the gateway's LiteLLM image with the enabled hooks baked in, start, wait
                         until healthy, provision teams / keys / Langfuse projects / Grafana orgs
  .\run.ps1 test-unit    offline tests (tests/gateway, tests/autorouter): no stack needed
  .\run.ps1 test         end-to-end self-test of the running stack (temporary keys only)
  .\run.ps1 test-routing autorouter end to end: prompts of every complexity, sent by every team
  .\run.ps1 provision    re-apply config/teams.yaml + hook setup (no restart)
  .\run.ps1 render       only validate config/ and regenerate .build/
  .\run.ps1 status       container states
  .\run.ps1 logs [svc]   follow logs (e.g. litellm)
  .\run.ps1 compose ...  any docker compose command with the generated env, e.g. compose ps
  .\run.ps1 pull         pull the images of config/stack.yaml
  .\run.ps1 down         stop containers, KEEP data   (delete data: .\run.ps1 compose down -v)

Edit: config/*.yaml (settings, ports, models, teams, hooks) and .env (credentials).
If scripts are blocked:  powershell -ExecutionPolicy Bypass -File .\run.ps1
#>
param(
    [ValidateSet('up', 'test-unit', 'test', 'test-routing', 'provision', 'render', 'status', 'logs', 'compose', 'pull', 'down')]
    [string]$Command = 'up',
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest = @()
)

# Native tools write progress to stderr; with 'Stop' Windows PowerShell 5.1 would treat that as
# a failure. Exit codes are checked explicitly instead.
$ErrorActionPreference = 'Continue'
Set-Location -LiteralPath $PSScriptRoot
$Root = $PSScriptRoot
$ComposeEnv = Join-Path $Root '.build\compose.env'

function Write-Step([string]$Text) { Write-Host ''; Write-Host "==> $Text" -ForegroundColor Cyan }
function Stop-Run([string]$Text) { Write-Host "ERROR: $Text" -ForegroundColor Red; exit 1 }

function Get-EnvValue([string]$Key) {
    if (-not (Test-Path -LiteralPath $ComposeEnv)) { return '' }
    $line = Get-Content -LiteralPath $ComposeEnv | Where-Object { $_ -match "^$Key=" } | Select-Object -Last 1
    if (-not $line) { return '' }
    return ($line.Substring($Key.Length + 1)).Trim("'")
}

function Get-StackValue([string]$Section, [string]$Key) {
    # two-level keys of config/stack.yaml only (enough to find the image the renderer runs in)
    $cur = ''
    foreach ($raw in Get-Content -LiteralPath 'config\stack.yaml') {
        $line = ($raw -replace '(^|\s)#.*$', '').TrimEnd()
        if (-not $line.Trim()) { continue }
        if ($line -match '^([A-Za-z0-9_]+):') { $cur = $Matches[1]; continue }
        if ($cur -eq $Section -and $line -match "^\s+${Key}:\s*(.+)$") { return $Matches[1].Trim().Trim('"', "'") }
    }
    return ''
}

function Get-ComposeFiles {
    # compose.yaml + the compose files of enabled hooks (e.g. the autorouter's Router service)
    $list = Join-Path $Root '.build\compose-files.txt'
    $names = @('compose.yaml')
    if (Test-Path -LiteralPath $list) { $names = @(Get-Content -LiteralPath $list | ForEach-Object { $_.Trim() } | Where-Object { $_ }) }
    $out = @()
    foreach ($n in $names) { $out += '-f'; $out += (Join-Path $Root $n) }
    return $out
}

# Image build contexts are copied to a local folder first: inside OneDrive (or another cloud-synced
# folder) files are reparse points, which Docker's builder refuses ("invalid file request").
$BuildRoot = Join-Path $env:LOCALAPPDATA 'llm-gateway-build'
function Sync-BuildContext {
    $dst = Join-Path $BuildRoot (Split-Path -Leaf $Root)
    if (Test-Path -LiteralPath $dst) { Remove-Item -LiteralPath $dst -Recurse -Force }
    New-Item -ItemType Directory -Force -Path (Join-Path $dst '.build') | Out-Null
    Copy-Item -LiteralPath (Join-Path $Root '.build\litellm-image') -Destination (Join-Path $dst '.build') -Recurse -Force
    Copy-Item -LiteralPath (Join-Path $Root 'gateway') -Destination $dst -Recurse -Force
    $env:BUILD_ROOT = $dst
}

function Invoke-Compose {
    if (-not (Test-Path -LiteralPath $ComposeEnv)) { Stop-Run 'no .build/compose.env yet - run .\run.ps1 first' }
    if (-not $env:BUILD_ROOT) {
        $local = Join-Path $BuildRoot (Split-Path -Leaf $Root)
        $env:BUILD_ROOT = if (Test-Path -LiteralPath $local) { $local } else { $Root }
    }
    $files = Get-ComposeFiles
    docker compose --env-file $ComposeEnv @files @args
}

function Test-Image([string]$Image) { docker image inspect $Image *> $null; return ($LASTEXITCODE -eq 0) }

function Initialize-Image([string]$Image) {
    $need = ($Pull -eq 'always') -or (($Pull -eq 'missing') -and -not (Test-Image $Image))
    if ($need) {
        Write-Host "  pull  $Image"
        docker pull -q $Image | Out-Null
        if ($LASTEXITCODE -ne 0) { Stop-Run "could not pull $Image (registry reachable? tag exists?)" }
    } elseif (-not (Test-Image $Image)) {
        Stop-Run "image $Image is not on this machine and images.pull is 'never'"
    }
}

function Invoke-Render([string[]]$RenderArgs) {
    docker run --rm --pull never --user 0:0 --entrypoint python -v "${Root}:/w" -w /w $LiteImage -I tools/render.py @RenderArgs
}

# ------------------------------------------------------------------ preflight
docker info *> $null
if ($LASTEXITCODE -ne 0) { Stop-Run 'Docker is not running (start Docker Desktop).' }
docker compose version *> $null
if ($LASTEXITCODE -ne 0) { Stop-Run 'docker compose v2 is required.' }
New-Item -ItemType Directory -Force -Path (Join-Path $Root '.state') | Out-Null

switch ($Command) {
    'status'    { Invoke-Compose ps; exit $LASTEXITCODE }
    'logs'      { Invoke-Compose logs -f --tail 100 @Rest; exit $LASTEXITCODE }
    'compose'   { Invoke-Compose @Rest; exit $LASTEXITCODE }
    'down'      { Invoke-Compose down; Write-Host 'Stopped. Data kept in the volumes.'; exit $LASTEXITCODE }
    'provision' { Write-Step 'provision'; Invoke-Compose run --rm -T provision; exit $LASTEXITCODE }
    'test-unit' {
        # Runs in the LiteLLM image (same FastAPI / LiteLLM as the gateway). pytest is not in that
        # image: it is installed once into the volume llm-gateway-pytest (python image, pip).
        Write-Step 'offline tests: tests/gateway, tests/autorouter (no stack needed)'
        $lite = Get-StackValue 'images' 'litellm'; $py = Get-StackValue 'images' 'python'
        $vol = 'llm-gateway-pytest'
        docker run --rm -v "${vol}:/pt" $py python -c "import os,sys; sys.exit(0 if os.path.isdir('/pt/pytest') else 1)" *> $null
        if ($LASTEXITCODE -ne 0) {
            Write-Host "  installing pytest into volume $vol (once)"
            $cert = @(); if (Test-Path -LiteralPath (Join-Path $Root 'certs\ca-bundle.pem')) { $cert = @('--cert', '/certs/ca-bundle.pem') }
            docker run --rm -v "${vol}:/pt" -v "$(Join-Path $Root 'certs'):/certs:ro" $py pip install -q --root-user-action=ignore --target /pt @cert pytest
            if ($LASTEXITCODE -ne 0) { Stop-Run 'could not install pytest (network / certs/README.md)' }
        }
        docker run --rm --user 0:0 -e PYTHONPATH=/pt -e PYTHONDONTWRITEBYTECODE=1 -e LITELLM_LOCAL_MODEL_COST_MAP=True `
            -v "${vol}:/pt:ro" -v "${Root}:/w:ro" -w /w --entrypoint python $lite -m pytest -q -p no:cacheprovider tests @Rest
        exit $LASTEXITCODE
    }
    'test'      { Write-Step 'self-test'; Invoke-Compose run --rm -T selftest; exit $LASTEXITCODE }
    'test-routing' {
        Write-Step 'routing end to end: prompts of every complexity x every team (autorouter)'
        $fwd = @(); foreach ($v in @("E2E_TEAMS", "E2E_SKIP", "E2E_MAX_TOKENS", "E2E_PAUSE")) { if ([Environment]::GetEnvironmentVariable($v)) { $fwd += "-e"; $fwd += $v } }
        Invoke-Compose run --rm -T @fwd --entrypoint python selftest -I -u /w/tests/e2e/routing_e2e.py; exit $LASTEXITCODE
    }
}

$LiteImage = Get-StackValue 'images' 'litellm'
$Pull = Get-StackValue 'images' 'pull'
if (-not $Pull) { $Pull = 'missing' }
if (-not $LiteImage) { Stop-Run 'config/stack.yaml: images.litellm is missing' }

# ------------------------------------------------------------------ 1 config
Write-Step '1/6 config (config/*.yaml + .env -> .build/)'
Initialize-Image $LiteImage
Invoke-Render @()
if ($LASTEXITCODE -ne 0) { Stop-Run 'fix the above and run again' }
if ($Command -eq 'render') { exit 0 }

# ------------------------------------------------------------------ 2 images
Write-Step "2/6 images (images.pull: $Pull; build the gateway image)"
$Images = @(Invoke-Render @('--images') | ForEach-Object { $_.Trim() } | Where-Object { $_ })
foreach ($img in $Images) { Initialize-Image $img }
$lock = @("# image digests in use - written by run.ps1 $((Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'))")
foreach ($img in $Images) {
    $digest = docker image inspect --format '{{index .RepoDigests 0}}' $img 2> $null
    if (-not $digest) { $digest = '(local build)' }
    $lock += "$img  $digest"
}
Write-Host "  $($Images.Count) images ready"
if ($Command -eq 'pull') { [System.IO.File]::WriteAllLines((Join-Path $Root 'images.lock'), [string[]]$lock); exit 0 }

# The gateway's LiteLLM image (images.litellm + entrypoint + ENABLED hooks only) and the images of
# services that enabled hooks add (e.g. the autorouter's Router), built from the pulled bases.
Write-Host "  build gateway image ($(Get-EnvValue 'IMG_GATEWAY'), hooks: $(Get-EnvValue 'GATEWAY_HOOKS'))"
Sync-BuildContext
Invoke-Compose build --quiet
if ($LASTEXITCODE -ne 0) { Stop-Run 'docker compose build failed - see above' }
foreach ($img in @(Invoke-Compose config --images 2> $null | Where-Object { $_ -like '*:local' } | Sort-Object -Unique)) {
    $id = docker image inspect --format '{{.Id}}' $img 2> $null
    $lock += "$img  (local build $id)"
}
[System.IO.File]::WriteAllLines((Join-Path $Root 'images.lock'), [string[]]$lock)
Write-Host '  images ready (digests in images.lock)'

# Corporate TLS inspection: rebuild certs/ca-bundle.pem from the LiteLLM image in use (certs/README.md)
$corpRoot = Join-Path $Root 'certs\corp-root-ca.pem'
if ((Test-Path -LiteralPath $corpRoot) -and ((Get-Item -LiteralPath $corpRoot).Length -gt 0)) {
    docker run --rm --pull never --user 0:0 --entrypoint python -v "${Root}:/w" -w /w $LiteImage -I tools/build_ca_bundle.py
    if ($LASTEXITCODE -ne 0) { Stop-Run 'could not build certs/ca-bundle.pem' }
}

# ------------------------------------------------------------------ 3 up
Write-Step '3/6 start containers'
Invoke-Compose up -d --remove-orphans
if ($LASTEXITCODE -ne 0) { Stop-Run 'docker compose up failed - see above (.\run.ps1 logs <service>)' }
# LiteLLM reads its config + hooks only at start: restart so edits of config/ always apply.
Invoke-Compose restart litellm | Out-Null

# ------------------------------------------------------------------ 4 health
Write-Step '4/6 wait until healthy'
$HostName = Get-EnvValue 'BIND_ADDRESS'
if ($HostName -eq '0.0.0.0') { $HostName = '127.0.0.1' }

function Test-Endpoint([string]$Name, [string]$Url, [string]$Svc) {
    for ($i = 0; $i -lt 60; $i++) {
        try {
            $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop
            if ($r.StatusCode -ge 200 -and $r.StatusCode -lt 300) { Write-Host "  ok    $Name"; return $true }
        } catch { }
        Start-Sleep -Seconds 5
    }
    Write-Host "  FAIL  $Name did not answer at $Url (.\run.ps1 logs $Svc)" -ForegroundColor Red
    return $false
}

$ok = $true
$last = [int](Get-EnvValue 'PORT_LITELLM_LAST')
for ($p = [int](Get-EnvValue 'PORT_LITELLM'); $p -le $last; $p++) {
    if (-not (Test-Endpoint "LiteLLM :$p" "http://${HostName}:$p/health/liveliness" 'litellm')) { $ok = $false }
}
if (-not (Test-Endpoint 'Langfuse'   "http://${HostName}:$(Get-EnvValue 'PORT_LANGFUSE')/api/public/health" 'langfuse-web')) { $ok = $false }
if (-not (Test-Endpoint 'Grafana'    "http://${HostName}:$(Get-EnvValue 'PORT_GRAFANA')/api/health" 'grafana'))              { $ok = $false }
if (-not (Test-Endpoint 'Prometheus' "http://${HostName}:$(Get-EnvValue 'PORT_PROMETHEUS')/-/ready" 'prometheus'))           { $ok = $false }
$code = Invoke-Compose ps -a --format '{{.ExitCode}}' db-setup 2> $null | Select-Object -First 1
if ("$code".Trim() -eq '0') { Write-Host '  ok    db-setup' }
else { Write-Host "  FAIL  db-setup (exit $code): .\run.ps1 logs db-setup" -ForegroundColor Red; $ok = $false }

# Services added by hooks (.build/wait.txt: service|minutes|note). Not ready in time = a note,
# not a failure: e.g. the Router keeps loading its model in the background.
$waitFile = Join-Path $Root '.build\wait.txt'
if (Test-Path -LiteralPath $waitFile) {
    foreach ($line in @(Get-Content -LiteralPath $waitFile | Where-Object { $_.Trim() })) {
        $svc, $minutes, $note = $line.Split('|', 3)
        $deadline = (Get-Date).AddMinutes([int]$minutes)
        $health = ''
        while ((Get-Date) -lt $deadline) {
            $health = "$(Invoke-Compose ps --format '{{.Health}}' $svc 2> $null | Select-Object -First 1)".Trim()
            if ($health -eq 'healthy') { break }
            Start-Sleep -Seconds 15
        }
        if ($health -eq 'healthy') { Write-Host "  ok    $svc" }
        else { Write-Host "  note  $svc not ready after $minutes min ($health): $note. Watch: .\run.ps1 logs $svc" -ForegroundColor Yellow }
    }
}

# ------------------------------------------------------------------ 5 provision
Write-Step '5/6 provision (teams, keys, Langfuse projects, Grafana team orgs, metrics key)'
if ($ok) {
    Invoke-Compose run --rm -T provision
    if ($LASTEXITCODE -ne 0) { $ok = $false }
} else { Write-Host '  skipped (stack not healthy)' }

# ------------------------------------------------------------------ 6 ready
Write-Step '6/6 ready'
Invoke-Compose ps --format '  {{.Service}}: {{.State}} {{.Health}}' | Sort-Object -Unique
$lit = Get-EnvValue 'LITELLM_PUBLIC_URL'
Write-Host ''
Write-Host "  LiteLLM API  $lit          Bearer KEY_<TEAM>_<KEY> (apps) | LITELLM_MASTER_KEY (admin)"
Write-Host "  LiteLLM UI   $lit/ui       LITELLM_UI_USERNAME / LITELLM_UI_PASSWORD"
Write-Host "  Langfuse     $(Get-EnvValue 'LANGFUSE_PUBLIC_URL')          LANGFUSE_ADMIN_EMAIL / LANGFUSE_ADMIN_PASSWORD"
Write-Host "  Grafana      $(Get-EnvValue 'GRAFANA_PUBLIC_URL')          GRAFANA_ADMIN_USER / GRAFANA_ADMIN_PASSWORD (admin: all teams, autorouter savings)"
Write-Host "                                         team-<id> / GRAFANA_TEAM_<ID>_PASSWORD (a team: its own spend only)"
Write-Host "  Prometheus   $(Get-EnvValue 'PROMETHEUS_PUBLIC_URL')"
Write-Host '  Credentials: .env (this folder).  Self-test: .\run.ps1 test'
if (-not $ok) { Write-Host ''; Stop-Run 'some checks failed - see above' }
