[CmdletBinding()]
param([switch]$CopyReviewToken)

$ErrorActionPreference = 'Stop'
$previousEnvironment = $env:APP_ENV
$previousToken = $env:ITERA_REVIEW_TOKEN

Push-Location -LiteralPath $PSScriptRoot
try {
    $localUv = Join-Path $PSScriptRoot '.tooling/bin/uv.exe'
    $uvOptions = @()
    if (Test-Path -LiteralPath $localUv -PathType Leaf) {
        $uvPath = $localUv
        $uvOptions = @('--cache-dir', (Join-Path $PSScriptRoot '.tooling/uv-cache'))
    } else {
        $uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue
        if (-not $uv) { throw 'Install uv 0.9.17 as described in README.md, then run this launcher again.' }
        $uvPath = $uv.Source
    }

    $env:APP_ENV = 'local'
    if (-not $env:ITERA_REVIEW_TOKEN) {
        if (-not $CopyReviewToken) { throw 'Use -CopyReviewToken or set ITERA_REVIEW_TOKEN before launching.' }
        $env:ITERA_REVIEW_TOKEN = & $uvPath @uvOptions run --locked python -c 'import secrets; print(secrets.token_urlsafe(32))'
        if ($LASTEXITCODE -ne 0 -or -not $env:ITERA_REVIEW_TOKEN) { throw 'Could not generate the local review token.' }
    }
    if ($CopyReviewToken) {
        Set-Clipboard -Value $env:ITERA_REVIEW_TOKEN
        Write-Host 'The review token is on your clipboard.'
    }

    $reviewHost = if ($env:APP_HOST -eq '::1') { '[::1]' } else { '127.0.0.1' }
    $reviewPort = if ($env:APP_PORT) { $env:APP_PORT } else { '8000' }
    Write-Host "Open http://${reviewHost}:${reviewPort}/ in your browser. Keep this terminal open."
    & $uvPath @uvOptions run --locked python -m itera.api
    if ($LASTEXITCODE -ne 0) { throw "Itera exited with code $LASTEXITCODE." }
} finally {
    $env:APP_ENV = $previousEnvironment
    $env:ITERA_REVIEW_TOKEN = $previousToken
    Pop-Location
}
