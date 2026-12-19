# 在背景啟動排休小助理（不會出現黑色視窗）：ngrok 通道 + 伺服器。
# 開機登入時由「啟動」資料夾的捷徑自動執行；已經在跑的部分不會重複開。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
New-Item -ItemType Directory -Force (Join-Path $root "logs") | Out-Null

# 等網路好了再開（開機後最多等 2 分鐘）
for ($i = 0; $i -lt 24; $i++) {
    if (Test-Connection -ComputerName 8.8.8.8 -Count 1 -Quiet) { break }
    Start-Sleep -Seconds 5
}

# 1. ngrok 通道（固定網址）
if (-not (Get-Process ngrok -ErrorAction SilentlyContinue)) {
    $ngrok = (Get-Command ngrok -ErrorAction SilentlyContinue).Source
    if ($ngrok) {
        Start-Process -FilePath $ngrok -ArgumentList "http", "8000", "--url=https://isotope-ancient-uncoiled.ngrok-free.dev", "--log", ('"' + (Join-Path $root "logs\ngrok.log") + '"') -WindowStyle Hidden
    }
}

# 2. 伺服器（輸出寫到 logs\server.log）
$listening = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue
if (-not $listening) {
    $env:PYTHONUTF8 = "1"   # 紀錄檔用 UTF-8，中文才不會亂碼
    Start-Process -FilePath (Join-Path $root ".venv\Scripts\python.exe") `
        -ArgumentList "-m", "uvicorn", "app.main:app", "--port", "8000" `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $root "logs\server-out.log") `
        -RedirectStandardError (Join-Path $root "logs\server.log")
}
