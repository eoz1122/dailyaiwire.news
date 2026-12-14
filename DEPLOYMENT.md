# DailyAIWire.news - VPS Deployment Guide

## Current Production Baseline

Verified on 2026-04-28:

- Production app path: `/home/dailyai/dailyaiwire.news`
- Web process manager: systemd unit `dailyaiwire-web.service`
- Fetcher process manager: Supervisor program `dailyaiwire_fetcher`
- Active systemd timer: `dailyaiwire-weekly-newsletter.timer`
- X posting: signed-in Codex browser automation, not the paid X API
- Active Google credential path: `/home/dailyai/.secrets/google-cloud.json`
- Default deploy model: push committed code to GitHub, pull on VPS, restart Supervisor services
- Avoid direct local-to-VPS sync of uncommitted files. That was the main source of drift during cleanup.

## 🚀 Quick Deploy to Ubuntu VPS

### 1. Initial Server Setup

```bash
# SSH into your VPS
ssh dailyai@72.62.95.46

# Update system
apt update && apt upgrade -y

# Install Python 3.11 (patch level 3.11.5 or later) and dependencies
apt install python3.11 python3.11-venv python3-pip nginx supervisor git -y

# Create app user
adduser dailyai
usermod -aG sudo dailyai
su - dailyai
```

### 2. Clone and Setup Application

```bash
# Clone your repository
cd /home/dailyai
git clone https://github.com/eoz1122/dailyaiwire.news.git
cd dailyaiwire.news

# Confirm the interpreter meets the parser dependency's minimum, then create the virtual environment
python3.11 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11, 5) else "Python 3.11.5 or newer required")' && \
python3.11 -m venv venv
source venv/bin/activate

# Fresh environment only: pre-stage the reviewed wheel in WHEEL_DIR.
venv/bin/python3 -I scripts/install_r12_wheel.py "$WHEEL_DIR/soupsieve-4.1.3-py3-none-any.whl"
pip install -r requirements.txt

# Setup environment variables
cp .env.example .env
nano .env  # Add your GEMINI_API_KEY and domain
```

### 3. Initialize Database

```bash
# Run fetcher once to create database and fetch initial articles
python fetcher.py
```

### 3b. Setup Audio Generation (Google TTS)

1. Go to Google Cloud Console and enable **Cloud Text-to-Speech API**.
2. Create a **Service Account** and generate a **JSON Key**.
3. Store the key outside the repo:

```bash
mkdir -p /home/dailyai/.secrets
mv google-cloud.json /home/dailyai/.secrets/google-cloud.json
chmod 600 /home/dailyai/.secrets/google-cloud.json
```

4. Update `.env`:

```bash
GOOGLE_APPLICATION_CREDENTIALS=/home/dailyai/.secrets/google-cloud.json
```

Do not keep the credential JSON in the repo root.

### 4. Configure Gunicorn

Create `/home/dailyai/dailyaiwire.news/gunicorn_config.py`:

```python
bind = "127.0.0.1:8000"
workers = 4
worker_class = "sync"
worker_connections = 1000
timeout = 30
keepalive = 2
errorlog = "/home/dailyai/dailyaiwire.news/logs/gunicorn-error.log"
accesslog = "/home/dailyai/dailyaiwire.news/logs/gunicorn-access.log"
loglevel = "info"
```

Create logs directory:

```bash
mkdir -p /home/dailyai/dailyaiwire.news/logs
```

### 5. Configure Web systemd Service

Create `/etc/systemd/system/dailyaiwire-web.service`:

```ini
[Unit]
Description=DailyAIWire Web Service
After=network.target

[Service]
User=dailyai
Group=dailyai
WorkingDirectory=/home/dailyai/dailyaiwire.news
ExecStart=/home/dailyai/dailyaiwire.news/venv/bin/gunicorn -c gunicorn_config.py app:app
Restart=always

[Install]
WantedBy=multi-user.target
```

Start the web service:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now dailyaiwire-web.service
sudo systemctl status dailyaiwire-web.service
```

### 5b. Configure Fetcher Supervisor Service

Production currently runs the fetcher as a long-lived Supervisor program, not from cron.

Create `/etc/supervisor/conf.d/dailyaiwire_fetcher.conf`:

```ini
[program:dailyaiwire_fetcher]
directory=/home/dailyai/dailyaiwire.news
command=/home/dailyai/dailyaiwire.news/venv/bin/python fetcher.py --loop
user=dailyai
autostart=true
autorestart=true
stopasgroup=true
killasgroup=true
stderr_logfile=/home/dailyai/dailyaiwire.news/logs/fetcher-error.log
stdout_logfile=/home/dailyai/dailyaiwire.news/logs/fetcher.log
```

Start the fetcher:

```bash
sudo supervisorctl reread
sudo supervisorctl update
sudo supervisorctl start dailyaiwire_fetcher
sudo supervisorctl status dailyaiwire_fetcher
```

### 5c. Configure Weekly Newsletter Timer

Install the dedicated systemd units. This replaces the retired social scheduler's
weekly polling loop.

```bash
sudo install -m 0644 ops/systemd/dailyaiwire-weekly-newsletter.service /etc/systemd/system/
sudo install -m 0644 ops/systemd/dailyaiwire-weekly-newsletter.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dailyaiwire-weekly-newsletter.timer
sudo systemctl status dailyaiwire-weekly-newsletter.timer
```

The timer runs on Sunday at 18:05 Europe/Berlin with a short randomized delay.
The runner skips generation when any newsletter was created in the previous 24
hours, so manual and scheduled runs cannot create duplicate drafts.

### 5d. Configure the Brevo signup confirmation timer

This is separate from the weekly draft timer. Install it **before opening
signup traffic** on a fresh deployment with queued confirmations enabled.
Confirm the web process and worker use the same application directory, SQLite
database and environment. Set `DAILYAIWIRE_EMAIL_PROVIDER=brevo`,
`CONFIRMATION_QUEUE_ENABLED=1`, and the Brevo credential in the private
environment file. Do not print that file. On an existing host, check for a
confirmation timer or cron worker under another name before installing a second.

```bash
sudo install -m 0644 ops/systemd/dailyaiwire-confirmation-queue.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dailyaiwire-confirmation-queue.timer
systemctl is-enabled dailyaiwire-confirmation-queue.timer
systemctl is-active dailyaiwire-confirmation-queue.timer
systemctl list-timers --all dailyaiwire-confirmation-queue.timer
systemctl show dailyaiwire-confirmation-queue.service -p Result -p ExecMainStatus -p ExecMainExitTimestamp
```

Expect an enabled, active timer with a next firing and, after its first tick,
a recent service exit with `Result=success` and `ExecMainStatus=0`. The
one-shot service is normally inactive between ticks. It processes at most one
due confirmation per run; successful exits alone do not prove delivery.
If signups remain queued, verify the enable flag and monitor the age of due
outbox rows without dumping recipient addresses or payloads. A provider
acceptance does not activate a subscriber.

To pause or roll back scheduling, pause new signup admissions, then run
`sudo systemctl disable --now dailyaiwire-confirmation-queue.timer`.
Allow any in-flight service invocation to finish. Leave the outbox and
receipts intact; do not switch to synchronous sends to clear a backlog.

With the queue disabled, a public Brevo signup still records its attempt before
contacting the provider. An interrupted attempt can remain in `sending` with
`last_error='inline_unconfirmed'` and no lease; a timeout or ambiguous HTTP
response becomes `uncertain`. These are not timer jobs. Reconcile held attempts
against provider records; do not delete the rows or force another send.
Before reverting to a version without the inline guard, pause signup admissions
and keep the outbox and receipts intact.

### 6. Configure Nginx

Create `/etc/nginx/sites-available/dailyaiwire`:

```nginx
server {
    listen 80;
    server_name yourdomain.com www.yourdomain.com;

    # Security headers
    add_header X-Frame-Options "SAMEORIGIN" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-XSS-Protection "1; mode=block" always;

    # Static files
    location /static {
        alias /home/dailyai/dailyaiwire.news/static;
        expires 30d;
        add_header Cache-Control "public, immutable";
    }

    # Proxy to Gunicorn
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_redirect off;
    }

    # Increase timeout for long requests
    proxy_connect_timeout 60s;
    proxy_send_timeout 60s;
    proxy_read_timeout 60s;
}
```

Enable site:

```bash
sudo ln -s /etc/nginx/sites-available/dailyaiwire /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl restart nginx
```

### 7. Setup SSL with Let's Encrypt

```bash
sudo apt install certbot python3-certbot-nginx -y
sudo certbot --nginx -d yourdomain.com -d www.yourdomain.com
```

Follow prompts and select option 2 (redirect HTTP to HTTPS).

### 8. Legacy Cron Fallback

Production currently uses `dailyaiwire_fetcher` under Supervisor. Do not enable cron and Supervisor for the same fetcher workload at the same time.

If you ever need a temporary fallback one-shot fetch job, use cron deliberately and remove it once Supervisor is restored:

```cron
0 * * * * cd /home/dailyai/dailyaiwire.news && /home/dailyai/dailyaiwire.news/venv/bin/python fetcher.py >> /home/dailyai/dailyaiwire.news/logs/fetcher.log 2>&1
```

### 9. Firewall Configuration

```bash
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```

### 10. Recommended Production Deploy

VPS prerequisite for non-root deploys:

```sudoers
Cmnd_Alias DAILYAIWIRE_WEB = /usr/bin/systemctl restart dailyaiwire-web.service, /usr/bin/systemctl status dailyaiwire-web.service
Cmnd_Alias DAILYAIWIRE_FETCHER = /usr/bin/supervisorctl restart dailyaiwire_fetcher, /usr/bin/supervisorctl status dailyaiwire_fetcher
dailyai ALL=(root) NOPASSWD: DAILYAIWIRE_WEB, DAILYAIWIRE_FETCHER
```

Validate it once after installation:

```bash
sudo visudo -cf /etc/sudoers.d/dailyaiwire-supervisor
```

Do not grant `dailyai` general `supervisorctl` access or broad passwordless sudo. Keep the rule limited to the DailyAIWire programs above.

```bash
# Commit and push first
git push origin main

# SSH to the VPS
ssh dailyai@72.62.95.46

# Deploy the exact ref now on main
cd /home/dailyai/dailyaiwire.news
./deploy_to_vps.sh --ref origin/main
```

**R12 exception for an existing VPS:** Do not use the installed pre-R12 deploy
script, a workflow checked out at an older ref, or a full requirements install
for this change. Before the maintenance window, stage the reviewed installer
from the exact release outside the live checkout and both wheels listed in
`DECISIONS.md`. Confirm interpreter compatibility, ownership, the running
version and ingestion state. With ingestion paused and the rollback wheel
available, run as the venv owner:

```bash
venv/bin/python3 -I "$RELEASE/scripts/install_r12_wheel.py" "$WHEEL_DIR/soupsieve-4.1.3-py3-none-any.whl"
venv/bin/python3 -I "$RELEASE/scripts/install_r12_wheel.py" --check
```

For a package-only rollout do not run the generic deploy. Reload only affected
processes and verify their health and first ingestion cycle. For a subsequent
code rollout use the reviewed deploy script: it checks pip's installed wheel
provenance and skips the full installer on an R12-only dependency diff.
If rollback is needed, pause ingestion, run the same installer with the verified
`soupsieve-2.9-py3-none-any.whl`, and keep untrusted ingestion paused. Do not
deploy an older requirements file as a substitute: its pin is not the observed
VPS rollback version.

The generic script defaults to a web-only deploy. For changes to
`fetcher/__init__.py`, `services/indexing_promotions.py` or
`services/indexability.py`, use the reviewed deploy script from the release
that includes the Reader Picks restart guard, not an older installed copy.
The guard refuses both rollout and rollback without explicit fetcher restart
approval. It does **not** check ingestion activity. Confirm ingestion is idle
before approving either operation.

For a release requiring a fetcher restart:

```bash
./deploy_to_vps.sh --ref origin/main --with-fetcher
```

For an intentional web-only rollback to a previous commit:

```bash
./deploy_to_vps.sh --ref <previous-sha> --allow-reset
```

For a Reader Picks rollback, use the same reviewed helper with
`--ref <previous-sha> --allow-reset --with-fetcher`. In either direction,
verify web health, the new fetcher process and the next scheduled cycle.
Do not delete or backfill promotion records.

Do not rsync or copy uncommitted local files directly into production.

### 10b. GitHub Actions Production Deploy

For a more standard audited deploy path, use the manual `Deploy Production` workflow in GitHub Actions.

Required GitHub environment or repository secrets:

- `PROD_HOST`
- `PROD_USER`
- `PROD_SSH_KEY`

Recommended usage:

1. Push the commit you want to deploy.
2. Open GitHub Actions.
3. Run `Deploy Production`.
4. Deploy the exact ref or SHA you want.
5. Leave `restart_fetcher` off for normal web-only deploys.
6. Set `restart_fetcher=true` for Reader Picks code changes after confirming
   ingestion is idle. Leave other optional services untouched.

---

## 🔄 Deployment Updates

When you push code changes:

```bash
cd /home/dailyai/dailyaiwire.news
./deploy_to_vps.sh --ref origin/main
```

---

## 📊 Monitoring Commands

```bash
# Check app status
sudo -n systemctl status dailyaiwire-web.service
sudo -n supervisorctl status dailyaiwire_fetcher
systemctl status dailyaiwire-weekly-newsletter.timer

# View logs
tail -f /home/dailyai/dailyaiwire.news/logs/gunicorn-error.log
tail -f /home/dailyai/dailyaiwire.news/logs/fetcher.log
tail -f /home/dailyai/dailyaiwire.news/logs/supervisor-error.log

# Restart services
sudo -n systemctl restart dailyaiwire-web.service
sudo -n supervisorctl restart dailyaiwire_fetcher
sudo systemctl restart nginx

# Check Nginx
sudo nginx -t
sudo systemctl status nginx
```

---

## 🛡️ Security Checklist

- [ ] Change default SSH port (optional but recommended)
- [ ] Disable root SSH login
- [ ] Setup fail2ban for brute force protection
- [ ] Regular system updates: `apt update && apt upgrade`
- [ ] Monitor logs regularly
- [ ] Backup database daily
- [ ] Validate `/etc/sudoers.d/dailyaiwire-supervisor` with `sudo visudo -cf /etc/sudoers.d/dailyaiwire-supervisor`

---

## 📈 Performance Optimization

### Database Backup Script

Use `scripts/database_backups.py` as `dailyai` on Linux. It uses SQLite's
online backup API so committed changes in the write-ahead log (WAL) are
included without stopping the site. Never copy a live `news.db` on its own.

Check that `/usr/bin/python3` is Python 3.11 or newer (required for
`hashlib.file_digest`). If not, use the installed Python 3.11+ absolute path
in the examples, the crontab and Runbook C. No app imports or keys are needed.

For a new installation, prepare a dedicated private directory before enabling
cron. Check free space for the snapshot, compression and temporary restore.
Run the following as the application account, not root:

```bash
(
  set -eu
  umask 077
  cd /home/dailyai/dailyaiwire.news
  dest=/home/dailyai/backups/database-daily
  mkdir -p "$dest"
  touch "$dest/backup.log"
  chmod 700 "$dest"
  chmod 600 "$dest/backup.log"
  /usr/bin/python3 scripts/database_backups.py backup news.db "$dest" --keep 7
)
```

Each run compresses a snapshot, restores it in a private temporary directory,
checks hashes, schema, table counts and SQLite `integrity_check`, then verifies
the published archive. Retention applies only to this tool's matching daily
archive/manifest pairs. Keep seven **snapshots**, not seven days. For incident
snapshots use a fresh destination as described in Runbook C.

Check the existing `dailyai` crontab first. Use one job only (02:15 UTC on
the production host), not a second copy alongside an older job:

```cron
15 2 * * * cd /home/dailyai/dailyaiwire.news && /usr/bin/python3 scripts/database_backups.py backup news.db /home/dailyai/backups/database-daily --keep 7 >> /home/dailyai/backups/database-daily/backup.log 2>&1
```

Check the private job log for successful completion and the corresponding
archive and manifest. A cron entry or timestamp alone does not prove a
recoverable backup. Investigate nonzero exits, including lock contention,
timeouts, corruption and disk exhaustion. Do not schedule `archive-legacy`:
that separate maintenance command can remove the original cold snapshot.
It stages the pair privately and checks the source and sidecars before and
after publication. If it fails, investigate first. Never delete an existing
archive, manifest or SQLite sidecar just to force a retry.

For manual legacy archival, check the JSON `status` and stderr:

- `archived`: the archive and manifest were verified and cleanup completed.
- `archived_with_warnings` (exit zero): the original was removed, but a
  cleanup step failed. The pair passed a second verification. Do not retry
  archival. Keep both files, inspect any residual sidecars and investigate
  the warning. A failed directory sync means the removal may not survive
  a crash. Recheck the filesystem and run `verify` after resolving the fault.
- Nonzero exit: stop. If the original is gone or its state is uncertain,
  preserve all remaining files for recovery. Do not rerun archival. If the
  original is intact, confirm the fault is fixed and no output pair or
  unexpected sidecars remain before considering a retry.

### Restore Drill and Recovery

Select a trusted `.db.gz` archive and keep its matching `.db.gz.json`
manifest beside it. Set `ARCHIVE` to the absolute archive path. The drill
needs a writable private directory for its temporary restore:

```bash
(
  set -eu
  cd /home/dailyai/dailyaiwire.news
  /usr/bin/python3 scripts/database_backups.py verify "${ARCHIVE:?select a recovery point}"
)
```

The `verify` command removes its temporary database. To retain a verified
copy, use `restore ARCHIVE NEW_DIRECTORY` as shown in
[Runbook C: Database Recovery](INCIDENT_RESPONSE.md#runbook-c-database-recovery).
Both commands check the same archive and database hashes, size, integrity,
schema and row counts. Neither switches the live database. Stop on any
error or missing manifest. Treat a staged copy as private production data.
Never restore a database for a code-only rollback. These local gzip archives
are not encrypted or offsite; they cannot protect against loss of the VPS disk.

---

## 🚨 Troubleshooting

**App won't start:**

```bash
sudo journalctl -u dailyaiwire-web.service -n 100 --no-pager
```

**502 Bad Gateway:**

- Check if Gunicorn is running: `sudo systemctl status dailyaiwire-web.service`
- Check Nginx config: `sudo nginx -t`

**Database locked:**

Identify the writer or long transaction first. Restarting only the web service
does not stop other writers. Do not copy the live main file or delete sidecars.
If a snapshot is needed, use a new private destination as shown in
[Runbook C](INCIDENT_RESPONSE.md#runbook-c-database-recovery), not the daily retention directory.

---

## 📞 Support

For issues, check logs first:

- Gunicorn: `/home/dailyai/dailyaiwire.news/logs/gunicorn-error.log`
- Fetcher: `/home/dailyai/dailyaiwire.news/logs/fetcher.log`
- Supervisor: `/home/dailyai/dailyaiwire.news/logs/supervisor-error.log`
- Nginx: `/var/log/nginx/error.log`
