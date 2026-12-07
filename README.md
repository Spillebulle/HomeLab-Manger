<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/images/banner-paper.png">
    <img src="docs/images/banner.png" alt="HomeLab Manager" width="800">
  </picture>
</p>

<p align="center">One page for <b>the whole rack</b>: switches, servers, BMCs and UPSes, each read over the protocol it already speaks.</p>

![The dashboard: a sidebar listing devices grouped into switches and servers, beside a grid of device cards each showing a state dot, the address, the adapter and when it was last seen](docs/images/dashboard.png)

## Download

**HomeLab Manager 0.8.5** · [Release notes](https://github.com/Spillebulle/HomeLab-Manger/releases/latest)

| Registry | Image | Tag |
|---|---|---|
| GitHub Container Registry | `ghcr.io/spillebulle/homelab-manger` | `0.8.5` |
| Docker Hub | `spillebulle/homelab-manger` | `0.8.5` |

One image for amd64 and arm64. `:latest` also exists and moves with every release, so pin a version to choose when
to upgrade.

## Install

```yaml
services:
  homelab-manger:
    image: ghcr.io/spillebulle/homelab-manger:0.8.5
    ports:
      - "8080:8080"
    environment:
      ADMIN_PASSWORD: pick-something
    volumes:
      - homelab-data:/data
    restart: unless-stopped

volumes:
  homelab-data:
```

Run `docker compose up -d`, open <http://localhost:8080> and sign in as `admin`; keep the `/data` volume, which holds
the database and the encryption key. Every variable, USB passthrough for a UPS, security and building from source are
in [`docs/configuration.md`](docs/configuration.md).

## Switches

<img src="docs/images/ports-switch.png" alt="A switch's Ports tab: a front-panel diagram with a coloured box per port, above a table of VLAN, link, speed, traffic and PoE state for all 48 ports" align="right" width="300">

Port status, PoE and per-port power, VLANs, and every learned MAC with its port and vendor, for the D-Link DGS-3120,
HPE OfficeConnect 1820 and anything that answers IF-MIB. Changes go over SNMP, SSH or the web interface, whichever
the firmware supports ([adapters](docs/adapters.md)).

<br clear="right">

## Servers and BMCs

<img src="docs/images/server.png" alt="A server's Hardware tab: the CPUs pane with a card per processor giving model, core count, thread count and clock, beside panes for memory and PCIe" align="right" width="300">

HP iLO, Dell iDRAC, Huawei iBMC and Cisco UCS C-series: inventory down to the DIMM, live sensors and per-PSU wattage,
power actions, and a KVM launch that downloads the console file the firmware itself generates.

<br clear="right">

## UPS and outage plan

<img src="docs/images/ups-graphs.png" alt="The UPS Graphs tab: four charts over the last 24 hours, showing load and watts together, battery charge, runtime remaining and input voltage" align="right" width="300">

A USB UPS is read over the standard HID power device class, without NUT, and its charge, runtime, load and watts are
graphed. On battery, the machines you pick shut down in order at their own thresholds; Test plan rehearses it without
powering anything off.

<br clear="right">

## Publishing services

<img src="docs/images/services.png" alt="The Services page: published services grouped by Docker host, each row showing its address, forward port, container chip and status marks" align="right" width="300">

One form publishes an internal app at `https://name.your-domain`: the Namecheap DNS record, the Nginx Proxy Manager
host and the Let's Encrypt certificate, in order, with a retry that picks up where it stopped. Portainer fills in
forward targets and container state ([setup](docs/integrations)).

<br clear="right">

## Monitoring and notifications

Devices and published services become Kuvasz monitors, with their channels and status pages managed here and every
step reversible. Each device keeps a log of what happened to it and can post going offline, UPS state and shutdown
actions to a Discord webhook.

## Themes

Dark, light or follow the system. A theme is a `.umbertheme` file you can import, edit and hand on, shared with the
other apps built to [the same principles](docs/ui-conventions.md).

## Credits

| What | By | Licence |
|---|---|---|
| [Archivo](https://github.com/Omnibus-Type/Archivo), the typeface | Omnibus-Type | SIL Open Font License 1.1 |
| [Lucide](https://lucide.dev), the icons | Lucide Contributors | ISC |
| [IEEE OUI registry](https://standards-oui.ieee.org/), the MAC vendor names | IEEE Registration Authority | Public listing |

## Licence

GNU General Public License v3.0. See [LICENSE](LICENSE).
