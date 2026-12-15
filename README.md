# RingCentral Fax API Gateway

A Linux fax gateway that receives SAP print jobs over **LPD (TCP/515)**, preserves the original PJL/PCL stream with **CUPS**, converts the document to PDF with **GhostPDL**, and submits faxes through the **RingCentral Fax API** using a persistent Python worker.

The gateway is designed to replace a legacy RightFax workflow without requiring SAP to change its existing print output.

---

# Architecture

The production design separates **job ingestion** from **fax processing**.

```text
┌─────────┐
│   SAP   │
└────┬────┘
     │ LPR / TCP 515
     ▼
┌─────────────────────────────┐
│ Linux RingCentral Gateway   │
│                             │
│ cups-lpd                    │
│     │                       │
│     ▼                       │
│ CUPS raw queue              │
│     │                       │
│     ▼                       │
│ sapfax backend              │
│     │                       │
│     ├─ Save original job    │
│     │  into pending/        │
│     │                       │
│     └─ Return success       │
│        immediately to CUPS  │
└──────────────┬──────────────┘
               │
               ▼
     /var/spool/ringcentral-fax/
               │
               ▼
          pending/
               │
               ▼
┌─────────────────────────────┐
│ ringcentral-fax-worker      │
│                             │
│ Authenticate once           │
│ Reuse RingCentral session   │
│ Process jobs sequentially   │
│ Pace outbound submissions   │
│ Retry transient failures    │
│                             │
│ process_print_job.py        │
│   ├─ Parse RightFax metadata│
│   ├─ Save PCL               │
│   ├─ GhostPDL → PDF         │
│   └─ Remove routing page    │
└──────────────┬──────────────┘
               │ HTTPS
               ▼
        ┌───────────────┐
        │ RingCentral   │
        │ Fax API       │
        └───────┬───────┘
                │
                ▼
               Fax
```

This design prevents a temporary RingCentral/API problem from disabling the CUPS printer. CUPS only needs to safely persist the incoming SAP print job. The long-running worker handles document conversion and RingCentral submission independently.

---

# Why a Persistent Worker Is Used

The original implementation launched `send_fax.py` as a new process for every print job. Each process authenticated separately with RingCentral, which caused bulk SAP fax batches to hit the RingCentral **Auth** throttling limit.

Observed application limits during testing:

```text
Auth:   5 requests / 60 seconds
Heavy: 10 requests / 60 seconds
```

A bulk test consistently processed five jobs and then received:

```text
POST /restapi/oauth/token
HTTP 429
CMN-301
Request rate exceeded
```

The persistent worker fixes this by authenticating once when the service starts and reusing the same RingCentral SDK/platform session for multiple fax submissions.

A six-fax test produced:

```text
1 x POST /restapi/oauth/token  -> 200
6 x POST /restapi/.../fax     -> 200
```

The worker also spaces fax submissions by approximately seven seconds so normal batch processing remains below the observed Heavy request limit.

## Delivery tracking and busy retries

The worker now waits for confirmed delivery before moving a live job to
`completed/`. It sends one fax at a time per destination and retries final
`SendingFailed / LineBusy` results after 120 seconds, up to five retries.
State and message IDs survive restarts. Uncertain submissions are held for review.

See [delivery tracking, upgrade steps, and reconciliation](docs/delivery-tracking.md)
before upgrading an existing server. The RingCentral application needs Message
Store read access (`ReadMessages`) as well as fax sending access.

## Persistent Session Re-Authentication

The worker initially authenticates with the configured RingCentral ExUser JWT
when the service starts. It then reuses the RingCentral SDK/platform session
for subsequent fax submissions.

If a submission detects an expired or unauthorized OAuth session (for example,
a stale access or refresh token after an extended idle period), the worker:

1. Re-authenticates the existing platform with the configured ExUser JWT.
2. Retries the fax using the newly authenticated session.
3. Defers confirmed authentication/rate-limit rejections; holds ambiguous submissions for review instead of blindly resending.

This is reactive re-authentication: it occurs when RingCentral reports an
authentication failure. The worker does not currently perform a scheduled
seven-day re-authentication while idle. The JWT in `RC_JWT_TOKEN` must belong to
the intended RingCentral ExUser, because that user account owns the outbound
fax submission.

---

# Repository Layout

```text
RingCentral_Fax_API/
├── README.md
├── install.sh
├── requirements.txt
├── process_print_job.py
├── send_fax.py
├── fax_worker.py
├── delivery_queue.py
├── ringcentral-fax-worker.service
├── sapfax
├── .env.example
├── test_sap_fax.txt
├── docs/
│   └── delivery-tracking.md
├── scripts/
│   ├── sam_fax_delivery_check.py
│   └── sam_fax_health_check.sh
└── tests/
```

Production layout:

```text
/opt/ringcentral-fax/
├── .env
├── bin/
│   └── gpdl
├── process_print_job.py
├── send_fax.py
├── fax_worker.py
├── delivery_queue.py
└── venv/

/usr/lib/cups/backend/sapfax
/etc/systemd/system/ringcentral-fax-worker.service
/etc/tmpfiles.d/ringcentral-fax.conf

/var/spool/ringcentral-fax/
├── pending/
├── processing/
├── completed/
├── failed/
└── artifacts/
    ├── *.pcl
    ├── *-full.pdf
    └── *.pdf
```

---

# Incoming SAP Print Format

SAP sends the fax job as a **raw PJL/PCL print stream**, not as a PDF or normal text document.

CUPS uses a raw queue so the original byte stream reaches the gateway without printer-driver conversion.

The PCL stream contains legacy RightFax routing metadata as printable ASCII. A sanitized example:

```text
{{rem}}{{fax 555-555-5555}}
{{rem}}{{contact TEST VENDOR}}
{{rem}}{{owner test@example.com}}
{{rem}}{{winsecid 00000000}}
{{rem}}{{billing 1234567890}}
{{rem}}{{notifyhost success.inc failure.inc sendmail}}
```

Observed fields:

```text
fax         Required destination fax number.
contact     Vendor/contact information.
owner       Legacy RightFax metadata; may be blank.
winsecid    Legacy RightFax/Windows identifier.
billing     PO/job correlation value.
notifyhost  Legacy RightFax notification directive.
```

The `.raw` extension used by CUPS does **not** describe the true document format. It means CUPS preserved the incoming stream. The tested SAP jobs contain PJL followed by PCL.

A typical captured job contains:

```text
@PJL ENTER LANGUAGE=PCL
```

---

# Document Processing

`process_print_job.py` performs the document-processing portion of the workflow.

It:

1. Reads the original SAP PJL/PCL bytes.
2. Extracts the embedded RightFax metadata.
3. Saves a working copy of the original print stream as `.pcl` under `/var/spool/ringcentral-fax/artifacts/`.
4. Uses GhostPDL `gpdl` to render the PCL to a full PDF in `artifacts/`.
5. Removes the legacy RightFax routing page.
6. Writes the cleaned fax PDF to `artifacts/` and returns its path and metadata to the worker.

Artifact filenames use the processing date, billing value, and contact value:

```text
YYYYMMDD-BILLING-CONTACT.pcl
YYYYMMDD-BILLING-CONTACT-full.pdf
YYYYMMDD-BILLING-CONTACT.pdf
```

Metadata values are sanitized before being used in filenames. If the same
filename already exists, a time-based uniqueness suffix is added so one job
cannot overwrite another.

The tested SAP output renders as:

```text
Page 1   RightFax routing metadata
Page 2+  Purchase order / actual fax document
```

The processor refuses to blindly remove page 1 unless expected RightFax metadata is present.

The processor supports both stdin and file-based operation.

Dry-run from a captured file:

```bash
sudo -u lp \
  /opt/ringcentral-fax/venv/bin/python \
  /opt/ringcentral-fax/process_print_job.py \
  --file /path/to/job.raw \
  --no-send
```

Backward-compatible stdin testing:

```bash
sudo -u lp sh -c \
'/opt/ringcentral-fax/venv/bin/python \
 /opt/ringcentral-fax/process_print_job.py \
 --no-send \
 < /path/to/job.raw'
```

Because `fax_worker.py` imports `process_job()` from `process_print_job.py`, restart the persistent worker after changing processor code so it loads the updated module:

```bash
sudo systemctl restart ringcentral-fax-worker
```

`send_fax.py` remains useful as a standalone API diagnostic tool, but the production worker submits faxes directly through its persistent RingCentral session.

---

# Queue and Worker Behavior

The CUPS `sapfax` backend does **not** perform PCL conversion or call RingCentral.

Its job is intentionally small:

```text
Receive complete CUPS job
        ↓
Write temporary file in pending/
        ↓
Atomically rename to *.raw
        ↓
Return exit 0 to CUPS
```

The temporary-file/rename pattern prevents the worker from seeing a partially written SAP job.

The worker then handles:

```text
pending/
   ↓
processing/
   ↓
PCL conversion
   ↓
PDF cleanup
   ↓
RingCentral submission (message ID saved)
   ↓
Delivery monitoring / per-number queue / busy retry
   ↓
Confirmed Sent
   ↓
completed/
```

If processing fails:

```text
processing/
   ↓
failed/
```

A RingCentral failure therefore does not disable the CUPS queue or prevent later SAP print jobs from being accepted.

---

# Installation

The gateway has been tested on RHEL 9.

## 1. Install Required Packages

```bash
sudo dnf install -y \
  cups \
  cups-lpd \
  python3 \
  python3-pip \
  firewalld \
  policycoreutils-python-utils
```

Enable CUPS and LPD:

```bash
sudo systemctl enable --now cups
sudo systemctl enable --now cups-lpd.socket
```

Verify TCP/515:

```bash
sudo ss -lntp | grep ':515'
```

Expected:

```text
LISTEN ... *:515
```

---

## 2. Install the Application

```bash
sudo mkdir -p /opt/ringcentral-fax
sudo mkdir -p /opt/ringcentral-fax/bin
```

Copy the application:

```bash
sudo cp process_print_job.py send_fax.py fax_worker.py delivery_queue.py \
  /opt/ringcentral-fax/
```

Recommended ownership and permissions:

```bash
sudo chown root:lp \
  /opt/ringcentral-fax/process_print_job.py \
  /opt/ringcentral-fax/send_fax.py \
  /opt/ringcentral-fax/fax_worker.py \
  /opt/ringcentral-fax/delivery_queue.py

sudo chmod 750 \
  /opt/ringcentral-fax/process_print_job.py \
  /opt/ringcentral-fax/send_fax.py \
  /opt/ringcentral-fax/fax_worker.py \
  /opt/ringcentral-fax/delivery_queue.py
```

Avoid `chmod 777` on application files.

For administrative editing, use `sudoedit`, an editor through `sudo`, or an ACL for the administrator account.

Example ACL:

```bash
sudo setfacl -m u:ADMINUSER:rwx /opt/ringcentral-fax

sudo setfacl -m u:ADMINUSER:rw \
  /opt/ringcentral-fax/process_print_job.py \
  /opt/ringcentral-fax/send_fax.py \
  /opt/ringcentral-fax/fax_worker.py

sudo setfacl -m d:u:ADMINUSER:rwX /opt/ringcentral-fax
```

Replace `ADMINUSER` with the appropriate administrator account.

---

## 3. Create the Python Environment

```bash
sudo python3 -m venv /opt/ringcentral-fax/venv

sudo /opt/ringcentral-fax/venv/bin/pip install --upgrade pip

sudo /opt/ringcentral-fax/venv/bin/pip install \
  -r requirements.txt
```

The processor requires `pypdf`. If it is not already in `requirements.txt`:

```bash
sudo /opt/ringcentral-fax/venv/bin/pip install pypdf
```

---

## 4. Install GhostPDL

SAP sends PJL/PCL, so the gateway requires GhostPDL with PCL support.

The tested version is:

```text
GhostPDL 10.08.0
```

The tested installation procedure:

```bash
cd /tmp

wget \
  https://github.com/ArtifexSoftware/ghostpdl-downloads/releases/download/gs10080/ghostpdl-10.08.0.tar.gz

tar -xzf ghostpdl-10.08.0.tar.gz

cd ghostpdl-10.08.0

./configure

make
```

Install the compiled `gpdl` executable:

```bash
sudo install -d -o root -g root -m 755 \
  /opt/ringcentral-fax/bin

sudo install -o root -g root -m 755 \
  /tmp/ghostpdl-10.08.0/bin/gpdl \
  /opt/ringcentral-fax/bin/gpdl
```

Verify:

```bash
sudo -u lp /opt/ringcentral-fax/bin/gpdl --version
```

Check linked libraries:

```bash
ldd /opt/ringcentral-fax/bin/gpdl | grep 'not found'
```

No output from the `ldd` command indicates that no linked libraries are missing.

Do not depend on the build under `/tmp`; copy the working executable into the permanent application tree.

---

## 5. Configure RingCentral API Access

The gateway requires both a RingCentral Developer application and a dedicated
RingCentral extension user (ExUser). The application credentials authenticate
the API client, while the ExUser is the RingCentral account context used to
submit fax requests.

Complete these steps in RingCentral before configuring the Linux gateway:

1. Create or identify the dedicated RingCentral ExUser that should own the
   outbound faxes. This user must have the permissions and fax capability
   required by the deployment.
2. Sign in to the RingCentral Developer Console as that ExUser, not as a
   RingCentral administrator or another user.
3. Create the `fax_api` application and associate that ExUser with the
   application. Confirm that production credentials and JWT authentication are
   enabled for the application.
4. Generate the JWT while authenticated as the ExUser and store it securely.
   The application's client ID and client secret identify the API application;
   the JWT identifies the ExUser account context used for fax submission. Do
   not commit the JWT to Git, paste it into tickets, or include it in shell
   history.
5. Confirm that the ExUser can send a fax in RingCentral before testing from
   the Linux host. The API will submit every fax from this ExUser's account.

**Important:** Do not substitute an administrator's credentials or JWT. The
RingCentral ExUser represented by the JWT is the account that sends the fax.
If an administrator JWT is configured, outbound faxes will be sent from that
administrator's RingCentral ExUser account—not from the intended SAP fax user.
The SAP sender does not override the RingCentral account represented by the
JWT.

Record the following deployment values:

```text
RingCentral Developer application: fax_api
RingCentral ExUser:               <dedicated extension user>
Client ID:                        <application client ID>
Client secret:                    <application client secret>
ExUser JWT:                       <JWT for the ExUser>
Server URL:                       https://platform.ringcentral.com
```

The exact RingCentral console labels can change. If the ExUser cannot obtain a
JWT, authenticate, or submit a fax, verify that the user belongs to the same
RingCentral account as the application and that the application is authorized
for that account and fax capability.

### Configure the Linux Gateway

Copy the environment file:

```bash
sudo cp .env.example /opt/ringcentral-fax/.env
sudo vi /opt/ringcentral-fax/.env
```

The current Python code expects variables similar to:

```text
RC_CLIENT_ID=replace_me
RC_CLIENT_SECRET=replace_me
RC_JWT_TOKEN=replace_me
RC_SERVER=https://platform.ringcentral.com
```

Protect the credentials:

```bash
sudo chown root:lp /opt/ringcentral-fax/.env
sudo chmod 640 /opt/ringcentral-fax/.env
```

Verify that the worker account can read the file:

```bash
sudo -u lp test -r /opt/ringcentral-fax/.env \
  && echo "ENV readable" \
  || echo "ENV NOT readable"
```

Never commit `.env` or production credentials to Git.

---

## 6. Create the Fax Queue Directories

```bash
sudo mkdir -p \
  /var/spool/ringcentral-fax/pending \
  /var/spool/ringcentral-fax/processing \
  /var/spool/ringcentral-fax/completed \
  /var/spool/ringcentral-fax/failed \
  /var/spool/ringcentral-fax/artifacts
```

Set ownership and permissions:

```bash
sudo chown -R lp:lp \
  /var/spool/ringcentral-fax/pending \
  /var/spool/ringcentral-fax/processing \
  /var/spool/ringcentral-fax/completed \
  /var/spool/ringcentral-fax/failed \
  /var/spool/ringcentral-fax/artifacts

sudo chmod 750 \
  /var/spool/ringcentral-fax/pending \
  /var/spool/ringcentral-fax/processing \
  /var/spool/ringcentral-fax/completed \
  /var/spool/ringcentral-fax/failed \
  /var/spool/ringcentral-fax/artifacts
```

Configure SELinux:

```bash
sudo semanage fcontext -a -t print_spool_t \
  '/var/spool/ringcentral-fax(/.*)?'

sudo restorecon -Rv /var/spool/ringcentral-fax
```

Verify:

```bash
sudo ls -ldZ \
  /var/spool/ringcentral-fax/{pending,processing,completed,failed,artifacts}
```

The SELinux type should be:

```text
print_spool_t
```

Verify `lp` can write:

```bash
sudo -u lp touch \
  /var/spool/ringcentral-fax/pending/test-write

sudo -u lp rm \
  /var/spool/ringcentral-fax/pending/test-write
```

---

## 7. Install the CUPS Backend

Install the asynchronous `sapfax` backend:

```bash
sudo install -o root -g root -m 755 \
  sapfax \
  /usr/lib/cups/backend/sapfax
```

Restore its SELinux context:

```bash
sudo restorecon -v /usr/lib/cups/backend/sapfax
```

Syntax check:

```bash
sudo bash -n /usr/lib/cups/backend/sapfax
```

Verify that CUPS can query the backend:

```bash
sudo -u lp /usr/lib/cups/backend/sapfax
```

Expected:

```text
direct sapfax "Unknown" "SAP RingCentral Fax Queue Backend"
```

---

## 8. Create the CUPS Queue

Production example:

```bash
sudo lpadmin \
  -p sap_rfax \
  -E \
  -v sapfax:/ \
  -m raw
```

Verify:

```bash
lpstat -v sap_rfax
lpstat -p sap_rfax -l
```

Expected:

```text
device for sap_rfax: sapfax:/
printer sap_rfax is idle. enabled ...
```

Testing environments may use a queue such as:

```text
sap_rfax_test
```

Substitute the actual queue name in all CUPS commands.

---

## 9. Install the Persistent Worker Service

Install the service:

```bash
sudo cp ringcentral-fax-worker.service \
  /etc/systemd/system/ringcentral-fax-worker.service
```

Reload systemd:

```bash
sudo systemctl daemon-reload
```

Enable and start the worker:

```bash
sudo systemctl enable --now ringcentral-fax-worker
```

Verify:

```bash
systemctl status ringcentral-fax-worker
```

Expected:

```text
Active: active (running)
```

Watch the worker:

```bash
sudo journalctl -u ringcentral-fax-worker -f
```

At startup the worker should authenticate once:

```text
Creating RingCentral SDK session...
Authenticating to RingCentral...
RingCentral authentication successful.
```

---

# Example systemd Service

`ringcentral-fax-worker.service`:

```ini
[Unit]
Description=RingCentral Fax Queue Worker
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=lp
Group=lp
WorkingDirectory=/opt/ringcentral-fax

ExecStart=/opt/ringcentral-fax/venv/bin/python /opt/ringcentral-fax/fax_worker.py --send

Restart=on-failure
RestartSec=5

StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

---

# Firewall

LPD uses TCP/515.

For temporary testing:

```bash
sudo firewall-cmd --add-port=515/tcp
```

For production, restrict access to the authorized SAP/Linux print server:

```bash
sudo firewall-cmd --permanent \
  --add-rich-rule='rule family="ipv4" source address="192.0.2.10/32" port port="515" protocol="tcp" accept'

sudo firewall-cmd --reload
```

Replace `192.0.2.10` with the actual source print-server address.

---

# Spool Retention and Cleanup

The gateway uses **systemd-tmpfiles** for automatic spool cleanup.

Configuration:

```text
/etc/tmpfiles.d/ringcentral-fax.conf
```

Recommended production rule:

```text
# RingCentral Fax spool structure

d /var/spool/ringcentral-fax 0750 lp lp -
d /var/spool/ringcentral-fax/pending 0750 lp lp -
d /var/spool/ringcentral-fax/processing 0750 lp lp -
d /var/spool/ringcentral-fax/completed 0750 lp lp -
d /var/spool/ringcentral-fax/failed 0750 lp lp -
d /var/spool/ringcentral-fax/artifacts 0750 lp lp -

# Completed jobs: keep for 7 days
e /var/spool/ringcentral-fax/completed - - - 7d

# Generated PCL/PDF artifacts: keep for 7 days
e /var/spool/ringcentral-fax/artifacts - - - 7d

# Failed jobs: keep longer for troubleshooting
e /var/spool/ringcentral-fax/failed - - - 30d
```

Retention behavior:

```text
pending/      no automatic cleanup
processing/   no automatic cleanup
completed/    7 days
failed/       30 days
artifacts/    7 days
```

`pending/` and `processing/` are intentionally excluded from age-based cleanup so an unsent fax cannot disappear simply because it has been waiting too long. Jobs in those directories should remain visible until the worker processes them or an administrator intentionally resolves them.

`completed/` contains the original queued job after confirmed delivery in live mode. `artifacts/` contains generated working files such as the PCL copy, GhostPDL full PDF, and cleaned fax PDF. `failed/` is retained longer to allow troubleshooting and controlled retry.

Verify the installed rule:

```bash
sudo cat /etc/tmpfiles.d/ringcentral-fax.conf
```

Apply directory creation/permissions from the rule:

```bash
sudo systemd-tmpfiles --create \
  /etc/tmpfiles.d/ringcentral-fax.conf
```

Verify the periodic cleanup timer:

```bash
systemctl status systemd-tmpfiles-clean.timer
systemctl list-timers systemd-tmpfiles-clean.timer
```

Run the configured cleanup manually:

```bash
sudo systemd-tmpfiles --clean \
  /etc/tmpfiles.d/ringcentral-fax.conf
```

Only files eligible under the configured age rules should be removed.


# Testing

## Test 1 — Standalone RingCentral API

Use a known PDF:

```bash
sudo -u lp \
  /opt/ringcentral-fax/venv/bin/python \
  /opt/ringcentral-fax/send_fax.py \
  --to 555-555-5555 \
  --file /path/to/test_fax.pdf \
  --cover 0 \
  --wait
```

This verifies credentials, network access, and basic RingCentral fax API functionality.

---

## Test 2 — PCL Processor Dry Run

```bash
sudo -u lp \
  /opt/ringcentral-fax/venv/bin/python \
  /opt/ringcentral-fax/process_print_job.py \
  --file /path/to/captured-job.raw \
  --no-send
```

Expected output includes:

```text
RightFax routing metadata detected.
Converting PCL to PDF...
Rendered PDF: /var/spool/ringcentral-fax/artifacts/...
Removing RightFax routing page...
Fax PDF: /var/spool/ringcentral-fax/artifacts/...
DRY RUN SUCCESS
```

Generated `.pcl`, `-full.pdf`, and cleaned `.pdf` files should appear under:

```text
/var/spool/ringcentral-fax/artifacts/
```

---

## Test 3 — Worker Dry Run

Copy a known job into `pending/`:

```bash
sudo cp /path/to/captured-job.raw \
  /var/spool/ringcentral-fax/pending/test-worker.raw

sudo chown lp:lp \
  /var/spool/ringcentral-fax/pending/test-worker.raw
```

Process one job without sending:

```bash
sudo -u lp \
  /opt/ringcentral-fax/venv/bin/python \
  /opt/ringcentral-fax/fax_worker.py \
  --once
```

The original job is converted and returned to `pending/`; a dry run does not
send or mark it delivered. Stop the service before running this diagnostic.

---

## Test 4 — One Live Worker Fax

Stop the service before this one-shot diagnostic. `--once --send` runs one
scheduler cycle, leaving the accepted job in `processing/` with its message ID.
Restart the service to monitor delivery; only confirmed `Sent` moves it to
`completed/`.

Place one safe test job in `pending/`, then:

```bash
sudo -u lp \
  /opt/ringcentral-fax/venv/bin/python \
  /opt/ringcentral-fax/fax_worker.py \
  --once \
  --send
```

Expected RingCentral API behavior:

```text
POST /restapi/oauth/token       200
POST /restapi/.../fax           200
```

---

## Test 5 — Persistent Session / Bulk Worker Test

Queue several safe test jobs and run:

```bash
sudo -u lp \
  /opt/ringcentral-fax/venv/bin/python \
  /opt/ringcentral-fax/fax_worker.py \
  --send
```

The worker should authenticate once and send all queued jobs using the same session.

A validated six-job test produced:

```text
1 OAuth token request
6 successful fax submissions
0 Auth 429 errors
```

---

## Test 6 — Full SAP → CUPS → Worker Path

Watch CUPS:

```bash
sudo journalctl -u cups -f
```

Watch the worker:

```bash
sudo journalctl -u ringcentral-fax-worker -f
```

Have SAP send one controlled fax job.

Expected behavior:

```text
SAP
 ↓
LPD/515
 ↓
CUPS
 ↓
sapfax
 ↓
pending/
 ↓
CUPS marks print job complete
 ↓
worker claims job
 ↓
processing/
 ↓
PCL → PDF
 ↓
RingCentral submission
 ↓
Delivery monitoring (retry final LineBusy)
 ↓
Confirmed Sent
 ↓
completed/
```

The CUPS queue should clear independently of the RingCentral processing time.

---

# Monitoring

## Worker Status

```bash
systemctl status ringcentral-fax-worker
```

## Worker Logs

```bash
sudo journalctl -u ringcentral-fax-worker -f
```

Recent worker activity:

```bash
sudo journalctl \
  -u ringcentral-fax-worker \
  --since "30 minutes ago" \
  --no-pager
```

## CUPS Status

```bash
systemctl is-active cups
systemctl is-active cups-lpd.socket

lpstat -v sap_rfax
lpstat -p sap_rfax -l
lpstat -o sap_rfax
```

## Queue Directories

```bash
sudo find /var/spool/ringcentral-fax \
  -maxdepth 2 \
  -type f \
  \( -path '*/pending/*' \
     -o -path '*/processing/*' \
     -o -path '*/completed/*' \
     -o -path '*/failed/*' \) \
  -ls
```

Quick interactive view:

```bash
watch -n 1 '
echo "=== PENDING ==="
ls -1 /var/spool/ringcentral-fax/pending 2>/dev/null
echo
echo "=== PROCESSING ==="
ls -1 /var/spool/ringcentral-fax/processing 2>/dev/null
echo
echo "=== COMPLETED ==="
ls -1 /var/spool/ringcentral-fax/completed 2>/dev/null | tail -10
echo
echo "=== FAILED ==="
ls -1 /var/spool/ringcentral-fax/failed 2>/dev/null
'
```

## Service and Queue Health (SolarWinds SAM)

[`scripts/sam_fax_health_check.sh`](scripts/sam_fax_health_check.sh) is the
source-of-record copy of the bash check for a SolarWinds SAM **Linux/Unix Script
Monitor** covering the local services and CUPS queue. Configure:

```text
Script Arguments: /bin/bash ${SCRIPT}
```

It checks `cups.service`, `ringcentral-fax-worker.service`, and the CUPS queue
named in the script (shown as `sap_rfax_test`; substitute the deployed queue
name such as `sap_rfax` if different). The script has no hostname, IP address,
company name, or credentials built in; it queries the local host with `lpstat
-h localhost` and relies on SAM's node configuration for SSH connectivity.

It always exits 0 and emits:

```text
CUPS          0=active, 1=not active
RingCentral   0=active, 1=not active
FaxQueue      0=enabled, 1=disabled or status unavailable
```

Set each statistic's Critical threshold to `> 0` (or Warning `> 0` if you only
want notification). Expected healthy output:

```text
Statistic.CUPS: 0
Message.CUPS: cups.service is active
Statistic.RingCentral: 0
Message.RingCentral: ringcentral-fax-worker.service is active
Statistic.FaxQueue: 0
Message.FaxQueue: sap_rfax_test is enabled
```

## Delivery-State Holds (SolarWinds SAM)

CUPS, worker-service, and queue-directory checks can all be green while one
destination is held in `delivery-state/queue.sqlite3`. The read-only script in
[`scripts/sam_fax_delivery_check.py`](scripts/sam_fax_delivery_check.py) backs a
SolarWinds SAM **Linux/Unix Script Monitor** (SSH Script Monitor) for that state.
The version-controlled file is the source of record; SAM stores a copy in the
monitor's Script Body.

Configure the monitor:

```text
Script Arguments: /usr/bin/python3 ${SCRIPT}
```

The script has no hostname, IP address, company name, credentials, or
destination numbers built in. Deployment details stay in SAM's node and
credential configuration. At runtime it prints job filenames, recipients,
message IDs, and details for held jobs into SAM's script output, so treat that
output as operational data.

Create a dedicated read-only monitoring account (or use an existing SAM SSH
account) and grant only traversal on the spool path plus read access to the
database and state directory:

```bash
sudo setfacl -m u:SAM_ACCOUNT:--x /var/spool/ringcentral-fax
sudo setfacl -m u:SAM_ACCOUNT:--x /var/spool/ringcentral-fax/delivery-state
sudo setfacl -m u:SAM_ACCOUNT:r-- /var/spool/ringcentral-fax/delivery-state/queue.sqlite3
sudo setfacl -d -m u:SAM_ACCOUNT:r-- /var/spool/ringcentral-fax/delivery-state
```

If SQLite WAL/SHM files already exist in `delivery-state/`, grant the account
read access to those too. The script opens SQLite with `mode=ro` and only calls
`systemctl`/`pgrep` to check whether the worker is active; it sends, edits, and
deletes nothing.

The script always exits 0 and emits these `Statistic.*` / `Message.*` pairs:

```text
severity       0=OK, 1=Warning, 2=Critical
review         count of unfinished jobs in state=review
blocked        ready/retry jobs behind an older review job for the same number
stalled        ready/retry jobs older than 15 minutes with no fax in flight for that number
               (active/submitting, or a retry due within the 15-minute grace period)
workerDown     1 when the worker service/process is not active
activeTrouble  active jobs queued over 30 minutes or reporting unavailable status
```

Set SAM thresholds to let those statistics drive component status:

```text
severity       Warning > 0, Critical > 1
review         Critical > 0
workerDown     Critical > 0
blocked        Warning > 0 (or Critical)
stalled        Warning > 0
activeTrouble  Warning > 0
```

Apply the template as a separate Application Monitor (do not override the
existing CUPS/RingCentral/queue monitor), then create an alert rule scoped to
that node and component. Include Warning in the trigger if stall/backlog alerts
are wanted, and set a reset condition such as `Component Status is equal to Up`.

Healthy output looks like:

```text
Statistic.severity: 0
Message.severity: OK - no holds, worker active
Statistic.review: 0
Statistic.blocked: 0
Statistic.stalled: 0
Statistic.workerDown: 0
Statistic.activeTrouble: 0
```

---

# Troubleshooting

## Worker Is Not Running

```bash
systemctl status ringcentral-fax-worker
sudo journalctl -u ringcentral-fax-worker -n 100 --no-pager
```

Restart:

```bash
sudo systemctl restart ringcentral-fax-worker
```

---

## Job Is Stuck in `pending/`

Verify the worker is active:

```bash
systemctl is-active ringcentral-fax-worker
```

Check permissions:

```bash
sudo ls -ldZ \
  /var/spool/ringcentral-fax/pending \
  /var/spool/ringcentral-fax/processing
```

Test worker access:

```bash
sudo -u lp test -r \
  /var/spool/ringcentral-fax/pending/<job>.raw \
  && echo readable
```

---

## Job Is in `failed/`

Review the worker log:

```bash
sudo journalctl \
  -u ringcentral-fax-worker \
  --since "30 minutes ago" \
  --no-pager
```

Inspect metadata:

```bash
sudo strings /var/spool/ringcentral-fax/failed/<job>.raw |
grep -E '\{\{(fax|contact|owner|winsecid|billing|notifyhost)'
```

Dry-run the processor:

```bash
sudo -u lp \
  /opt/ringcentral-fax/venv/bin/python \
  /opt/ringcentral-fax/process_print_job.py \
  --file /var/spool/ringcentral-fax/failed/<job>.raw \
  --no-send
```

---

## One Fax Number Stopped While Others Work

The worker submits one fax at a time per normalized destination. If a
submission fails ambiguously (for example, `ApiException (HTTP 520)`, a timeout,
or a connection loss during the POST), the job is put in `state='review'` with
no message ID and is deliberately **not retried** to avoid duplicate faxes.
That held job keeps the destination lock, so every later `ready` job for the
same number waits silently while other destinations continue normally.

Confirm the hold with a read-only query (safe while the worker is running):

```bash
sudo python3 - <<'PY'
import sqlite3
db = sqlite3.connect(
    "file:/var/spool/ringcentral-fax/delivery-state/queue.sqlite3?mode=ro",
    uri=True, timeout=5)
for row in db.execute("""
    select recipient, job, state, attempts, ifnull(message_id, '-'), detail
    from jobs
    where state not in ('completed', 'failed')
    order by recipient, rowid
"""):
    print(row)
PY
```

Look for a row with `state='review'`, usually `message_id` empty and detail
`Submission uncertain: ...`. Check the worker log for the original event:

```bash
sudo journalctl \
  -u ringcentral-fax-worker \
  --since "24 hours ago" \
  --no-pager |
grep -E 'REVIEW|Status unavailable|SUBMITTED|DELIVERED|FAILED'
```

To resolve it, verify the held fax in RingCentral using destination, submission
time, and document/PO identity (not destination alone). Stop the worker, then
reconcile the exact job filename:

```bash
sudo systemctl stop ringcentral-fax-worker

sudo -u lp /opt/ringcentral-fax/venv/bin/python \
  /opt/ringcentral-fax/delivery_queue.py \
  --job EXACT_JOB_FILENAME --confirmed-failed

sudo systemctl start ringcentral-fax-worker
```

If the fax was delivered, use `--confirmed-sent` instead, or
`--message-id VERIFIED_NUMERIC_MESSAGE_ID` to resume monitoring. See
[delivery tracking and reconciliation](docs/delivery-tracking.md) for details.

**Do not delete rows from `queue.sqlite3`** and **do not copy a raw job back
into `pending/`** to force a resend. Reusing an existing job filename can cause
a `UNIQUE constraint failed` loop on every worker start; reprint from SAP as a
new job with a new filename. Also note that the gateway does not deduplicate by
PO content: duplicate SAP prints are sent as separate faxes unless cancelled
before submission.

---

## Verify a Backlog Drained

Use read-only queries to check whether a destination has unfinished work:

```bash
sudo python3 - <<'PY'
import sqlite3
db = sqlite3.connect(
    "file:/var/spool/ringcentral-fax/delivery-state/queue.sqlite3?mode=ro",
    uri=True, timeout=5)
print("unfinished by recipient and state:")
for row in db.execute("""
    select recipient, state, count(*)
    from jobs
    where state not in ('completed', 'failed')
    group by recipient, state
    order by recipient, state
"""):
    print(row)
print("\nunfinished rows:")
for row in db.execute("""
    select recipient, job, state, attempts, ifnull(message_id, '-'),
           datetime(nullif(submitted, 0), 'unixepoch', 'localtime'), detail
    from jobs
    where state not in ('completed', 'failed')
    order by recipient, rowid
"""):
    print(row)
PY
```

A drained destination has no unfinished rows. For the historical batch, confirm
`completed` means RingCentral reported `Sent` (the gateway cannot independently
prove the receiving fax machine printed it), and inspect every `failed` row —
failed jobs need business follow-up, normally a new SAP reprint. To cancel a
duplicate that is provably still `ready` with `attempts=0`, no `message_id`,
and no `submitted` timestamp, stop the worker and use a reviewed offline
procedure or reconciliation command; never raw-delete database rows.

---

## RingCentral HTTP 429

The persistent worker should prevent repeated OAuth authentication during normal batches.

If the RingCentral API still returns `429`, inspect the worker log and RingCentral developer-console request history.

The worker is designed to identify common rate-limit indicators, wait before retrying, and pace normal fax submissions.

Do not repeatedly restart the worker during an active penalty interval unless necessary, because a restart causes a new authentication request.

---

## RingCentral HTTP 5xx / HTTP 520

A 5xx response such as `ApiException (HTTP 520)` is an HTTP response from
RingCentral or its edge provider; it is not proof of a local internet outage.
The outcome of the fax POST is ambiguous: RingCentral may or may not have
accepted the submission. That is why the worker holds the job in `review`
instead of retrying automatically. Check RingCentral outbound fax history and
reconcile the held job as described above and in
[delivery tracking](docs/delivery-tracking.md).

---

## CUPS Queue Disabled

With the asynchronous backend, RingCentral/API failures should no longer disable CUPS.

If the CUPS printer itself becomes disabled:

```bash
lpstat -p sap_rfax -l
lpstat -o sap_rfax
```

After correcting the underlying CUPS/backend problem:

```bash
sudo cupsenable sap_rfax
sudo cupsaccept sap_rfax
```

Do not automatically cancel queued jobs unless they are known duplicates or should not be transmitted.

---

## Nothing Reaches TCP/515

```bash
sudo ss -lntp | grep ':515'
sudo firewall-cmd --list-all
sudo tcpdump -nni any 'tcp port 515'
```

If no traffic reaches TCP/515, troubleshoot the upstream print server, routing, network ACLs, or host firewall.

---

## Inspect an Original SAP Job

```bash
sudo file /path/to/job.raw
sudo xxd -l 512 /path/to/job.raw
```

Look for:

```text
@PJL ENTER LANGUAGE=PCL
```

Metadata can be inspected with:

```bash
sudo strings /path/to/job.raw |
grep -E '\{\{(fax|contact|owner|winsecid|billing|notifyhost)'
```

---

## GhostPDL Problems

```bash
sudo -u lp /opt/ringcentral-fax/bin/gpdl --version
ldd /opt/ringcentral-fax/bin/gpdl | grep 'not found'
namei -l /opt/ringcentral-fax/bin/gpdl
```

Check SELinux:

```bash
sudo ausearch -m AVC,USER_AVC -ts recent
```

Keep SELinux enforcing and troubleshoot the actual denial rather than permanently disabling SELinux.

---

# CUPS Compatibility

The gateway currently depends on:

- `cups-lpd`
- a CUPS raw queue
- a traditional custom backend

The validated CUPS build is:

```text
CUPS 2.3.3op2-39.el9_8
```

These are legacy CUPS mechanisms, so major CUPS upgrades should be tested before deployment.

## Optional CUPS Version Hold

Under the existing `[main]` section of:

```text
/etc/dnf/dnf.conf
```

add:

```ini
# CUPS held at known-working version for SAP -> RingCentral fax gateway.
# Validate the complete fax pipeline before allowing CUPS upgrades.
excludepkgs=cups*
```

Record the known-good package set:

```bash
rpm -qa | grep '^cups' | sort |
sudo tee /opt/ringcentral-fax/cups-known-good-versions.txt
```

Before removing the hold, validate:

```text
SAP
 ↓
LPD/515
 ↓
CUPS
 ↓
sapfax
 ↓
pending/
 ↓
worker
 ↓
PCL → PDF
 ↓
RingCentral
```

## Long-Term CUPS Migration Path

If a future CUPS release removes raw queues or traditional backends, the intended migration is:

```text
SAP
 ↓ LPD/TCP 515
dedicated LPD receiver
 ↓
pending/
 ↓
ringcentral-fax-worker
 ↓
process_print_job.py
 ↓
GhostPDL
 ↓
RingCentral
```

Because the fax processing and RingCentral submission are already separated from CUPS, replacing the CUPS/LPD ingestion layer should not require redesigning the worker or document-processing pipeline.

---

# Security

For production:

- Restrict TCP/515 to authorized source systems.
- Keep SELinux enforcing.
- Protect `/opt/ringcentral-fax/.env`.
- Never commit JWTs, client secrets, or `.env`.
- Run the worker as `lp`, not root.
- Keep application files non-world-writable.
- Treat raw PCL files and generated PDFs as sensitive business documents.
- Review failed jobs rather than silently discarding them.
- Define retention appropriate for purchase-order data.
- Monitor the worker service and failed queue.
- Validate CUPS compatibility before major upgrades.
- Rotate RingCentral credentials according to organizational policy.

---

# `.gitignore`

Recommended:

```gitignore
.env
venv/
.venv/
__pycache__/
*.py[cod]
*.log
*.raw
*.pcl
*.pdf
```

Do not commit production fax documents, raw spool captures, RingCentral credentials, JWTs, client secrets, or other sensitive data.
