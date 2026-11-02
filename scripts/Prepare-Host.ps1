param(
    [string]$Root = (Split-Path -Parent $PSScriptRoot),
    [switch]$Elevated,
    [string]$OperationId
)

$script:HostPreparationSourceRoot = Split-Path -Parent $PSScriptRoot

function Initialize-HostPreparationNative {
    if ('PortableHostPreparationNative' -as [type]) { return }
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Text;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Threading;
using Microsoft.Win32.SafeHandles;
public sealed class HostPreparationMachineLease : IDisposable {
    readonly Mutex mutex;
    public HostPreparationMachineLease(Mutex value) { mutex=value; }
    public void Dispose() { try { mutex.ReleaseMutex(); } finally { mutex.Dispose(); } }
}
public sealed class HostPreparationActiveLease : IDisposable {
    public readonly FileStream Stream;
    public readonly bool Created;
    public HostPreparationActiveLease(FileStream stream, bool created) { Stream=stream; Created=created; }
    public string Read() {
        Stream.Position=0;
        using(StreamReader reader=new StreamReader(Stream,new UTF8Encoding(false,true),true,1024,true)) { return reader.ReadToEnd(); }
    }
    public void Write(string value) {
        byte[] bytes=new UTF8Encoding(false,true).GetBytes(value);
        if(bytes.Length>8192) throw new IOException("Invalid active operation");
        Stream.Position=0;Stream.SetLength(0);Stream.Write(bytes,0,bytes.Length);Stream.Flush(true);
    }
    public void Dispose() { Stream.Dispose(); }
}
public static class PortableHostPreparationNative {
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
    struct VersionInfo { public int Size, Major, Minor, Build, Platform; [MarshalAs(UnmanagedType.ByValTStr, SizeConst=128)] public string Text; public ushort SPmajor, SPminor, Suite; public byte ProductType, Reserved; }
    [StructLayout(LayoutKind.Sequential)]
    struct FileInfo { public uint Attributes; public System.Runtime.InteropServices.ComTypes.FILETIME Creation, Access, Write; public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow; }
    [StructLayout(LayoutKind.Sequential)]
    struct BootInfo { public Guid Identifier; public int FirmwareType; public ulong Flags; }
    [DllImport("ntdll.dll", CharSet=CharSet.Unicode)] static extern int RtlGetVersion(ref VersionInfo info);
    [DllImport("ntdll.dll")] static extern int NtQuerySystemInformation(int kind, ref BootInfo info, uint size, out uint written);
    [DllImport("kernel32.dll")] static extern bool IsWow64Process2(IntPtr process, out ushort machine, out ushort native);
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
    [DllImport("WinHvPlatform.dll")] static extern int WHvGetCapability(int code, out int present, uint size, out uint written);
    [DllImport("kernel32.dll")] static extern bool IsProcessorFeaturePresent(uint feature);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern uint GetWindowsDirectory(StringBuilder path, uint size);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern bool CreateDirectory(string path, IntPtr security);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern SafeFileHandle CreateFile(string path, uint access, uint share, IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool GetFileInformationByHandle(SafeFileHandle handle, out FileInfo info);
    public static bool Supported() {
        VersionInfo version = new VersionInfo(); version.Size = Marshal.SizeOf(version);
        ushort machine, native;
        // Windows 10 2004; keep in sync with portable_app.MIN_WINDOWS_BUILD.
        return IntPtr.Size == 8 && RtlGetVersion(ref version) == 0 && version.Major == 10 && version.Build >= 19041 && version.ProductType == 1 && IsWow64Process2(GetCurrentProcess(), out machine, out native) && native == 0x8664;
    }
    public static bool Whpx() {
        try { int present; uint written; return WHvGetCapability(0, out present, 4, out written) == 0 && present != 0; }
        catch (DllNotFoundException) { return false; } catch (EntryPointNotFoundException) { return false; }
    }
    public static bool FirmwareVirtualization() { return IsProcessorFeaturePresent(21); }
    public static HostPreparationMachineLease LockMachine() {
        MutexSecurity security=new MutexSecurity();
        security.SetAccessRuleProtection(true,false);
        foreach(WellKnownSidType sid in new[] {WellKnownSidType.BuiltinAdministratorsSid,WellKnownSidType.LocalSystemSid})
            security.AddAccessRule(new MutexAccessRule(new SecurityIdentifier(sid,null),MutexRights.FullControl,AccessControlType.Allow));
        bool created;
        Mutex mutex=new Mutex(false,@"Global\PocketWindows.HostPreparation.v2",out created,security);
        try {
            try { if(!mutex.WaitOne(0)) { mutex.Dispose();return null; } }
            catch(AbandonedMutexException) { }
            return new HostPreparationMachineLease(mutex);
        } catch { mutex.Dispose();throw; }
    }
    public static string BootId() {
        try {
            BootInfo info=new BootInfo();uint written;
            // SystemBootEnvironmentInformation contains the kernel boot GUID, not a wall-clock estimate.
            if(NtQuerySystemInformation(90,ref info,(uint)Marshal.SizeOf(info),out written)!=0 || written<16 || info.Identifier==Guid.Empty) return null;
            return info.Identifier.ToString("N");
        } catch(EntryPointNotFoundException) { return null; }
    }
    public static string WindowsDirectory() {
        StringBuilder path = new StringBuilder(32768);
        uint size = GetWindowsDirectory(path, (uint)path.Capacity);
        if (size == 0 || size >= path.Capacity) throw new IOException("System directory unavailable");
        return path.ToString();
    }
    public static SafeFileHandle PinDirectory(string path) {
        // Directory data access is required for the no-delete share to prevent ancestor replacement.
        SafeFileHandle handle = CreateFile(path, 0x81, 3, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero);
        FileInfo info;
        if (handle.IsInvalid || !GetFileInformationByHandle(handle, out info) || (info.Attributes & 0x400) != 0 || (info.Attributes & 0x10) == 0) {
            handle.Dispose(); throw new IOException("Unsafe directory");
        }
        return handle;
    }
    public static void NewDirectory(string path) {
        if (!CreateDirectory(path, IntPtr.Zero)) throw new IOException("Operation directory already exists or is unavailable");
    }
    public static string ReadPlainFile(string path) {
        SafeFileHandle handle = CreateFile(path, 0x80000000, 0, IntPtr.Zero, 3, 0x00200000, IntPtr.Zero);
        FileInfo info;
        if (handle.IsInvalid || !GetFileInformationByHandle(handle, out info) || (info.Attributes & 0x410) != 0 || info.Links != 1 || info.SizeHigh != 0 || info.SizeLow > 8192) {
            handle.Dispose(); throw new IOException("Invalid operation result");
        }
        using (FileStream stream = new FileStream(handle, FileAccess.Read))
        using (StreamReader reader = new StreamReader(stream, new UTF8Encoding(false, true), true)) { return reader.ReadToEnd(); }
    }
    public static HostPreparationActiveLease OpenActiveOperation(string path) {
        SafeFileHandle handle=CreateFile(path,0xC0000000,0,IntPtr.Zero,4,0x00200000,IntPtr.Zero);
        int error=Marshal.GetLastWin32Error();
        if(handle.IsInvalid) { handle.Dispose();throw new System.ComponentModel.Win32Exception(error); }
        FileInfo info;
        if(!GetFileInformationByHandle(handle,out info) || (info.Attributes&0x410)!=0 || info.Links!=1 || info.SizeHigh!=0 || info.SizeLow>8192) {
            handle.Dispose();throw new IOException("Unsafe active operation file");
        }
        return new HostPreparationActiveLease(new FileStream(handle,FileAccess.ReadWrite),error!=183);
    }
}
'@
}

function New-HostPreparationDiagnostics($Facts, $Feature, [string]$BootSetting='Unknown', [string]$Stage='check', [string]$ErrorCode) {
    $firmware = $null
    if ($Facts -and $Facts.firmware_enabled -is [bool]) { $firmware = $Facts.firmware_enabled }
    $state = 'Unknown'
    if ($Feature -and $Feature.state -in @('Enabled','Disabled','EnablePending','DisablePending','DisabledWithPayloadRemoved','PartiallyInstalled','Unknown','Absent')) { $state = $Feature.state }
    if ($BootSetting -notin @('Auto','Off','Unknown')) { $BootSetting = 'Unknown' }
    $boot = Get-HostPreparationBootId
    if ($boot -isnot [string] -or $boot -cnotmatch '^[0-9a-f]{32}$') { $boot = $null }
    $errorValue=$null
    if ($ErrorCode -cmatch '^[0-9A-Fa-f]{8}$') { $errorValue=$ErrorCode.ToUpperInvariant() }
    return [ordered]@{feature_state=$state;hypervisor_launch=$BootSetting;firmware_enabled=$firmware;whpx=[bool]($Facts -and $Facts.whpx);boot_id=$boot;error_code=$errorValue;stage=$Stage}
}

function New-HostPreparationResult([string]$Code, $Diagnostics) {
    $messages = @{
        ready = 'This PC is ready to run the virtual machines.'
        restart_required = 'The virtualization component is enabled. Restart Windows when convenient, then check this PC again.'
        uac_cancelled = 'Administrator approval was cancelled. The PC preparation was not started.'
        outcome_unknown = 'Preparation is still pending or its outcome is unknown. Check again later. If this persists, restart this PC when convenient, then retry preparation. Windows will not restart automatically.'
        unsupported_host = 'Windows 10 version 2004 or later, or Windows 11, on an x64 processor and Windows PowerShell 5.1 are required.'
        unsafe_path = 'The portable directory or operation files are unavailable or contain unsupported links.'
        dism_failed = 'Windows could not enable Hypervisor Platform. Check Windows component servicing and try again.'
        feature_unavailable = 'Hypervisor Platform is still unavailable. Check virtualization support and restart Windows if required.'
        invalid_result = 'The preparation result is missing or invalid. Check this PC again before continuing.'
        error = 'PC preparation could not be completed. Check permissions and retry diagnostics.'
        feature_query_failed = 'Windows did not provide the Hypervisor Platform feature state.'
        feature_missing = 'This Windows installation does not contain the Hypervisor Platform feature.'
        source_missing = 'Windows could not find the source files for the virtualization component.'
        download_failed = 'Windows could not download the virtualization component files.'
        access_denied = 'Windows denied access to component servicing. Check administrator permissions and policy.'
        hypervisor_disabled = 'The Windows boot configuration explicitly disables the hypervisor. No boot settings were changed.'
        virtualization_unavailable = 'Windows does not expose hardware virtualization. Check firmware or the outer virtual machine configuration.'
        hypervisor_unavailable = 'The component is enabled, but the Windows hypervisor is unavailable. No installation was repeated.'
        servicing_busy = 'Another Windows component servicing operation is running. Wait for it to finish.'
        feature_pending = 'Windows is still completing an existing component change. No installation was started.'
    }
    if (-not $messages.ContainsKey($Code)) { $Code = 'error' }
    if (-not $Diagnostics) { $Diagnostics = New-HostPreparationDiagnostics }
    return [ordered]@{schema=2;ok=($Code -in @('ready','restart_required'));code=$Code;message=$messages[$Code];restart_required=($Code -eq 'restart_required');diagnostics=$Diagnostics}
}

function Get-HostPreparationFacts {
    Initialize-HostPreparationNative
    return @{supported=($PSVersionTable.PSVersion.Major -eq 5 -and [PortableHostPreparationNative]::Supported());whpx=[PortableHostPreparationNative]::Whpx();firmware_enabled=[PortableHostPreparationNative]::FirmwareVirtualization()}
}

function Get-HostPreparationErrorCode($Exception) {
    $value = $null
    while ($Exception) {
        if ($Exception -is [ComponentModel.Win32Exception]) { $value = $Exception.NativeErrorCode;break }
        if ($Exception.HResult) { $value = $Exception.HResult }
        $Exception = $Exception.InnerException
    }
    if ($null -eq $value) { return $null }
    return '{0:X8}' -f ([uint32]([int64]$value -band 4294967295L))
}

function Get-HostPreparationFeature {
    try {
        $feature = Get-WindowsOptionalFeature -Online -FeatureName 'HypervisorPlatform' -ErrorAction Stop
        return @{state=[string]$feature.State;error_code=$null}
    } catch {
        $code = Get-HostPreparationErrorCode $_.Exception
        return @{state=$(if($code -eq '800F080C'){'Absent'}else{'Unknown'});error_code=$code}
    }
}

function Get-HostPreparationBootSetting {
    $process = $null
    try {
        Initialize-HostPreparationNative
        $info = [Diagnostics.ProcessStartInfo]::new((Join-Path ([PortableHostPreparationNative]::WindowsDirectory()) 'System32/bcdedit.exe'),'/enum {current}')
        $info.UseShellExecute=$false;$info.CreateNoWindow=$true;$info.RedirectStandardOutput=$true;$info.RedirectStandardError=$true
        $process=[Diagnostics.Process]::Start($info)
        $output=$process.StandardOutput.ReadToEndAsync();$errors=$process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit(10000)) { $process.Kill();return 'Unknown' }
        if ($process.ExitCode -ne 0) { return 'Unknown' }
        if ($output.Result -match '(?im)^\s*hypervisorlaunchtype\s+(Off|Auto)\s*$') {
            if ($Matches[1] -ieq 'Off') { return 'Off' };return 'Auto'
        }
    } catch { }
    finally { if($process){$process.Dispose()} }
    return 'Unknown'
}

function Enter-HostPreparationMachineLock {
    Initialize-HostPreparationNative
    return [PortableHostPreparationNative]::LockMachine()
}

function Test-HostPreparationServicingBusy {
    $processes=[Diagnostics.Process]::GetProcessesByName('dism')
    try { return $processes.Length -gt 0 }
    finally { foreach($process in $processes){$process.Dispose()} }
}

function Get-HostPreparationFailureCode([string]$ErrorCode, [string]$Default='dism_failed') {
    switch ($ErrorCode) {
        {$_ -in @('00000005','80070005')} { return 'access_denied' }
        '800F080C' { return 'feature_missing' }
        '800F081F' { return 'source_missing' }
        '800F0906' { return 'download_failed' }
        default { return $Default }
    }
}

function Get-HostPreparationUnavailableCode($Facts, $Feature, [string]$BootSetting) {
    if ($Feature.state -eq 'EnablePending') { return 'restart_required' }
    if ($Feature.state -in @('DisablePending','PartiallyInstalled')) { return 'feature_pending' }
    if ($BootSetting -eq 'Off') { return 'hypervisor_disabled' }
    if ($Feature.state -eq 'Absent') { return 'feature_missing' }
    if ($Feature.state -eq 'Unknown') { return Get-HostPreparationFailureCode $Feature.error_code 'feature_query_failed' }
    if ($Feature.state -eq 'Enabled') {
        if ($Facts.firmware_enabled -is [bool] -and -not $Facts.firmware_enabled) { return 'virtualization_unavailable' }
        return 'hypervisor_unavailable'
    }
    return 'feature_unavailable'
}

function Get-HostPreparationBootId {
    try { Initialize-HostPreparationNative; return [PortableHostPreparationNative]::BootId() }
    catch { return $null }
}

function Test-HostPreparationAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    try { return ([Security.Principal.WindowsPrincipal]::new($identity)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) }
    finally { $identity.Dispose() }
}

function Open-HostPreparationPath([string]$Root, [string]$OperationId, [switch]$Create, [switch]$StateOnly) {
    Initialize-HostPreparationNative
    $handles = [Collections.Generic.List[IDisposable]]::new()
    try {
        if (-not [IO.Path]::IsPathRooted($Root) -or $Root.StartsWith('\\') -or @($Root.Split([char[]]'\/') | Where-Object {$_ -eq '..'}).Count) { throw 'Unsafe root' }
        $full = [IO.Path]::GetFullPath($Root).TrimEnd('\')
        $expected = [IO.Path]::GetFullPath($script:HostPreparationSourceRoot).TrimEnd('\')
        if (-not $full.Equals($expected,[StringComparison]::OrdinalIgnoreCase) -or (-not $StateOnly -and $OperationId -cnotmatch '^[0-9a-f]{32}$')) { throw 'Unexpected operation' }
        $ancestors = [Collections.Generic.List[string]]::new()
        $current = $full
        while ($current) { $ancestors.Insert(0,$current);$current=[IO.Path]::GetDirectoryName($current) }
        foreach ($path in $ancestors) { $handles.Add([PortableHostPreparationNative]::PinDirectory($path)) }
        $state = Join-Path $full 'state'
        if ($Create -and -not [IO.Directory]::Exists($state)) { [PortableHostPreparationNative]::NewDirectory($state) }
        $handles.Add([PortableHostPreparationNative]::PinDirectory($state))
        if ($StateOnly) { return @{root=$full;state=$state;handles=$handles} }
        $operation = Join-Path $state ('host-prepare-'+$OperationId)
        if ($Create) { [PortableHostPreparationNative]::NewDirectory($operation) }
        $handles.Add([PortableHostPreparationNative]::PinDirectory($operation))
        return @{root=$full;operation=$operation;handles=$handles}
    } catch {
        foreach ($handle in $handles) { $handle.Dispose() }
        throw
    }
}

function Close-HostPreparationPath($Context) {
    if ($Context) { foreach ($handle in $Context.handles) { $handle.Dispose() } }
}

function Write-HostPreparationFile([string]$Path, $Value) {
    $bytes = [Text.UTF8Encoding]::new($false).GetBytes(($Value | ConvertTo-Json -Depth 5 -Compress))
    $file = [IO.File]::Open($Path,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try { $file.Write($bytes,0,$bytes.Length);$file.Flush($true) } finally { $file.Dispose() }
}

function Test-HostPreparationFields($Value, [string[]]$Fields) {
    if ($null -eq $Value -or $Value -isnot [pscustomobject]) { return $false }
    $names = @($Value.PSObject.Properties.Name)
    return $names.Count -eq $Fields.Count -and @($names | Where-Object {$_ -cnotin $Fields}).Count -eq 0
}

function Read-HostPreparationResult($Context, [string]$OperationId) {
    try {
        $envelope = [PortableHostPreparationNative]::ReadPlainFile((Join-Path $Context.operation 'result.json')) | ConvertFrom-Json
        if (-not (Test-HostPreparationFields $envelope @('operation_id','result')) -or $envelope.operation_id -cne $OperationId) { throw 'Invalid envelope' }
        $result = $envelope.result
        $fields=@('schema','ok','code','message','restart_required')
        if ($result.schema -eq 2) { $fields += 'diagnostics' }
        if (-not (Test-HostPreparationFields $result $fields) -or $result.schema -isnot [int] -or $result.schema -notin @(1,2) -or $result.ok -isnot [bool] -or $result.restart_required -isnot [bool]) { throw 'Invalid result' }
        $diagnostics=$null
        if ($result.schema -eq 2) {
            $diagnostics=$result.diagnostics
            if (-not (Test-HostPreparationFields $diagnostics @('feature_state','hypervisor_launch','firmware_enabled','whpx','boot_id','error_code','stage')) -or $diagnostics.feature_state -cnotin @('Enabled','Disabled','EnablePending','DisablePending','DisabledWithPayloadRemoved','PartiallyInstalled','Unknown','Absent') -or $diagnostics.hypervisor_launch -cnotin @('Auto','Off','Unknown') -or ($null -ne $diagnostics.firmware_enabled -and $diagnostics.firmware_enabled -isnot [bool]) -or $diagnostics.whpx -isnot [bool] -or ($null -ne $diagnostics.boot_id -and ($diagnostics.boot_id -isnot [string] -or $diagnostics.boot_id -cnotmatch '^[0-9a-f]{32}$')) -or ($null -ne $diagnostics.error_code -and ($diagnostics.error_code -isnot [string] -or $diagnostics.error_code -cnotmatch '^[0-9A-Fa-f]{8}$')) -or $diagnostics.stage -cnotin @('check','enable','complete')) { throw 'Invalid diagnostics' }
        }
        $expected = New-HostPreparationResult $result.code $diagnostics
        if ($result.code -cne $expected.code -or $result.ok -ne $expected.ok -or $result.restart_required -ne $expected.restart_required -or $result.message -cne $expected.message) { throw 'Unexpected result' }
        return $expected
    } catch { return New-HostPreparationResult 'invalid_result' }
}

function Invoke-HostPreparationDism {
    Initialize-HostPreparationNative
    $dism = Join-Path ([PortableHostPreparationNative]::WindowsDirectory()) 'System32/dism.exe'
    $process = Start-Process -FilePath $dism -ArgumentList @('/Online','/Enable-Feature','/FeatureName:HypervisorPlatform','/All','/NoRestart') -WindowStyle Hidden -PassThru
    try {
        # The elevated helper owns the machine lock until servicing actually ends, even after the panel times out.
        $process.WaitForExit()
        return $process.ExitCode
    } finally { $process.Dispose() }
}

function Invoke-HostPreparationElevated([string]$Root, [string]$OperationId) {
    $context = $null
    $machine = $null
    $feature=@{state='Unknown';error_code=$null};$bootSetting='Unknown';$stage='check'
    try {
        $context = Open-HostPreparationPath -Root $Root -OperationId $OperationId
        $request = [PortableHostPreparationNative]::ReadPlainFile((Join-Path $context.operation 'request.json')) | ConvertFrom-Json
        if (-not (Test-HostPreparationFields $request @('schema','operation_id')) -or $request.schema -isnot [int] -or $request.schema -ne 1 -or $request.operation_id -cne $OperationId) { throw 'Invalid request' }
        if (-not (Test-HostPreparationAdministrator)) {
            $result=New-HostPreparationResult 'access_denied' (New-HostPreparationDiagnostics $null $feature $bootSetting $stage '00000005')
            Write-HostPreparationFile (Join-Path $context.operation 'result.json') @{operation_id=$OperationId;result=$result}
            return $result
        }
        $facts = Get-HostPreparationFacts
        if (-not $facts.supported) { $result = New-HostPreparationResult 'unsupported_host' }
        elseif ($facts.whpx) { $result = New-HostPreparationResult 'ready' (New-HostPreparationDiagnostics $facts $feature $bootSetting 'complete') }
        else {
            try {
                $machine = Enter-HostPreparationMachineLock
                $errorCode=$null
                if ($null -eq $machine -or (Test-HostPreparationServicingBusy)) { $code='servicing_busy' }
                else {
                    $feature = Get-HostPreparationFeature
                    $bootSetting = Get-HostPreparationBootSetting
                    $code = Get-HostPreparationUnavailableCode $facts $feature $bootSetting
                    $errorCode=$feature.error_code
                    if ($feature.state -in @('Disabled','DisabledWithPayloadRemoved') -and $bootSetting -ne 'Off') {
                        $stage='enable'
                        $exitCode = Invoke-HostPreparationDism
                        if ($null -eq $exitCode) { $code='outcome_unknown' }
                        elseif ($exitCode -eq 3010) { $code='restart_required' }
                        elseif ($exitCode -ne 0) {
                            $errorCode='{0:X8}' -f ([uint32]([int64]$exitCode -band 4294967295L))
                            $code=Get-HostPreparationFailureCode $errorCode
                        } else {
                            $stage='complete';$facts=Get-HostPreparationFacts;$feature=Get-HostPreparationFeature
                            $errorCode=$feature.error_code
                            if ($facts.whpx) { $code='ready' }
                            else { $code=Get-HostPreparationUnavailableCode $facts $feature $bootSetting }
                        }
                    }
                }
                $result=New-HostPreparationResult $code (New-HostPreparationDiagnostics $facts $feature $bootSetting $stage $errorCode)
            } catch {
                $errorCode=Get-HostPreparationErrorCode $_.Exception
                $result=New-HostPreparationResult (Get-HostPreparationFailureCode $errorCode 'error') (New-HostPreparationDiagnostics $facts $feature $bootSetting $stage $errorCode)
            }
        }
        Write-HostPreparationFile (Join-Path $context.operation 'result.json') @{operation_id=$OperationId;result=$result}
        return $result
    } catch { return New-HostPreparationResult 'unsafe_path' }
    finally { if($machine){$machine.Dispose()};Close-HostPreparationPath $context }
}

function Start-ElevatedHostPreparation([string]$Root, [string]$OperationId) {
    Initialize-HostPreparationNative
    $powershell = Join-Path ([PortableHostPreparationNative]::WindowsDirectory()) 'System32/WindowsPowerShell/v1.0/powershell.exe'
    $source = Join-Path $Root 'scripts/Prepare-Host.ps1'
    if ($Root.Contains('"')) { throw 'Invalid root' }
    $arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "'+$source+'" -Root "'+$Root+'" -Elevated -OperationId '+$OperationId
    # The parent remains alive to persist even a late UAC cancellation; the WPF bridge has its own non-destructive timeout.
    return Start-Process -FilePath $powershell -ArgumentList $arguments -Verb RunAs -WindowStyle Hidden -PassThru
}

function Wait-HostPreparationProcess($Process) { return $Process.WaitForExit(150000) }

function Get-HostPreparationNativeError($Exception) {
    while ($Exception) {
        if ($Exception -is [ComponentModel.Win32Exception]) { return $Exception.NativeErrorCode }
        $Exception = $Exception.InnerException
    }
    return 0
}

function Invoke-HostPreparation([string]$Root) {
    $context = $null
    $stateContext = $null
    $active = $null
    try {
        $facts = Get-HostPreparationFacts
        if (-not $facts.supported) { return New-HostPreparationResult 'unsupported_host' }
        if ($facts.whpx) { return New-HostPreparationResult 'ready' (New-HostPreparationDiagnostics $facts $null 'Unknown' 'complete') }
        $bootId = Get-HostPreparationBootId
        if ($bootId -isnot [string] -or $bootId -cnotmatch '^[a-f0-9]{32}$') { $bootId = $null }
        try {
            $stateContext = Open-HostPreparationPath -Root $Root -StateOnly -Create
            try { $active = [PortableHostPreparationNative]::OpenActiveOperation((Join-Path $stateContext.state 'host-prepare-active.json')) }
            catch {
                if ((Get-HostPreparationNativeError $_.Exception) -in @(32,33)) { return New-HostPreparationResult 'outcome_unknown' }
                return New-HostPreparationResult 'unsafe_path'
            }
            if (-not $active.Created) {
                $previous = $active.Read() | ConvertFrom-Json
                $fields = @('schema','kind','operation_id')
                if ($previous.PSObject.Properties.Name -ccontains 'boot_id') { $fields += 'boot_id' }
                if (-not (Test-HostPreparationFields $previous $fields) -or $previous.schema -isnot [int] -or $previous.schema -ne 1 -or $previous.kind -cne 'host-preparation' -or $previous.operation_id -cnotmatch '^[0-9a-f]{32}$' -or ($null -ne $previous.boot_id -and ($previous.boot_id -isnot [string] -or $previous.boot_id -cnotmatch '^[a-f0-9]{32}$'))) { throw 'Invalid active operation' }
                $newBoot = $bootId -and $previous.boot_id -and $bootId -cne $previous.boot_id
                if (-not $newBoot) {
                    $context = Open-HostPreparationPath -Root $Root -OperationId $previous.operation_id
                    if (-not [IO.File]::Exists((Join-Path $context.operation 'result.json'))) { return New-HostPreparationResult 'outcome_unknown' }
                    $priorResult = Read-HostPreparationResult $context $previous.operation_id
                    if ($priorResult.code -in @('outcome_unknown','restart_required','invalid_result','feature_pending')) { return $priorResult }
                    Close-HostPreparationPath $context
                    $context = $null
                }
            }
            $operationId = [Guid]::NewGuid().ToString('N')
            $context = Open-HostPreparationPath -Root $Root -OperationId $operationId -Create
            Write-HostPreparationFile (Join-Path $context.operation 'request.json') @{schema=1;operation_id=$operationId}
            # The exclusively opened pointer survives panel/process restarts; a torn write blocks a new launch.
            $active.Write((@{schema=1;kind='host-preparation';operation_id=$operationId;boot_id=$bootId} | ConvertTo-Json -Compress))
        } catch { return New-HostPreparationResult 'unsafe_path' }
        try { $process = Start-ElevatedHostPreparation -Root $context.root -OperationId $operationId }
        catch {
            if ((Get-HostPreparationNativeError $_.Exception) -eq 1223) {
                $cancelled = New-HostPreparationResult 'uac_cancelled'
                Write-HostPreparationFile (Join-Path $context.operation 'result.json') @{operation_id=$operationId;result=$cancelled}
                return $cancelled
            }
            return New-HostPreparationResult 'outcome_unknown'
        }
        if ($null -eq $process -or -not (Wait-HostPreparationProcess $process)) { return New-HostPreparationResult 'outcome_unknown' }
        return Read-HostPreparationResult $context $operationId
    } catch { return New-HostPreparationResult 'error' }
    finally {
        Close-HostPreparationPath $context
        if ($active) { $active.Dispose() }
        Close-HostPreparationPath $stateContext
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    $ErrorActionPreference = 'Stop'
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    if ($Elevated) { $result = Invoke-HostPreparationElevated -Root $Root -OperationId $OperationId }
    else { $result = Invoke-HostPreparation -Root $Root }
    $result | ConvertTo-Json -Compress
    if ($result.ok) { exit 0 } else { exit 1 }
}
