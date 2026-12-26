# Raspberry Pi Home Lab Control Center

![Version](https://img.shields.io/badge/version-1.0.0-e60012?style=for-the-badge)
![Python](https://img.shields.io/badge/Python-3.x%20stdlib%20only-3776AB?style=for-the-badge&logo=python&logoColor=white)
![VMware ESXi](https://img.shields.io/badge/VMware-ESXi%208.x-607078?style=for-the-badge&logo=vmware&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-2eb82e?style=for-the-badge)

> **Safe, zero-dependency, dark-themed Home Lab Power-ON Console & ESXi Health Dashboard built for Raspberry Pi.**
> Control your smart plug (Tuya/Antela), Fujitsu iRMC / IPMI server, ESXi maintenance mode, virtual machines, and monitor **12-hour CPU / Memory / Network / Disk telemetry** — with **power-off actions intentionally disabled** so you never accidentally bring down your lab.

---

## Screenshots

### Power Control, Antela Smart Plug & Live iRMC Host Sensors
![Power Control and iRMC Host Sensors](screenshots/power-control-and-irmc-sensors.jpg)

### ESXi Health Overview & 12-Hour Performance Dashboard (CPU / Mem / Net / Disk)
![ESXi Health and 12-Hour Dashboard](screenshots/esxi-health-and-12h-dashboard.jpg)

### ESXi Health Checks, Datastores, Disks, Network & Hardware Sensors
![ESXi Checks, Datastores, Disks and Sensors](screenshots/esxi-checks-datastores-hardware.jpg)

### Virtual Machines — Safe Multi-Select Power-On
![Virtual Machines Power On](screenshots/virtual-machines-power-on.png)

---

## Why This Project?

Running a home lab or small bare-metal ESXi server remotely means you want:
- A **fast, lightweight web console** that runs on a Raspberry Pi with **zero pip/npm dependencies** (pure Python 3 standard library + vanilla HTML/CSS/JS).
- **Safe remote power-on** — energize a smart plug, wait for iRMC/IPMI standby, inspect live voltages/temperatures/fans, and power on the host safely.
- **Zero risk of accidental shutdown** — no power-off, reset, or suspend routes exist in the backend.
- **Instant visibility** into ESXi health, datastores, NICs, sensors, VMs, and **12-hour rolling performance graphs**.
- **Built-in Recent Tasks bar** inspired by the VMware ESXi Host Client so every queued action shows live status.

---

## Key Features (v1.0.0)

- **Power-ON-Only Safety Design**: Host power-off, reset, cycle, VM power-off, and suspend are intentionally not implemented. Every mutating action requires HTTP Basic Auth **and** a custom `X-Confirm` header.
- **Antela / Tuya Smart Plug Control**:
  - Live plug details: Name, IP, State (`ON`/`OFF`), Voltage (`V`), and Power Draw (`W`).
  - Red/Green status button (`Power On Antela Plug` when `OFF`, green `ON` indicator when energized).
  - Manual **Refresh** button on every tab.
- **iRMC / IPMI Host Management**:
  - Clear power state progression: `iRMC Not Energized` → `iRMC Energized, Host Power OFF` → `iRMC Energized, Host Power ON`.
  - Live **iRMC Host Sensors** available even in standby (Voltages & Power, Temperatures, and Fans) with active sensor counters and status LEDs.
  - 60-second cooldown guard on host power-on.
- **ESXi Health Check Tab**:
  - Overall health verdict (`HEALTHY`, `WARNING`, `CRITICAL`) with automated checks for SSH reachability, connection state, maintenance mode, CPU, memory, VMFS datastores, physical disks, NIC links, hottest thermal sensor, and fans.
  - One-click **Exit Maintenance Mode** button (enabled only when maintenance mode is active).
- **12-Hour ESXi Metrics Dashboard (`Basic CPU / Mem / Net / Disk`)**:
  - Background sampler polls ESXi every 60 seconds and persists rolling 12-hour data in `metrics.jsonl`.
  - Pure HTML5 `<canvas>` 2×2 dark dashboard:
    - **CPU Basic** (`0%–100%`)
    - **Memory Basic** (`Used` vs `Total` in GiB)
    - **Network Traffic Basic** (`vmnic0` Rx above zero, Tx below zero in `kB/s`)
    - **Disk Space Used Basic** (VMFS datastores `% used`)
- **Virtual Machines Tab**:
  - Searchable VM list showing power state, guest OS, datastore, and hardware compatibility.
  - Select one or multiple powered-off (or suspended) VMs and click **Power On Selected** — tasks run sequentially and report live progress.
  - Automatically hides `vCLS` system VMs.
- **Dark / Black Theme with Locked Sticky Header & ESXi-Style Task Bar**:
  - Sleek `#000` / `#0b0c0e` theme with `#e60012` accents, sticky top banner + tab navigation, and collapsible **Recent Tasks** panel docked at the bottom.

---

## Architecture

```mermaid
flowchart LR
    B[Web Browser] -->|HTTP Basic Auth :3000| S[server.py<br/>Python stdlib]
    S -->|tinytuya wrapper| P[Antela / Tuya Smart Plug]
    S -->|ipmitool lanplus| I[Server iRMC / IPMI]
    S -->|SSH askpass + esxcli / vim-cmd| E[VMware ESXi Host]
    S --> M[(metrics.jsonl<br/>12h rolling)]
    S --> T[(tasks.log)]
```

---

## Quick Start

### Prerequisites
- Linux host or **Raspberry Pi** with **Python 3.9+**
- `ipmitool` installed (`sudo apt install ipmitool`)
- `openssh-client` with `known_hosts` entry for your ESXi host (accept host key once via `ssh root@<ESXI_IP>`)
- Optional smart-plug helper script (`~/lab_power.py`) using `tinytuya`

### Installation

```bash
git clone https://github.com/abuzabdi/raspberry-pi-lab-control-center.git ~/lab_web
cd ~/lab_web

# Configure credentials safely
cp config.env.example config.env
chmod 600 config.env
nano config.env

chmod 700 askpass.sh
```

### Run as a `systemd` User Service (Start on Boot)

```bash
mkdir -p ~/.config/systemd/user
cp lab-control-center.service.example ~/.config/systemd/user/lab-control-center.service
systemctl --user daemon-reload
systemctl --user enable --now lab-control-center.service

# Optional: ensure user services start on boot without interactive login
sudo loginctl enable-linger "$USER"
```

Useful commands:
```bash
systemctl --user status lab-control-center
systemctl --user restart lab-control-center
journalctl --user -u lab-control-center -f
```

Open `http://<raspberry-pi-ip>:3000` in your browser and sign in with `WEB_USER` / `WEB_PASS` from `config.env`.

---

## API Endpoints

All endpoints require HTTP Basic Auth. Mutating `POST` endpoints require the corresponding `X-Confirm` header.

| Method | Endpoint | Header | Description |
|--------|----------|--------|-------------|
| `GET` | `/` | — | Web UI (`index.html`) |
| `GET` | `/api/status` | — | Smart plug telemetry, iRMC power state & host sensors |
| `GET` | `/api/tasks` | — | Recent queued/running/completed/failed tasks |
| `GET` | `/api/esxi/health` | — | ESXi host info, health checks, datastores, disks, NICs, sensors |
| `GET` | `/api/esxi/metrics` | — | Rolling 12-hour CPU / Memory / Network / Disk samples |
| `GET` | `/api/esxi/vms` | — | Registered VMs and power states |
| `POST` | `/api/plug/poweron` | `X-Confirm: PLUG-POWER-ON` | Power ON smart plug |
| `POST` | `/api/poweron` | `X-Confirm: POWER-ON` | Energize plug if needed + IPMI chassis power ON |
| `POST` | `/api/esxi/exit-maintenance` | `X-Confirm: EXIT-MAINTENANCE` | Exit ESXi maintenance mode |
| `POST` | `/api/vm/poweron` | `X-Confirm: VM-POWER-ON` | Power ON / resume selected VMs |

---

## Security Notes

- Credentials live only in `config.env` (`chmod 600`), which is excluded via `.gitignore`.
- IPMI password is passed via `IPMI_PASSWORD` env var (`-E`), never on the command line.
- ESXi SSH password is passed via `SSH_ASKPASS` (`askpass.sh`), never on the command line.
- SSH enforces `StrictHostKeyChecking=yes`.
- To restrict access to localhost only, set `BIND=127.0.0.1` in `config.env` or place the server behind a TLS reverse proxy (Nginx / Caddy / Tailscale).

---

## Author & Commercial Support — Napnux

Created by **abuzabdi** — **Napnux**

**Napnux** is a software development and infrastructure engineering company based in **Latin America**. We offer **commercial support, custom development, and consulting** to clients interested in adopting, extending, or operating this solution and related enterprise stacks:

- **VMware / ESXi** administration, automation & health monitoring
- **Kubernetes** deployment, hardening & operations
- **Linux Support** (Debian/Ubuntu/RHEL/Raspberry Pi automation & hardening)
- **ERPNext** implementation, customization & integrations
- **Jira Development** (custom workflows, plugins & automation)

📩 **Interested in professional support or custom features?** Contact us at **[info@napnux.com](mailto:info@napnux.com)**.

---

## License

Released under the [MIT License](LICENSE). Copyright © 2026 abuzabdi — Napnux.
