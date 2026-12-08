$ErrorActionPreference = 'Stop'
$gatewayArguments = @($args)
$gatewayInput = @($input)
$runtimeFile = Join-Path $PSScriptRoot 'python-path.txt'
$gatewayPython = [IO.File]::ReadAllText($runtimeFile).Trim()
if (-not (Test-Path -LiteralPath $gatewayPython -PathType Leaf)) {
    throw 'Python was moved. Reinstall GigaChad with -Python pointing at Python 3.11 or newer.'
}

$previous = @{}
$keyNames = @()
$gatewayProvider = 'nvidia'
for ($argIndex = 0; $argIndex -lt $gatewayArguments.Count; $argIndex++) {
    if ($gatewayArguments[$argIndex] -eq '--provider' -and ($argIndex + 1) -lt $gatewayArguments.Count) {
        $gatewayProvider = $gatewayArguments[$argIndex + 1]
    } elseif ($gatewayArguments[$argIndex] -match '^--provider=(.*)$') {
        $gatewayProvider = $Matches[1]
    }
}
if ($gatewayArguments -notcontains '--doctor' -and $gatewayArguments -notcontains '--list-models') {
    if ($gatewayProvider -eq 'nvidia') { $keyNames = @('NVIDIA_API_KEY') }
    if ($gatewayProvider -eq 'openrouter') { $keyNames = @('OPENROUTER_API_KEY') }
}
foreach ($keyName in $keyNames) {
    $previous[$keyName] = [Environment]::GetEnvironmentVariable($keyName)
    $localValue = [Environment]::GetEnvironmentVariable($keyName, 'User')
    if (-not [string]::IsNullOrWhiteSpace($localValue)) {
        [Environment]::SetEnvironmentVariable($keyName, $localValue)
    }
}
try {
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $entry = Join-Path $PSScriptRoot 'gateway.py'
    if ($gatewayInput.Count) {
        ($gatewayInput -join "`n") | & $gatewayPython -X utf8 -B $entry @gatewayArguments
    } else {
        & $gatewayPython -X utf8 -B $entry @gatewayArguments
    }
    $gatewayExit = $LASTEXITCODE
} finally {
    foreach ($keyName in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($keyName, $previous[$keyName])
    }
}
exit $gatewayExit
