@echo off
rem Remote Claude installer for Windows. Double-click this file. It installs for your user only and needs no administrator rights.
title Remote Claude setup
set "RC_SELF=%~f0"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$t=[IO.File]::ReadAllText($env:RC_SELF); $i=$t.IndexOf('#'+'PS-BEGIN'); Invoke-Expression ($t.Substring($i))"
set "RC_CODE=%ERRORLEVEL%"
if defined RC_QUIET exit /b %RC_CODE%
echo.
pause
exit /b %RC_CODE%
#PS-BEGIN
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }

$Portal = '@PORTAL@'
$Alternates = '@ALTERNATES@'
$Build = '@BUILD@'
$FilesB64 = '@FILES_B64@'
$Python = @{
  AMD64 = @{ Url = '@PYTHON_AMD64_URL@'; Sha = '@PYTHON_AMD64_SHA@' }
  ARM64 = @{ Url = '@PYTHON_ARM64_URL@'; Sha = '@PYTHON_ARM64_SHA@' }
}
$WebView2Url = '@WEBVIEW2_URL@'
$WebView2Sha = '@WEBVIEW2_SHA@'
$WebView2BootUrl = '@WEBVIEW2_BOOT_URL@'

$Root = Join-Path $env:LOCALAPPDATA 'RemoteClaude'
$LegacyRoot = Join-Path $env:LOCALAPPDATA 'ClaudePortal'

Write-Host ''
Write-Host '  Remote Claude for Windows'
Write-Host ('  Portal: ' + $Portal)
Write-Host ''

try {
  New-Item -ItemType Directory -Force -Path $Root | Out-Null

  Write-Host '  Unpacking sources...'
  $ZipPath = Join-Path $Root 'win_app.zip'
  [IO.File]::WriteAllBytes($ZipPath, [Convert]::FromBase64String($FilesB64))
  Expand-Archive -Path $ZipPath -DestinationPath $Root -Force
  Remove-Item $ZipPath -Force

  $Arch = $env:PROCESSOR_ARCHITECTURE
  if ($env:PROCESSOR_ARCHITEW6432) { $Arch = $env:PROCESSOR_ARCHITEW6432 }
  if (-not $Python.ContainsKey($Arch)) { throw ('Unsupported processor architecture: ' + $Arch) }
  $ArchNative = if ($Arch -eq 'ARM64') { 'win-arm64' } else { 'win-x64' }

  $PyExe = Join-Path $Root 'python\python.exe'
  $LegacyPyDir = Join-Path $LegacyRoot 'python'
  if (-not (Test-Path $PyExe)) {
    if (Test-Path (Join-Path $LegacyPyDir 'python.exe')) {
      Write-Host '  Copying existing Python runtime...'
      Copy-Item $LegacyPyDir (Join-Path $Root 'python') -Recurse -Force
    } else {
      $PyInfo = $Python[$Arch]
      $PyZip = Join-Path $Root 'python.zip'
      $NearPy = Join-Path (Split-Path -Parent $env:RC_SELF) (Split-Path -Leaf $PyInfo.Url)
      if (Test-Path $NearPy) {
        Copy-Item $NearPy $PyZip -Force
      } else {
        Write-Host '  Downloading Python (~11 MB)...'
        Invoke-WebRequest -UseBasicParsing -Uri $PyInfo.Url -OutFile $PyZip
      }
      if ((Get-FileHash -Algorithm SHA256 $PyZip).Hash.ToLower() -ne $PyInfo.Sha) {
        Remove-Item $PyZip -Force
        throw 'Python archive checksum mismatch.'
      }
      Expand-Archive -Path $PyZip -DestinationPath (Join-Path $Root 'python') -Force
      Remove-Item $PyZip -Force
    }
  }

  # The running app holds these files, so new ones wait in their own folder until it is closed. The mark says which version is in place.
  # On an ARM computer Windows may run the app as ARM64 or as emulated x64, and each needs its own loader (Program.cs picks it).
  $WvFiles = @('Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.WinForms.dll', 'WebView2Loader.dll', 'win-x64\WebView2Loader.dll')
  $WvMark = Join-Path $Root 'webview2.txt'
  $WvDir = $Root
  $WvNew = Join-Path $Root 'wv2_new'
  $Missing = @($WvFiles | Where-Object { -not (Test-Path (Join-Path $Root $_)) })
  if ($Missing.Count -or -not (Test-Path $WvMark) -or ([IO.File]::ReadAllText($WvMark).Trim() -ne $WebView2Sha)) {
    Write-Host '  Downloading WebView2 SDK (~4 MB)...'
    $PkgZip = Join-Path $Root 'wv2.zip'
    Invoke-WebRequest -UseBasicParsing -Uri $WebView2Url -OutFile $PkgZip
    if ((Get-FileHash -Algorithm SHA256 $PkgZip).Hash.ToLower() -ne $WebView2Sha) {
      Remove-Item $PkgZip -Force
      throw 'WebView2 SDK checksum mismatch.'
    }
    $PkgOut = Join-Path $Root 'wv2_tmp'
    foreach ($Old in @($PkgOut, $WvNew)) { if (Test-Path $Old) { Remove-Item $Old -Recurse -Force } }
    Expand-Archive -Path $PkgZip -DestinationPath $PkgOut -Force
    Remove-Item $PkgZip -Force
    New-Item -ItemType Directory -Force -Path (Join-Path $WvNew 'win-x64') | Out-Null
    Copy-Item (Join-Path $PkgOut 'lib\net462\Microsoft.Web.WebView2.Core.dll') $WvNew -Force
    Copy-Item (Join-Path $PkgOut 'lib\net462\Microsoft.Web.WebView2.WinForms.dll') $WvNew -Force
    Copy-Item (Join-Path $PkgOut ('runtimes\' + $ArchNative + '\native\WebView2Loader.dll')) $WvNew -Force
    Copy-Item (Join-Path $PkgOut 'runtimes\win-x64\native\WebView2Loader.dll') (Join-Path $WvNew 'win-x64') -Force
    Remove-Item $PkgOut -Recurse -Force
    $WvDir = $WvNew
  }

  $HasRuntime = $false
  foreach ($rk in @(
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
    'HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
    'HKCU:\Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
  )) {
    if (Test-Path $rk) {
      $pv = (Get-ItemProperty -Path $rk -Name 'pv' -ErrorAction SilentlyContinue).pv
      if ($pv -and $pv -ne '0.0.0.0') { $HasRuntime = $true; break }
    }
  }
  if (-not $HasRuntime) {
    Write-Host '  Installing Microsoft Edge WebView2 Runtime...'
    $BootExe = Join-Path $Root 'MicrosoftEdgeWebview2Setup.exe'
    Invoke-WebRequest -UseBasicParsing -Uri $WebView2BootUrl -OutFile $BootExe
    $proc = Start-Process -FilePath $BootExe -ArgumentList '/silent', '/install' -Wait -PassThru
    Remove-Item $BootExe -Force -ErrorAction SilentlyContinue
    if ($proc.ExitCode -ne 0) {
      throw ('WebView2 Runtime installer exited with code ' + $proc.ExitCode)
    }
  }

  $IconPng = Join-Path $Root 'icon.png'
  $IconIco = Join-Path $Root 'icon.ico'
  if (Test-Path $IconPng) {
    Add-Type -AssemblyName System.Drawing
    $src = [System.Drawing.Image]::FromFile($IconPng)
    try {
      $bmp = New-Object System.Drawing.Bitmap 256, 256
      try {
        $g = [System.Drawing.Graphics]::FromImage($bmp)
        $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
        $g.DrawImage($src, 0, 0, 256, 256)
        $g.Dispose()
        $ms = New-Object System.IO.MemoryStream
        $bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
        $pngBytes = $ms.ToArray()
        $ms.Dispose()
        $fs = [System.IO.File]::Open($IconIco, [System.IO.FileMode]::Create)
        $bw = New-Object System.IO.BinaryWriter($fs)
        $bw.Write([UInt16]0); $bw.Write([UInt16]1); $bw.Write([UInt16]1)
        $bw.Write([Byte]0); $bw.Write([Byte]0); $bw.Write([Byte]0); $bw.Write([Byte]0)
        $bw.Write([UInt16]1); $bw.Write([UInt16]32)
        $bw.Write([UInt32]$pngBytes.Length); $bw.Write([UInt32]22)
        $bw.Write($pngBytes)
        $bw.Dispose(); $fs.Dispose()
      } finally { $bmp.Dispose() }
    } finally { $src.Dispose() }
  }

  $Fw64 = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
  $Fw32 = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319'
  $Fw = if (Test-Path (Join-Path $Fw64 'csc.exe')) { $Fw64 } else { $Fw32 }
  $Csc = Join-Path $Fw 'csc.exe'
  if (-not (Test-Path $Csc)) { throw '.NET Framework 4.x compiler (csc.exe) was not found.' }

  Write-Host '  Building RemoteClaude.exe and rc-elements.exe...'
  $OutExe = Join-Path $Root 'RemoteClaude.exe'
  $OutElem = Join-Path $Root 'rc-elements.exe'
  $NewExe = Join-Path $Root 'RemoteClaude.new.exe'
  $NewElem = Join-Path $Root 'rc-elements.new.exe'
  $AppArgs = @(
    '/nologo', '/optimize+', '/platform:anycpu', '/target:winexe', ('/out:' + $NewExe),
    ('/win32manifest:' + (Join-Path $Root 'app.manifest')),
    '/r:System.Windows.Forms.dll', '/r:System.Drawing.dll', '/r:System.Net.Http.dll', '/r:System.Web.Extensions.dll',
    ('/r:' + (Join-Path $WvDir $WvFiles[0])), ('/r:' + (Join-Path $WvDir $WvFiles[1]))
  )
  if (Test-Path $IconIco) { $AppArgs += ('/win32icon:' + $IconIco) }
  $AppArgs += (Join-Path $Root 'Program.cs')
  $AppArgs += (Join-Path $Root 'Browser.cs')
  & $Csc @AppArgs
  if ($LASTEXITCODE -ne 0) { throw ('RemoteClaude.exe build failed with code ' + $LASTEXITCODE) }

  $Wpf = Join-Path $Fw 'WPF'
  $ElemArgs = @(
    '/nologo', '/optimize+', '/platform:anycpu', '/target:exe', ('/out:' + $NewElem),
    ('/r:' + (Join-Path $Wpf 'UIAutomationClient.dll')),
    ('/r:' + (Join-Path $Wpf 'UIAutomationTypes.dll')),
    ('/r:' + (Join-Path $Wpf 'WindowsBase.dll')),
    '/r:System.Web.Extensions.dll',
    (Join-Path $Root 'Elements.cs')
  )
  & $Csc @ElemArgs
  if ($LASTEXITCODE -ne 0) { throw ('rc-elements.exe build failed with code ' + $LASTEXITCODE) }

  Get-Process RemoteClaude, rc-elements -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
  Get-Process pythonw, python -ErrorAction SilentlyContinue | Where-Object {
    $_.Path -and ($_.Path.StartsWith($Root) -or $_.Path.StartsWith($LegacyRoot))
  } | Stop-Process -Force -ErrorAction SilentlyContinue
  $Moved = $false
  for ($n = 0; $n -lt 20 -and -not $Moved; $n++) {
    Start-Sleep -Milliseconds 500
    try {
      if ($WvDir -eq $WvNew) {
        New-Item -ItemType Directory -Force -Path (Join-Path $Root 'win-x64') | Out-Null
        foreach ($Name in $WvFiles) { Copy-Item (Join-Path $WvNew $Name) (Join-Path $Root $Name) -Force }
        [IO.File]::WriteAllText($WvMark, $WebView2Sha)
      }
      if (Test-Path $NewExe) { Move-Item $NewExe $OutExe -Force }
      if (Test-Path $NewElem) { Move-Item $NewElem $OutElem -Force }
      $Moved = $true
    } catch { }
  }
  if (-not $Moved) { throw 'The old version is still running. Close Remote Claude and try again.' }
  if (Test-Path $WvNew) { Remove-Item $WvNew -Recurse -Force -ErrorAction SilentlyContinue }
  Copy-Item (Join-Path $Root 'app.config') ($OutExe + '.config') -Force

  $AltList = @()
  if ($Alternates) { $AltList = @($Alternates -split '\s+' | Where-Object { $_ }) }
  $AppCfg = @{ portal = $Portal; alternates = $AltList; build = $Build } | ConvertTo-Json -Compress
  [IO.File]::WriteAllText((Join-Path $Root 'app.json'), $AppCfg, (New-Object System.Text.UTF8Encoding $false))

  $RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
  if (Test-Path $RunKey) {
    Remove-ItemProperty -Path $RunKey -Name 'ClaudePortalAgent' -ErrorAction SilentlyContinue
  } else {
    New-Item -Path $RunKey -Force | Out-Null
  }
  Set-ItemProperty -Path $RunKey -Name 'RemoteClaude' -Value ('"' + $OutExe + '"')

  $LegacyMenu = Join-Path ([Environment]::GetFolderPath('Programs')) 'Claude Portal'
  if (Test-Path $LegacyMenu) { Remove-Item $LegacyMenu -Recurse -Force -ErrorAction SilentlyContinue }

  $Shell = New-Object -ComObject WScript.Shell
  foreach ($LinkPath in @(
    (Join-Path ([Environment]::GetFolderPath('Programs')) 'Remote Claude.lnk'),
    (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Remote Claude.lnk')
  )) {
    $s = $Shell.CreateShortcut($LinkPath)
    $s.TargetPath = $OutExe
    $s.WorkingDirectory = $Root
    if (Test-Path $IconIco) { $s.IconLocation = $IconIco }
    $s.Description = 'Remote Claude'
    $s.Save()
  }

  Start-Process -FilePath $OutExe -WorkingDirectory $Root
  Write-Host ''
  Write-Host '  Done! Remote Claude is starting now.'
  Write-Host '  Shortcut Ctrl+Alt+Space opens or hides the window.'
} catch {
  Write-Host ''
  Write-Host ('  Setup failed: ' + $_.Exception.Message) -ForegroundColor Red
  exit 1
}
