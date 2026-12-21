param(
    [Parameter(Position = 0, Mandatory = $true)]
    [ValidateSet("doctor", "smoke", "test-iso", "inspect-img", "boot")]
    [string]$Action,

    [ValidateSet("loongarch64", "aarch64", "arm64", "x86_64")]
    [string]$Arch = "loongarch64",

    [string]$IsoPath = "",
    [string]$ImgPath = "",

    [ValidateSet("auto", "fat32", "split")]
    [string]$Mode = "auto",

    [ValidateSet("headless", "vnc", "interactive")]
    [string]$Display = "headless",

    [int]$RamMb = 4096,
    [int]$Timeout = 120,
    [switch]$SecureBoot,
    [switch]$NoShieldArm64,
    [ValidateSet("mkfs", "python")]
    [string]$Fat32Formatter = "mkfs",
    [string]$Distro = "Ubuntu"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Convert-ToWslPath {
    param([string]$WinPath)
    $resolved = $WinPath
    if (Test-Path -LiteralPath $WinPath) {
        $resolved = (Resolve-Path -LiteralPath $WinPath).Path
    } elseif (-not [System.IO.Path]::IsPathRooted($WinPath)) {
        $resolved = Join-Path (Get-Location).Path $WinPath
    }
    $norm = $resolved.Replace('\', '/')
    if ($norm -match '^([A-Za-z]):/(.*)$') {
        $drive = $Matches[1].ToLower()
        $rest = $Matches[2]
        return "/mnt/$drive/$rest"
    }
    return $norm
}

function Convert-ToBashArg {
    param([string]$Val)
    $escaped = $Val.Replace("'", "'""'""'")
    return "'$escaped'"
}

$RepoWin = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$RepoWsl = Convert-ToWslPath $RepoWin

function Invoke-LabWsl {
    param([string[]]$LabArgs)
    $quotedArgs = ($LabArgs | ForEach-Object { Convert-ToBashArg $_ }) -join " "
    $repoQ = Convert-ToBashArg $RepoWsl
    $bashCmd = "cd $repoQ && PYTHONPATH=src:. python3 -m tools.qemu_lab $quotedArgs"
    & wsl -d $Distro -u root -- bash -c $bashCmd
    exit $LASTEXITCODE
}

switch ($Action) {
    "doctor" {
        Invoke-LabWsl @("doctor")
    }
    "smoke" {
        Invoke-LabWsl @("smoke")
    }
    "inspect-img" {
        if (-not $ImgPath) { throw "-ImgPath is required for inspect-img" }
        $imgWsl = Convert-ToWslPath $ImgPath
        Invoke-LabWsl @("inspect-img", "--usb-img", $imgWsl)
    }
    "boot" {
        if (-not $ImgPath) { throw "-ImgPath is required for boot" }
        $imgWsl = Convert-ToWslPath $ImgPath
        $bootArgs = @(
            "boot",
            "--arch", $Arch,
            "--usb-img", $imgWsl,
            "--display", $Display,
            "--ram-mb", "$RamMb",
            "--timeout", "$Timeout"
        )
        if ($SecureBoot) { $bootArgs += "--secure-boot" }
        if ($Display -eq "headless") { $bootArgs += "--show-output" }
        Invoke-LabWsl $bootArgs
    }
    "test-iso" {
        if (-not $IsoPath) { throw "-IsoPath is required for test-iso" }
        $isoWsl = Convert-ToWslPath $IsoPath
        $baseName = [System.IO.Path]::GetFileNameWithoutExtension($IsoPath)
        $outImgWin = if ($ImgPath) { $ImgPath } else { Join-Path $RepoWin "build\qemu_lab\manual\$baseName.img" }
        $outImgWsl = Convert-ToWslPath $outImgWin
        $logWsl = Convert-ToWslPath (Join-Path $RepoWin "build\qemu_lab\manual\$baseName.log")

        $flashArgs = @(
            "flash",
            "--out", $outImgWsl,
            "--iso", $isoWsl,
            "--mode", $Mode,
            "--fat32-formatter", $Fat32Formatter
        )
        if ($NoShieldArm64) { $flashArgs += "--no-shield-arm64" }

        $bootArgs = @(
            "boot",
            "--arch", $Arch,
            "--usb-img", $outImgWsl,
            "--display", $Display,
            "--ram-mb", "$RamMb",
            "--timeout", "$Timeout",
            "--log", $logWsl
        )
        if ($SecureBoot) { $bootArgs += "--secure-boot" }
        if ($Display -eq "headless") { $bootArgs += "--show-output" }

        $flashQ = ($flashArgs | ForEach-Object { Convert-ToBashArg $_ }) -join " "
        $bootQ = ($bootArgs | ForEach-Object { Convert-ToBashArg $_ }) -join " "
        $repoQ = Convert-ToBashArg $RepoWsl
        $bashCmd = "cd $repoQ && PYTHONPATH=src:. python3 -m tools.qemu_lab $flashQ && PYTHONPATH=src:. python3 -m tools.qemu_lab $bootQ"
        & wsl -d $Distro -u root -- bash -c $bashCmd
        exit $LASTEXITCODE
    }
}
