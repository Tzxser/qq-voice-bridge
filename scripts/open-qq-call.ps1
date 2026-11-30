[CmdletBinding()]
param(
    [ValidateSet('Menu','Check','Dial','Wait','ReturnMissed','StartWatch','StopWatch','WatchStatus','ResumeWatch','JoinGroup','Pair')]
    [string]$Mode = 'Menu',
    [string]$GroupId
)
$ErrorActionPreference = 'Stop'
$services = Join-Path $env:LOCALAPPDATA 'LIFE-QQ'
$callDir = Join-Path $services 'native-call'
$python = Join-Path $services 'astrbot/Scripts/python.exe'
$controller = Join-Path $callDir 'call.py'
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = Join-Path $callDir 'vendor'
$env:PYTHONNOUSERSITE = '1'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

function Invoke-Call([string]$action, [string]$selectedGroup) {
    if (!(Test-Path -LiteralPath $python -PathType Leaf) -or !(Test-Path -LiteralPath $controller -PathType Leaf)) {
        Write-Host '请先在融合版配置 QQ 助手服务，再运行随包的 setup-qq-call.ps1 安装通话组件。'
        return 2
    }
    if ($action -eq 'JoinGroup') {
        if (!$selectedGroup) { $selectedGroup = Read-Host '请输入正在语音通话的 QQ 群号' }
        $selectedGroup = $selectedGroup.Trim()
        if ($selectedGroup -cnotmatch '^[1-9][0-9]{4,14}$') {
            Write-Host '请输入完整的数字群号。'
            return 2
        }
        & $python $controller '--join-group' $selectedGroup | Out-Host
        return $LASTEXITCODE
    }
    $argument = @{
        Pair = '--pair'
        Check = '--check'
        Dial = '--dial'
        Wait = '--wait'
        ReturnMissed = '--return-missed'
        StartWatch = 'start'
        StopWatch = 'stop'
        WatchStatus = 'status'
        ResumeWatch = 'resume'
    }[$action]
    $scriptFile = $controller
    if ($action -in 'StartWatch','StopWatch','WatchStatus','ResumeWatch') {
        $scriptFile = Join-Path $callDir 'call_service.py'
        if (!(Test-Path -LiteralPath $scriptFile -PathType Leaf)) {
            Write-Host '请先安装融合版的 QQ 通话组件。'
            return 2
        }
    }
    & $python $scriptFile $argument | Out-Host
    return $LASTEXITCODE
}

function Show-CallerLabel {
    $labelTool = Join-Path $callDir 'call_label.py'
    if (!(Test-Path -LiteralPath $labelTool -PathType Leaf) -or !(Test-Path -LiteralPath $python -PathType Leaf)) {
        Write-Host '请先安装融合版的 QQ 通话组件。'
        return
    }
    $stageNames = @{
        off = '未设置'
        preparing = '等待 QQ 同步好友备注'
        trial = '已准备好，请用主号拨一次语音电话'
        proven = '主号来电已核实并接通，可以保留这项设置'
        active = '已启用'
        expired = '试用已过期，请确认原备注已恢复'
        restoring = '正在核对原备注是否已恢复'
        pending_revert = '正在等待 QQ 同步后恢复原备注'
    }
    while ($true) {
        $statusLine = & $python $labelTool status
        if ($LASTEXITCODE -ne 0) { return }
        $phase = [string]$statusLine -replace '^private_label=', ''
        $stage = $stageNames[$phase]
        if (!$stage) { $stage = '请重新核实 QQ 账号状态' }
        Write-Host "主号来电识别 · $stage"
        if ($phase -eq 'preparing') { Write-Host '1  重新核对 QQ 同步状态' }
        else { Write-Host '1  给主号好友备注加上识别后缀并开始试用' }
        Write-Host '2  保留已通过来电测试的备注'
        Write-Host '3  恢复原备注'
        Write-Host '0  返回'
        switch (Read-Host '请选择') {
            '1' {
                $action = if ($phase -eq 'preparing') { 'verify' } else { 'start' }
                & $python $labelTool $action | Out-Null
            }
            '2' { & $python $labelTool keep | Out-Null }
            '3' { & $python $labelTool restore | Out-Null }
            '0' { return }
            default { Write-Host '请输入 0 到 3。' }
        }
    }
}

if ($Mode -ne 'Menu') { exit (Invoke-Call $Mode $GroupId) }
Write-Host '肥鱼 QQ 语音通话'
Write-Host '已配对的主号也可以私聊肥鱼发送「/QQ电话」，从 QQ 接听回拨。'
while ($true) {
    $null = Invoke-Call 'WatchStatus'
    Write-Host "`n1  检查通话设备"
    Write-Host '2  让肥鱼给已配对的主号打一次 QQ 语音电话'
    Write-Host '3  等候主号来电，QQ 显示可核对的号码时接听（试用）'
    Write-Host '4  两分钟内，主号从这台电脑拨给肥鱼若未接，回拨一次（试用）'
    Write-Host '5  开启或重新核实主号来电守候（核实语音来电后直接接听，语音或视频未接后回语音）'
    Write-Host '6  暂停自动接听与未接回拨'
    Write-Host '7  刷新守候状态'
    Write-Host '8  管理主号的来电识别备注'
    Write-Host '9  让肥鱼加入指定群正在进行的 QQ 语音'
    Write-Host '10  首次配对助手与主号的电脑 QQ'
    Write-Host '0  退出'
    $choice = Read-Host '请选择'
    switch ($choice) {
        '1' { $null = Invoke-Call 'Check' }
        '2' { $null = Invoke-Call 'Dial' }
        '3' { $null = Invoke-Call 'Wait' }
        '4' { $null = Invoke-Call 'ReturnMissed' }
        '5' { $null = Invoke-Call 'StartWatch' }
        '6' { $null = Invoke-Call 'StopWatch' }
        '7' { continue }
        '8' { Show-CallerLabel }
        '9' { $null = Invoke-Call 'JoinGroup' $GroupId }
        '10' { $null = Invoke-Call 'Pair' }
        '0' { return }
        default { Write-Host '请输入 0 到 10。' }
    }
}
