# Scripts Directory

This directory contains auxiliary scripts for development, setup, and utilities.

## 📁 Purpose

**Scripts** are helper programs that support development and deployment but are **not part of the main application**. They are typically:
- Run manually by developers
- Used during setup or maintenance
- Development/testing utilities
- One-off automation tasks

## 📜 Available Scripts

### `tailscale-watchdog.sh`

**Purpose**: Detect and auto-heal Tailscale/Funnel outages on the Raspberry Pi

**What it does**:
- Checks `tailscale status --json` (`BackendState` must be `Running`).
- Verifies the three Funnel rules exist (`:443 → localhost:8443`, `:8443 → localhost:8444`, `:10000 → localhost:2283`).
- If the node is connected but the Funnel config is missing (the config is wiped on logout), re-applies the three `tailscale funnel --bg` rules automatically.
- Sends a Telegram message (using `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_IDS` from `~/smart-home-prod/.env`) on every state transition, with de-duplication via `/tmp/tailscale-watchdog.state`.

**Usage**:
```bash
# Dry run (no changes, no Telegram)
~/scripts/tailscale-watchdog.sh --dry-run

# Normal run
~/scripts/tailscale-watchdog.sh
```

**Setup on Raspberry Pi**:
```bash
scp scripts/tailscale-watchdog.sh pi@raspberrypi.local:~/scripts/tailscale-watchdog.sh
ssh pi@raspberrypi.local "chmod +x ~/scripts/tailscale-watchdog.sh"
ssh pi@raspberrypi.local "crontab -e"
# Add: */5 * * * * /home/pi/scripts/tailscale-watchdog.sh >> /var/log/tailscale-watchdog.log 2>&1
```

**Requirements**:
- `tailscale` CLI (status works as any user; `sudo -n tailscale funnel` needs passwordless sudo)
- `curl`, `python3`

**Note**: the watchdog can recover a lost Funnel config, but it cannot re-authenticate a logged-out node. Disable key expiry for the `raspberrypi` node in the Tailscale admin console (Machines → raspberrypi → ⋯ → Disable key expiry) so the node never logs out on its own.

---

### `backup-vaultwarden.sh`

**Purpose**: Automated backup for Vaultwarden password manager

**What it does**:
- Creates hot backups of the SQLite database (no downtime required)
- Backs up RSA keys (critical for decryption - rsa_key.pem, rsa_key.der, rsa_key.pub.der)
- Backs up attachments and sends directories
- Rotates old backups keeping the last 7 days
- Logs to /var/log/vaultwarden-backup.log

**Usage**:
```bash
# Dry run to see what would happen
./backup-vaultwarden.sh --dry-run

# Run actual backup
./backup-vaultwarden.sh
```

**Setup on Raspberry Pi**:
```bash
# 1. Copy to Pi
scp scripts/backup-vaultwarden.sh pi@raspberrypi.local:~/projects/smart-home/scripts/

# 2. Make executable
ssh pi@raspberrypi.local "chmod +x ~/projects/smart-home/scripts/backup-vaultwarden.sh"

# 3. Test dry run
ssh pi@raspberrypi.local "~/projects/smart-home/scripts/backup-vaultwarden.sh --dry-run"

# 4. Add to crontab (daily at 3 AM)
ssh pi@raspberrypi.local "crontab -e"
# Add: 0 3 * * * /home/pi/projects/smart-home/scripts/backup-vaultwarden.sh >> /var/log/vaultwarden-backup.log 2>&1
```

**Requirements**:
- `sqlite3` package on the Pi
- Write access to backup directory (~~/backups/vaultwarden)

---

### `serial_bridge.py`

**Purpose**: TCP/IP bridge for Zigbee USB dongle (Windows development only)

**What it does**:
- Exposes Windows COM3 port as TCP server on port 8282
- Allows Docker containers to access USB Zigbee coordinator
- Required for local development on Windows

**Usage**:
```bash
# From project root
python scripts/serial_bridge.py

# Or from scripts directory
cd scripts
python serial_bridge.py
```

**When to use**:
- ✅ Local Windows development
- ❌ Raspberry Pi production (uses USB directly)

**Requirements**:
- Python 3.x
- `pyserial` package: `pip install pyserial`
- Zigbee dongle connected to COM3

**Configuration**:
Edit line 11 in the script to change COM port if needed:
```python
COM_PORT = "COM3"  # Change this if your dongle is on a different port
```

## 🔧 Directory Convention

### Why `scripts/` and not root?

**Problems with root location**:
- ❌ Clutters project root
- ❌ Mixes utilities with core project files
- ❌ Not standard for auxiliary scripts
- ❌ Harder to find and organize

**Benefits of `scripts/` directory**:
- ✅ Industry standard (Python.org recommendation)
- ✅ Clean project root
- ✅ Clear separation: core code vs utilities
- ✅ Easy to add more scripts
- ✅ Better for `.dockerignore` (exclude entire directory)

### Standard Project Structure

```
smart-home/
├── src/                 # Main application code
├── scripts/             # Auxiliary scripts (this directory)
├── tests/               # Test files
├── docs/                # Documentation
├── infrastructure/      # Service configurations
├── data/                # Runtime data
└── [config files]       # docker-compose.yml, .env, etc.
```

## 📚 Scripts vs Source Code

| Aspect | `src/` | `scripts/` |
|--------|--------|------------|
| **Purpose** | Main application | Development utilities |
| **Deployment** | Deployed to production | Not deployed |
| **Docker** | Inside containers | Run on host |
| **Import** | Importable modules | Standalone executables |
| **Testing** | Unit tested | Usually not tested |

## 🆕 Adding New Scripts

When adding a new script to this directory:

1. **Name it descriptively**: `setup_database.py`, `migrate_data.py`, `backup_config.py`
2. **Add shebang**: `#!/usr/bin/env python3`
3. **Make it executable** (optional, Unix): `chmod +x script_name.py`
4. **Document usage** in this README
5. **Add dependencies** to `requirements-dev.txt` if needed

### Script Template

```python
#!/usr/bin/env python3
"""
Brief description of what this script does.

Usage:
    python scripts/script_name.py [options]

Requirements:
    - Dependency 1
    - Dependency 2
"""


def main():
    # Your script logic here
    pass


if __name__ == "__main__":
    main()
```

## 🚫 What NOT to Put Here

- ❌ Main application code (belongs in `src/`)
- ❌ Tests (belongs in `tests/`)
- ❌ Configuration files (belongs in `infrastructure/` or root)
- ❌ Docker-related files (belongs in root)
- ❌ CI/CD pipelines (belongs in `.github/workflows/`)

## 🔗 Related

- Main application: `src/backend/`
- Docker setup: See [DOCKER.md](../DOCKER.md)
- Project structure: See [README.md](../README.md)

---

**Last updated**: June 24, 2026
