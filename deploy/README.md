# Deploy RxLens (single service: backend + frontend)

One systemd service runs both the backend (port 8010) and frontend (port 3010). Both bind to **0.0.0.0** so the app is reachable on the server’s IP (e.g. **98.70.41.227**).

## Using systemd (recommended) — app starts automatically

You **do not** run the start script yourself. You install the service **once**, then **systemd** runs the app:

1. **One-time install** (from project root):
   ```bash
   ./deploy/install-service.sh
   ```
2. After that:
   - The app **starts immediately** and **starts automatically after every reboot** (because the service is **enabled**).
   - You use `systemctl` to control it (restart, stop, status). You never run `start-smartparcha.sh` by hand.

The start script (`start-smartparcha.sh`) is only **invoked by systemd** when the service starts — you don’t run it every time.

## Run manually (no systemd; optional)

```bash
cd /path/to/smartparcha-live
./deploy/start-smartparcha.sh
```

Press Ctrl+C to stop both.

## Install as systemd service (one time)

From the project root:

```bash
./deploy/install-service.sh
```

This copies the unit to `/etc/systemd/system/smartparcha.service`, sets your user and project path, **enables** the service (so it starts on boot), and **starts** it now. After this, the app runs until you stop it and starts again automatically on server reboot.

## Reachable on server IP (98.70.41.227)

After `sudo systemctl start smartparcha` (or `install-service.sh`):

| What        | URL |
|-------------|-----|
| **Frontend** (browser) | **http://98.70.41.227:3010** |
| **Backend API**        | **http://98.70.41.227:8010** |

Test from another machine:

```bash
# Health check
curl -s http://98.70.41.227:8010/health

# Frontend (should return HTML)
curl -sI http://98.70.41.227:3010/
```

If you can’t reach them, check firewall (open 3010 and 8010) and `sudo systemctl status smartparcha`.

## Commands

| Action        | Command |
|---------------|---------|
| Status        | `sudo systemctl status smartparcha` |
| Logs (follow) | `journalctl -u smartparcha -f` |
| Restart       | `sudo systemctl restart smartparcha` |
| Stop          | `sudo systemctl stop smartparcha` |
| Disable       | `sudo systemctl disable smartparcha` |

## Ports

- **Frontend:** 3010 (bind 0.0.0.0)
- **Backend API:** 8010 (bind 0.0.0.0)
