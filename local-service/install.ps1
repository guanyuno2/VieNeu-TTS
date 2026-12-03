<#
.SYNOPSIS
  Install (or repair) the local VieNeu-TTS service. Safe to run again any time.

.DESCRIPTION
  Layout under -Root:  repo\  uv\  hf\  tmp\  output\  logs\
  All caches (uv, Python, Hugging Face, temp) are set for this process only;
  user and system environment variables are not changed.

  1. Create the folders.
  2. Use uv from PATH or Root\uv\bin; otherwise install it to Root\uv\bin.
  3. Clone the repo to Root\repo if it is missing (needs -RepoUrl).
  4. uv sync --extra cuda, then check that torch sees CUDA.
  5. Copy SKILL.md to %USERPROFILE%\.claude\skills\vieneu-tts\ with paths set to
     -Root. An existing, different SKILL.md is kept unless -ForceSkill is given.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install.ps1 -Root D:\Tools\vieneu-tts
#>
[CmdletBinding()]
param(
    [string]$Root = 'D:\Tools\vieneu-tts',
    [string]$RepoUrl = '',
    [string]$Branch = 'local-service',
    [switch]$SkipSkill,
    [switch]$ForceSkill
)
$ErrorActionPreference = 'Stop'
$Root = [IO.Path]::GetFullPath($Root)
$Repo = Join-Path $Root 'repo'

function Step($m) { Write-Host "==> $m" -ForegroundColor Cyan }

Step "folders under $Root"
foreach ($d in 'repo', 'uv', 'hf', 'tmp', 'output', 'logs') {
    New-Item -ItemType Directory -Force (Join-Path $Root $d) | Out-Null
}

# Process-scoped environment only.
$env:UV_CACHE_DIR = Join-Path $Root 'uv\cache'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $Root 'uv\python'
$env:HF_HOME = Join-Path $Root 'hf'
$env:TEMP = Join-Path $Root 'tmp'
$env:TMP = $env:TEMP

Step 'uv'
$uv = $null
$cmd = Get-Command uv -ErrorAction SilentlyContinue
if ($cmd) { $uv = $cmd.Source }
elseif (Test-Path (Join-Path $Root 'uv\bin\uv.exe')) { $uv = Join-Path $Root 'uv\bin\uv.exe' }
else {
    $env:UV_INSTALL_DIR = Join-Path $Root 'uv\bin'
    $env:UV_NO_MODIFY_PATH = '1'
    $installer = Join-Path $env:TEMP 'uv-install.ps1'
    Invoke-RestMethod 'https://astral.sh/uv/install.ps1' | Out-File -Encoding utf8 $installer
    & powershell -NoProfile -ExecutionPolicy Bypass -File $installer
    if ($LASTEXITCODE -ne 0) { throw 'uv installer failed' }
    Remove-Item $installer -ErrorAction SilentlyContinue
    $uv = Join-Path $Root 'uv\bin\uv.exe'
}
Write-Host "uv: $uv ($(& $uv --version))"

Step "repo at $Repo"
if (-not (Test-Path (Join-Path $Repo 'pyproject.toml'))) {
    if (-not $RepoUrl) { throw "$Repo has no checkout; pass -RepoUrl https://github.com/<you>/VieNeu-TTS.git" }
    if ((Get-ChildItem -Force $Repo | Measure-Object).Count -gt 0) { throw "$Repo is not empty and is not a checkout" }
    git clone --branch $Branch $RepoUrl $Repo
    if ($LASTEXITCODE -ne 0) { throw 'git clone failed' }
}

Step 'uv sync --extra cuda (several GB on the first run)'
Push-Location $Repo
try {
    & $uv sync --extra cuda
    if ($LASTEXITCODE -ne 0) { throw 'uv sync failed' }
} finally { Pop-Location }

Step 'CUDA check'
$py = Join-Path $Repo '.venv\Scripts\python.exe'
& $py -c "import torch,sys; ok=torch.cuda.is_available(); print('torch', torch.__version__, 'cuda available:', ok); sys.exit(0 if ok else 3)"
if ($LASTEXITCODE -ne 0) { Write-Warning 'CUDA is not available: the server will fall back to CPU (ONNX).' }

if (-not $SkipSkill) {
    Step 'Claude Code skill'
    $src = Join-Path $PSScriptRoot 'SKILL.md'
    $dstDir = Join-Path $env:USERPROFILE '.claude\skills\vieneu-tts'
    $dst = Join-Path $dstDir 'SKILL.md'
    $rootFwd = $Root -replace '\\', '/'
    $text = [IO.File]::ReadAllText($src, [Text.Encoding]::UTF8)
    $text = $text.Replace('D:/Tools/vieneu-tts', $rootFwd).Replace('D:\Tools\vieneu-tts', $Root)
    if ((Test-Path $dst) -and -not $ForceSkill) {
        $old = [IO.File]::ReadAllText($dst, [Text.Encoding]::UTF8)
        if ($old -eq $text) { Write-Host "skill already up to date: $dst" }
        else { Write-Warning "$dst exists and differs; kept it. Re-run with -ForceSkill to overwrite." }
    } else {
        New-Item -ItemType Directory -Force $dstDir | Out-Null
        [IO.File]::WriteAllText($dst, $text, (New-Object Text.UTF8Encoding $false))
        Write-Host "skill written: $dst"
    }
}

Step 'done'
Write-Host "Try:  $py $(Join-Path $Repo 'local-service\tts.py') --text `"Xin chao`" --out hello.wav"
