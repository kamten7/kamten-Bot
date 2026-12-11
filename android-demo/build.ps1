param(
    [string]$Sdk = (Join-Path $env:USERPROFILE 'AppData/Local/Android/Sdk'),
    [string]$Platform = 'android-36',
    [string]$Tools = '36.0.0'
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$out = Join-Path $root 'build'
$classes = Join-Path $out 'classes'
$dex = Join-Path $out 'dex'
$toolsDir = Join-Path $Sdk "build-tools/$Tools"
$platformJar = Join-Path $Sdk "platforms/$Platform/android.jar"
$raw = Join-Path $out 'unsigned.apk'
$aligned = Join-Path $out 'aligned.apk'
$apk = Join-Path $out 'kamten-focus-demo.apk'
$key = Join-Path $out 'demo-debug.keystore'
foreach ($folder in @($out, $classes, $dex)) {
    New-Item -Force -ItemType Directory -Path $folder | Out-Null
}

# 执行本地编译工具，并在失败时终止后续打包。
function Invoke-BuildTool([string]$Tool, [string[]]$Arguments) {
    & $Tool @Arguments
    if ($LASTEXITCODE -ne 0) { throw "编译工具执行失败 $Tool" }
}

Invoke-BuildTool 'javac' @('-encoding','UTF-8','-source','8','-target','8','-classpath',$platformJar,'-d',$classes,(Join-Path $root 'MainActivity.java'))
$bytecode = @(Get-ChildItem -LiteralPath $classes -Filter '*.class' -File -Recurse | ForEach-Object FullName)
Invoke-BuildTool (Join-Path $toolsDir 'd8.bat') (@('--min-api','26','--lib',$platformJar,'--output',$dex) + $bytecode)
Invoke-BuildTool (Join-Path $toolsDir 'aapt2.exe') @('link','-I',$platformJar,'--manifest',(Join-Path $root 'AndroidManifest.xml'),'-o',$raw)
Invoke-BuildTool 'jar' @('uf',$raw,'-C',$dex,'classes.dex')
Invoke-BuildTool (Join-Path $toolsDir 'zipalign.exe') @('-f','4',$raw,$aligned)
if (-not (Test-Path -LiteralPath $key)) {
    Invoke-BuildTool 'keytool' @('-genkeypair','-keystore',$key,'-storepass','android','-keypass','android','-alias','focus-demo','-keyalg','RSA','-keysize','2048','-validity','3650','-dname','CN=Kamten Local Demo')
}
Invoke-BuildTool (Join-Path $toolsDir 'apksigner.bat') @('sign','--ks',$key,'--ks-pass','pass:android','--out',$apk,$aligned)
Write-Output $apk
