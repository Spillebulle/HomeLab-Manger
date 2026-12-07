# Adapters

Each device is read by an adapter, picked in the add-device dialog. Writes go over
whichever surface the firmware actually supports, which is not always SNMP.

## Switches

D-Link DGS-3120, HPE OfficeConnect 1820 and anything generic enough to answer
IF-MIB. PoE and VLANs on the DGS-3120 are driven over SSH, and the 1820 is driven
through its web interface, because neither exposes them any other way.

| Adapter | Reads | Writes |
|---|---|---|
| `dlink` | SNMP, SSH | SSH |
| `hpe1820` | SNMP | Web interface |
| `snmp` | SNMP | SNMP |

## Servers and BMCs

Cisco needs the right adapter for its firmware: `cimc` for anything before 3.0,
`cimc_redfish` for 3.0 and later, which reads sensors far faster and adds BIOS
and BMC detail the older interface never exposed.

| Adapter | For |
|---|---|
| `ilo`, `idrac`, `redfish` | Anything speaking Redfish |
| `ibmc` | Huawei iBMC, which rejects basic authentication |
| `cimc` | UCS C-series, CIMC before 3.0 |
| `cimc_redfish` | UCS C-series, CIMC 3.0 and later |

## UPS

`usbups` reads a USB-connected UPS over the standard HID power device class, so
most units work without NUT or any per-model configuration. The container needs
the USB passthrough described in [`configuration.md`](configuration.md#usb-passthrough-for-a-ups).
Only the HID power device class is read: Megatec and Voltronic units that answer
`Q1` over a serial bridge are not supported. Routers and PDUs go through the
generic `snmp` adapter.
