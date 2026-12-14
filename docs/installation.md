# Installation & Setup Guide

`fuck_data_brokers` runs with **zero external Python dependencies** on Linux, macOS, and Windows, or inside a **Docker** container if you do not have Python installed.

---

## Option 1: Docker (Recommended for Windows & macOS, No Python Required)

1. Install [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Windows/macOS) or Docker Engine + Compose (Linux).
2. Clone or download this repository, open a terminal in the project folder, and start the container:

   ```bash
   docker compose up -d --build
   ```

3. Open **http://localhost:8420/** in your browser.
4. Your state and drafted letters are persisted in `./data/state.json` on your host machine (`FDB_HOME=/data`).

To view logs or stop the service:

```bash
docker compose logs -f
docker compose down
```

---

## Option 2: Direct Python (Linux, macOS, Windows)

Requires **Python 3.8 or newer** (`python3 --version`). No `pip install` or virtual environment is needed.

1. Clone or download this repository and run the built-in web dashboard and automation daemon:

   ```bash
   python3 fuck_data_brokers.py serve
   ```

   Options:
   - `--host 127.0.0.1` (bind address; use `0.0.0.0` only behind a trusted reverse proxy)
   - `--port 8420` (HTTP port)
   - `--interval 3600` (daemon cycle interval in seconds)
   - `--no-daemon` (run the web UI without automatic background cycles)

2. Open **http://127.0.0.1:8420/** in your browser.

---

## First-Time Configuration (Web Dashboard)

1. Open **Actions → Settings**.
2. Under **Your Identity (Minimum Data)**:
   - Enter your **Full Legal Name**, **Primary Email**, optional **Other Known Emails**, and **Legal Jurisdiction** (e.g., California, EU, UK, Canada, etc.).
   - Location fields (**City**, **State / Region**, **Country**) are optional; street address, phone number, birthday, and government ID are **never** collected or sent.
   - Click **Save Profile**.
3. Under **Automation & Transport**:
   - **Sandbox (Staging):** Writes `.eml` files locally to `outbox/sandbox/` without sending anything—ideal for verifying your setup before going live.
   - **SMTP (App Password):** Works on Windows, macOS, Linux, and Docker with Gmail, iCloud, Yahoo, etc. Enter your mailbox App Password in the **In-Memory SMTP/IMAP App Password** box (never saved to disk) or set `FDB_SMTP_PASS`.
   - **Sendmail (Production):** Uses `/usr/sbin/sendmail -t` (or `FDB_MAIL_CMD`) on Linux mail servers.
   - Set **Batch Limit** (default `20`), **Cycle Interval** (default `3600` seconds), and **Watchdog Re-Check Cadence** (default `180` days).
   - Toggle **Auto-send**, **Auto-poll IMAP inbox**, **Auto-inspect pending web forms**, **Auto-convert ID-wall forms (`noid`)**, and **Auto-verify safe same-domain confirmation links** as desired.
   - Click **Save Automation Settings**.
4. Click **Run Cycle Now** to import the broker registry and start your first batch.

---

## Day-to-Day Usage

- **Needs Attention:** Review `unclear` replies (1-click classify + teach), external `click_link` confirmations, unmatched inbound emails, and regulator complaints ready to file.
- **Forms Queued:** Brokers without an email address (or that require a CAPTCHA web form). Click the broker's name to open their form in a popup window, use the **Copy** buttons to paste your details, and click **Mark Submitted** (or **Refuse ID / Extra Info** if they demand a government ID or extra personal details, or **Skip** if they hold nothing on you).
- **Sent / Waiting & Deleted / Clear:** Inspect active requests, timelines, and broker reference numbers.
- **Re-Checks & Brokers:** Monitor completed brokers scheduled for Watchdog re-verification (flagging any **Repeat Offenders**), search the registry, add custom brokers, or skip brokers.

---

## Optional: Production Linux Service & Reverse Proxy

### Systemd Service

Create `/etc/systemd/system/fdb-dashboard.service`:

```ini
[Unit]
Description=Fuck Data Brokers Automation & Dashboard Daemon
After=network.target

[Service]
Type=simple
User=youruser
WorkingDirectory=/opt/fdb
ExecStart=/usr/bin/python3 /opt/fdb/fuck_data_brokers.py serve --host 127.0.0.1 --port 8420
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Enable and start it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now fdb-dashboard.service
```

### Nginx Reverse Proxy

To expose the dashboard at `/fdb/` behind HTTPS (without a port number):

```nginx
location ^~ /fdb/ {
    proxy_pass http://127.0.0.1:8420/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

### Optional AI Reply Triage

Set `GEMINI_API_KEY` (or `FDB_LLM_API_KEY`) in the environment to automatically suggest classifications and `teach` rules for `unclear` broker replies in the **Needs Attention** queue.
