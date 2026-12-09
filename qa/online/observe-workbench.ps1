param([Parameter(Mandatory)][int]$WorkbenchPid)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$process = Get-Process -Id $WorkbenchPid
$handle = $process.MainWindowHandle
if ($handle -eq [IntPtr]::Zero) {
    throw 'No visible main window on the supplied Workbench process.'
}
$window = [System.Windows.Automation.AutomationElement]::FromHandle($handle)
if ($window.Current.ProcessId -ne $WorkbenchPid) {
    throw 'Workbench window ownership changed.'
}
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$pending = [System.Collections.Generic.Queue[System.Windows.Automation.AutomationElement]]::new()
$pending.Enqueue($window)
$types = [System.Collections.Generic.List[string]]::new()
$cap = 256
while ($pending.Count -gt 0 -and $types.Count -lt $cap) {
    $element = $pending.Dequeue()
    $types.Add($element.Current.ControlType.ProgrammaticName)
    $child = $walker.GetFirstChild($element)
    while ($null -ne $child -and ($pending.Count + $types.Count) -lt $cap) {
        $pending.Enqueue($child)
        $child = $walker.GetNextSibling($child)
    }
}
[ordered]@{
    observer = 'Windows UI Automation Control View'
    observed_at = [DateTimeOffset]::UtcNow.ToString('o')
    pid = $WorkbenchPid
    control_types = @($types)
    limit_reached = ($types.Count -eq $cap)
} | ConvertTo-Json -Depth 3 -Compress
