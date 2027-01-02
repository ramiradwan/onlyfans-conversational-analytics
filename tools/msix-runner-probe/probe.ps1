# Local checks stop before any trust or installation change.
param([string]$PackOnly)

$ErrorActionPreference = 'Stop'
if (!$PackOnly -and ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or
    $env:RUNNER_OS -ne 'Windows' -or $env:ImageOS -notlike 'win*')) {
    throw 'Only run installation on a disposable GitHub-hosted Windows runner'
}
$base = Resolve-Path "$PSScriptRoot\..\..\packaging\msix"
$profile = Get-Content "$base\profiles\qualification-direct.json" -Raw | ConvertFrom-Json
$id = $profile.identity
$work = if ($PackOnly) { $PackOnly } else { Join-Path $env:RUNNER_TEMP 'msix-probe' }
New-Item -ItemType Directory -Path "$work\stage\app" | Out-Null
Set-Location $work
$kits = "${env:ProgramFiles(x86)}\Windows Kits\10"
$sdk = Get-ChildItem "$kits\bin\10.0.*\x64\makeappx.exe" |
    Where-Object { [version]$_.Directory.Parent.Name -ge [version]'10.0.26100.0' } |
    Sort-Object FullName | Select-Object -Last 1
$meta = "$kits\UnionMetadata\$($sdk.Directory.Parent.Name)\Windows.winmd"
$fw = "$env:windir\Microsoft.NET\Framework64\v4.0.30319"
$facades = (Get-ChildItem "${env:ProgramFiles(x86)}\Reference Assemblies\Microsoft\Framework\.NETFramework\v4.*\Facades\System.Runtime.dll" |
    Sort-Object FullName | Select-Object -Last 1).DirectoryName
& "$fw\csc.exe" /nologo /target:winexe /platform:x64 /out:stage\app\Bridge.exe "/r:$meta" `
    "/r:$facades\System.Runtime.dll" "/r:$facades\System.Runtime.InteropServices.WindowsRuntime.dll" `
    "/r:$fw\System.Runtime.WindowsRuntime.dll" /r:System.Windows.Forms.dll "$PSScriptRoot\Probe.cs"
if ($LASTEXITCODE) { throw 'Probe compilation failed' }
& go build -o feed.exe "$PSScriptRoot\feed.go"
if ($LASTEXITCODE) { throw 'Feed compilation failed' }

# Reuse the real virtualization rules and the isolated identity. No protocol or WebView needed.
$manifest = Get-Content "$base\AppxManifest.xml.in" -Raw
$manifest = $manifest -replace '(?s)<Extensions>.*?</Extensions>', '' -replace '(?s)<win32dependencies:ExternalDependency .*?/>', ''
$fields = @{
    NAME = $id.name; PUBLISHER = $id.publisher; PUBLISHER_DISPLAY_NAME = $id.publisher_display_name
    APPLICATION_ID = $id.application_id; PACKAGE_VERSION = '1.0.1.0'
    MINIMUM_OS = $profile.minimum_os_version; TESTED_OS = $profile.maximum_os_version_tested
}
foreach ($key in $fields.Keys) { $manifest = $manifest.Replace("@$key@", $fields[$key]) }
if ($manifest -match '@[A-Z_]+@' -or $id.name -cne 'OFCA.Qualification.Direct') { throw 'Unexpected probe identity' }
$manifest | Set-Content stage\AppxManifest.xml -Encoding UTF8
Copy-Item "$base\Assets" stage\Assets -Recurse
& $sdk.FullName pack /d stage /p probe.msix /o
if ($LASTEXITCODE) { throw 'Package construction failed' }
$url = 'https://qualification.example.test/probe.appinstaller'
@"
<AppInstaller xmlns="http://schemas.microsoft.com/appx/appinstaller/2018" Version="1.0.1.0" Uri="$url">
  <MainPackage Name="$($id.name)" Publisher="$($id.publisher)" Version="1.0.1.0" ProcessorArchitecture="x64" Uri="https://qualification.example.test/probe.msix"/>
  <UpdateSettings><OnLaunch HoursBetweenUpdateChecks="6" ShowPrompt="false" UpdateBlocksActivation="false"/><AutomaticBackgroundTask/></UpdateSettings>
</AppInstaller>
"@ | Set-Content probe.appinstaller -Encoding UTF8
if ($PackOnly) { return }

$session = (Get-Process -Id $PID).SessionId
$policy = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System'
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole('Administrators')
Write-Host "OS=$((Get-CimInstance Win32_OperatingSystem).Caption) build=$([Environment]::OSVersion.Version) session=$session admin=$admin"
Write-Host "EnableLUA=$($policy.EnableLUA) ConsentPromptBehaviorAdmin=$($policy.ConsentPromptBehaviorAdmin)"
$lockDir = "$env:LOCALAPPDATA\ConversationAnalytics.Servicing"
$control = "$env:LOCALAPPDATA\OnlyFans Conversational Analytics\runner.control"
if ((Test-Path $lockDir) -or (Test-Path $control) -or (Get-AppxPackage -Name $id.name)) { throw 'Expected a clean runner' }

# Trust exists only on this throwaway runner. No exported signing key or upload.
$cert = New-SelfSignedCertificate -Type Custom -Subject $id.publisher -KeyUsage DigitalSignature `
    -CertStoreLocation Cert:\CurrentUser\My -NotAfter (Get-Date).AddHours(1) `
    -TextExtension @('2.5.29.37={text}1.3.6.1.5.5.7.3.3','2.5.29.19={text}')
Export-Certificate -Cert $cert -FilePath "$work\probe.cer" | Out-Null
Import-Certificate -FilePath "$work\probe.cer" -CertStoreLocation Cert:\LocalMachine\TrustedPeople | Out-Null
& "$($sdk.DirectoryName)\signtool.exe" sign /fd SHA256 /sha1 $cert.Thumbprint probe.msix
if ($LASTEXITCODE) { throw 'Test signing failed' }
& "$env:ProgramFiles\Git\usr\bin\openssl.exe" req -x509 -newkey rsa:2048 -nodes -days 1 `
    -subj '/CN=qualification.example.test' -addext 'subjectAltName=DNS:qualification.example.test' `
    -addext 'extendedKeyUsage=serverAuth' -keyout feed.key -out feed.crt
if ($LASTEXITCODE) { throw 'Test TLS certificate failed' }
Import-Certificate -FilePath "$work\feed.crt" -CertStoreLocation Cert:\LocalMachine\Root | Out-Null
Add-Content -LiteralPath "$env:windir\System32\drivers\etc\hosts" -Value "`r`n127.0.0.1 qualification.example.test" -Encoding ASCII
$server = Start-Process "$work\feed.exe" -WindowStyle Hidden -RedirectStandardError "$work\feed.log" -PassThru
try {
    Start-Sleep -Seconds 1
    if ($server.HasExited) { throw 'Local feed failed to start' }
    $process = Start-Process "$work\stage\app\Bridge.exe" -ArgumentList 'register',$url -WindowStyle Hidden -PassThru -RedirectStandardError "$work\registration.log"
    $null = $process.Handle
    if (!$process.WaitForExit(90000)) { throw 'Feed registration timed out' }
    Write-Host "Registration exit=$($process.ExitCode)"
    Get-Content registration.log
    $registered = $false
    $pkg = Get-AppxPackage -Name $id.name
    if ($pkg) {
        [void][Windows.Management.Deployment.PackageManager, Windows.Management.Deployment, ContentType=WindowsRuntime]
        $manager = New-Object Windows.Management.Deployment.PackageManager
        $installed = $manager.FindPackagesForUser('') | Where-Object { $_.Id.FullName -eq $pkg.PackageFullName }
        $registered = $process.ExitCode -eq 0 -and $installed.GetAppInstallerInfo().Uri.AbsoluteUri -ceq $url
    } else {
        Write-Host 'Feed installation failed. Test activation independently with the same local package.'
        Add-AppxPackage -Path "$work\probe.msix"
        $pkg = Get-AppxPackage -Name $id.name
    }
    $trace = Get-Content feed.log -Raw
    $registered = $registered -and $trace -match 'GET probe\.appinstaller' -and $trace -match 'GET probe\.msix'
    Write-Host "HTTPS registration=$registered fullName=$($pkg.PackageFullName)"
    $privateLease = "$env:LOCALAPPDATA\Packages\$($pkg.PackageFamilyName)\LocalCache\Local\ConversationAnalytics.Servicing\runner.lease"
    Start-Process explorer.exe -ArgumentList "shell:AppsFolder\$($pkg.PackageFamilyName)!$($id.application_id)"
    for ($i = 0; $i -lt 60; $i++) {
        $app = Get-Process -Name Bridge -ErrorAction SilentlyContinue | Where-Object {
            $_.Path -eq "$($pkg.InstallLocation)\app\Bridge.exe" -and $_.SessionId -eq $session -and $_.MainWindowHandle -ne [IntPtr]::Zero
        }
        if ($app -and (Test-Path $control)) { break }
        Start-Sleep -Milliseconds 500
    }
    if (!$app -or !(Test-Path $control) -or (Get-Content $control -Raw) -cne $pkg.PackageFullName) {
        throw 'Explorer activation or shared control file missing'
    }
    Copy-Item "$($pkg.InstallLocation)\app\Bridge.exe" "$work\outside.exe"
    $outside = Start-Process "$work\outside.exe" -ArgumentList outside -WindowStyle Hidden -Wait -PassThru
    $redirected = (Test-Path $privateLease) -and (Get-Content $privateLease -Raw) -ceq $pkg.PackageFullName
    $real = Test-Path "$lockDir\runner.lease"
    Write-Host "Window PID=$($app.Id) control=shared privateLease=$redirected realLease=$real outsideExit=$($outside.ExitCode)"
    if (!$registered -or !$redirected -or $real -or $outside.ExitCode -ne 1) { throw 'Runner did not reproduce all three conditions' }
    Write-Host 'PASS: registered feed, desktop window and expected lock divergence'
} finally {
    if ($app) { $null = $app.CloseMainWindow() }
    if (!$server.HasExited) { $server.Kill() }
    Get-Content feed.log
}
