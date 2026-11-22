function Assert-SimulationPortsAvailable {
    param([int[]]$Ports)

    $listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    $occupied = @($listeners | Where-Object { $_.Port -in $Ports -and
        $_.Address.ToString() -in @('127.0.0.1', '0.0.0.0', '::') } | ForEach-Object Port | Sort-Object -Unique)
    if ($occupied.Count) {
        throw "模拟服务端口已被占用（$($occupied -join '、')）。使用主管理器时，请在主管理器运行 start mintagw。"
    }
}

function Test-SimulationListener {
    param([Diagnostics.Process]$Process, [int]$Port)

    if ($Process.HasExited) { return $false }
    $listeners = Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1' -LocalPort $Port -ErrorAction SilentlyContinue
    foreach ($listener in $listeners) {
        $child = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
        while ($child -and $child.ProcessId -ne $Process.Id) {
            if ($child.ParentProcessId -eq $child.ProcessId -or $child.CreationDate -lt $Process.StartTime) { break }
            $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($child.ParentProcessId)"
            if (-not $parent -or $parent.CreationDate -gt $child.CreationDate) { break }
            $child = $parent
        }
        if ($child -and $child.ProcessId -eq $Process.Id -and -not $Process.HasExited) { return $true }
    }
    return $false
}

function Stop-SimulationProcess {
    param([int]$ProcessId, [long]$EarliestStart, [long]$LatestStart)

    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (-not $process) { return }
    try {
        if ($process.HasExited) { return }
        $null = $process.Handle
        $started = $process.StartTime.ToUniversalTime().Ticks
        if ($started -lt $EarliestStart -or $started -gt $LatestStart) { return }
        foreach ($child in Get-CimInstance Win32_Process -Filter "ParentProcessId=$ProcessId") {
            # CIM gives microseconds. An older process with a recycled parent PID is unrelated.
            $childStart = $child.CreationDate.ToUniversalTime().Ticks
            if ($childStart + 9 -ge $started) {
                Stop-SimulationProcess -ProcessId $child.ProcessId -EarliestStart ([Math]::Max($started, $childStart)) -LatestStart ($childStart + 9)
            }
        }
        if (-not $process.HasExited) {
            try { $process.Kill() } catch [System.InvalidOperationException] {
                if (-not $process.HasExited) { throw }
            }
            if (-not $process.WaitForExit(5000)) { throw "Process $ProcessId did not stop" }
        }
    } finally {
        $process.Dispose()
    }
}

function Stop-RecordedSimulationProcess {
    param($Entry, [long]$RecordedBefore)

    if ($Entry.start_ticks) {
        Stop-SimulationProcess -ProcessId $Entry.pid -EarliestStart $Entry.start_ticks -LatestStart $Entry.start_ticks
        return
    }
    # Old manifests recorded only the PID. Also require ownership of its service port.
    $ports = @{mintagw=19000; gymnasium=19001; club=19002; library=19003; classroom=19004; schedule=19005}
    $process = Get-Process -Id $Entry.pid -ErrorAction SilentlyContinue
    if (-not $process) { return }
    try {
        if ($process.HasExited) { return }
        $started = $process.StartTime.ToUniversalTime().Ticks
        if ($started -le $RecordedBefore -and $ports.ContainsKey($Entry.name) -and
            (Test-SimulationListener -Process $process -Port $ports[$Entry.name])) {
            Stop-SimulationProcess -ProcessId $Entry.pid -EarliestStart $started -LatestStart $started
        }
    } finally {
        $process.Dispose()
    }
}
