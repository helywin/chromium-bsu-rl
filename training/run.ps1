param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('dqn', 'ppo')]
    [string] $Model,
    [ValidateSet('campaign', 'evaluate', 'train', 'video')]
    [string] $Mode = 'campaign',
    [ValidateRange(1, 2147483647)]
    [int] $Ticks,
    [uint32] $Seed,
    [ValidateRange(1, 2147483647)]
    [int] $Trials,
    [ValidateRange(1, 2147483647)]
    [int] $Episodes,
    [ValidateRange(1, 16)]
    [int[]] $StartLevels,
    [switch] $Fast,
    [switch] $BasicControls,
    [string] $Checkpoint
)

$ErrorActionPreference = 'Stop'
$Model = $Model.ToLowerInvariant()
$Mode = $Mode.ToLowerInvariant()
$root = Split-Path -Parent $PSScriptRoot
$artifacts = Join-Path $root 'artifacts'
$weights = "training/models/$Model.pt"
if ($PSBoundParameters.ContainsKey('Trials') -and $Mode -ne 'campaign') {
    throw '-Trials is only for campaigns without restarts.'
}
if ($StartLevels -and $Mode -ne 'train') {
    throw '-StartLevels is only for training.'
}
if ($Fast -and $Mode -ne 'campaign') { throw '-Fast is only for campaign inference.' }
if ($BasicControls -and $Mode -eq 'train') { throw 'Training already uses the basic controls.' }
if ($Episodes -and $Mode -ne 'evaluate') { throw '-Episodes is only for first-level evaluation.' }
if ($Checkpoint) {
    $resolved = (Resolve-Path -LiteralPath $Checkpoint).ProviderPath
    $prefix = "$artifacts\"
    if (!$resolved.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The selected checkpoint must be inside this project''s artifacts directory.'
    }
    $weights = $resolved.Substring($prefix.Length).Replace('\', '/')
}
if ($Mode -ne 'train' -and !(Test-Path -LiteralPath (Join-Path $artifacts $weights) -PathType Leaf)) {
    throw "Missing local model $weights. See training/README.md."
}
New-Item -ItemType Directory -Path $artifacts -Force | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
$output = "training/runs/$stamp-$Model-$Mode"
$options = @('run', '--rm', '--init', '--network', 'none', '--mount',
    "type=bind,source=$artifacts,target=/opt/chromium-bsu-rl/artifacts")
if ($Mode -eq 'train') {
    $options += @('--gpus', 'all')
    $params = @($Model)
    if ($Checkpoint) { $params += @('--initial', "artifacts/$weights") }
    if ($StartLevels) { $params += @('--start-levels') + $StartLevels }
} else {
    $params = @('--model', "artifacts/$weights")
}
$params += @('--output', "artifacts/$output")
if ($PSBoundParameters.ContainsKey('Ticks')) { $params += @('--ticks', "$Ticks") }
if ($PSBoundParameters.ContainsKey('Seed')) { $params += @('--seed', "$Seed") }
if ($PSBoundParameters.ContainsKey('Trials')) { $params += @('--trials', "$Trials") }
if ($Fast) { $params += '--fast' }
if ($BasicControls) { $params += '--basic-controls' }
if ($Episodes) { $params += @('--episodes', "$Episodes") }
if ($Mode -eq 'video') {
    $options += @('--entrypoint', 'xvfb-run', '--env', 'LP_NUM_THREADS=3')
    docker @options chromium-bsu-rl-train:local -a -s '-screen 0 640x480x24 -nolisten tcp -fbdir /tmp' `
        .venv/bin/python -m training.video --framebuffer /tmp/Xvfb_screen0 @params
} else {
    docker @options chromium-bsu-rl-train:local "training.$Mode" @params
}
if ($LASTEXITCODE -ne 0) { throw "Training container failed with exit code $LASTEXITCODE." }
Write-Output (Join-Path $artifacts $output)
