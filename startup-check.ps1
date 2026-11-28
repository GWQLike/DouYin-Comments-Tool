function Get-ExpectedService {
    param([string]$Python)
    $identityJson = & $Python -m backend.launch_check
    if ($LASTEXITCODE -ne 0) {
        throw '本地构建检查未通过，请按上方提示重新初始化。'
    }
    try {
        $expected = $identityJson | ConvertFrom-Json -ErrorAction Stop
    }
    catch {
        throw '无法读取本地启动信息，请重新初始化。'
    }
    if (-not (Test-ServiceIdentity -Identity $expected) -or $expected.status -cne 'ok' -or $expected.app -cne 'douyin-comments') {
        throw '本地启动信息无效，请重新初始化。'
    }
    return $expected
}

function New-ServiceResult {
    param([string]$Code, [string]$Message = '', $Health = $null)
    return [PSCustomObject]@{ Code = $Code; Message = $Message; Health = $Health; Reusable = ($Code -eq 'match') }
}

function Get-ServiceHealth {
    param([string]$BaseUrl, [int]$TimeoutSec = 2)
    try {
        $response = Invoke-WebRequest -Uri "$BaseUrl/api/health" -UseBasicParsing -TimeoutSec $TimeoutSec -MaximumRedirection 0 -ErrorAction Stop
    }
    catch {
        if ($_.FullyQualifiedErrorId -like 'MaximumRedirectExceeded*') {
            return (New-ServiceResult 'redirect' '健康接口发生重定向，无法确认服务身份，已停止打开页面。请检查端口上的服务。')
        }
        $errorObject = $_.Exception
        for ($depth = 0; $depth -lt 8 -and $null -ne $errorObject; $depth++) {
            $responseProperty = $errorObject.PSObject.Properties['Response']
            if ($null -ne $responseProperty -and $null -ne $responseProperty.Value) {
                $status = [int]$responseProperty.Value.StatusCode
                if ($status -eq 503) {
                    return (New-ServiceResult 'not_ready' '端口上的服务尚未就绪，请等待原服务启动；持续无响应时，请正常退出原服务后重试。')
                }
                if ($status -ge 300 -and $status -lt 400) {
                    return (New-ServiceResult 'redirect' '健康接口发生重定向，无法确认服务身份，已停止打开页面。请检查端口上的服务。')
                }
                return (New-ServiceResult 'http_error' '健康接口返回 HTTP 错误，无法核对服务。请检查原服务窗口，正常退出后重试。')
            }
            $statusProperty = $errorObject.PSObject.Properties['Status']
            if ($null -ne $statusProperty -and $statusProperty.Value -eq [Net.WebExceptionStatus]::Timeout) {
                return (New-ServiceResult 'request_timeout' '健康接口请求超时，无法确认原服务状态。请检查原服务窗口，正常退出后重试。')
            }
            $errorObject = $errorObject.InnerException
        }
        return (New-ServiceResult 'request_failed' '无法连接健康接口。若端口仍被占用，请检查原服务窗口并正常退出后重试。')
    }
    if ([int]$response.StatusCode -ne 200) {
        return (New-ServiceResult 'http_error' '健康接口未返回成功状态，无法核对服务。请检查原服务窗口，正常退出后重试。')
    }
    try {
        if ($response.Content -isnot [string] -or [string]::IsNullOrWhiteSpace($response.Content) -or
            $response.Content.Length -gt 16384 -or -not $response.Content.TrimStart().StartsWith('{')) {
            throw 'invalid content'
        }
        $health = ConvertFrom-Json -InputObject $response.Content -ErrorAction Stop
    }
    catch {
        return (New-ServiceResult 'invalid_response' '健康接口内容无效，无法核对服务。请检查原服务窗口，正常退出后重试。')
    }
    return (New-ServiceResult -Code 'response' -Health $health)
}

function Test-ServiceIdentity {
    param($Identity, [switch]$WithInstance)
    if ($Identity -isnot [PSCustomObject]) { return $false }
    foreach ($field in @('status', 'app', 'app_version', 'build_id', 'engine_version', 'project_id')) {
        $property = $Identity.PSObject.Properties[$field]
        if ($null -eq $property -or $property.Value -isnot [string] -or [string]::IsNullOrEmpty($property.Value)) {
            return $false
        }
    }
    foreach ($field in @('build_id', 'project_id')) {
        if ($Identity.PSObject.Properties[$field].Value -cnotmatch '\A[0-9a-f]{64}\z') { return $false }
    }
    if (-not $WithInstance) { return $true }
    $instance = $Identity.PSObject.Properties['instance_id']
    return ($null -ne $instance -and $instance.Value -is [string] -and
            $instance.Value -cmatch '\A[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}\z')
}

function Get-ServiceDecision {
    param($Health, $Expected)
    if (-not (Test-ServiceIdentity -Identity $Expected) -or $Expected.status -cne 'ok' -or $Expected.app -cne 'douyin-comments') {
        return (New-ServiceResult 'invalid_local' '本地启动信息无效，请重新初始化。')
    }
    if ($Health -isnot [PSCustomObject]) {
        return (New-ServiceResult 'invalid_response' '健康接口内容无效，无法核对服务。请检查原服务窗口，正常退出后重试。')
    }
    $appProperty = $Health.PSObject.Properties['app']
    $statusProperty = $Health.PSObject.Properties['status']
    if ($null -eq $appProperty -or $appProperty.Value -isnot [string] -or
        $null -eq $statusProperty -or $statusProperty.Value -isnot [string]) {
        return (New-ServiceResult 'invalid_response' '健康接口缺少有效的服务信息，请检查原服务窗口，正常退出后重试。')
    }
    if ($appProperty.Value -cne $Expected.app) {
        return (New-ServiceResult 'other_service' '端口 8765 上运行的是其他程序，不能复用。请使用其他程序的窗口正常退出后重试。')
    }
    foreach ($field in @('app_version', 'build_id', 'engine_version', 'project_id', 'instance_id')) {
        if ($null -eq $Health.PSObject.Properties[$field]) {
            return (New-ServiceResult 'legacy_service' '运行中的工具缺少版本或实例信息，可能是旧版。请先在原页面停止采集，正常退出原服务，再重新初始化并启动。')
        }
    }
    if (-not (Test-ServiceIdentity -Identity $Health -WithInstance) -or $statusProperty.Value -cne 'ok') {
        return (New-ServiceResult 'invalid_response' '运行中服务的版本或实例信息无效，不能复用。请检查原服务窗口，正常退出后重新初始化。')
    }
    if ($Health.project_id -cne $Expected.project_id) {
        return (New-ServiceResult 'different_project' '端口上的工具属于另一份项目或数据目录。请使用对应项目的窗口，或在停止采集后正常退出原服务，再启动当前项目。')
    }
    foreach ($field in @('app_version', 'build_id', 'engine_version')) {
        if ($Health.PSObject.Properties[$field].Value -cne $Expected.PSObject.Properties[$field].Value) {
            return (New-ServiceResult 'outdated_service' '运行中的服务与当前构建不一致。请先在原页面停止采集，正常退出原服务，重新初始化后再启动。')
        }
    }
    return (New-ServiceResult 'match')
}

function Test-ServiceMatch {
    param($Health, $Expected)
    return (Get-ServiceDecision -Health $Health -Expected $Expected).Reusable
}

function Get-ServiceProbeDecision {
    param($Probe, $Expected)
    if ($Probe.Code -eq 'response') {
        return (Get-ServiceDecision -Health $Probe.Health -Expected $Expected)
    }
    return $Probe
}

function Get-ServicePortState {
    param([string]$HostName = '127.0.0.1', [int]$Port = 8765)
    $client = New-Object Net.Sockets.TcpClient
    try {
        $operation = $client.ConnectAsync($HostName, $Port)
        # Windows may take two seconds to report a loopback connection refusal.
        if (-not $operation.Wait(3000)) { return 'unknown' }
        if ($client.Connected) { return 'open' }
        return 'unknown'
    }
    catch {
        $errorObject = $_.Exception
        for ($depth = 0; $depth -lt 8 -and $null -ne $errorObject; $depth++) {
            if ($errorObject -is [Net.Sockets.SocketException] -and $errorObject.SocketErrorCode -eq [Net.Sockets.SocketError]::ConnectionRefused) {
                return 'closed'
            }
            $errorObject = $errorObject.InnerException
        }
        return 'unknown'
    }
    finally { $client.Dispose() }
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
    $probe = Get-ServiceHealth -BaseUrl '__BASE_URL__' -TimeoutSec 1
    $decision = Get-ServiceProbeDecision -Probe $probe -Expected $expected
    if ($decision.Reusable) {
        Start-Process '__BASE_URL__'
        exit 0
    }
    if ($decision.Code -notin @('not_ready', 'request_timeout', 'request_failed')) {
        [Console]::Error.WriteLine($decision.Message)
        exit 1
    }
    Start-Sleep -Seconds 1
}
[Console]::Error.WriteLine('等待服务就绪超时，已停止自动打开页面。请检查原服务窗口，正常退出后重试。')
exit 1
'@
    return $template.Replace('__EXPECTED__', $encodedExpected).Replace('__BASE_URL__', $BaseUrl.Replace("'", "''")).Replace('__CHECK_SCRIPT__', $CheckScript.Replace("'", "''"))
}
