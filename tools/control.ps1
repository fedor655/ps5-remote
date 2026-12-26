# PS5 Remote — запуск / остановка / статус всей системы одной командой.
#   powershell -ExecutionPolicy Bypass -File tools\control.ps1 start|stop|stop-all|status|autostart-on|autostart-off
param([string]$Action = "status")

[Console]::OutputEncoding = [Text.Encoding]::UTF8
$root   = Split-Path -Parent $PSScriptRoot
$py     = Join-Path $root ".venv\Scripts\python.exe"
$pyw    = Join-Path $root ".venv\Scripts\pythonw.exe"
$cli    = Join-Path $root "tools\ps5.py"
$cfgFile = Join-Path $PSScriptRoot "control.json"
if (-not (Test-Path $cfgFile)) { Write-Host "Нет tools\control.json: скопируй control.example.json и впиши свой сервер и адрес сайта." -ForegroundColor Red; exit 1 }
$cfg    = Get-Content $cfgFile -Raw -Encoding UTF8 | ConvertFrom-Json
$server = $cfg.server
$site   = $cfg.site
$env:PYTHONIOENCODING = "utf-8"

function Get-Agent { Get-CimInstance Win32_Process | Where-Object { $_.Name -match "python" -and $_.CommandLine -match "agent\.py" } }

function Server([string]$cmd) {
    $out = & ssh -o BatchMode=yes -o ConnectTimeout=10 $server $cmd 2>&1
    return ($out | Out-String).Trim()
}

function Show-Status {
    Write-Host ""
    $agent = Get-Agent
    if ($agent) { Write-Host "Мост на компе:    работает" -ForegroundColor Green }
    else        { Write-Host "Мост на компе:    ВЫКЛЮЧЕН" -ForegroundColor Red }
    try {
        $s = & $py $cli status | ConvertFrom-Json
        $states = @{ offline = "мост не на связи"; idle = "ждёт зрителей (консоль свободна)"; connecting = "подключается к PS5";
                     waking = "будит PS5"; streaming = "ТРАНСЛЯЦИЯ ИДЁТ"; switching = "переподключается"; busy = "консоль занята другим устройством"; error = "ошибка" }
        $st = $states[$s.state]; if (-not $st) { $st = $s.state }
        Write-Host "Сайт:             работает — $site" -ForegroundColor Green
        Write-Host "Состояние:        $st $(if ($s.detail) { '(' + $s.detail + ')' })"
        if ($s.state -eq "streaming") { Write-Host "Видео:            $($s.fps) к/с, качество $($s.preset)" }
        Write-Host ""
        & $py $cli people
    } catch {
        Write-Host "Сайт:             НЕ ОТВЕЧАЕТ (сервер выключен или нет интернета)" -ForegroundColor Red
    }
    Write-Host ""
}

switch ($Action) {
    "start" {
        Write-Host "Запускаю сервер..."
        $r = Server "systemctl start ps5-remote && systemctl is-active ps5-remote"
        if ($r -match "active") { Write-Host "  сервер: работает" -ForegroundColor Green } else { Write-Host "  сервер: $r" -ForegroundColor Red }
        if (Get-Agent) { Write-Host "  мост уже работает" }
        else {
            Write-Host "Запускаю мост на компе..."
            Start-Process -FilePath $pyw -ArgumentList "agent.py" -WorkingDirectory (Join-Path $root "agent") -WindowStyle Hidden
            Start-Sleep 6
        }
        Show-Status
        Write-Host "Готово. Трансляция с PS5 включится сама, когда кто-то откроет сайт."
    }
    "stop" {
        $a = Get-Agent
        if ($a) { $a | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {} }; Write-Host "Мост остановлен: консоль свободна, сайт показывает «компьютер не на связи»." -ForegroundColor Yellow }
        else { Write-Host "Мост и так не запущен." }
    }
    "stop-all" {
        $a = Get-Agent
        if ($a) { $a | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop } catch {} } }
        $r = Server "systemctl stop ps5-remote; systemctl is-active ps5-remote"
        Write-Host "Мост остановлен, сервер: $r (сайт не открывается)." -ForegroundColor Yellow
    }
    "status" { Show-Status }
    "autostart-on" {
        $lnk = Join-Path ([Environment]::GetFolderPath("Startup")) "PS5 Remote bridge.lnk"
        $sh = New-Object -ComObject WScript.Shell; $l = $sh.CreateShortcut($lnk)
        $l.TargetPath = $pyw; $l.Arguments = "agent.py"; $l.WorkingDirectory = (Join-Path $root "agent"); $l.WindowStyle = 7; $l.Save()
        Write-Host "Мост будет запускаться сам при входе в Windows ($lnk)."
    }
    "autostart-off" {
        $lnk = Join-Path ([Environment]::GetFolderPath("Startup")) "PS5 Remote bridge.lnk"
        if (Test-Path $lnk) { Remove-Item $lnk; Write-Host "Автозапуск выключен." } else { Write-Host "Автозапуск и так выключен." }
    }
    default { Write-Host "Действия: start | stop | stop-all | status | autostart-on | autostart-off" }
}
