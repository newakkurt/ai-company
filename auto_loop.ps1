# Yerel yedek dongu (Windows, bilgisayar acikken). Limit/hata olursa 15 dk bekleyip TODO.md'den devam eder.
# Kullanim:  powershell -ExecutionPolicy Bypass -File .\auto_loop.ps1
# Durdurmak icin Ctrl+C veya .gorev_tamamlandi dosyasi olusturun.
# Not: --dangerously-skip-permissions yalnizca guvendiginiz bu depo klasorunde kullanin.
$ErrorActionPreference = 'Continue'
Set-Location -Path $PSScriptRoot

$WaitSeconds = if ($env:WAIT_SECONDS) { [int]$env:WAIT_SECONDS } else { 900 }  # 15 dakika
$LogFile = if ($env:LOG_FILE) { $env:LOG_FILE } else { 'auto_loop.log' }
$first = $true

function Write-Log([string]$msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Write-Host $line
    Add-Content -Path $LogFile -Value $line
}

if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
    Write-Log 'claude CLI bulunamadi (npm i -g @anthropic-ai/claude-code)'
    exit 1
}

while ($true) {
    if (Test-Path '.gorev_tamamlandi') {
        Write-Log 'Gorev tamamlandi (.gorev_tamamlandi var). Cikiliyor.'
        exit 0
    }

    Write-Log "Claude calisiyor (TODO.md'den devam)..."
    & claude -c -p "TODO.md dosyasından devam et" --dangerously-skip-permissions 2>&1 | Tee-Object -FilePath $LogFile -Append | Out-Null
    $rc = $LASTEXITCODE
    if ($rc -ne 0 -and $first) {
        Write-Log "claude -c basarisiz (rc=$rc); yeni oturumla deneniyor."
        & claude -p "CLAUDE.md ve TODO.md dosyalarını oku, kaldığın yerden devam et. Bittiğinde .gorev_tamamlandi dosyasını oluştur." --dangerously-skip-permissions 2>&1 | Tee-Object -FilePath $LogFile -Append | Out-Null
        $rc = $LASTEXITCODE
    }
    $first = $false

    if (Test-Path '.gorev_tamamlandi') {
        Write-Log 'Gorev tamamlandi.'
        exit 0
    }

    Write-Log ("Oturum bitti (rc={0}). Limit/hata olabilir; {1} dk bekleniyor." -f $rc, [int]($WaitSeconds / 60))
    Start-Sleep -Seconds $WaitSeconds
}
