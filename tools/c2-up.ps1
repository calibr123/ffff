<#
    c2-up.ps1 — brings a stable public address up for the panel.

    Quick tunnels (trycloudflare.com and friends) die with the process, and the
    address is baked into every exe at build time: the panel restarts, the tunnel
    dies, every build made before that point goes silent forever. That is what
    "logs stopped coming" looks like from the chat.

    Tailscale Funnel gives one address that never changes while the machine is
    online: https://<host>.<tailnet>.ts.net

    Usage:
        .\tools\c2-up.ps1                 # panel on 8080
        .\tools\c2-up.ps1 -Port 10000
        .\tools\c2-up.ps1 -Url https://... # just verify an address
#>
param(
    [int]$Port = 8080,
    [string]$Url = ""
)

$ErrorActionPreference = "Stop"

function Write-Step($text) { Write-Host "`n>> $text" -ForegroundColor Cyan }
function Write-Ok($text) { Write-Host "   OK  $text" -ForegroundColor Green }
function Write-Bad($text) { Write-Host "   !!  $text" -ForegroundColor Red }

function Get-Health([string]$base) {
    try {
        $response = Invoke-WebRequest -Uri "$($base.TrimEnd('/'))/health" `
            -TimeoutSec 12 -UseBasicParsing
        return $response.StatusCode
    } catch {
        if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode }
        return 0
    }
}

if ($Url) {
    Write-Step "Проверяю адрес $Url"
    $code = Get-Health $Url
    if ($code -eq 200) {
        Write-Ok "отвечает /health"
        Write-Host "`nC2_PUBLIC_URL=$Url" -ForegroundColor Yellow
        exit 0
    }
    Write-Bad "нет ответа (код $code)"
    exit 1
}

Write-Step "Локальная панель на 127.0.0.1:$Port"
$local = Get-Health "http://127.0.0.1:$Port"
if ($local -ne 200) {
    Write-Bad "панель не отвечает ($local) — сначала .\start.ps1"
    exit 1
}
Write-Ok "панель жива"

$tailscale = "C:\Program Files\Tailscale\tailscale.exe"
if (-not (Test-Path $tailscale)) {
    $tailscale = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
}
if (-not $tailscale) {
    Write-Bad "tailscale не найден. Поставь Tailscale или подними туннель с доменом:"
    Write-Host "  cloudflared tunnel login"
    Write-Host "  cloudflared tunnel create panel"
    Write-Host "  cloudflared tunnel route dns panel panel.example.com"
    Write-Host "  cloudflared tunnel run --url http://127.0.0.1:$Port panel"
    exit 1
}

Write-Step "Состояние Tailscale"
$state = (& $tailscale status --json | ConvertFrom-Json).BackendState
if ($state -ne "Running") {
    Write-Bad "Tailscale не в сети ($state) — запускаю вход"
    & $tailscale up
    Start-Sleep -Seconds 3
    $state = (& $tailscale status --json | ConvertFrom-Json).BackendState
    if ($state -ne "Running") {
        Write-Bad "всё ещё $state — открой ссылку входа выше и повтори скрипт"
        exit 1
    }
}
Write-Ok "Tailscale в сети"

Write-Step "Поднимаю Funnel на $Port"
# Funnel = публичный HTTPS на порт. Serve был бы только внутри tailnet.
& $tailscale funnel --bg $Port | Out-Null
Start-Sleep -Seconds 2

$status = (& $tailscale funnel status) -join "`n"
$match = [regex]::Match($status, "https://[a-z0-9.-]+\.ts\.net")
if (-not $match.Success) {
    Write-Bad "Funnel не выдал адрес:"
    Write-Host $status
    Write-Host "`nВ админке Tailscale включи HTTPS Certificates и Funnel для этого узла."
    exit 1
}

$public = $match.Value
Write-Ok "адрес: $public"

Write-Step "Проверяю адрес снаружи"
for ($i = 0; $i -lt 10; $i++) {
    if ((Get-Health $public) -eq 200) {
        Write-Ok "/health отвечает"
        Write-Host "`nПоложи в .env и перезапусти панель:" -ForegroundColor Yellow
        Write-Host "C2_PUBLIC_URL=$public" -ForegroundColor Yellow
        Write-Host "`nДальше — пересобери сборки: старые вшили прежний адрес и уже не оживут." -ForegroundColor Yellow
        exit 0
    }
    Start-Sleep -Seconds 3
}

Write-Bad "адрес есть, но /health не отвечает"
Write-Host "Проверь: порт $Port слушается, Funnel включён для узла, сертификат выпущен."
exit 1
