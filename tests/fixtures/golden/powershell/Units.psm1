function Format-Size {
    param([long] $Bytes)
    return "{0:N1} GB" -f ($Bytes / 1GB)
}

Export-ModuleMember -Function Format-Size
