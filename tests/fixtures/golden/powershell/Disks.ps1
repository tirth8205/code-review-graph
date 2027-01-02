Import-Module ./Units.psm1

class Disk {
    [string] $Name
    [long] $Bytes

    [string] Label() {
        return "$($this.Name): $(Format-Size $this.Bytes)"
    }
}

function Get-LargeDisk {
    param([Disk[]] $Disks, [long] $Limit = 1GB)
    $Disks | Where-Object { $_.Bytes -gt $Limit }
}

function Show-LargeDisk {
    param([Disk[]] $Disks)
    Get-LargeDisk -Disks $Disks | ForEach-Object { Write-Output $_.Label() }
}
