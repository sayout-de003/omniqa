# Compiles the Windows helper with the C# compiler that is part of Windows. Run once after install.
$ErrorActionPreference = 'Stop'
$net = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319"
$out = Join-Path $PSScriptRoot 'build'
New-Item -ItemType Directory -Force $out | Out-Null
$refs = 'System.dll', 'System.Core.dll', 'System.Drawing.dll', 'System.Web.Extensions.dll',
  'WPF\WindowsBase.dll', 'WPF\UIAutomationClient.dll', 'WPF\UIAutomationTypes.dll' | ForEach-Object { "/r:$net\$_" }
& "$net\csc.exe" /nologo /optimize /platform:x64 /target:exe "/out:$out\omniqa-desktop-helper.exe" $refs `
  (Join-Path $PSScriptRoot 'vendor\opensky\windows-helper.cs')
if ($LASTEXITCODE) { exit $LASTEXITCODE }
