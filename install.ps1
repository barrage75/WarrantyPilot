#Requires -Version 5.1
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

Set-Location -Path $PSScriptRoot

$Port = if ($env:WP_PORT) { $env:WP_PORT } else { "8080" }
$BindHost = if ($env:WP_BIND_HOST) { $env:WP_BIND_HOST } else { "127.0.0.1" }

function Write-Info([string]$Message) {
    Write-Host "[Warranty] $Message" -ForegroundColor Cyan
}

function New-RandomHex([int]$ByteCount = 32) {
    $bytes = New-Object byte[] $ByteCount
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    return ([System.BitConverter]::ToString($bytes) -replace "-", "").ToLowerInvariant()
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Info "Docker n'est pas installe. Tentative d'installation via winget..."
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install -e --id Docker.DockerDesktop --accept-package-agreements --accept-source-agreements
        if ($LASTEXITCODE -ne 0) {
            throw "Echec de l'installation de Docker Desktop via winget (code $LASTEXITCODE)."
        }
        Write-Host "[Warranty] Docker Desktop a ete installe. Ouvrez Docker Desktop (et redemarrez Windows si demande), puis relancez .\install.ps1." -ForegroundColor Yellow
        exit 0
    }
    throw "Installez Docker Desktop pour Windows puis relancez .\install.ps1 : https://www.docker.com/products/docker-desktop/"
}

docker info | Out-Null
if ($LASTEXITCODE -ne 0) {
    $dockerDesktop = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
    if (Test-Path $dockerDesktop) {
        Write-Info "Demarrage de Docker Desktop..."
        Start-Process -FilePath $dockerDesktop
        $dockerReady = $false
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Seconds 3
            docker info | Out-Null
            if ($LASTEXITCODE -eq 0) {
                $dockerReady = $true
                break
            }
        }
        if (-not $dockerReady) {
            throw "Docker Desktop n'est pas encore pret. Attendez qu'il soit demarre puis relancez .\install.ps1."
        }
    } else {
        throw "Le service Docker n'est pas demarre. Ouvrez Docker Desktop puis relancez .\install.ps1."
    }
}

docker compose version | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Le plugin 'docker compose' est manquant. Mettez a jour Docker puis relancez .\install.ps1."
}

$envFile = Join-Path $PSScriptRoot ".env"
$setupKeyCreated = $null
if (-not (Test-Path $envFile)) {
    Write-Info "Creation du fichier .env local avec des cles secretes uniques..."
    $anchorKey = New-RandomHex -ByteCount 32
    $secretKey = New-RandomHex -ByteCount 32
    $setupKey = New-RandomHex -ByteCount 32
    $setupKeyCreated = $setupKey
    $envContent = @(
        "WP_MODE=production"
        "WP_ENV=production"
        "WP_JOURNAL_ANCHOR_KEY=$anchorKey"
        "WP_SECRET_KEY=$secretKey"
        "WP_SETUP_KEY=$setupKey"
        "WP_PORT=$Port"
        "WP_BIND_HOST=$BindHost"
        "WP_PUBLIC_URL=http://localhost:$Port"
        "WP_COOKIE_SECURE=true"
        "WP_BACKUP_INTERVAL_SECONDS=86400"
        "WP_BACKUP_RETENTION=14"
    ) -join "`n"
    [System.IO.File]::WriteAllText($envFile, $envContent + "`n", (New-Object System.Text.UTF8Encoding($false)))
    Write-Info "Fichier .env cree (conserve uniquement sur cette machine)."
} else {
    Write-Info "Fichier .env existant detecte : conservation des cles actuelles."
    $portLine = Get-Content $envFile | Where-Object { $_ -match "^WP_PORT=" } | Select-Object -Last 1
    if ($portLine) {
        $Port = ($portLine -split "=", 2)[1].Trim()
    }
}

Write-Info "Construction et demarrage de Warranty (redemarrage automatique actif)..."
docker compose -f docker-compose.local.yml up -d --build
if ($LASTEXITCODE -ne 0) {
    throw "Le demarrage de Warranty a echoue (code $LASTEXITCODE)."
}

$url = "http://localhost:$Port"
Write-Info "Attente du demarrage sur $url/health..."
$ready = $false
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -UseBasicParsing -TimeoutSec 3
        if ($resp.StatusCode -eq 200) {
            $ready = $true
            break
        }
    } catch {
    }
    Start-Sleep -Seconds 2
}

if (-not $ready) {
    throw "Warranty n'a pas repondu a temps. Consultez les journaux : docker compose -f docker-compose.local.yml logs"
}

Write-Info "Warranty est pret : $url"
if ($setupKeyCreated) {
    Write-Info "Premier lancement : ouvrez $url pour creer votre espace entreprise."
    Write-Host "[Warranty] Cle d'installation (WP_SETUP_KEY) enregistree dans .env : $setupKeyCreated" -ForegroundColor Yellow
}
Write-Info "Conseil : dans Docker Desktop > Settings > General, laissez coche 'Start Docker Desktop when you sign in to your computer' pour le demarrage automatique."
Start-Process $url
