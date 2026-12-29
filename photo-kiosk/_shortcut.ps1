# Shortcuts with the shop's icon for one of the two programs: desktop, Start menu,
# and the start-up folder (so the program comes up by itself when the computer is turned on).
# This file is saved as UTF-8 with BOM, otherwise Windows PowerShell misreads the Hebrew names.
param([ValidateSet('main', 'station')][string]$Kind)
$name, $script, $old, $about = if ($Kind -eq 'main') {
  'פוטו איכות - הזמנות', 'main_app.py', 'Photo Orders', 'מסך ההזמנות של המחשב הראשי'
} else {
  'פוטו איכות - עמדת לקוח', 'station_app.py', 'Photo Station', 'מסך הלקוח בעמדה'
}
$shell = New-Object -ComObject WScript.Shell
foreach ($place in 'Desktop', 'Programs', 'Startup') {
  $folder = [Environment]::GetFolderPath($place)
  Remove-Item (Join-Path $folder "$old.lnk") -ErrorAction SilentlyContinue  # name used by earlier versions
  $link = $shell.CreateShortcut((Join-Path $folder "$name.lnk"))
  $link.TargetPath = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
  $link.Arguments = '"' + (Join-Path $PSScriptRoot $script) + '"'
  $link.WorkingDirectory = $PSScriptRoot
  $link.IconLocation = (Join-Path $PSScriptRoot "icons\$Kind.ico") + ',0'
  $link.Description = $about
  $link.Save()
}
