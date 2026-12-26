# Desktop + start-up shortcuts for one of the two programs.
param([string]$Name, [string]$Script)
$shell = New-Object -ComObject WScript.Shell
foreach ($place in 'Desktop', 'Startup') {
  $link = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath($place)) "$Name.lnk"))
  $link.TargetPath = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
  $link.Arguments = '"' + (Join-Path $PSScriptRoot $Script) + '"'
  $link.WorkingDirectory = $PSScriptRoot
  $link.Save()
}
