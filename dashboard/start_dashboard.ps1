$repoRoot = Split-Path -Parent $PSScriptRoot
$py = Join-Path $repoRoot "client\.venv\Scripts\python.exe"
$srv = Join-Path $PSScriptRoot "server.py"
& $py $srv --host 127.0.0.1 --port 18765
