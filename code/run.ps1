# 背景常駐：啟動代理、定期從 GitHub 更新精選內容，並套用「有簽章」的程式更新。
# 由登入時的排程工作以一般權限執行（conhost --headless，無視窗）。
param([string]$AfterUpdate)   # 程式更新後自我重啟時帶入新版本號，用來監看是否需要還原
$ErrorActionPreference = 'Continue'
$App = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $App
$Settings = Get-Content (Join-Path $Root 'settings.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$Port = [int]$Settings.port
$Mitmdump = Join-Path $Root 'mitmproxy\mitmdump.exe'
$CertDir = Join-Path $Root 'certs'
$Cache = Join-Path $App 'cache'
$LogFile = Join-Path $Root 'run-log.txt'
$AllowHosts = '^(gatherings[\w-]*\.franchise|layout\.mktpl|cdn\.gatherings\.franchise)\.minecraft-services\.net(:\d+)?$'

# 程式更新
$UpdatableFiles = @('replace_featured.py', 'pac.py', 'run.ps1')
$VersionFile = Join-Path $App 'version.txt'
$PubKeyFile = Join-Path $App 'update-pubkey.xml'
$BadFile = Join-Path $App 'bad-versions.txt'
$BackupDir = Join-Path $App 'backup'
$Staging = Join-Path $App 'update-staging'
$CodeHours = if ($Settings.code_update_hours) { [double]$Settings.code_update_hours } else { 24 }

function Write-Log($msg) {
    $line = "{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
    # 記錄檔只留最後 500 行
    $all = Get-Content $LogFile -Encoding UTF8
    if ($all.Count -gt 600) { $all | Select-Object -Last 500 | Set-Content $LogFile -Encoding UTF8 }
}

# 同一個使用者只允許一份在跑（自我重啟時，等舊的那份結束）
$mutex = New-Object System.Threading.Mutex($false, "Local\HomeFeaturedProxy")
try { $got = $mutex.WaitOne(30000) } catch [System.Threading.AbandonedMutexException] { $got = $true }
if (-not $got) { exit 0 }

function Get-BaseUrl {
    $base = [string]$Settings.update_url
    if (-not $base) { return $null }
    if (-not $base.EndsWith('/')) { $base += '/' }
    return $base
}

function Get-Bytes($url, [int]$maxBytes) {
    $tmp = Join-Path $env:TEMP ("hf-" + [guid]::NewGuid().ToString('N'))
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $tmp -TimeoutSec 60
        if ((Get-Item $tmp).Length -gt $maxBytes) { throw "檔案太大：$url" }
        return , [IO.File]::ReadAllBytes($tmp)
    } finally { Remove-Item $tmp -ErrorAction SilentlyContinue }
}

function Get-Sha256Hex([byte[]]$b) {
    ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($b)) -replace '-', '').ToLower()
}

function Update-Content {
    $base = Get-BaseUrl
    if (-not $base) { return }
    try {
        $bytes = Get-Bytes ($base + 'featured.json') 1MB
        $text = (New-Object Text.UTF8Encoding($false)).GetString($bytes).TrimStart([char]0xFEFF)
        $cfg = $text | ConvertFrom-Json
        if (-not $cfg.replacements) { throw 'featured.json 格式不對（沒有 replacements）' }

        New-Item -ItemType Directory -Force (Join-Path $Cache 'images') | Out-Null
        foreach ($rep in $cfg.replacements.PSObject.Properties.Value) {
            if (-not $rep.images) { continue }
            foreach ($src in $rep.images.PSObject.Properties.Value) {
                if (-not $src -or $src -match '^https://') { continue }
                # 只接受 images/檔名.png|jpg，避免路徑跳出資料夾
                if ($src -notmatch '^images/[A-Za-z0-9_.-]+\.(png|jpg|jpeg)$') { throw "不允許的圖片路徑：$src" }
                $dst = Join-Path $Cache ($src -replace '/', '\')
                if (Test-Path $dst) { continue }   # 換圖請用新檔名
                [IO.File]::WriteAllBytes("$dst.part", (Get-Bytes ($base + $src) 8MB))
                Move-Item -Force "$dst.part" $dst
                Write-Log "下載圖片 $src"
            }
        }
        $dstCfg = Join-Path $Cache 'featured.json'
        $old = if (Test-Path $dstCfg) { [IO.File]::ReadAllText($dstCfg, [Text.Encoding]::UTF8) } else { '' }
        if ($old -ne $text) {
            [IO.File]::WriteAllText($dstCfg, $text, (New-Object Text.UTF8Encoding($false)))
            Write-Log '精選內容已更新'
        }
    } catch {
        Write-Log "內容更新失敗（沿用目前內容）：$($_.Exception.Message)"
    }
}

# 回傳：$null = 沒更新；'py' = 只更新 addon；'self' = run.ps1 也更新了（需要自我重啟）
function Update-Code {
    $base = Get-BaseUrl
    if (-not $base -or -not (Test-Path $PubKeyFile)) { return $null }
    try {
        $mBytes = Get-Bytes ($base + 'code/manifest.json') 64KB
        $sigB64 = [Text.Encoding]::ASCII.GetString((Get-Bytes ($base + 'code/manifest.sig') 4KB)).Trim()
        $rsa = New-Object Security.Cryptography.RSACng
        $rsa.FromXmlString([IO.File]::ReadAllText($PubKeyFile))
        $ok = $rsa.VerifyData($mBytes, [Convert]::FromBase64String($sigB64),
            [Security.Cryptography.HashAlgorithmName]::SHA256, [Security.Cryptography.RSASignaturePadding]::Pkcs1)
        if (-not $ok) { Write-Log '程式更新的簽章不符，已拒絕（可能被竄改）'; return $null }

        $m = (New-Object Text.UTF8Encoding($false)).GetString($mBytes) | ConvertFrom-Json
        $newVer = [Version]$m.version
        $curVer = [Version]((Get-Content $VersionFile -Raw).Trim())
        if ($newVer -le $curVer) { return $null }
        if ((Test-Path $BadFile) -and ((Get-Content $BadFile) -contains "$newVer")) { return $null }

        # 下載到暫存區並逐一核對大小與雜湊
        Remove-Item -Recurse -Force $Staging -ErrorAction SilentlyContinue
        New-Item -ItemType Directory -Force $Staging | Out-Null
        $names = @()
        foreach ($f in $m.files) {
            if ($UpdatableFiles -notcontains $f.name) { throw "清單裡有不允許的檔案：$($f.name)" }
            $b = Get-Bytes ($base + 'code/' + $f.name) 2MB
            if ($b.Length -ne [int]$f.size -or (Get-Sha256Hex $b) -ne $f.sha256) { throw "檔案雜湊不符：$($f.name)" }
            [IO.File]::WriteAllBytes((Join-Path $Staging $f.name), $b)
            $names += $f.name
        }
        if ($names -contains 'run.ps1') {
            $tk = $null; $pe = $null
            $null = [Management.Automation.Language.Parser]::ParseFile((Join-Path $Staging 'run.ps1'), [ref]$tk, [ref]$pe)
            if ($pe) { throw "新版 run.ps1 有語法錯誤：$($pe[0].Message)" }
        }

        # 備份目前版本，再換上新版
        Remove-Item -Recurse -Force $BackupDir -ErrorAction SilentlyContinue
        New-Item -ItemType Directory -Force $BackupDir | Out-Null
        foreach ($n in $UpdatableFiles) { Copy-Item (Join-Path $App $n) $BackupDir -ErrorAction SilentlyContinue }
        Copy-Item $VersionFile $BackupDir
        $selfChanged = $false
        foreach ($n in $names) {
            $dst = Join-Path $App $n
            if ($n -eq 'run.ps1' -and (Get-Sha256Hex ([IO.File]::ReadAllBytes($dst))) -ne (Get-Sha256Hex ([IO.File]::ReadAllBytes((Join-Path $Staging $n))))) { $selfChanged = $true }
            Copy-Item -Force (Join-Path $Staging $n) $dst
        }
        [IO.File]::WriteAllText($VersionFile, "$newVer", (New-Object Text.UTF8Encoding($false)))
        Remove-Item -Recurse -Force $Staging -ErrorAction SilentlyContinue
        Write-Log "程式已更新：$curVer → $newVer（簽章驗證通過）"
        if ($selfChanged) { return 'self' } else { return 'py' }
    } catch {
        Write-Log "程式更新失敗（沿用目前版本）：$($_.Exception.Message)"
        Remove-Item -Recurse -Force $Staging -ErrorAction SilentlyContinue
        return $null
    }
}

function Restore-Backup($badVersion) {
    if (-not (Test-Path (Join-Path $BackupDir 'version.txt'))) { return }
    foreach ($n in $UpdatableFiles) {
        $b = Join-Path $BackupDir $n
        if (Test-Path $b) { Copy-Item -Force $b (Join-Path $App $n) }
    }
    Copy-Item -Force (Join-Path $BackupDir 'version.txt') $VersionFile
    Add-Content -Path $BadFile -Value "$badVersion" -Encoding ASCII
    Write-Log "新版 $badVersion 啟動失敗，已還原成 $((Get-Content $VersionFile -Raw).Trim())，之後不會再裝這一版"
}

function Stop-Proxy {
    Get-CimInstance Win32_Process -Filter "Name='mitmdump.exe'" | Where-Object { $_.ExecutablePath -like "$Root\*" } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

function Start-Proxy {
    $args_ = @('--listen-host', '127.0.0.1', '-p', "$Port",
        '--allow-hosts', $AllowHosts,
        '--set', "confdir=$CertDir",
        '-s', (Join-Path $App 'pac.py'),
        '-s', (Join-Path $App 'replace_featured.py'),
        '-q')
    $quoted = $args_ | ForEach-Object { if ($_ -match '[\s"|()^]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ } }
    $psi = New-Object Diagnostics.ProcessStartInfo $Mitmdump
    $psi.Arguments = ($quoted -join ' ')
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true   # 不開任何主控台視窗（Windows Terminal 也不會跳出來）
    $psi.WorkingDirectory = $Root
    [Diagnostics.Process]::Start($psi)
}

function Restart-Self($ver) {
    Write-Log '背景程式本身已變更，重新啟動'
    $a = @('--headless', 'powershell.exe', '-NoProfile', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass',
        '-File', "`"$PSCommandPath`"")
    if ($ver) { $a += @('-AfterUpdate', $ver) }
    Start-Process -FilePath "$env:WINDIR\System32\conhost.exe" -WorkingDirectory $Root -ArgumentList $a
    $mutex.ReleaseMutex()
    exit 0
}

$ver = (Get-Content $VersionFile -Raw -ErrorAction SilentlyContinue)
Write-Log "啟動（port $Port，程式版本 $($ver.Trim())）"
# 上次被強制結束時可能留下的代理程序（PyInstaller 子程序），先清掉以免占用 port
Stop-Proxy
Start-Sleep -Seconds 1

$watch = $null   # 剛更新完的版本：若代理在 10 分鐘內連續掛掉 3 次就還原
if ($AfterUpdate) { $watch = @{ Version = $AfterUpdate; Since = Get-Date; Crashes = 0 } }
else {
    switch (Update-Code) {
        'self' { Restart-Self ((Get-Content $VersionFile -Raw).Trim()) }
        'py' { $watch = @{ Version = (Get-Content $VersionFile -Raw).Trim(); Since = Get-Date; Crashes = 0 } }
    }
}
Update-Content
$proc = Start-Proxy
$nextContent = (Get-Date).AddMinutes([double]$Settings.update_minutes)
$nextCode = (Get-Date).AddHours($CodeHours)

while ($true) {
    Start-Sleep -Seconds 15
    if ($proc.HasExited) {
        Write-Log "代理結束（代碼 $($proc.ExitCode)），10 秒後重新啟動"
        if ($watch -and ((Get-Date) - $watch.Since).TotalMinutes -lt 10) {
            $watch.Crashes++
            if ($watch.Crashes -ge 3) {
                # 還原前先判斷 run.ps1 本身會不會被換回去（會的話要自我重啟）
                $bk = Join-Path $BackupDir 'run.ps1'
                $selfBack = (Test-Path $bk) -and ((Get-Sha256Hex ([IO.File]::ReadAllBytes($PSCommandPath))) -ne (Get-Sha256Hex ([IO.File]::ReadAllBytes($bk))))
                Restore-Backup $watch.Version
                $watch = $null
                if ($selfBack) { Stop-Proxy; Restart-Self $null }
            }
        }
        Start-Sleep -Seconds 10
        $proc = Start-Proxy
    }
    if ($watch -and ((Get-Date) - $watch.Since).TotalMinutes -ge 10) { $watch = $null }   # 撐過 10 分鐘就算穩定
    if ((Get-Date) -ge $nextContent) {
        Update-Content
        $nextContent = (Get-Date).AddMinutes([double]$Settings.update_minutes)
    }
    if ((Get-Date) -ge $nextCode) {
        $nextCode = (Get-Date).AddHours($CodeHours)
        switch (Update-Code) {
            'self' { Stop-Proxy; Restart-Self ((Get-Content $VersionFile -Raw).Trim()) }
            'py' {
                # addon 換新：重啟代理確保乾淨載入，並開始監看
                Stop-Proxy; Start-Sleep -Seconds 1; $proc = Start-Proxy
                $watch = @{ Version = (Get-Content $VersionFile -Raw).Trim(); Since = Get-Date; Crashes = 0 }
            }
        }
    }
}

# 1.0.9：自動更新流程測試（無功能變更）
