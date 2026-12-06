# Foundry Local CPU Core

The optional Windows x64 worker uses Microsoft Foundry Local 2.5.0 with a small native patch. The Rust SDK keeps Microsoft's 2.5.0 C API table. The patch removes the telemetry uploader and the source files that derive its device ID. The build script's CMake options turn off the embedded HTTP service and Windows ML provider discovery, and a guard in the patch refuses any configuration that enables them.

The worker admits the `Phi-4-mini-instruct-generic-cpu:5` model with its verified file inventory. Core checks the model ID, CPU provider, classic text generator and GenAI configuration hash. Both preflight and generation use the native rendered token count, including template and special tokens. The input ceiling is 512. Generation stops after at most 64 new tokens, and the token allocation is the rendered input length plus 64, at most 576. Each turn rebuilds from committed history. The decoder uses two intra-op threads, one inter-op thread, sequential execution and disabled spinning.

Obtain the eight model files from `azureml://registries/azureml/models/Phi-4-mini-instruct-generic-cpu/versions/5`. For the inventory digest, sort the files by exact ASCII basename in ordinal order. Write one ASCII line per file as `basename size_in_decimal lowercase_sha256`, using one space between fields and ending each line with LF. Hash those bytes with SHA-256.

## Build the Core

Use Windows x64, PowerShell 7, Git, CMake, Visual Studio 2022 Build Tools with Desktop development with C++, and vcpkg. The upstream manifest pins its vcpkg port baseline. Use the same toolchain and vcpkg baseline when rebuilding for a release.

Obtain the Foundry Local 2.5.0 Git source at commit `b67031d25e6abce0ce1b333a3d656eca06a745b5`. The build verifies tree `86e748fb2da22b486e67d80eb92d414714122ce0` and exports the committed source without changing the input checkout. Microsoft's package metadata identifies the commit. If the Microsoft repository is unavailable, the recipe accepts a source mirror with the same commit and tree. [Release metadata](https://api.nuget.org/v3-flatcontainer/microsoft.ai.foundry.local/2.5.0/microsoft.ai.foundry.local.nuspec) · [Source mirror](https://github.com/bradcstevens/Foundry-Local/commit/b67031d25e6abce0ce1b333a3d656eca06a745b5)

From the product root, replace the example paths with your local paths.

```powershell
pwsh -File tools/nlp-worker/foundry/build-cpu-core.ps1 `
  -UpstreamGit C:/src/Foundry-Local `
  -VcpkgRoot C:/src/vcpkg `
  -WorkDirectory C:/build/foundry-cpu
```

The work directory must be new. Pass `-CMake` if CMake is outside PATH. The script downloads the official ONNX Runtime 1.32.0 and Foundry GenAI 0.20.0 NuGet packages and verifies their whole-package SHA-256 before using the headers, import libraries and DLLs. You can pass existing packages with `-OrtPackage` and `-GenAiPackage`. Model files are supplied separately and this build does not download them.

## Use the output

The build places four DLLs in `closure/` and writes their SHA-256, the source commit and tree, and the patch hash to `build-receipt.json`. Use the receipt to bind those exact artifacts to packaging. Keep one admitted `onnxruntime.dll` image when packaging multiple consumers. Use the regenerated Core hash for each release build. Compiler, linker and build directory may affect the Core bytes.

The optional Engine needs the four DLLs in `closure/` and five app-local Microsoft VC runtime DLLs. Take the five files from `VC/Redist/MSVC/14.44.35112/x64/Microsoft.VC143.CRT/` under the Visual Studio 2022 Build Tools installation. The files have version `14.44.35211.0`.

- `vcruntime140.dll`
- `vcruntime140_1.dll`
- `msvcp140.dll`
- `msvcp140_1.dll`
- `msvcp140_atomic_wait.dll`

Place all nine DLLs beside the worker in the optional Engine package only. The packager checks the expected SHA-256 for each VC runtime and ONNX Runtime DLL. [Packager digest constants](../../optional_engine_packaging.py)

Prepare the worker from immutable Git sources using the [worker build instructions](../../../native/nlp-worker/README.md). From the prepared directory, point the SDK build at the source-built closure and leave `FOUNDRY_LOCAL_RUNTIME_VERSION` unset. The worker requires the static CRT before startup and loads its verified inference DLLs through the installed owner.

```powershell
$env:FOUNDRY_LOCAL_NATIVE_BIN_DIR = 'C:/build/foundry-cpu/closure'
$env:RUSTFLAGS = '-C target-feature=+crt-static'
cargo build --release --locked --offline --features foundry-cpu
```

A loader must verify the packaged hashes before loading the DLLs, then resolve `DipsyFoundryCpuPolicyVersion` from the exact Core handle. Its Windows system ABI takes no arguments and returns a 32-bit unsigned integer. The expected value is `1`. The stock Core lacks this export. The marker supplements the package hashes and Microsoft's API version negotiation.

Include the notices collected under `notices/` alongside the distribution. The upstream SDK license is reproduced in [MICROSOFT-LICENSE.txt](MICROSOFT-LICENSE.txt). The recipe also collects each runtime package's notices and the vcpkg port notices. The model's delivery and notices are separate.
