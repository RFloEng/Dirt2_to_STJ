# SPDX-License-Identifier: Apache-2.0
# Dirt2 Stage Importer: a small Windows GUI around dr2-extract and the Blender add-on.
#   DiRT Rally 2.0 install -> stage list -> extract a stage (glb + dds + stage.json) -> open it in Blender, ready to edit
# Every action is logged with timestamps, the exact command lines, exit codes and full tool output to
# logs\gui_<date>.log next to this script (one file per session).
#Requires -Version 5.1
# -SelfTest: build the window and exit. -TestOpen <stage id> [-TestWork <dir>]: run "Open in Blender" for an already
# extracted stage through the real step queue (without opening the interactive Blender), then exit 0/1.
# -TestDiag / -TestStj <stage id> [-TestWork <dir>]: run "Collect diagnostics" / "Export STJ"
# the same way; -TestExtract <stage id> runs "Extract" (needs the DR2 install). All are for checking a package
# without clicking.
param([switch]$SelfTest, [string]$TestOpen = '', [string]$TestDiag = '', [string]$TestStj = '', [string]$TestStjLite = '', [string]$TestStjDirect = '', [string]$TestExtract = '', [string]$TestWork = '')

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$AppName = 'Dirt2 Stage Importer'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Version = '0.18.5'
$Dr2Extract = Join-Path $Root 'tools\dr2-extract\dr2-extract.exe'
$AddonPy = Join-Path $Root 'blender\dr2_stage_importer.py'
$ConverterPy = Join-Path $Root 'tools\dr2_stj.py'
$SurfaceMap = Join-Path $Root 'config\surface-map.toml'
$script:NoLaunch = $false
# shared with scriptblocks made by GetNewClosure (their $script: is their own module, not this script)
$State = @{ NoLaunch = $false; DiagZip = $null; StjFile = $null }
$SettingsDir = Join-Path $env:APPDATA 'Dirt2StageImporter'
$SettingsFile = Join-Path $SettingsDir 'settings.json'
$LogDir = Join-Path $Root 'logs'
New-Item -ItemType Directory -Force -Path $LogDir, $SettingsDir | Out-Null
$LogFile = Join-Path $LogDir ("gui_{0:yyyyMMdd_HHmmss}.log" -f (Get-Date))
# settings of the earlier name of this tool (ACR Stage Tools): DR2 / Blender / work folders carry over
$OldSettings = Join-Path $env:APPDATA 'ACRStageTools\settings.json'
if (-not (Test-Path $SettingsFile) -and (Test-Path $OldSettings)) { Copy-Item $OldSettings $SettingsFile }

# ---- logging ---------------------------------------------------------------------------------------------------------
$script:LogBox = $null
$script:LogWriter = $null
$script:LogPending = New-Object System.Collections.Generic.List[string]
# The log file stays open (shared for reading and writing) for the whole session. Sync clients (Synology Drive,
# OneDrive...) and antivirus lock files while they read them; then the lines wait in memory and are written on the next
# call. Logging never throws: a failed write must not close the GUI.
function Write-Log([string]$Text, [string]$Level = 'INFO') {
    $line = '{0:HH:mm:ss.fff} {1,-5} {2}' -f (Get-Date), $Level, $Text
    $script:LogPending.Add($line)
    try {
        if (-not $script:LogWriter) {
            $fs = New-Object System.IO.FileStream($LogFile, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write,
                ([System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete))
            $script:LogWriter = New-Object System.IO.StreamWriter($fs, (New-Object System.Text.UTF8Encoding($false)))
            $script:LogWriter.AutoFlush = $true
            if ($script:LogPending.Count -gt 1) { $script:LogWriter.WriteLine(('{0:HH:mm:ss.fff} WARN  log file was locked by another program; {1} lines written late' -f (Get-Date), ($script:LogPending.Count - 1))) }
        }
        while ($script:LogPending.Count -gt 0) { $script:LogWriter.WriteLine($script:LogPending[0]); $script:LogPending.RemoveAt(0) }
    } catch {
        if ($script:LogWriter) { try { $script:LogWriter.Dispose() } catch { } }
        $script:LogWriter = $null
        if ($script:LogPending.Count -gt 20000) { $script:LogPending.RemoveRange(0, 10000) }
    }
    if ($script:LogBox -and $Level -ne 'DEBUG') {
        try { $script:LogBox.AppendText($line + [Environment]::NewLine) } catch { }
    }
}
function Close-Log { if ($script:LogWriter) { try { $script:LogWriter.Dispose() } catch { }; $script:LogWriter = $null } }

# Folders synced by a cloud client: the sync locks files while it uploads them (the log, a .blend Blender is saving)
# and uploads gigabytes of extracted stage data.
function Get-SyncFolder([string]$Path) {
    if (-not $Path) { return $null }
    foreach ($v in $env:OneDrive, $env:OneDriveCommercial, $env:OneDriveConsumer) {
        if ($v -and $Path.StartsWith($v.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) { return 'OneDrive' }
    }
    if ($Path -match '\\(SynologyDrive|OneDrive[^\\]*|Dropbox|Google Drive|My Drive|iCloudDrive|iCloud Drive|pCloud Drive|MEGA|Nextcloud|ownCloud|Box)(\\|$)') { return $Matches[1] }
    return $null
}

function Write-Environment {
    Write-Log "$AppName $Version, script $($MyInvocation.ScriptName)" 'DEBUG'
    Write-Log ("Windows {0}, PowerShell {1} ({2}), .NET CLR {3}, culture {4}" -f [Environment]::OSVersion.Version,
        $PSVersionTable.PSVersion, $PSVersionTable.PSEdition, [Environment]::Version, (Get-Culture).Name) 'DEBUG'
    Write-Log "tool folder $Root; settings $SettingsFile; log $LogFile" 'DEBUG'
    foreach ($f in $Dr2Extract, $AddonPy, $SurfaceMap) {
        if (Test-Path $f) { $i = Get-Item $f; Write-Log ("found {0} ({1:N0} bytes, {2:yyyy-MM-dd HH:mm})" -f $f, $i.Length, $i.LastWriteTime) 'DEBUG' }
        else { Write-Log "MISSING $f" 'WARN' }
    }
    $drive = (Get-Item $Root).PSDrive
    if ($drive) { Write-Log ("free space on {0}: {1:N1} GB" -f $drive.Name, ($drive.Free / 1GB)) 'DEBUG' }
}

# ---- settings --------------------------------------------------------------------------------------------------------
function Load-Settings {
    $s = @{ Dr2 = ''; Blender = ''; Work = (Join-Path $Root 'work'); Out = (Join-Path $Root 'output'); MakeBlend = '1' }
    if (Test-Path $SettingsFile) {
        try {
            $j = Get-Content $SettingsFile -Raw | ConvertFrom-Json
            foreach ($k in @($s.Keys)) { if ($j.$k) { $s[$k] = [string]$j.$k } }
        } catch { Write-Log "settings unreadable, using defaults: $_" 'WARN' }
    }
    return $s
}
function Save-Settings {
    $o = [ordered]@{ Dr2 = $tbDr2.Text; Blender = $tbBlender.Text; Work = $tbWork.Text; Out = $tbOut.Text; MakeBlend = $(if ($cbBlend.Checked) { '1' } else { '0' }) }
    $o | ConvertTo-Json | Set-Content -Path $SettingsFile -Encoding UTF8
    Write-Log "settings saved: $(($o.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join '; ')" 'DEBUG'
}

# ---- detection -------------------------------------------------------------------------------------------------------
function Get-SteamLibraries {
    $libs = @()
    foreach ($k in 'HKLM:\SOFTWARE\WOW6432Node\Valve\Steam', 'HKLM:\SOFTWARE\Valve\Steam', 'HKCU:\SOFTWARE\Valve\Steam') {
        try {
            $p = (Get-ItemProperty -Path $k -ErrorAction Stop)
            $steam = if ($p.InstallPath) { $p.InstallPath } else { $p.SteamPath }
            if ($steam) {
                $steam = $steam -replace '/', '\'
                $libs += $steam
                $vdf = [IO.Path]::Combine($steam, 'steamapps\libraryfolders.vdf')
                if (Test-Path -LiteralPath $vdf) {
                    foreach ($m in [regex]::Matches((Get-Content $vdf -Raw), '"path"\s+"([^"]+)"')) { $libs += ($m.Groups[1].Value -replace '\\\\', '\') }
                }
            }
        } catch { }
    }
    return $libs | Select-Object -Unique
}

function Find-Dr2 {
    $cands = @()
    foreach ($lib in Get-SteamLibraries) { $cands += [IO.Path]::Combine($lib, 'steamapps\common\DiRT Rally 2.0') }
    $cands += 'C:\Games\DiRT Rally 2.0', 'C:\Program Files\EA Games\DiRT Rally 2.0', 'C:\Program Files (x86)\Origin Games\DiRT Rally 2.0',
              'C:\Program Files\Epic Games\DiRTRally20', 'D:\SteamLibrary\steamapps\common\DiRT Rally 2.0', 'E:\SteamLibrary\steamapps\common\DiRT Rally 2.0'
    foreach ($c in $cands) {
        Write-Log "DR2 candidate: $c" 'DEBUG'
        if (Test-Dr2 $c) { return $c }
    }
    return $null
}

function Test-Dr2([string]$Dir) {
    if (-not $Dir) { return $false }
    try { return (Test-Path -LiteralPath ([IO.Path]::Combine($Dir, 'dirtrally2.exe'))) -and (Test-Path -LiteralPath ([IO.Path]::Combine($Dir, 'locations'))) }
    catch { return $false }
}

function Find-Blender {
    $found = @()
    foreach ($base in "$env:ProgramFiles\Blender Foundation", "${env:ProgramFiles(x86)}\Blender Foundation") {
        if (Test-Path -LiteralPath $base) { $found += Get-ChildItem -LiteralPath $base -Directory | ForEach-Object { [IO.Path]::Combine($_.FullName, 'blender.exe') } | Where-Object { Test-Path -LiteralPath $_ } }
    }
    foreach ($lib in Get-SteamLibraries) { try { $p = [IO.Path]::Combine($lib, 'steamapps\common\Blender\blender.exe'); if (Test-Path -LiteralPath $p) { $found += $p } } catch { } }
    $found | ForEach-Object { Write-Log "Blender candidate: $_" 'DEBUG' }
    return $found | Sort-Object { (Get-Item $_).VersionInfo.FileVersion } -Descending | Select-Object -First 1
}

# ---- process queue: runs one command at a time, output to a file that a timer tails into the log ----------------------
$script:Queue = New-Object System.Collections.Queue
$script:Proc = $null
$script:ProcOut = $null
$script:ProcPos = 0
$script:ProcStart = $null
$script:ProcStep = $null
$script:OnDone = $null

function Quote([string]$a) { if ($a -match '[\s"|&()<>^]' -or $a -eq '') { '"' + ($a -replace '"', '\"') + '"' } else { $a } }

# OutFile: the step's output goes to that file instead of the log (long diagnostic dumps); a failed step stops the queue
# unless AllowFail is set.
function Add-Step([string]$Title, [string]$Exe, [string[]]$Arguments, [string]$WorkDir = $Root, [scriptblock]$After = $null,
                  [string]$OutFile = '', [switch]$AllowFail) {
    $script:Queue.Enqueue(@{ Title = $Title; Exe = $Exe; Args = $Arguments; Dir = $WorkDir; After = $After; OutFile = $OutFile; AllowFail = [bool]$AllowFail })
}

function Start-Next {
    if ($script:Proc) { return }
    if ($script:Queue.Count -eq 0) { Set-Busy $false; if ($script:OnDone) { $d = $script:OnDone; $script:OnDone = $null; & $d }; return }
    $step = $script:Queue.Dequeue()
    $script:ProcStep = $step
    $script:ProcOut = if ($step.OutFile) { $step.OutFile } else { Join-Path $env:TEMP ("d2si_{0}.out" -f [guid]::NewGuid().ToString('N')) }
    $argLine = ($step.Args | ForEach-Object { Quote $_ }) -join ' '
    Write-Log "---- $($step.Title)"
    Write-Log "run: $(Quote $step.Exe) $argLine   (in $($step.Dir))" 'DEBUG'
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $env:ComSpec
    $psi.Arguments = '/d /s /c "' + (Quote $step.Exe) + ' ' + $argLine + ' > ' + (Quote $script:ProcOut) + ' 2>&1"'
    $psi.WorkingDirectory = $step.Dir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.EnvironmentVariables['DR2_DEBUG'] = '1'
    try {
        $script:Proc = [System.Diagnostics.Process]::Start($psi)
        $script:ProcPos = 0
        $script:ProcStart = Get-Date
        Set-Busy $true $step.Title
    } catch {
        Write-Log "could not start $($step.Exe): $_" 'ERROR'
        $script:Queue.Clear(); $script:Proc = $null; Set-Busy $false
    }
}

function Read-ProcOutput {
    if (-not $script:ProcOut -or -not (Test-Path $script:ProcOut)) { return }
    if ($script:ProcStep.OutFile) { return }
    $fs = [System.IO.File]::Open($script:ProcOut, 'Open', 'Read', 'ReadWrite')
    try {
        if ($fs.Length -le $script:ProcPos) { return }
        $fs.Seek($script:ProcPos, 'Begin') | Out-Null
        $buf = New-Object byte[] ($fs.Length - $script:ProcPos)
        $n = $fs.Read($buf, 0, $buf.Length)
        $script:ProcPos += $n
        $text = [System.Text.Encoding]::UTF8.GetString($buf, 0, $n)
        foreach ($l in ($text -split "`r?`n")) { if ($l.Trim()) { Write-Log "  | $l" $(if ($l -match 'ERROR|Traceback|Exception') { 'WARN' } else { 'INFO' }) } }
    } finally { $fs.Close() }
}

function On-Tick {
    if (-not $script:Proc) { return }
    Read-ProcOutput
    if ($script:Proc.HasExited) {
        Read-ProcOutput
        $code = $script:Proc.ExitCode
        $secs = ((Get-Date) - $script:ProcStart).TotalSeconds
        $step = $script:ProcStep
        $script:Proc = $null
        if ($step.OutFile) {
            $n = if (Test-Path $step.OutFile) { (Get-Item $step.OutFile).Length } else { 0 }
            Write-Log ("  output: {0} ({1:N0} bytes)" -f $step.OutFile, $n)
        } else { Remove-Item $script:ProcOut -ErrorAction SilentlyContinue }
        if ($code -eq 0 -or $step.AllowFail) {
            if ($code -ne 0) { Write-Log ("{0} exited with code {1}; continuing" -f $step.Title, $code) 'WARN' }
            else { Write-Log ("ok: {0} ({1:N1} s)" -f $step.Title, $secs) }
            if ($step.After) { try { & $step.After } catch { Write-Log "after-step failed: $_" 'ERROR' } }
            Start-Next
        } else {
            Write-Log ("FAILED: {0} exited with code {1} after {2:N1} s; remaining steps cancelled. Full output is in {3}" -f $step.Title, $code, $secs, $LogFile) 'ERROR'
            $script:Queue.Clear(); $script:OnDone = $null
            Set-Busy $false
        }
    }
}

# ---- actions ---------------------------------------------------------------------------------------------------------
function Need([bool]$Ok, [string]$Msg) {
    if (-not $Ok) { Write-Log $Msg 'ERROR'; [System.Windows.Forms.MessageBox]::Show($Msg, $AppName, 'OK', 'Warning') | Out-Null }
    return $Ok
}
function Check-Dr2 { Need (Test-Dr2 $tbDr2.Text) "DiRT Rally 2.0 folder not valid (needs dirtrally2.exe and the locations folder): '$($tbDr2.Text)'" }
function Check-Tool { Need (Test-Path $Dr2Extract) "dr2-extract.exe not found at $Dr2Extract" }
function Check-Blender { Need ($tbBlender.Text -and (Test-Path $tbBlender.Text)) "Blender not found: '$($tbBlender.Text)'" }
function Work([string]$Sub) { $p = Join-Path $tbWork.Text $Sub; New-Item -ItemType Directory -Force -Path $p | Out-Null; return $p }

# Rebuilds the stage list; the selected stage stays selected (a running extraction refreshes the list when it ends)
function Load-Catalog {
    $keep = if ($lvStages.SelectedItems.Count) { $lvStages.SelectedItems[0].Text } else { '' }
    $json = Join-Path $tbWork.Text 'dr2\catalog.json'
    $lvStages.Items.Clear()
    if (-not (Test-Path $json)) { return }
    $cat = Get-Content $json -Raw -Encoding UTF8 | ConvertFrom-Json
    $filter = $tbFilter.Text.Trim()
    foreach ($s in $cat.stages) {
        $text = "$($s.id) $($s.name) $($s.location)"
        if ($filter -and $text -notmatch [regex]::Escape($filter)) { continue }
        $irDone = Test-Path (Join-Path $tbWork.Text "ir\$($s.id)\stage.json")
        $blendDone = Test-Path (Join-Path $tbWork.Text "blend\$($s.id).blend")
        $item = New-Object System.Windows.Forms.ListViewItem($s.id)
        [void]$item.SubItems.Add([string]$s.name)
        [void]$item.SubItems.Add([string]$s.location)
        [void]$item.SubItems.Add(('{0:N2}' -f ($s.length_m / 1000)))
        [void]$item.SubItems.Add($(if ($blendDone) { 'in Blender' } elseif ($irDone) { 'extracted' } else { '' }))
        $lvStages.Items.Add($item) | Out-Null
        if ($s.id -eq $keep) { $item.Selected = $true; $item.EnsureVisible() }
    }
    Write-Log "stage list: $($lvStages.Items.Count) of $(@($cat.stages).Count) stages shown" 'DEBUG'
}

function Selected-Stage {
    if ($lvStages.SelectedItems.Count -eq 0) { Need $false 'Select a stage in the list first.' | Out-Null; return $null }
    return $lvStages.SelectedItems[0].Text
}

function Do-Catalog {
    if (-not ((Check-Dr2) -and (Check-Tool))) { return }
    Save-Settings
    Add-Step 'Reading the DR2 stage list' $Dr2Extract @('catalog', '--meta-only', '--dr2', $tbDr2.Text, '--cache', (Work 'dr2\cache'),
        '--surface-map', $SurfaceMap, '--out', (Join-Path (Work 'dr2') 'catalog')) $Root { Load-Catalog }
    Start-Next
}

function Do-Extract([string]$StageId = '', [switch]$QueueOnly) {
    $id = if ($StageId) { $StageId } else { Selected-Stage }; if (-not $id) { return }
    if (-not ((Check-Dr2) -and (Check-Tool))) { return }
    Save-Settings
    $irRoot = Work 'ir'
    # dr2mesh: every DR2 vertex stream, read straight into Blender; the .glb as well while dr2mesh is new (fallback)
    $a = @('stage-ir', $id, '--render', '--dr2', $tbDr2.Text, '--cache', (Work 'dr2\cache'), '--surface-map', $SurfaceMap, '--out', $irRoot,
        '--mesh-format', 'both')
    Add-Step "Extracting $id (meshes, route, objects, pace notes)" $Dr2Extract $a
    # start grid (route_N/grids.pssg) and lighting / weather / wind files: the add-on reads them from <stage>\dr2_extra
    $loc = $id -replace '_route_\d+$', ''; $rt = [regex]::Match($id, 'route_(\d+)$').Groups[1].Value
    $arc = Get-ChildItem (Join-Path $tbDr2.Text 'locations') -Filter "*__$loc.nefs" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($arc -and $rt) {
        Add-Step "Extracting $id start grid" $Dr2Extract @('extract', $arc.FullName, (Join-Path (Join-Path $irRoot $id) 'dr2_extra'),
            '--filter', "route_$rt/(grids\.pssg|start_lights|ai_track|replay_camera_config)|$loc/(lighting_[a-z_0-9]+|weather|basewind2|audio_markup)\.xml$|$loc/landscape\.heightfield$") $Root -AllowFail
        Add-Step "Converting $id lighting files" $Dr2Extract @('xml', (Join-Path (Join-Path $irRoot $id) 'dr2_extra')) $Root -AllowFail
        # cloth (tape and cables between poles): objects.ens and route_objecttypes.pssg, read by the add-on as text XML
        Add-Step "Extracting $id objects (cloth)" $Dr2Extract @('extract', $arc.FullName, (Join-Path (Join-Path $irRoot $id) 'dr2_extra'),
            '--filter', "route_$rt/(objects\.ens|route_objecttypes\.pssg)$") $Root -AllowFail
        $rdir = Join-Path (Join-Path (Join-Path (Join-Path (Join-Path (Join-Path $irRoot $id) 'dr2_extra') 'tracks') 'locations') ($arc.BaseName -split '__')[0]) "$loc\route_$rt"
        Add-Step "Converting $id objects" $Dr2Extract @('xml', (Join-Path $rdir 'objects.ens'), (Join-Path $rdir 'objects.text.xml')) $Root -AllowFail
        Add-Step "Converting $id object types" $Dr2Extract @('xml', (Join-Path $rdir 'route_objecttypes.pssg'), (Join-Path $rdir 'route_objecttypes.text.xml')) $Root -AllowFail
    }
    # the location's water (niwater.pssg: Wales, Finland...): render/water.glb + water.json; before the textures, which read its materials
    Add-Step "Extracting $id water" $Dr2Extract @('stage-water', $id, '--ir', $irRoot, '--dr2', $tbDr2.Text, '--cache', (Work 'dr2\cache')) $Root -AllowFail
    Add-Step "Extracting $id textures" $Dr2Extract @('stage-textures', $id, '--ir', $irRoot, '--dr2', $tbDr2.Text, '--cache', (Work 'dr2\cache')) $Root { Load-Catalog }
    # the stage id is captured now: a scriptblock run later does not see this function's variables
    if ($Script:cbOpen.Checked -and -not $QueueOnly) { $script:OnDone = { Do-OpenBlender $id }.GetNewClosure() }
    if (-not $QueueOnly) { Start-Next }
}

# One click: extract the stage, then one Blender run (or Python without Blender when no .blend is wanted) writes
# <Output>\<stage>\ with the STJ track, its textures and, if ticked, <stage>.blend with its textures in dr2_textures.
function Do-Convert([string]$Id = '') {
    if (-not $Id) { $Id = Selected-Stage; if (-not $Id) { return } }
    if (-not ((Check-Dr2) -and (Check-Tool))) { return }
    if (-not (Need ([bool]$tbOut.Text.Trim()) 'Pick an output folder first.')) { return }
    $out = $tbOut.Text.Trim()
    $makeBlend = $cbBlend.Checked
    $py = $null
    if (-not $makeBlend) { $py = Find-Python }
    if ($makeBlend -or -not $py) {
        if (-not $makeBlend) { Write-Log 'No Python with numpy, usd-core and pillow: Blender makes the STJ (the .blend is not saved).' 'WARN' }
        if (-not (Check-Blender)) { return }
    }
    Save-Settings
    New-Item -ItemType Directory -Force -Path $out | Out-Null
    Do-Extract $Id -QueueOnly
    $ir = Join-Path $tbWork.Text "ir\$Id"
    $t0 = Get-Date
    $done = {
        $dir = Join-Path $out $Id
        $stj = Join-Path $dir "$Id.usda"
        if ((Test-Path $stj) -and ((Get-Item $stj).LastWriteTime -ge $t0)) {
            Write-Log ("converted: {0} (STJ {1:N1} MB{2})" -f $dir, ((Get-Item $stj).Length / 1MB), $(if (Test-Path (Join-Path $dir "$Id.blend")) { ', with .blend' } else { '' }))
            $State.StjFile = $stj
            if (-not $State.NoLaunch) { Start-Process explorer.exe $dir }
        } else {
            Write-Log "No STJ track was written for $Id; see the log above" 'ERROR'
            Save-BlenderCrash $out $t0
        }
    }.GetNewClosure()
    if ($py) {
        $pargs = @($py.Pre) + @('-B', $ConverterPy, '--ir', $ir, '--out', $out)
        if (-not $cbObjects.Checked) { $pargs += '--no-objects' }
        Add-Step "Converting $Id to an STJ track (Python, no Blender)" $py.Exe $pargs $Root $done -AllowFail
    } else {
        $bargs = @('-b', '--factory-startup', '--python', $AddonPy, '--', '--convert', $ir, '--out', $out, '--blend', $(if ($makeBlend) { '1' } else { '0' }))
        if (-not $cbObjects.Checked) { $bargs += @('--no-objects', '1') }
        Add-Step ("Converting $Id to an STJ track" + $(if ($makeBlend) { ' and a .blend' } else { '' })) $tbBlender.Text $bargs $Root $done -AllowFail
    }
    Start-Next
}

function Do-OpenBlender([string]$Id) {
    if (-not $Id) { $Id = Selected-Stage; if (-not $Id) { return } }
    if (-not (Check-Blender)) { return }
    $ir = Join-Path $tbWork.Text "ir\$Id"
    if (-not (Need (Test-Path (Join-Path $ir 'stage.json')) "No extracted stage at $ir; extract it first.")) { return }
    $blend = Join-Path (Work 'blend') "$Id.blend"
    $import = @('-b', '--factory-startup', '--python', $AddonPy, '--', '--import', $ir, '--save', $blend)
    if (-not $cbObjects.Checked) { $import += @('--no-objects', '1') }
    Add-Step "Building $Id.blend" $tbBlender.Text $import $Root {
        Load-Catalog
        Open-Blend $blend
    }.GetNewClosure()
    Start-Next
}

# STJ track from the stage's .blend (with your edits): work\stj\<stage>\<stage>.usda (root layer with the STJ document)
# + _geometry.usdc + _collision.usdc + textures + <stage>.usdz; settings from the .blend's DR2 tab (defaults otherwise)
function Do-ExportStj([string]$Id, [bool]$Direct = $false) {
    if (-not $Id) { $Id = Selected-Stage; if (-not $Id) { return } }
    if (-not (Check-Blender)) { return }
    $blend = Join-Path $tbWork.Text "blend\$Id.blend"
    $ir = Join-Path $tbWork.Text "ir\$Id"
    $out = Work 'stj'
    if ($Direct) {
        # straight from the extracted stage: Blender runs headless, builds the scene in memory and exports; no .blend
        if (-not (Need (Test-Path (Join-Path $ir 'stage.json')) "No extracted stage at $ir; extract it first.")) { return }
        $bargs = @('-b', '--factory-startup', '--python', $AddonPy, '--', '--stj', $out, '--ir', $ir)
        if (-not $cbObjects.Checked) { $bargs += @('--no-objects', '1') }
        $what = "Exporting $Id to an STJ track straight from the extracted DR2 stage"
    } else {
        if (-not (Need (Test-Path $blend) "No $Id.blend yet: use Open in Blender first (and save your edits there), or STJ from DR2 to skip Blender.")) { return }
        $bargs = @('-b', '--factory-startup', $blend, '--python', $AddonPy, '--', '--stj', $out)
        $what = "Exporting $Id to an STJ track from its .blend"
    }
    # AllowFail: a Blender crash (Spain: EXCEPTION_ACCESS_VIOLATION) still runs the block below, which keeps Blender's crash
    # report and, for the direct export, retries without Blender when Python with the modules is installed
    $t0 = Get-Date
    Add-Step $what $tbBlender.Text $bargs $Root {
        $stj = Join-Path $out "$Id\$Id.usda"
        if ((Test-Path $stj) -and ((Get-Item $stj).LastWriteTime -ge $t0)) {
            Write-Log ("STJ: {0} ({1:N1} MB)" -f $stj, ((Get-Item $stj).Length / 1MB))
            $State.StjFile = $stj
            if (-not $State.NoLaunch) { Start-Process explorer.exe "/select,`"$stj`"" }
        } else {
            Write-Log "Blender did not write an STJ track (it probably crashed); see the log above" 'ERROR'
            Save-BlenderCrash $out $t0
            if ($Direct) {
                $py = Find-Python
                if ($py) { Write-Log 'Retrying without Blender (Python)...' 'WARN'; Queue-StjLite $Id $ir $out $py }
                else { Write-Log 'To retry without Blender: install Python 3.10+ and run  py -m pip install numpy usd-core pillow  then use the "no Blender" button.' 'WARN' }
            }
        }
    }.GetNewClosure() -AllowFail
    Start-Next
}

# Blender's crash report (%TEMP%\<name>.crash.txt, written when it dies) copied next to the STJ output, with the live log
function Save-BlenderCrash([string]$Out, [datetime]$Since) {
    $dest = Join-Path $Out 'logs'
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    foreach ($c in Get-ChildItem -Path $env:TEMP -Filter '*.crash.txt' -ErrorAction SilentlyContinue | Where-Object { $_.LastWriteTime -ge $Since }) {
        Copy-Item $c.FullName $dest -Force
        Write-Log "Blender crash report kept: $(Join-Path $dest $c.Name)" 'WARN'
    }
    $live = Join-Path $Out 'stj_export_live.log'
    if (Test-Path $live) { Write-Log "last step reached is at the end of $live" 'WARN' }
}

# Python with numpy, usd-core (pxr) and pillow, for the converter that needs no Blender; $null (and a message) if none
function Find-Python {
    foreach ($n in 'py', 'python', 'python3') {
        $c = Get-Command $n -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $c) { continue }
        $pre = if ((Split-Path $c.Source -Leaf) -ieq 'py.exe') { @('-3') } else { @() }
        try {
            $o = & $c.Source @pre -c "import numpy, pxr, PIL; print('modules-ok')" 2>&1 | Out-String
            Write-Log "Python candidate $($c.Source): $($o.Trim().Split("`n")[-1])" 'DEBUG'
            if ($o -match 'modules-ok') { return @{ Exe = $c.Source; Pre = $pre } }
        } catch { Write-Log "Python candidate $($c.Source): $_" 'DEBUG' }
    }
    return $null
}

# STJ track straight from the extracted stage with no Blender: tools\dr2_stj.py (the same import and export code, on a
# stand-in for Blender's API). Same output as STJ from DR2.
function Do-ExportStjLite([string]$Id) {
    if (-not $Id) { $Id = Selected-Stage; if (-not $Id) { return } }
    $ir = Join-Path $tbWork.Text "ir\$Id"
    $out = Work 'stj'
    if (-not (Need (Test-Path $ConverterPy) "tools\dr2_stj.py is missing from this folder.")) { return }
    if (-not (Need (Test-Path (Join-Path $ir 'stage.json')) "No extracted stage at $ir; extract it first.")) { return }
    $py = Find-Python
    if (-not $py) {
        Write-Log 'No Python with numpy, usd-core and pillow found. Install Python 3.10 or newer (python.org), then run:  py -m pip install numpy usd-core pillow   (or use STJ from DR2, which uses Blender instead).' 'ERROR'
        return
    }
    Queue-StjLite $Id $ir $out $py
    Start-Next
}

# queues the Python step (no Start-Next: the caller, or the queue after a finished step, starts it)
function Queue-StjLite([string]$Id, [string]$ir, [string]$out, $py) {
    $pargs = @($py.Pre) + @('-B', $ConverterPy, '--ir', $ir, '--out', $out)
    if (-not $cbObjects.Checked) { $pargs += '--no-objects' }
    Add-Step "Exporting $Id to an STJ track without Blender (Python)" $py.Exe $pargs $Root {
        $stj = Join-Path $out "$Id\$Id.usda"
        if (Test-Path $stj) {
            Write-Log ("STJ: {0} ({1:N1} MB)" -f $stj, ((Get-Item $stj).Length / 1MB))
            $State.StjFile = $stj
            if (-not $State.NoLaunch) { Start-Process explorer.exe "/select,`"$stj`"" }
        } else { Write-Log "no STJ track was written; see the log above" 'ERROR' }
    }.GetNewClosure()
}

function Open-Blend([string]$Blend) {
    if (-not (Check-Blender)) { return }
    if (-not (Need ($Blend -and (Test-Path $Blend)) "No .blend file at '$Blend'")) { return }
    if ($script:NoLaunch) { Write-Log "test mode: would open $Blend in Blender"; return }
    Write-Log "opening $Blend in Blender (DR2 tab in the sidebar, N key)"
    Start-Process -FilePath $tbBlender.Text -ArgumentList @((Quote $Blend), '--python', (Quote $AddonPy)) | Out-Null
}

function Do-InstallAddon {
    if (-not (Check-Blender)) { return }
    # also removes the add-on of this tool's earlier name (ACR Stage Tools), whose panel would sit next to this one
    $py = "import bpy, addon_utils`n" +
          "for old in ('acr_stage_tools', 'acr_stage_exporter'):`n" +
          "    if old in {m.__name__ for m in addon_utils.modules()}:`n" +
          "        try:`n" +
          "            bpy.ops.preferences.addon_disable(module=old); bpy.ops.preferences.addon_remove(module=old); print('removed old add-on', old)`n" +
          "        except Exception as e:`n" +
          "            print('could not remove', old, e)`n" +
          ("bpy.ops.preferences.addon_install(filepath=r'{0}', overwrite=True)`n" -f $AddonPy) +
          "bpy.ops.preferences.addon_enable(module='dr2_stage_importer')`n" +
          "bpy.ops.wm.save_userpref()`n" +
          "print('add-on installed: Dirt2 Stage Importer')"
    Add-Step 'Installing the Dirt2 Stage Importer add-on in Blender' $tbBlender.Text @('-b', '--python-expr', $py)
    Start-Next
}

# Diagnostics: what a stage's DR2 shaders and vertex data look like, to make new DR2 terrain shaders show their textures.
# Writes diagnostics\<stage>_<time>\ and a zip of it: the stage's materials files and logs, a list of its textures with
# their DDS formats, and dr2-extract terrain-info dumps of the location's tracksplit.pssg.
function Do-Diagnostics([string]$Id) {
    if (-not $Id) { $Id = Selected-Stage; if (-not $Id) { return } }
    if (-not (Check-Tool)) { return }
    $ir = Join-Path $tbWork.Text "ir\$Id"
    if (-not (Need (Test-Path (Join-Path $ir 'stage.json')) "No extracted stage at $ir; extract it first.")) { return }
    $out = Join-Path (Join-Path $Root 'diagnostics') ("{0}_{1:yyyyMMdd_HHmmss}" -f $Id, (Get-Date))
    New-Item -ItemType Directory -Force -Path $out | Out-Null
    Write-Log "diagnostics for $Id -> $out"
    $loc = $Id -replace '_route_\d+$', ''
    $pssg = Get-ChildItem (Join-Path $tbWork.Text 'dr2\cache') -Recurse -Filter tracksplit.pssg -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match ('\\' + [regex]::Escape($loc) + '\\tracksplit\.pssg$') } | Select-Object -First 1
    if ($pssg) {
        foreach ($node in 'SHADOWCASTING_', 'LOW_', 'NONLOD_', 'DECAL_') {
            Add-Step "terrain-info $node" $Dr2Extract @('terrain-info', $pssg.FullName, '--node', $node, '--vertices', '24') $Root -OutFile (Join-Path $out "terrain-info_$($node.TrimEnd('_')).txt") -AllowFail
        }
        Add-Step 'terrain-info --stats' $Dr2Extract @('terrain-info', $pssg.FullName, '--stats') $Root -OutFile (Join-Path $out 'terrain-info_stats.txt') -AllowFail
    } else { Write-Log "tracksplit.pssg of $loc not in the cache (work\dr2\cache); the terrain dumps are skipped" 'WARN' }
    # grass and ground cover: DR2's own vegetation files, not decoded yet (file list, small raw files, PSSG trees)
    if (Test-Dr2 $tbDr2.Text) {
        Add-Step 'vegetation probe' $Dr2Extract @('vegetation-probe', $Id, '--out', (Join-Path $out 'vegetation'), '--dr2', $tbDr2.Text,
            '--cache', (Work 'dr2\cache')) $Root -OutFile (Join-Path $out 'vegetation-probe.txt') -AllowFail
    } else { Write-Log 'DiRT Rally 2.0 folder not set; the vegetation probe is skipped' 'WARN' }
    $script:OnDone = {
        try {
            foreach ($f in Get-ChildItem (Join-Path $ir 'render') -Filter *.json -ErrorAction SilentlyContinue) { Copy-Item $f.FullName $out }
            $logs = Join-Path $out 'logs'; New-Item -ItemType Directory -Force -Path $logs | Out-Null
            Get-ChildItem (Join-Path $ir 'logs') -File -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 5 | Copy-Item -Destination $logs
            Get-ChildItem (Join-Path $ir 'render\ground_bake') -Filter *.json -ErrorAction SilentlyContinue | Copy-Item -Destination $out
            # stage.json without the bulky arrays
            try {
                $st = Get-Content (Join-Path $ir 'stage.json') -Raw -Encoding UTF8 | ConvertFrom-Json
                foreach ($k in 'centreline', 'gates', 'pacenotes', 'triggers') { if ($st.PSObject.Properties[$k]) { $st.PSObject.Properties.Remove($k) } }
                # objects: the summary (placements, missing meshes...) without the instance and template lists
                if ($st.PSObject.Properties['objects'] -and $st.objects) { foreach ($k in 'instances', 'templates') { if ($st.objects.PSObject.Properties[$k]) { $st.objects.PSObject.Properties.Remove($k) } } }
                $st | ConvertTo-Json -Depth 6 | Set-Content (Join-Path $out 'stage_summary.json') -Encoding UTF8
            } catch { Write-Log "stage.json summary failed: $_" 'WARN' }
            # textures: name, size, DDS format (FourCC or DXGI number), dimensions
            $rows = foreach ($t in Get-ChildItem (Join-Path $ir 'textures') -File -ErrorAction SilentlyContinue) {
                $fmt = ''; $w = ''; $h = ''
                try {
                    $fs = [IO.File]::OpenRead($t.FullName); $hdr = New-Object byte[] 148; [void]$fs.Read($hdr, 0, 148); $fs.Close()
                    $h = [BitConverter]::ToUInt32($hdr, 12); $w = [BitConverter]::ToUInt32($hdr, 16)
                    $cc = [Text.Encoding]::ASCII.GetString($hdr, 84, 4)
                    $fmt = if ($cc -eq 'DX10') { 'DXGI ' + [BitConverter]::ToUInt32($hdr, 128) } elseif ($cc.Trim([char]0)) { $cc } else { 'RGB ' + [BitConverter]::ToUInt32($hdr, 88) + 'bit' }
                } catch { $fmt = "unreadable: $_" }
                "{0}`t{1}`t{2}x{3}`t{4}" -f $t.Name, $t.Length, $w, $h, $fmt
            }
            ("name`tbytes`tsize`tformat" + "`r`n" + ($rows -join "`r`n")) | Set-Content (Join-Path $out 'textures.tsv') -Encoding UTF8
            Copy-Item $LogFile (Join-Path $out 'gui.log') -ErrorAction SilentlyContinue
            $zip = "$out.zip"
            Compress-Archive -Path (Join-Path $out '*') -DestinationPath $zip -Force
            Write-Log ("diagnostics ready: {0} ({1:N1} MB). Send me this zip (e.g. copy it to your SynologyDrive folder)." -f $zip, ((Get-Item $zip).Length / 1MB))
            if (-not $State.NoLaunch) { Start-Process explorer.exe "/select,`"$zip`"" }
            $State.DiagZip = $zip
        } catch { Write-Log "diagnostics failed: $_" 'ERROR' }
    }.GetNewClosure()
    Start-Next
}

# ---- UI --------------------------------------------------------------------------------------------------------------
$form = New-Object System.Windows.Forms.Form
$form.Text = "$AppName $Version - DiRT Rally 2.0 stages into Blender"
$form.Size = New-Object System.Drawing.Size(1000, 792)
$form.MinimumSize = New-Object System.Drawing.Size(900, 692)
$form.StartPosition = 'CenterScreen'
$font = New-Object System.Drawing.Font('Segoe UI', 9)
$form.Font = $font

function Label($p, $t, $x, $y, $w = 120) { $l = New-Object System.Windows.Forms.Label; $l.Text = $t; $l.Location = "$x,$y"; $l.Size = "$w,22"; $l.TextAlign = 'MiddleLeft'; $p.Controls.Add($l); $l }
function TextBox($p, $x, $y, $w) { $t = New-Object System.Windows.Forms.TextBox; $t.Location = "$x,$y"; $t.Size = "$w,24"; $t.Anchor = 'Top,Left,Right'; $p.Controls.Add($t); $t }
function Button($p, $t, $x, $y, $w, $cb) {
    $b = New-Object System.Windows.Forms.Button; $b.Text = $t; $b.Location = "$x,$y"; $b.Size = "$w,26"
    $b.Tag = $cb
    $b.Add_Click({
        param($sender, $e)
        Write-Log "button: $($sender.Text)" 'DEBUG'
        try { & $sender.Tag }
        catch { Write-Log "$($sender.Text) failed: $_" 'ERROR'; Write-Log $_.ScriptStackTrace 'DEBUG'; Set-Busy $false }
    })
    $p.Controls.Add($b); $b
}
function Check($p, $t, $x, $y, $w, $on) { $c = New-Object System.Windows.Forms.CheckBox; $c.Text = $t; $c.Location = "$x,$y"; $c.Size = "$w,22"; $c.Checked = $on; $p.Controls.Add($c); $c }

# paths
$gp = New-Object System.Windows.Forms.GroupBox; $gp.Text = '1. Folders'; $gp.Location = '10,8'; $gp.Size = '965,154'; $gp.Anchor = 'Top,Left,Right'; $form.Controls.Add($gp)
Label $gp 'DiRT Rally 2.0' 10 22 | Out-Null
$tbDr2 = TextBox $gp 135 22 560
$bR = Button $gp 'Browse...' 705 20 80 { $d = New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description = 'DiRT Rally 2.0 install folder (with dirtrally2.exe)'; if ($d.ShowDialog() -eq 'OK') { $tbDr2.Text = $d.SelectedPath; Update-Dr2Status } }
$bR.Anchor = 'Top,Right'
$bD = Button $gp 'Detect' 790 20 70 { $f = Find-Dr2; if ($f) { $tbDr2.Text = $f; Write-Log "DR2 found: $f" } else { Write-Log 'DR2 not found automatically; use Browse' 'WARN' }; Update-Dr2Status }
$bD.Anchor = 'Top,Right'
$lblDr2 = Label $gp '' 865 22 95; $lblDr2.Anchor = 'Top,Right'
Label $gp 'Blender' 10 54 | Out-Null
$tbBlender = TextBox $gp 135 54 560
$b = Button $gp 'Browse...' 705 52 80 { $d = New-Object System.Windows.Forms.OpenFileDialog; $d.Filter = 'blender.exe|blender.exe'; if ($d.ShowDialog() -eq 'OK') { $tbBlender.Text = $d.FileName } }; $b.Anchor = 'Top,Right'
$b = Button $gp 'Detect' 790 52 70 { $f = Find-Blender; if ($f) { $tbBlender.Text = $f; Write-Log "Blender found: $f" } else { Write-Log 'Blender not found; use Browse' 'WARN' } }; $b.Anchor = 'Top,Right'
$b = Button $gp 'Install add-on' 865 52 95 { Do-InstallAddon }; $b.Anchor = 'Top,Right'
Label $gp 'Work folder' 10 86 | Out-Null
$tbWork = TextBox $gp 135 86 560
$b = Button $gp 'Browse...' 705 84 80 { $d = New-Object System.Windows.Forms.FolderBrowserDialog; if ($d.ShowDialog() -eq 'OK') { $tbWork.Text = $d.SelectedPath; Load-Catalog } }; $b.Anchor = 'Top,Right'
$b = Button $gp 'Open' 790 84 70 { New-Item -ItemType Directory -Force -Path $tbWork.Text | Out-Null; Start-Process explorer.exe $tbWork.Text }; $b.Anchor = 'Top,Right'

Label $gp 'Output folder' 10 118 | Out-Null
$tbOut = TextBox $gp 135 118 560
$b = Button $gp 'Browse...' 705 116 80 { $d = New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description = 'Where the converted stage goes (STJ track, textures and the .blend)'; if ($d.ShowDialog() -eq 'OK') { $tbOut.Text = $d.SelectedPath } }; $b.Anchor = 'Top,Right'
$b = Button $gp 'Open' 790 116 70 { New-Item -ItemType Directory -Force -Path $tbOut.Text | Out-Null; Start-Process explorer.exe $tbOut.Text }; $b.Anchor = 'Top,Right'
Label $gp 'one folder per stage' 865 118 95 | Out-Null

# DR2 stages
$gs = New-Object System.Windows.Forms.GroupBox; $gs.Text = '2. DiRT Rally 2.0 stage -> STJ track (and Blender)'; $gs.Location = '10,167'; $gs.Size = '965,402'; $gs.Anchor = 'Top,Left,Right'; $form.Controls.Add($gs)
Button $gs 'Load stage list' 10 22 120 { Do-Catalog } | Out-Null
Label $gs 'Filter' 145 24 40 | Out-Null
$tbFilter = TextBox $gs 190 24 200; $tbFilter.Anchor = 'Top,Left'; $tbFilter.Add_TextChanged({ Load-Catalog })
$lvStages = New-Object System.Windows.Forms.ListView
$lvStages.Location = '10,54'; $lvStages.Size = '945,270'; $lvStages.View = 'Details'; $lvStages.FullRowSelect = $true; $lvStages.MultiSelect = $false
$lvStages.Anchor = 'Top,Left,Right'; $lvStages.HideSelection = $false
foreach ($c in @(@('Stage id', 270), @('Name', 260), @('Location', 220), @('km', 60), @('Status', 110))) { [void]$lvStages.Columns.Add($c[0], $c[1]) }
$lvStages.Add_DoubleClick({ Do-OpenBlender })
$gs.Controls.Add($lvStages)
Button $gs 'Extract selected' 10 332 130 { Do-Extract } | Out-Null
$Script:cbOpen = Check $gs 'Open in Blender when done' 150 334 175 $true
$cbObjects = Check $gs 'Import objects' 325 334 100 $true
$b = Button $gs 'STJ from DR2' 430 332 105 { Do-ExportStj '' $true }; $b.Anchor = 'Top,Left'
$b = Button $gs 'Export STJ' 540 332 110 { Do-ExportStj }; $b.Anchor = 'Top,Right'
$b = Button $gs 'Collect diagnostics' 655 332 150 { Do-Diagnostics }; $b.Anchor = 'Top,Right'
$b = Button $gs 'Open in Blender' 815 332 140 { Do-OpenBlender }; $b.Anchor = 'Top,Right'
$b = Button $gs 'STJ from DR2, no Blender (Python)' 430 364 220 { Do-ExportStjLite }; $b.Anchor = 'Top,Left'
Label $gs 'needs Python with numpy, usd-core, pillow' 660 369 290 | Out-Null
$b = Button $gs 'Convert stage' 10 364 130 { Do-Convert }; $b.Font = New-Object System.Drawing.Font('Segoe UI', 9, [System.Drawing.FontStyle]::Bold)
$cbBlend = Check $gs 'Make the .blend file' 150 366 170 $true
$tip = New-Object System.Windows.Forms.ToolTip
$tip.SetToolTip($b, 'Extracts the selected stage, then writes the STJ track (and the .blend if ticked) into the output folder, one folder per stage')
$tip.SetToolTip($cbBlend, 'Also saves <stage>.blend in the stage folder, with its textures in dr2_textures (relative paths: the folder can be moved). Needs Blender; unticked, the STJ is made with Python when it is installed')

# log
$script:LogBox = New-Object System.Windows.Forms.TextBox
$script:LogBox.Multiline = $true; $script:LogBox.ScrollBars = 'Both'; $script:LogBox.WordWrap = $false; $script:LogBox.ReadOnly = $true
$script:LogBox.Font = New-Object System.Drawing.Font('Consolas', 8.5)
$script:LogBox.Location = '10,576'; $script:LogBox.Size = '965,140'; $script:LogBox.Anchor = 'Top,Bottom,Left,Right'
$form.Controls.Add($script:LogBox)
$status = New-Object System.Windows.Forms.StatusStrip
$statusLabel = New-Object System.Windows.Forms.ToolStripStatusLabel; $statusLabel.Spring = $true; $statusLabel.TextAlign = 'MiddleLeft'
$statusLog = New-Object System.Windows.Forms.ToolStripStatusLabel; $statusLog.IsLink = $true; $statusLog.Text = 'Open log file'
$statusLog.Add_Click({ Start-Process notepad.exe $LogFile })
[void]$status.Items.Add($statusLabel); [void]$status.Items.Add($statusLog)
$form.Controls.Add($status)

function Set-Busy([bool]$Busy, [string]$What = '') {
    foreach ($g in $gp, $gs) { $g.Enabled = -not $Busy }
    $statusLabel.Text = if ($Busy) { "Working: $What ..." } else { 'Ready' }
    $form.Cursor = if ($Busy) { 'AppStarting' } else { 'Default' }
}
function Update-Dr2Status {
    if (Test-Dr2 $tbDr2.Text) { $lblDr2.Text = 'OK'; $lblDr2.ForeColor = 'DarkGreen' }
    else { $lblDr2.Text = 'not found'; $lblDr2.ForeColor = 'Firebrick' }
}
$tbDr2.Add_Leave({ Update-Dr2Status })

$timer = New-Object System.Windows.Forms.Timer; $timer.Interval = 300; $timer.Add_Tick({ try { On-Tick } catch { try { Write-Log "timer: $_" 'ERROR' } catch { } } }); $timer.Start()

# ---- start -----------------------------------------------------------------------------------------------------------
Write-Environment
$s = Load-Settings
$tbDr2.Text = $s.Dr2; $tbBlender.Text = $s.Blender; $tbWork.Text = $s.Work; $tbOut.Text = $s.Out; $cbBlend.Checked = ($s.MakeBlend -ne '0')
if (-not $tbDr2.Text) { $f = Find-Dr2; if ($f) { $tbDr2.Text = $f; Write-Log "DiRT Rally 2.0 found: $f" } else { Write-Log 'DiRT Rally 2.0 not found automatically: use Browse to pick its folder' 'WARN' } }
if (-not $tbBlender.Text) { $f = Find-Blender; if ($f) { $tbBlender.Text = $f; Write-Log "Blender found: $f" } else { Write-Log 'Blender not found: use Browse to pick blender.exe' 'WARN' } }
Update-Dr2Status
Load-Catalog
Set-Busy $false
Write-Log "log file: $LogFile"
$script:SyncWarning = $null
foreach ($p in @($Root, $tbWork.Text)) {
    $sync = Get-SyncFolder $p
    if ($sync) {
        Write-Log "$p is inside a $sync folder: its sync locks files while uploading them and would upload GBs of stage data. Better: unzip to C:\Dirt2-Stage-Importer (or set Work folder outside $sync)" 'WARN'
        if (-not $script:SyncWarning) { $script:SyncWarning = "This folder is synced by ${sync}:`n$p`n`nThe sync locks files while uploading them (logs, .blend files Blender is saving) and would upload several GB per stage.`n`nRecommended: move the tool to a normal folder such as C:\Dirt2-Stage-Importer, or at least set the Work folder outside $sync." }
    }
}
$form.Add_FormClosing({ Save-Settings; Write-Log 'closed' 'DEBUG'; Close-Log })
if ($SelfTest) {
    # non-interactive check used by the packaging test: build the form, report, exit
    Write-Log "self-test: form built with $($form.Controls.Count) top-level controls; DR2 '$($tbDr2.Text)'; Blender '$($tbBlender.Text)'"
    exit 0
}
foreach ($t in @(@('open', $TestOpen), @('diag', $TestDiag), @('stj', $TestStj), @('stjlite', $TestStjLite), @('stjdirect', $TestStjDirect), @('extract', $TestExtract))) {
    if (-not $t[1]) { continue }
    $script:NoLaunch = $true; $State.NoLaunch = $true
    $script:TestKind = $t[0]; $script:TestId = $t[1]
    if ($TestWork) { $tbWork.Text = $TestWork }
    Load-Catalog
    $script:TestFailed = $true
    # the test ends when the queue is idle: passed if its result exists (the .blend / the diagnostics zip)
    $form.Add_Shown({
        Write-Log "test: $script:TestKind for $script:TestId (work $($tbWork.Text))"
        try {
            switch ($script:TestKind) { 'open' { Do-OpenBlender $script:TestId } 'diag' { Do-Diagnostics $script:TestId } 'extract' { Do-Extract $script:TestId } 'stj' { Do-ExportStj $script:TestId } 'stjlite' { Do-ExportStjLite $script:TestId } 'stjdirect' { Do-ExportStj $script:TestId $true } }
        } catch { Write-Log "test: $_" 'ERROR' }
        $script:TestStarted = $true
    })
    $watch = New-Object System.Windows.Forms.Timer; $watch.Interval = 500
    $watch.Add_Tick({
        if (-not $script:TestStarted -or $script:Proc -or $script:Queue.Count -gt 0 -or $script:OnDone -or $script:TestDone) { return }
        $script:TestDone = $true
        $result = switch ($script:TestKind) { 'extract' { Join-Path $tbWork.Text "ir\$script:TestId\stage.json" } 'open' { Join-Path $tbWork.Text "blend\$script:TestId.blend" } 'diag' { $State.DiagZip } 'stj' { $State.StjFile } 'stjlite' { $State.StjFile } 'stjdirect' { $State.StjFile } }
        $script:TestFailed = -not ($result -and (Test-Path $result))
        Write-Log "test: finished, result $result, $(if ($script:TestFailed) { 'FAILED' } else { 'ok' })"
        $form.Close()
    })
    $watch.Start()
    [void]$form.ShowDialog()
    Close-Log
    exit $(if ($script:TestFailed) { 1 } else { 0 })
}
if ($script:SyncWarning) { $form.Add_Shown({ [System.Windows.Forms.MessageBox]::Show($form, $script:SyncWarning, $AppName, 'OK', 'Warning') | Out-Null }) }
[void]$form.ShowDialog()
Close-Log
