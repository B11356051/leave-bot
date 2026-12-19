param([switch]$Remove)
# 開機自動啟動：在 Windows「啟動」資料夾放一個捷徑，每次登入 Windows 就在背景開啟排休小助理
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$link = Join-Path ([Environment]::GetFolderPath('Startup')) '排休小助理.lnk'
if ($Remove) {
    if (Test-Path $link) { Remove-Item $link; Write-Host '已取消開機自動啟動' } else { Write-Host '原本就沒有設定開機自動啟動' }
    return
}
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$s.TargetPath = 'powershell.exe'
$s.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + (Join-Path $root 'run_background.ps1') + '"'
$s.WorkingDirectory = $root
$s.WindowStyle = 7
$s.Save()
Write-Host ('已設定開機自動啟動：' + $link)
