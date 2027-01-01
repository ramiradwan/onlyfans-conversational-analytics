[CmdletBinding()]
param(
    # This must be an isolated build environment that contains requirements.txt
    # and packaging/requirements-build.txt; never point it at product/.venv.
    [Parameter(Mandatory)]
    [string] $BuildPython,

    # Optional command override for a hermetic build runner. It is not needed
    # for normal builds, which always use ``BuildPython -m PyInstaller``.
    [string] $PyInstallerExecutable = "",

    # A fresh per-process directory outside the repository avoids untracked
    # build output and makes the script non-destructive by default.
    [string] $OutputRoot = (Join-Path $env:TEMP ("brain-pyinstaller-" + $PID)),
    [string] $CustomerReleaseConfig = "",

    # Intended for build-gate tests with staged frontend, extension and native
    # fixtures. Normal builds rebuild all three before freezing Brain.
    [switch] $SkipAssetBuild,

    # A narrow falsifier seam. It can only inject named prohibited material
    # after freezing and before policy verification; it cannot alter a release.
    [ValidateSet("", "DevelopmentConfiguration", "InstallationClaim", "EmbeddedExtensionIdentityMismatch")]
    [string] $TestInjection = "",

    # Optional explicit Inno Setup compiler. When omitted, discovery runs
    # only after the staged artifact has passed every release gate.
    [string] $InnoSetupCompiler = "",

    # Desktop packaging is independent of Chrome extension release mode.
    [ValidateSet('inno', 'msix', 'both')]
    [string] $DesktopPackageTarget = 'inno',
    [string] $MsixPackageProfile = '',
    [string] $WindowsSdkVersion = '10.0.26100.0',
    [string] $MakeAppx = '',
    [string] $MsixPackageUri = '',

    # Retired input: dynamic builds refuse unsigned raw-rule overrides.
    # Publication origin and public trust are required, release-bound resources.
    [string] $PackagedSigningRule = "",
    [string] $LegalReleaseBindings = "",

    # Privacy policy URL for the packaged Agent configuration. A release
    # requires it too, derived from the same Legal bindings document above. A
    # development bundle may omit it, and then the checked-in extension
    # configuration must already carry one.
    [string] $PrivacyPolicyUrl = "",

    # Development packaging. It publishes a development bundle in place of the
    # Store candidate and mints no Store candidate at all.
    [switch] $DevelopmentAgentBundle
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = if ($env:BRAIN_PROJECT_ROOT) {
    [IO.Path]::GetFullPath($env:BRAIN_PROJECT_ROOT)
} else {
    Split-Path -Parent $PSScriptRoot
}
$SpecPath = Join-Path $ProjectRoot "packaging\pyinstaller\brain.spec"
$PolicyPath = Join-Path $ProjectRoot "tools\packaging_policy.py"
$RuntimePolicyPath = Join-Path $ProjectRoot "packaging\runtime-files.json"
$InnoScriptPath = Join-Path $ProjectRoot "packaging\inno\brain.iss"
$DigestScriptPath = Join-Path $ProjectRoot "packaging\write-digests.ps1"
$AgentBundleScriptPath = Join-Path $ProjectRoot "packaging\new-agent-bundle.ps1"
$ExtensionRoot = Join-Path $ProjectRoot "extension"
$ExtensionBuildScript = Join-Path $ExtensionRoot "build.mjs"
$SourceCustomerRelease = Join-Path $ProjectRoot "app\core\customer-release.json"

# The Legal instrument this package serves from disk, and the bindings field
# naming the approved rendering of it. packaging/runtime-files.json stages the
# same file under _internal/; tests hold the two in step.
$DisclosureAssetPath = Join-Path $ProjectRoot "app\provisioning\creator-platform-data-risk-disclosure.html"
$DisclosureInstrument = "risk_disclosure"
$OutputRoot = [IO.Path]::GetFullPath($OutputRoot)
$ProjectRoot = [IO.Path]::GetFullPath($ProjectRoot)

# The one filename a Chrome Web Store submission is made from. Only the archive
# extension/build.mjs --package produces is ever copied to it.
$StoreCandidateSuffix = "-chrome.zip"
$ReleaseMode = -not $DevelopmentAgentBundle
$ReusePublishedAgent = $ReleaseMode -and -not [string]::IsNullOrWhiteSpace($env:PUBLISHED_AGENT_ZIP)
$AgentDist = Join-Path $ProjectRoot "extension\dist"
if ($ReusePublishedAgent) {
    if ($env:DESKTOP_RELEASE_TARGET -cne 'msix-direct') { throw 'Published Agent requires direct MSIX' }
    $AgentDist = Join-Path $OutputRoot "published-agent"
}

function Get-WebView2MinimumVersion {
    param([Parameter(Mandatory)] [string] $Path)

    $policy = Get-Content -Raw -LiteralPath $Path | ConvertFrom-Json
    $names = @($policy.PSObject.Properties.Name)
    if ($names.Count -ne 3 -or
        @($names | Where-Object { $_ -cnotin @('schema', 'webview2_minimum_version', 'webview2_acquisition_uri') }).Count -or
        $policy.schema -cne 'ofca-desktop-prerequisite-policy/v1') {
        throw 'Desktop prerequisite policy is invalid'
    }
    $version = $null
    if ($policy.webview2_minimum_version -isnot [string] -or
        -not [Version]::TryParse($policy.webview2_minimum_version, [ref]$version) -or
        $version.Revision -lt 0 -or $version.Major -eq 0 -or
        $version.ToString(4) -cne $policy.webview2_minimum_version -or
        @($version.Major, $version.Minor, $version.Build, $version.Revision | Where-Object { $_ -gt 65535 }).Count) {
        throw 'Desktop WebView2 minimum version is invalid'
    }
    return $policy.webview2_minimum_version
}

# One source owns the native and installer compatibility floor. Validate before
# creating build output, then bind that value into the Inno prerequisite checks.
$webView2MinimumVersion = Get-WebView2MinimumVersion -Path (Join-Path $ProjectRoot 'shared/desktop-release/prerequisite-policy.json')

# Installed closure is owned by runtime-files/v2. The complete staged Agent is
# qualified before either adapter is allowed to select installed files.

if (-not (Test-Path -LiteralPath $BuildPython -PathType Leaf)) {
    throw "Build Python does not exist: $BuildPython"
}
# Keep using the validated interpreter when a build step changes its working directory.
$BuildPython = (Resolve-Path -LiteralPath $BuildPython).ProviderPath
if (-not (Test-Path -LiteralPath $SpecPath -PathType Leaf)) {
    throw "PyInstaller spec does not exist: $SpecPath"
}
if (-not (Test-Path -LiteralPath $RuntimePolicyPath -PathType Leaf)) {
    throw "Runtime packaging policy does not exist: $RuntimePolicyPath"
}
if ($DesktopPackageTarget -in @('inno', 'both') -and -not (Test-Path -LiteralPath $InnoScriptPath -PathType Leaf)) {
    throw "Inno Setup script does not exist: $InnoScriptPath"
}
if (-not (Test-Path -LiteralPath $DigestScriptPath -PathType Leaf)) {
    throw "Digest writer does not exist: $DigestScriptPath"
}
if (-not (Test-Path -LiteralPath $AgentBundleScriptPath -PathType Leaf)) {
    throw "Deterministic Agent bundle writer does not exist: $AgentBundleScriptPath"
}
if ($OutputRoot -eq $ProjectRoot -or $OutputRoot.StartsWith($ProjectRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Build output must be outside the repository: $OutputRoot"
}
if (Test-Path -LiteralPath $OutputRoot) {
    throw "Build output directory already exists; choose a fresh path: $OutputRoot"
}
if ($DesktopPackageTarget -in @('msix', 'both')) {
    if (-not (Test-Path -LiteralPath $MsixPackageProfile -PathType Leaf)) {
        throw 'MSIX builds require an explicit -MsixPackageProfile'
    }
    & $BuildPython (Join-Path $ProjectRoot 'tools/msix_packaging.py') validate-profile --profile $MsixPackageProfile
    if ($LASTEXITCODE -ne 0) { throw 'MSIX package profile was refused' }
}

function Resolve-ReleaseInput {
    <#
        Resolve a release input that a Store candidate may not be built without.
        It runs before anything is written, so a release missing one of them
        stops before the build output directory exists.
    #>
    param(
        [Parameter(Mandatory)] [AllowEmptyString()] [string] $Value,
        [Parameter(Mandatory)] [string] $Name
    )

    if ([string]::IsNullOrWhiteSpace($Value)) {
        throw "A release build requires -$Name; a Store candidate is never built without it"
    }
    $resolved = [IO.Path]::GetFullPath($Value)
    if (-not (Test-Path -LiteralPath $resolved -PathType Leaf)) {
        throw "The declared $Name does not exist: $resolved"
    }
    return $resolved
}

function Resolve-ReleaseUrl {
    <#
        Resolve a release input that names a URL rather than a file. It is
        required for the same reason the file inputs are, and it is checked here
        rather than only where it is consumed so a release missing it stops
        before the build output directory exists. Its shape stays the concern of
        extension/build.mjs, which packages only a URL it accepts.
    #>
    param(
        [Parameter(Mandatory)] [AllowEmptyString()] [string] $Value,
        [Parameter(Mandatory)] [string] $Name
    )

    if ([string]::IsNullOrWhiteSpace($Value)) {
        throw "A release build requires -$Name; a Store candidate is never built without it"
    }
    return $Value
}

if (-not (Test-Path -LiteralPath $ExtensionBuildScript -PathType Leaf)) {
    throw "Extension build script does not exist: $ExtensionBuildScript"
}
if ($PackagedSigningRule) {
    throw "Verified parameter builds refuse -PackagedSigningRule"
}
$SigningParameterReleasePath = Join-Path $ProjectRoot "app/core/signing-parameter-release.json"
$SigningPublicationTrustPath = Join-Path $ProjectRoot "app/security/signing-publication-trust.json"
foreach ($requiredResource in @($SigningParameterReleasePath, $SigningPublicationTrustPath)) {
    if (-not (Test-Path -LiteralPath $requiredResource -PathType Leaf)) {
        throw "Required signing publication release resource is absent: $requiredResource"
    }
}
# Validate the packaged public root and fixed origin before writing output.
# Runtime composition reads these same resources; no environment default applies.
$verifySigningRelease = @'
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.security.signing_parameter_publications import validate_trust
from app.services.signing_parameters import FixedDistribution
validate_trust(json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")), production=True)
FixedDistribution()
'@
$verifySigningRelease | & $BuildPython - $ProjectRoot $SigningPublicationTrustPath
if ($LASTEXITCODE -ne 0) {
    throw "Production signing publication trust or distribution binding is invalid"
}
if ($ReleaseMode) {
    $LegalReleaseBindings = Resolve-ReleaseInput -Value $LegalReleaseBindings -Name "LegalReleaseBindings"
    $PrivacyPolicyUrl = Resolve-ReleaseUrl -Value $PrivacyPolicyUrl -Name "PrivacyPolicyUrl"
} elseif ($LegalReleaseBindings) {
    # The extension validator runs in extension/, including development mode.
    # Bind an explicitly supplied fixture/input before changing directories.
    $LegalReleaseBindings = Resolve-ReleaseInput -Value $LegalReleaseBindings -Name "LegalReleaseBindings"
}

& $BuildPython -c "import struct, sys; sys.exit(0 if struct.calcsize('P') == 8 else 1)"
if ($LASTEXITCODE -ne 0) {
    throw "Windows Brain builds are x64 only; BuildPython is not 64-bit"
}

New-Item -ItemType Directory -Path $OutputRoot | Out-Null
$distPath = Join-Path $OutputRoot "dist"
$workPath = Join-Path $OutputRoot "work"
$CustomerReleaseConfigPath = Join-Path $OutputRoot "release-input/customer-release.json"
$selectedRelease = if ($CustomerReleaseConfig) {
    (Resolve-Path -LiteralPath $CustomerReleaseConfig).Path
} else { $SourceCustomerRelease }
$buildMode = if ($ReleaseMode) { "release" } else { "development" }
$assetMode = if ($SkipAssetBuild) { "prebuilt" } else { "rebuild" }
$snapshotRelease = @'
import hashlib, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.core.customer_release import validate_customer_release_document

source_path, selected_path, snapshot = map(Path, sys.argv[2:5])
release = sys.argv[5] == "release"
source_bytes = source_path.read_bytes()
selected_bytes = source_bytes if source_path == selected_path else selected_path.read_bytes()
source = json.loads(source_bytes.decode("utf-8"))
selected = source if selected_bytes == source_bytes else json.loads(selected_bytes.decode("utf-8"))
validate_customer_release_document(source, require_hosted=release)
config = validate_customer_release_document(selected, require_hosted=release)
if any(selected.get(field) != source.get(field)
       for field in source.keys() | selected.keys() if field != "support_channels"):
    raise SystemExit("The customer release authority fields differ from the source document")
if config.support_channels and sys.argv[6] == "prebuilt":
    raise SystemExit("Configured support requires a native asset build")
snapshot.parent.mkdir()
snapshot.write_bytes(selected_bytes)
print(hashlib.sha256(selected_bytes).hexdigest())
'@
$customerReleaseDigest = $snapshotRelease | & $BuildPython - $ProjectRoot $SourceCustomerRelease $selectedRelease $CustomerReleaseConfigPath $buildMode $assetMode
if ($LASTEXITCODE -ne 0) { throw "Customer release input was refused" }

function Invoke-RequiredCommand {
    param([Parameter(Mandatory)] [string] $FilePath, [Parameter(Mandatory)] [string[]] $Arguments)

    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed ($LASTEXITCODE): $FilePath $($Arguments -join ' ')"
    }
}

function Invoke-ExtensionBuild {
    <#
        Run extension/build.mjs, the validator for every Agent release input.
        Legal validation lives there and is never restated here; this reports
        what it said and refuses the build when it exits non-zero.
    #>
    param(
        [Parameter(Mandatory)] [string[]] $Arguments,
        [Parameter(Mandatory)] [string] $FailureMessage
    )

    # The validator reports refusals on standard error. That is diagnostic text
    # rather than a terminating error here, so the exit code decides.
    $ErrorActionPreference = "Continue"
    Push-Location $ExtensionRoot
    try {
        $output = & node.exe @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    $output | Write-Host
    if ($exitCode -ne 0) {
        throw "$FailureMessage (exit $exitCode)"
    }
}

function Get-ExtensionReleaseArguments {
    param([Parameter(Mandatory)] [AllowEmptyString()] [string] $Verb)

    $arguments = @($ExtensionBuildScript)
    if ($Verb) {
        $arguments += $Verb
    }
    if ($LegalReleaseBindings) {
        $arguments += "--legal-release-bindings=$LegalReleaseBindings"
    }
    if ($PrivacyPolicyUrl) {
        $arguments += "--privacy-policy-url=$PrivacyPolicyUrl"
    }
    # Brain's spec stages this exact document. There is no Agent-only override.
    if ((Get-Sha256Digest -Path $CustomerReleaseConfigPath) -ne $customerReleaseDigest) {
        throw "The customer release snapshot changed during the build"
    }
    $arguments += "--customer-release-config=$CustomerReleaseConfigPath"
    return $arguments
}

function Get-Sha256Digest {
    <#
        Hash a file the way packaging/write-digests.ps1 does, so a digest this
        script compares reads the same as the digest it publishes. The
        computation is .NET rather than a cmdlet because the release path must
        not depend on module autoloading.
    #>
    param([Parameter(Mandatory)] [string] $Path)

    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString(
            $hasher.ComputeHash([IO.File]::ReadAllBytes($Path))
        ).Replace("-", "").ToLowerInvariant()
    } finally {
        $hasher.Dispose()
    }
}

function Assert-DisclosureIsTheBoundInstrument {
    <#
        Refuse a release whose served Legal instrument is not the rendering the
        bindings name. The Agent records acknowledgment against
        instruments.<name>.rendered_sha256, while this package serves the
        instrument from disk, and nothing else relates the two: a package built
        from bindings naming a different rendering would record acknowledgment
        of a document the reader was never shown.

        This runs before the Store candidate is minted, so a mismatch leaves no
        archive. The bindings document is already validated by
        extension/build.mjs and that is not restated here; this reads one field
        out of it and compares one file against it.
    #>
    param(
        [Parameter(Mandatory)] [string] $BindingsPath,
        [Parameter(Mandatory)] [string] $AssetPath,
        [Parameter(Mandatory)] [string] $Instrument
    )

    if (-not (Test-Path -LiteralPath $AssetPath -PathType Leaf)) {
        throw "The $Instrument asset does not exist: $AssetPath"
    }
    # Every hop is read defensively: this runs under Windows PowerShell with
    # Set-StrictMode, where reading an absent property is a terminating error
    # whose message would say less than the ones below.
    $bindings = Get-Content -Raw -LiteralPath $BindingsPath | ConvertFrom-Json
    $bound = $null
    if ($bindings.PSObject.Properties.Name -contains "instruments") {
        $instruments = $bindings.instruments
        if ($instruments -and ($instruments.PSObject.Properties.Name -contains $Instrument)) {
            # Not $instrument: variable names are case-insensitive here, so that
            # would overwrite the $Instrument parameter the messages below name.
            $bindingEntry = $instruments.$Instrument
            if ($bindingEntry -and ($bindingEntry.PSObject.Properties.Name -contains "rendered_sha256")) {
                $bound = $bindingEntry.rendered_sha256
            }
        }
    }
    if ([string]::IsNullOrWhiteSpace($bound)) {
        throw "The Legal release bindings name no rendered $Instrument to serve"
    }
    $served = Get-Sha256Digest -Path $AssetPath
    if ($served -cne $bound) {
        throw "The served $Instrument is $served, but the bindings name $bound"
    }
    Write-Host "Served $Instrument matches the bound rendering: $served"
}

function New-AgentStorePackage {
    <#
        Mint the Store candidate with extension/build.mjs --package, the only
        archive engine a release uses. That step refuses the package when the
        publication trust/distribution, the Legal release bindings or the privacy policy
        configuration is absent or invalid, it writes the archive only after
        every one of those checks, and it removes an archive that fails its own
        audit, so a refusal leaves no archive behind.

        The archive is moved out of the source tree, which keeps the staged
        Agent directory the unpacked extension the archive was packed from.
    #>
    param([Parameter(Mandatory)] [string] $OutputRoot)

    $distRoot = Join-Path $ExtensionRoot "dist"
    Invoke-ExtensionBuild `
        -Arguments (Get-ExtensionReleaseArguments -Verb "--package") `
        -FailureMessage "The Agent Store package was refused"

    $metadata = Get-Content -Raw -LiteralPath (Join-Path $distRoot "build-meta.json") | ConvertFrom-Json
    foreach ($declaration in @("signing_parameters", "legal_bindings")) {
        if ($null -eq $metadata.$declaration) {
            throw "The packaged Agent artifact records no $declaration"
        }
    }
    if ($metadata.privacy_policy_configured -ne $true) {
        throw "The packaged Agent artifact records no privacy policy configuration"
    }

    $built = Join-Path $distRoot "conversation-analytics-$($metadata.extension_version).zip"
    if (-not (Test-Path -LiteralPath $built -PathType Leaf)) {
        throw "The Agent package step produced no archive: $built"
    }
    $packageRoot = Join-Path $OutputRoot "agent-package"
    New-Item -ItemType Directory -Path $packageRoot | Out-Null
    $archive = Join-Path $packageRoot (Split-Path -Leaf $built)
    $digest = Get-Sha256Digest -Path $built
    Move-Item -LiteralPath $built -Destination $archive
    $moved = Get-Sha256Digest -Path $archive
    if ($moved -ne $digest) {
        throw "The Agent archive changed while it left the source tree: $digest then $moved"
    }
    return [pscustomobject]@{
        Archive = $archive
        Sha256 = $digest
        ExtensionVersion = $metadata.extension_version
    }
}

function Copy-DeclaredTopLevelFiles {
    param([Parameter(Mandatory)] [string] $StagingRoot)

    $policy = Get-Content -Raw -LiteralPath $RuntimePolicyPath | ConvertFrom-Json
    $resources = @($policy.required_files)
    if ($DesktopPackageTarget -in @('inno', 'both')) { $resources += $policy.package_payloads.inno.adapter_resources }
    foreach ($relative in $resources) {
        if ($relative -in @("Brain.exe", "Bridge.exe", "release-manifest.json") -or $relative.StartsWith("_internal/")) {
            continue
        }
        $source = Join-Path $ProjectRoot $relative
        if ($relative -eq "NATIVE_SNOW_NOTICES.txt") {
            $source = Join-Path $ProjectRoot "native/companion-snow/THIRD_PARTY_NOTICES.txt"
        }
        if ($relative -eq 'ensure-webview2.ps1') {
            $source = Join-Path $ProjectRoot 'packaging/windows/ensure-webview2.ps1'
        }
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            throw "Declared top-level runtime file is absent: $source"
        }
        Copy-Item -LiteralPath $source -Destination (Join-Path $StagingRoot $relative)
    }
}

function Copy-AgentArtifact {
    param([Parameter(Mandatory)] [string] $StagingRoot)

    $source = $AgentDist
    if (-not (Test-Path -LiteralPath $source -PathType Container)) {
        throw "The declared Agent artifact is absent: $source"
    }
    Copy-Item -LiteralPath $source -Destination (Join-Path $StagingRoot "Agent") -Recurse
}

function New-PackagingSourceRoot {
    param(
        [Parameter(Mandatory)] [string] $BuildPython,
        [Parameter(Mandatory)] [string] $OutputRoot,
        [Parameter(Mandatory)] [string] $ProjectRoot
    )

    $sourceRoot = Join-Path $OutputRoot "source"
    $sourceApp = Join-Path $sourceRoot "app"
    Copy-Item -LiteralPath (Join-Path $ProjectRoot "app") -Destination $sourceApp -Recurse
    $manifestPath = Join-Path $ProjectRoot "extension\manifest.json"
    if ($ReusePublishedAgent) { $manifestPath = Join-Path $AgentDist "manifest.json" }
    $embeddedIdentityPath = Join-Path $sourceApp "core\packaged_extension_identity.py"
    Push-Location $ProjectRoot
    try {
        Invoke-RequiredCommand -FilePath $BuildPython -Arguments @(
            "-m", "app.core.extension_identity", "--manifest", $manifestPath,
            "--output", $embeddedIdentityPath
        )
    } finally {
        Pop-Location
    }
    return [pscustomobject]@{
        SourceRoot = $sourceRoot
        ManifestPath = $manifestPath
        EmbeddedIdentityPath = $embeddedIdentityPath
    }
}

function Assert-EmbeddedExtensionIdentity {
    param(
        [Parameter(Mandatory)] [string] $BuildPython,
        [Parameter(Mandatory)] [string] $ProjectRoot,
        [Parameter(Mandatory)] [string] $ManifestPath,
        [Parameter(Mandatory)] [string] $EmbeddedIdentityPath
    )

    Push-Location $ProjectRoot
    try {
        & $BuildPython -m app.core.extension_identity --manifest $ManifestPath --verify-embedded $EmbeddedIdentityPath
        $exitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    if ($exitCode -ne 0) {
        throw "Embedded extension identity does not match the current manifest key"
    }
}

function Get-BrainVersion {
    $config = Get-Content -Raw -LiteralPath (Join-Path $ProjectRoot "app\core\config.py")
    $match = [regex]::Match($config, '(?m)^\s*version:\s*str\s*=\s*"(?<version>[^"]+)"')
    if (-not $match.Success) {
        throw "The authoritative Brain version is absent from app/core/config.py"
    }
    return $match.Groups["version"].Value
}

function Resolve-InnoSetupCompiler {
    param([string] $ExplicitCompiler)

    $searched = [System.Collections.Generic.List[string]]::new()
    $candidates = [System.Collections.Generic.List[string]]::new()
    if ($ExplicitCompiler) {
        $searched.Add("explicit -InnoSetupCompiler: $ExplicitCompiler")
        $candidates.Add($ExplicitCompiler)
    } else {
        $searched.Add("explicit -InnoSetupCompiler (not supplied)")
    }
    foreach ($environmentVariable in @("INNO_SETUP_COMPILER", "ISCC")) {
        $value = [Environment]::GetEnvironmentVariable($environmentVariable)
        $searched.Add("environment variable $environmentVariable" + $(if ($value) { ": $value" } else { " (unset)" }))
        if ($value) {
            $candidates.Add($value)
        }
    }
    $searched.Add("PATH: ISCC.exe")
    $onPath = Get-Command -Name "ISCC.exe" -CommandType Application -ErrorAction SilentlyContinue
    if ($null -ne $onPath) {
        $candidates.Add($onPath.Source)
    }
    $knownBases = @(
        $env:LOCALAPPDATA,
        ${env:ProgramFiles(x86)},
        $env:ProgramFiles
    ) | Where-Object { $_ }
    foreach ($knownBase in $knownBases) {
        $knownLocation = Join-Path $knownBase "Programs\Inno Setup 6\ISCC.exe"
        if ($knownBase -ne $env:LOCALAPPDATA) {
            $knownLocation = Join-Path $knownBase "Inno Setup 6\ISCC.exe"
        }
        $searched.Add("known location: $knownLocation")
        $candidates.Add($knownLocation)
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return [IO.Path]::GetFullPath($candidate)
        }
    }
    throw "Inno Setup compiler was not found. Searched: $($searched -join '; ')"
}

function Write-ReleaseManifest {
    param([Parameter(Mandatory)] [string] $StagingRoot)

    $extensionMetadata = Get-Content -Raw -LiteralPath (Join-Path $AgentDist "build-meta.json") | ConvertFrom-Json
    $commit = (& git -C $ProjectRoot rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to resolve the source commit for release-manifest.json"
    }
    [ordered]@{
        schema = "ofca-release-manifest/v1"
        version = (Get-BrainVersion)
        source_commit = $commit
        architecture = "x64"
        extension_version = $extensionMetadata.extension_version
        extension_build_schema = $extensionMetadata.schema
        desktop_sha256 = (Get-Sha256Digest -Path (Join-Path $StagingRoot 'Bridge.exe'))
        desktop_cargo_lock_sha256 = (Get-Sha256Digest -Path (Join-Path $ProjectRoot 'desktop/src-tauri/Cargo.lock'))
        webview_runtime = 'shared-evergreen'
    } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $StagingRoot "release-manifest.json") -Encoding utf8
}

function Invoke-PackagingPolicy {
    param(
        [Parameter(Mandatory)] [string] $BuildPython,
        [Parameter(Mandatory)] [string] $ProjectRoot,
        [Parameter(Mandatory)] [string] $StagingRoot
    )

    $verifier = @'
import json
import sys
from dataclasses import asdict
from pathlib import Path

from tools.packaging_policy import verify_runtime_files

adapters = ('inno', 'msix') if sys.argv[2] == 'both' else (sys.argv[2],)
findings = verify_runtime_files(Path(sys.argv[1]), adapters=adapters)
print(json.dumps([asdict(finding) for finding in findings], sort_keys=True))
raise SystemExit(1 if findings else 0)
'@
    Push-Location $ProjectRoot
    try {
        $output = & $BuildPython -c $verifier $StagingRoot $DesktopPackageTarget 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    $output | Write-Host
    if ($exitCode -ne 0) {
        throw "Packaging policy rejected staged output (exit $exitCode)"
    }
}

function Get-RelativeFilePath {
    param(
        [Parameter(Mandatory)] [string] $Root,
        [Parameter(Mandatory)] [string] $FullName
    )

    return ($FullName.Substring($Root.Length).TrimStart('\', '/')) -replace '\\', '/'
}

function Get-InstalledRelativePath {
    <#
        The relative paths the installer places, which is the staged tree minus
        the directories the Inno script excludes and minus the digest file.
    #>
    param([Parameter(Mandatory)] [string] $StagingRoot)

    $collector = @'
import json
import sys
from pathlib import Path
from tools.packaging_policy import installed_runtime_files
paths = installed_runtime_files(Path(sys.argv[1]), 'inno')
print(json.dumps([path for path in paths if path != 'sha256sums.txt']))
'@
    Push-Location $ProjectRoot
    try { $result = & $BuildPython -c $collector $StagingRoot } finally { Pop-Location }
    if ($LASTEXITCODE -ne 0) { throw 'Installed Inno closure was refused' }
    $selected = ($result -join "`n") | ConvertFrom-Json
    foreach ($relative in $selected) { Write-Output ([string]$relative) }
}

function Write-Sha256Sums {
    <#
        Delegate to packaging/write-digests.ps1, the one digest writer the
        release path uses. The signing job runs the same script over the signed
        artifacts, so a digest file means the same thing in both places.
    #>
    param(
        [Parameter(Mandatory)] [string] $Directory,
        [Parameter(Mandatory)] [AllowEmptyCollection()] [string[]] $RelativePaths
    )

    & $DigestScriptPath -Directory $Directory -RelativePath $RelativePaths
}

function Write-PackageMeasurements {
    param([string] $StagingRoot, [string] $InstallerPath)

    # Payload bytes are logical file lengths, not filesystem allocation or the
    # user's data. Inno also creates its own uninstaller at installation time.
    $paths = @(Get-InstalledRelativePath -StagingRoot $StagingRoot) + 'sha256sums.txt'
    [long] $payloadBytes = 0
    foreach ($relative in $paths) {
        $payloadBytes += (Get-Item -LiteralPath (Join-Path $StagingRoot $relative)).Length
    }
    [ordered]@{
        schema = 'ofca-package-measurements/v1'
        release_manifest_sha256 = Get-Sha256Digest -Path (Join-Path $StagingRoot 'release-manifest.json')
        installer = [ordered]@{
            filename = [IO.Path]::GetFileName($InstallerPath)
            unsigned_bytes = (Get-Item -LiteralPath $InstallerPath).Length
            unsigned_sha256 = Get-Sha256Digest -Path $InstallerPath
        }
        installed_payload = [ordered]@{
            logical_bytes = $payloadBytes
            file_count = $paths.Count
            excludes = @('Inno-generated uninstaller', 'user data', 'shared WebView2 runtime', 'separately distributed extension')
        }
        webview2 = [ordered]@{
            distribution = 'shared-evergreen'
            bootstrapper_bundled = $false
            additional_download_bytes_when_present = 0
            additional_download_bytes_when_missing = $null
            missing_runtime_measurement = 'Requires installation network measurement; bootstrapper size is not total download size.'
        }
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $OutputRoot 'package-measurements.json') -Encoding utf8
}

function Get-AgentVersion {
    param([Parameter(Mandatory)] [string] $AgentRoot)

    $metadata = Get-Content -Raw -LiteralPath (Join-Path $AgentRoot "build-meta.json") | ConvertFrom-Json
    if ([string]::IsNullOrWhiteSpace($metadata.extension_version)) {
        throw "The staged Agent artifact declares no extension_version"
    }
    return $metadata.extension_version
}

function New-DevelopmentAgentBundle {
    <#
        Pack the staged Agent directory into a bundle a developer loads into
        the browser. It is a development artifact: the bundler refuses the
        Store candidate filename, and no release path calls this.
    #>
    param(
        [Parameter(Mandatory)] [string] $AgentRoot,
        [Parameter(Mandatory)] [string] $BundlePath
    )

    & $AgentBundleScriptPath -SourceDirectory $AgentRoot -BundlePath $BundlePath
}

$nativeTarget = Join-Path $ProjectRoot 'desktop/src-tauri/target'
if (-not $SkipAssetBuild) {
    $nativeTarget = Join-Path $OutputRoot 'native'
    Invoke-RequiredCommand -FilePath 'powershell.exe' -Arguments @(
        '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File',
        (Join-Path $ProjectRoot 'packaging/build-desktop.ps1'), '-ProjectRoot', $ProjectRoot,
        '-TargetDirectory', $nativeTarget, '-BuildPython', $BuildPython,
        '-CustomerReleaseConfig', $CustomerReleaseConfigPath
    )
    Invoke-RequiredCommand -FilePath "npm.cmd" -Arguments @("ci", "--prefix", (Join-Path $ProjectRoot "frontend"))
    Invoke-RequiredCommand -FilePath "npm.cmd" -Arguments @("run", "build", "--prefix", (Join-Path $ProjectRoot "frontend"))
    if (-not $ReusePublishedAgent) {
        Invoke-RequiredCommand -FilePath "npm.cmd" -Arguments @("ci", "--prefix", $ExtensionRoot)
    }
    if (-not $ReleaseMode) {
        Invoke-ExtensionBuild `
            -Arguments (Get-ExtensionReleaseArguments -Verb "") `
            -FailureMessage "The development Agent build failed"
    }
}
if ($ReleaseMode) {
    Assert-DisclosureIsTheBoundInstrument `
        -BindingsPath $LegalReleaseBindings `
        -AssetPath $DisclosureAssetPath `
        -Instrument $DisclosureInstrument
    if ($ReusePublishedAgent) {
        Invoke-RequiredCommand -FilePath $BuildPython -Arguments @(
            (Join-Path $ProjectRoot "tools\stage_published_agent.py"), $AgentDist,
            $CustomerReleaseConfigPath, $LegalReleaseBindings, $PrivacyPolicyUrl, $ProjectRoot
        )
        $storePackage = [pscustomobject]@{
            Archive = $env:PUBLISHED_AGENT_ZIP
            Sha256 = $env:PUBLISHED_AGENT_DIGEST
            ExtensionVersion = $env:PUBLISHED_AGENT_VERSION
        }
    } else {
        $storePackage = New-AgentStorePackage -OutputRoot $OutputRoot
    }
}

$packagingSource = New-PackagingSourceRoot -BuildPython $BuildPython -OutputRoot $OutputRoot -ProjectRoot $ProjectRoot
if ($TestInjection -eq "EmbeddedExtensionIdentityMismatch") {
    Set-Content -LiteralPath $packagingSource.EmbeddedIdentityPath -Value 'EXTENSION_ID = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"' -Encoding ascii
}
Assert-EmbeddedExtensionIdentity -BuildPython $BuildPython -ProjectRoot $ProjectRoot -ManifestPath $packagingSource.ManifestPath -EmbeddedIdentityPath $packagingSource.EmbeddedIdentityPath

$previousProjectRoot = $env:BRAIN_PROJECT_ROOT
$previousSourceRoot = $env:BRAIN_SOURCE_ROOT
$previousBuildMode = $env:BRAIN_BUILD_MODE
$previousBuildRelease = $env:BRAIN_BUILD_CUSTOMER_RELEASE_CONFIG
$env:BRAIN_PROJECT_ROOT = $ProjectRoot
$env:BRAIN_SOURCE_ROOT = $packagingSource.SourceRoot
$env:BRAIN_BUILD_MODE = $buildMode
$env:BRAIN_BUILD_CUSTOMER_RELEASE_CONFIG = $CustomerReleaseConfigPath
try {
    $pyInstallerArguments = @(
        "--noconfirm", "--clean", "--distpath", $distPath,
        "--workpath", $workPath, $SpecPath
    )
    if ($PyInstallerExecutable) {
        if (-not (Test-Path -LiteralPath $PyInstallerExecutable -PathType Leaf)) {
            throw "PyInstaller executable does not exist: $PyInstallerExecutable"
        }
        Invoke-RequiredCommand -FilePath $PyInstallerExecutable -Arguments $pyInstallerArguments
    } else {
        $pythonArguments = @("-m", "PyInstaller") + $pyInstallerArguments
        Invoke-RequiredCommand -FilePath $BuildPython -Arguments $pythonArguments
    }
} finally {
    $env:BRAIN_PROJECT_ROOT = $previousProjectRoot
    $env:BRAIN_SOURCE_ROOT = $previousSourceRoot
    $env:BRAIN_BUILD_MODE = $previousBuildMode
    $env:BRAIN_BUILD_CUSTOMER_RELEASE_CONFIG = $previousBuildRelease
}

$stagingRoot = Join-Path $distPath "Brain"
if (-not (Test-Path -LiteralPath (Join-Path $stagingRoot "Brain.exe") -PathType Leaf)) {
    throw "PyInstaller did not produce the required Brain.exe staging artifact"
}
$stagedCustomerRelease = Join-Path $stagingRoot "_internal\app\core\customer-release.json"
if (-not (Test-Path -LiteralPath $stagedCustomerRelease -PathType Leaf) -or
    (Get-Sha256Digest -Path $CustomerReleaseConfigPath) -ne $customerReleaseDigest -or
    (Get-Sha256Digest -Path $stagedCustomerRelease) -ne $customerReleaseDigest) {
    throw "Brain and Agent customer routing configuration must match"
}
Copy-DeclaredTopLevelFiles -StagingRoot $stagingRoot
$desktopExecutable = Join-Path $nativeTarget 'x86_64-pc-windows-msvc/release/Bridge.exe'
if (-not (Test-Path -LiteralPath $desktopExecutable -PathType Leaf)) {
    throw 'The native desktop artifact is absent: Bridge.exe'
}
Copy-Item -LiteralPath $desktopExecutable -Destination (Join-Path $stagingRoot 'Bridge.exe')
if ($DesktopPackageTarget -in @('msix', 'both')) {
    $peInspection = & (Join-Path $ProjectRoot 'packaging/verify-pe-manifests.ps1') `
        -Path @((Join-Path $stagingRoot 'Brain.exe'), (Join-Path $stagingRoot 'Bridge.exe'))
    $peInspectionPath = Join-Path $OutputRoot 'pe-manifests.json'
    $peInspection | Set-Content -LiteralPath $peInspectionPath -Encoding utf8
}
Copy-AgentArtifact -StagingRoot $stagingRoot
Write-ReleaseManifest -StagingRoot $stagingRoot

if ($TestInjection -eq "DevelopmentConfiguration") {
    Set-Content -LiteralPath (Join-Path $stagingRoot "_internal\app\runtime.env") -Value "ENVIRONMENT=development" -Encoding ascii
} elseif ($TestInjection -eq "InstallationClaim") {
    Set-Content -LiteralPath (Join-Path $stagingRoot "_internal\claim.txt") -Value "installation_claim=claim-package-with-secret" -Encoding ascii
}

Invoke-PackagingPolicy -BuildPython $BuildPython -ProjectRoot $ProjectRoot -StagingRoot $stagingRoot
if ($DesktopPackageTarget -in @('inno', 'both')) {
    Write-Sha256Sums -Directory $stagingRoot -RelativePaths (Get-InstalledRelativePath -StagingRoot $stagingRoot)
}

$installerOutput = Join-Path $OutputRoot "installer"
$version = Get-BrainVersion
$desktopArtifacts = [System.Collections.Generic.List[string]]::new()
New-Item -ItemType Directory -Path $installerOutput | Out-Null
if ($DesktopPackageTarget -in @('inno', 'both')) {
    $compiler = Resolve-InnoSetupCompiler -ExplicitCompiler $InnoSetupCompiler
    Invoke-RequiredCommand -FilePath $compiler -Arguments @(
        "/DStagingRoot=$stagingRoot",
        "/DOutputRoot=$installerOutput",
        "/DAppVersion=$version",
        "/DWebView2MinimumVersion=$webView2MinimumVersion",
        "/DAppIconFile=$(Join-Path $ProjectRoot 'packaging\windows\conversation-analytics.ico')",
        $InnoScriptPath
    )
    $installerName = "OnlyFans-Conversational-Analytics-Setup-$version-x64.exe"
    $installerPath = Join-Path $installerOutput $installerName
    if (-not (Test-Path -LiteralPath $installerPath -PathType Leaf)) {
        throw "Inno Setup did not produce the required installer: $installerPath"
    }
    $desktopArtifacts.Add($installerName)
    Write-PackageMeasurements -StagingRoot $stagingRoot -InstallerPath $installerPath
    Write-Host "Windows installer ready: $installerPath"
}
if ($DesktopPackageTarget -in @('msix', 'both')) {
    $msix = & (Join-Path $ProjectRoot 'packaging/build-msix.ps1') -BuildPython $BuildPython `
        -StagingRoot $stagingRoot -PackageProfile $MsixPackageProfile -OutputRoot (Join-Path $OutputRoot 'msix') `
        -WindowsSdkVersion $WindowsSdkVersion -MakeAppx $MakeAppx -PackageUri $MsixPackageUri
    foreach ($path in @($msix.PackagePath, $msix.InventoryPath, $msix.ProfilePath, $msix.BuildReceiptPath, $msix.AppInstallerPath)) {
        if (-not $path) { continue }
        Copy-Item -LiteralPath $path -Destination $installerOutput
        $desktopArtifacts.Add([IO.Path]::GetFileName($path))
    }
    $peInspectionName = [IO.Path]::GetFileNameWithoutExtension($msix.PackagePath) + '.pe-manifests.json'
    Copy-Item -LiteralPath $peInspectionPath -Destination (Join-Path $installerOutput $peInspectionName)
    $desktopArtifacts.Add($peInspectionName)
    Write-Host "Windows MSIX ready: $($msix.PackagePath)"
}

# The published artifact set: the installer, the Agent archive a user loads into
# the browser, and a digest file computed over both after they exist.
$stagedAgentRoot = Join-Path $stagingRoot "Agent"
$agentVersion = Get-AgentVersion -AgentRoot $stagedAgentRoot
if ($ReleaseMode) {
    if ($agentVersion -ne $storePackage.ExtensionVersion) {
        throw "The staged Agent artifact is not the packaged one: $agentVersion against $($storePackage.ExtensionVersion)"
    }
    $storeCandidateName = "OnlyFans-Conversational-Analytics-Agent-$agentVersion$StoreCandidateSuffix"
    $storeCandidate = Join-Path $installerOutput $storeCandidateName
    Copy-Item -LiteralPath $storePackage.Archive -Destination $storeCandidate
    $storeCandidateDigest = Get-Sha256Digest -Path $storeCandidate
    if ($storeCandidateDigest -ne $storePackage.Sha256) {
        Remove-Item -LiteralPath $storeCandidate -Force
        throw "The Store candidate is not the packaged archive: $($storePackage.Sha256) then $storeCandidateDigest"
    }
    if (-not $ReusePublishedAgent) {
        Invoke-ExtensionBuild `
            -Arguments ((Get-ExtensionReleaseArguments -Verb "--audit-package") + "--artifact=$storeCandidate") `
            -FailureMessage "The published Store candidate failed its package audit"
    }
    Write-Sha256Sums -Directory $installerOutput -RelativePaths @($desktopArtifacts.ToArray() + $storeCandidateName)
    Write-Host "Store candidate ready: $storeCandidate (sha256:$storeCandidateDigest)"
} else {
    $developmentOutput = Join-Path $OutputRoot "development"
    New-Item -ItemType Directory -Path $developmentOutput | Out-Null
    $developmentBundle = Join-Path $developmentOutput "agent-development-unpacked-$agentVersion.zip"
    New-DevelopmentAgentBundle -AgentRoot $stagedAgentRoot -BundlePath $developmentBundle
    Write-Sha256Sums -Directory $installerOutput -RelativePaths $desktopArtifacts.ToArray()
    Write-Host "Development Agent bundle ready: $developmentBundle"
}
Write-Host "Published digests ready: $(Join-Path $installerOutput 'sha256sums.txt')"
