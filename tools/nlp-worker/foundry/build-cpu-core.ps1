[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$UpstreamGit,
    [Parameter(Mandatory)][string]$WorkDirectory,
    [Parameter(Mandatory)][string]$VcpkgRoot,
    [string]$CMake = 'cmake',
    [string]$OrtPackage,
    [string]$GenAiPackage,
    [ValidateRange(1, 64)][int]$Jobs = 4
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not $IsWindows) { throw 'The Foundry CPU Core requires Windows x64.' }

$commit = 'b67031d25e6abce0ce1b333a3d656eca06a745b5'
$tree = '86e748fb2da22b486e67d80eb92d414714122ce0'
$ortVersion = '1.32.0'
$genAiVersion = '0.20.0'
$patch = Join-Path $PSScriptRoot 'cpu-core.patch'

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE." }
}

function Assert-FileHash {
    param([string]$Path, [string]$Expected)
    if ((Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -ne $Expected) {
        throw "Unexpected SHA-256 for $(Split-Path -Leaf $Path)."
    }
}

function Expand-NuGet {
    param([string]$Package, [string]$Id, [string]$Version, [string]$Hash, [string]$Destination)
    if (-not $Package) {
        $Package = Join-Path $WorkDirectory "$Id.$Version.nupkg"
        Invoke-WebRequest -UseBasicParsing "https://api.nuget.org/v3-flatcontainer/$Id/$Version/$Id.$Version.nupkg" -OutFile $Package
    }
    Assert-FileHash $Package $Hash
    New-Item -ItemType Directory -Path $Destination | Out-Null
    [System.IO.Compression.ZipFile]::ExtractToDirectory((Resolve-Path -LiteralPath $Package).Path, $Destination)
}

$verifiedTree = Invoke-Checked git @('-C', $UpstreamGit, 'rev-parse', "${commit}^{tree}")
if ($verifiedTree -cne $tree) { throw 'Foundry Local 2.5.0 source tree mismatch.' }

$toolchain = Join-Path (Resolve-Path -LiteralPath $VcpkgRoot).Path 'scripts/buildsystems/vcpkg.cmake'
if (-not (Test-Path -LiteralPath $toolchain -PathType Leaf)) { throw 'vcpkg toolchain file is missing.' }

$WorkDirectory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($WorkDirectory)
if (Test-Path -LiteralPath $WorkDirectory) {
    throw 'Choose a new build directory for the source, dependencies and result.'
}
New-Item -ItemType Directory -Path $WorkDirectory | Out-Null
$source = Join-Path $WorkDirectory 'source'
$build = Join-Path $WorkDirectory 'build'
$ort = Join-Path $WorkDirectory 'ort'
$genai = Join-Path $WorkDirectory 'genai'
$archive = Join-Path $WorkDirectory 'source.tar'
$closure = Join-Path $WorkDirectory 'closure'
New-Item -ItemType Directory -Path $source | Out-Null

Invoke-Checked git @('-C', $UpstreamGit, 'archive', '-o', $archive, $commit, 'sdk_v2')
Invoke-Checked tar.exe @('-xf', $archive, '-C', $source)
# Keep git apply rooted in the exported source even beneath another checkout.
Invoke-Checked git @('-C', $source, '--git-dir=./.git-unused', 'apply', '--whitespace=nowarn', $patch)

Expand-NuGet $OrtPackage 'microsoft.ml.onnxruntime' $ortVersion `
    'A9150BC2992CBBB6722070DA9910E1FFA989A8BFC67BDD5BB8E745CA755641DB' $ort
Expand-NuGet $GenAiPackage 'microsoft.ml.onnxruntimegenai.foundry' $genAiVersion `
    'E40C90BA5C4B97E7D62B06706E114D92677B7E453AE405A2A4DD53AA1263F0CA' $genai

$runtime = [ordered]@{
    'onnxruntime.dll' = '348C3D29D6995EEE37E3451825EADDB7EA7400BE3AFDA6CA2286B12BC775F042'
    'onnxruntime-genai.dll' = '67086F6DFC760725F15241AE0DFD4955F56FD64FE60BB6E62F453E2C3DE89DBE'
    'onnxruntime_providers_shared.dll' = '6CAF57AC07C9CF72FB4E73C5BB0FE156F02DD60BBBD7385530C9A5654F10F950'
}
foreach ($name in $runtime.Keys) {
    $packageDirectory = if ($name -eq 'onnxruntime-genai.dll') { $genai } else { $ort }
    Assert-FileHash (Join-Path $packageDirectory "runtimes/win-x64/native/$name") $runtime[$name]
}

Invoke-Checked $CMake @(
    '-S', (Join-Path $source 'sdk_v2/cpp'), '-B', $build,
    '-G', 'Visual Studio 17 2022', '-A', 'x64',
    "-DCMAKE_TOOLCHAIN_FILE=$toolchain", '-DVCPKG_TARGET_TRIPLET=x64-windows',
    "-DVCPKG_INSTALL_OPTIONS=--x-buildtrees-root=$build/vcpkg-buildtrees;--x-packages-root=$build/vcpkg-packages",
    '-DCMAKE_DISABLE_FIND_PACKAGE_WinMLEpCatalog=ON',
    '-DFOUNDRY_LOCAL_BUILD_SERVICE=OFF', '-DFOUNDRY_LOCAL_BUILD_TESTS=OFF', '-DFOUNDRY_LOCAL_BUILD_EXAMPLES=OFF',
    "-DORT_VERSION=$ortVersion", "-DORT_GENAI_VERSION=$genAiVersion",
    "-DFETCHCONTENT_SOURCE_DIR_ORTLIB=$ort", "-DFETCHCONTENT_SOURCE_DIR_GENAILIB=$genai"
)
Invoke-Checked $CMake @('--build', $build, '--config', 'Release', '--target', 'foundry_local', '--parallel', "$Jobs")

$bin = Join-Path $build 'bin/Release'
$core = Join-Path $bin 'foundry_local.dll'
$runtime['foundry_local.dll'] = (Get-FileHash -LiteralPath $core -Algorithm SHA256).Hash
foreach ($name in $runtime.Keys) {
    Assert-FileHash (Join-Path $bin $name) $runtime[$name]
}

# Collect notices from the exact inputs used for this build.
$notices = Join-Path $WorkDirectory 'notices'
New-Item -ItemType Directory $notices | Out-Null
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'MICROSOFT-LICENSE.txt') -Destination (Join-Path $notices 'foundry-local.txt')
foreach ($package in @(@{Name='onnxruntime'; Root=$ort}, @{Name='onnxruntime-genai'; Root=$genai})) {
    foreach ($notice in @('LICENSE', 'ThirdPartyNotices.txt')) {
        Copy-Item -LiteralPath (Join-Path $package.Root $notice) -Destination (Join-Path $notices "$($package.Name)-$notice")
    }
}
foreach ($port in Get-ChildItem -LiteralPath (Join-Path $build 'vcpkg_installed/x64-windows/share') -Directory) {
    $copyright = Join-Path $port.FullName 'copyright'
    if (Test-Path -LiteralPath $copyright -PathType Leaf) {
        Copy-Item -LiteralPath $copyright -Destination (Join-Path $notices "$($port.Name)-copyright.txt")
    }
}

New-Item -ItemType Directory $closure | Out-Null
foreach ($name in $runtime.Keys) {
    Copy-Item -LiteralPath (Join-Path $bin $name) -Destination $closure
}
[ordered]@{
    source_commit = $commit
    source_tree = $verifiedTree
    patch_sha256 = (Get-FileHash -LiteralPath $patch -Algorithm SHA256).Hash
    policy_version = 1
    ort_version = $ortVersion
    genai_version = $genAiVersion
    sha256 = $runtime
} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $WorkDirectory 'build-receipt.json') -Encoding utf8
Write-Output $closure
