# Builds dist\Dirt2-Stage-Importer-<version>.zip from this folder plus a published dr2-extract and an acr-extrastages
# checkout (dr2-extract's source, patched with patches\*.patch).
#   powershell -NoProfile -ExecutionPolicy Bypass -File build_package.ps1 -Dr2Extract <publish dir> -Repo <acr-extrastages> [-DotnetRoot <sdk dir>]
param(
    [Parameter(Mandatory)] [string]$Dr2Extract,
    [Parameter(Mandatory)] [string]$Repo,
    [string]$DotnetRoot = '',
    [string]$Version = '0.18.5'
)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$name = "Dirt2-Stage-Importer-$Version"
$dist = Join-Path $here 'dist'
$stage = Join-Path $dist $name
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force -Path $stage, "$stage\blender", "$stage\tools", "$stage\config", "$stage\licenses", "$stage\docs" | Out-Null

Copy-Item "$here\Start Dirt2 Stage Importer.cmd", "$here\Dirt2_Stage_Importer.ps1", "$here\README.md" $stage
Copy-Item "$here\dr2_stage_importer.py" "$stage\blender\dr2_stage_importer.py"
Copy-Item "$here\profile_audit.py" "$stage\tools\profile_audit.py"
# STJ without Blender: the driver, its stand-in for Blender's API, and what they need from pip
Copy-Item "$here\dr2_stj.py", "$here\dr2_bpylite.py" "$stage\tools"
Set-Content -Path "$stage\tools\requirements.txt" -Encoding ASCII -Value @('# for tools\dr2_stj.py (STJ without Blender): py -m pip install -r tools\requirements.txt', 'numpy', 'usd-core', 'pillow')
Copy-Item "$here\TEXTURAS_TERRENO_DR2.md", "$here\DR2_TO_STJ_GAPS.md", "$here\HANDOFF_stj_to_blender.md" "$stage\docs"
Copy-Item -Recurse $Dr2Extract "$stage\tools\dr2-extract"
Get-ChildItem "$stage\tools\dr2-extract" -Filter *.pdb | Remove-Item
Copy-Item "$Repo\config\surface-map.toml" "$stage\config"
Copy-Item "$here\..\LICENSE" "$stage\licenses\Dirt2-to-STJ-LICENSE"
Copy-Item "$here\..\NOTICE" "$stage\licenses\Dirt2-to-STJ-NOTICE"
Copy-Item "$Repo\LICENSE-MIT" "$stage\licenses\acr-extrastages-LICENSE-MIT"
Copy-Item "$Repo\LICENSE-APACHE" "$stage\licenses\acr-extrastages-LICENSE-APACHE"
Copy-Item "$Repo\THIRD_PARTY_NOTICES.md" "$stage\licenses\acr-extrastages-THIRD_PARTY_NOTICES.md"
Copy-Item "$Repo\third_party\ego.nefsedit\LICENSE" "$stage\licenses\ego.nefsedit-LICENSE"
Copy-Item "$Repo\third_party\Ego-Engine-Modding\LICENSE" "$stage\licenses\Ego-Engine-Modding-LICENSE"
Copy-Item "$Repo\tools\dr2-extract\vendor-patches\ego.nefsedit-aes-padding.patch" "$stage\licenses\ego.nefsedit-aes-padding.patch"
Copy-Item "$here\patches\dr2-extract-dr2stageimporter.patch" "$stage\licenses\dr2-extract-dr2stageimporter.patch"
if ($DotnetRoot) {
    foreach ($f in 'LICENSE.txt', 'ThirdPartyNotices.txt') {
        if (Test-Path "$DotnetRoot\$f") { Copy-Item "$DotnetRoot\$f" "$stage\licenses\dotnet-$f" }
    }
}
# a snapshot without .git (the dev zip) has no commit to report; git's stderr must not stop Windows PowerShell 5.1
function Get-Rev($dir) {
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    try { $r = (& git -C $dir rev-parse --short HEAD 2>$null | Out-String).Trim() } catch { $r = '' }
    $ErrorActionPreference = $old
    if ($r) { $r } else { 'unknown' }
}
@"
Dirt2 Stage Importer $Version, built $(Get-Date -Format 'yyyy-MM-dd HH:mm')
dr2-extract from acr-extrastages $((Get-Content "$Repo\VERSION" -Raw).Trim()) (git $(Get-Rev $Repo)) + dr2-extract-dr2stageimporter.patch (dr2mesh raw dump, terrain layer weights, shader constants)
NefsLib $(Get-Rev "$Repo\third_party\ego.nefsedit") + aes-padding patch, EgoEngineLibrary $(Get-Rev "$Repo\third_party\Ego-Engine-Modding")
"@ | Set-Content "$stage\BUILD.txt" -Encoding UTF8

$zip = Join-Path $dist "$name.zip"
if (Test-Path $zip) { Remove-Item $zip }
Compress-Archive -Path $stage -DestinationPath $zip -CompressionLevel Optimal
$h = (Get-FileHash $zip -Algorithm SHA256).Hash
"$h  $name.zip" | Set-Content (Join-Path $dist "$name.zip.sha256")
"{0} ({1:N1} MB), SHA256 {2}" -f $zip, ((Get-Item $zip).Length / 1MB), $h
