Set-Location -LiteralPath $PSScriptRoot
Start-Process -FilePath 'pythonw' -ArgumentList '-m', 'gui_app' -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
