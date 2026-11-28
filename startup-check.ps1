function Get-ExpectedService {
    param([string]$Python)
    $identityJson = & $Python -m backend.launch_check
    if ($LASTEXITCODE -ne 0) {
        throw '本地构建检查未通过，请按上方提示重新初始化。'
    }
    try {
        return ($identityJson | ConvertFrom-Json -ErrorAction Stop)
    }
    catch {
        throw '无法读取本地启动信息，请重新初始化。'
    }
}

function Get-ServiceHealth {
    param([string]$BaseUrl, [int]$TimeoutSec = 2)
    try {
        $result = Invoke-RestMethod -Uri "$BaseUrl/api/health" -TimeoutSec $TimeoutSec -MaximumRedirection 0 -ErrorAction Stop
        return ,$result
    }
    catch {
        return $null
    }
}

function Test-ServiceMatch {
    param($Health, $Expected)
    if ($Health -isnot [PSCustomObject] -or $Expected -isnot [PSCustomObject]) { return $false }
    foreach ($field in @('status', 'app', 'app_version', 'build_id', 'engine_version', 'project_id')) {
        $actual = $Health.PSObject.Properties[$field]
        $wanted = $Expected.PSObject.Properties[$field]
        if ($null -eq $actual -or $null -eq $wanted -or
            $actual.Value -isnot [string] -or $wanted.Value -isnot [string] -or
            [string]::IsNullOrEmpty($wanted.Value) -or $actual.Value -cne $wanted.Value) {
            return $false
        }
    }
    foreach ($field in @('build_id', 'project_id')) {
        if ($Health.PSObject.Properties[$field].Value -cnotmatch '\A[0-9a-f]{64}\z') { return $false }
    }
    $instance = $Health.PSObject.Properties['instance_id']
    return ($null -ne $instance -and $instance.Value -is [string] -and
            $instance.Value -cmatch '\A[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}\z')
}

function New-BrowserHelperSource {
    param([string]$CheckScript, $Expected, [string]$BaseUrl)
    $encodedExpected = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($Expected | ConvertTo-Json -Compress)))
    $template = @'
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. '__CHECK_SCRIPT__'
$expected = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__EXPECTED__')) | ConvertFrom-Json
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    $health = Get-ServiceHealth -BaseUrl '__BASE_URL__' -TimeoutSec 1
    if (Test-ServiceMatch -Health $health -Expected $expected) {
        Start-Process '__BASE_URL__'
        exit 0
    }
    if ($null -ne $health) { exit 1 }
    Start-Sleep -Seconds 1
}
exit 1
'@
    return $template.Replace('__EXPECTED__', $encodedExpected).Replace('__BASE_URL__', $BaseUrl.Replace("'", "''")).Replace('__CHECK_SCRIPT__', $CheckScript.Replace("'", "''"))
}
