# Read-only USB / PnP enumeration helper used by tools/usb_diagnose.py.
# It only READS information from Windows. It never installs, replaces or
# updates any driver, and it never changes device state.
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$keys = @(
    'DEVPKEY_Device_Service',
    'DEVPKEY_Device_ContainerId',
    'DEVPKEY_Device_HardwareIds',
    'DEVPKEY_Device_CompatibleIds',
    'DEVPKEY_Device_DriverVersion',
    'DEVPKEY_Device_DriverProvider',
    'DEVPKEY_Device_DriverInfPath',
    'DEVPKEY_Device_Manufacturer',
    'DEVPKEY_Device_ProblemCode',
    'DEVPKEY_Device_BusReportedDeviceDesc',
    'DEVPKEY_Device_Parent',
    'DEVPKEY_Device_Address',
    'DEVPKEY_Device_LocationInfo'
)

$present = @(Get-PnpDevice -PresentOnly)

# Candidates: anything on the USB or HID-over-USB bus, plus audio/media
# endpoints (resolved to their container later, in Python).
$wanted = $present | Where-Object {
    $_.InstanceId -like 'USB\*' -or
    $_.InstanceId -like 'HID\VID_*' -or
    $_.Class -in @('AudioEndpoint', 'MEDIA', 'Camera', 'Image', 'Ports', 'Modem')
}

$result = foreach ($d in $wanted) {
    $props = @{}
    foreach ($p in (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName $keys)) {
        if ($null -ne $p.Data) { $props[$p.KeyName] = $p.Data }
    }
    [pscustomobject]@{
        InstanceId     = $d.InstanceId
        FriendlyName   = $d.FriendlyName
        Class          = $d.Class
        Status         = $d.Status
        Present        = $d.Present
        Manufacturer   = $props['DEVPKEY_Device_Manufacturer']
        BusDescription = $props['DEVPKEY_Device_BusReportedDeviceDesc']
        Service        = $props['DEVPKEY_Device_Service']
        ContainerId    = if ($props['DEVPKEY_Device_ContainerId']) { "$($props['DEVPKEY_Device_ContainerId'])" } else { $null }
        HardwareIds    = @($props['DEVPKEY_Device_HardwareIds'])
        CompatibleIds  = @($props['DEVPKEY_Device_CompatibleIds'])
        DriverVersion  = $props['DEVPKEY_Device_DriverVersion']
        DriverProvider = $props['DEVPKEY_Device_DriverProvider']
        DriverInf      = $props['DEVPKEY_Device_DriverInfPath']
        ProblemCode    = $props['DEVPKEY_Device_ProblemCode']
        ProblemName    = "$($d.Problem)"
        Parent         = $props['DEVPKEY_Device_Parent']
        PortAddress    = $props['DEVPKEY_Device_Address']
        Location       = $props['DEVPKEY_Device_LocationInfo']
    }
}

ConvertTo-Json -InputObject @($result) -Depth 4 -Compress
