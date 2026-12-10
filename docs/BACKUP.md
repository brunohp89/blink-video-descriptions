# Backup to Google Drive

Every night at 04:15 `blink-backup.timer` sends an **encrypted** copy of what you need to
rebuild the system to Google Drive:

| What | Where on Drive (encrypted) | Kept |
|---|---|---|
| Settings and secrets: `config.yaml`, `.env`, `web.env`, the cloudflared unit (tunnel token) and `/etc/cloudflared`, the installed `blink-*` units, journald settings, Wi-Fi connections, `fstab`, hostname, boot `config.txt` / `cmdline.txt` | `snapshots/<date>/files.tar.gz` | `keep_days` (30) |
| The database (descriptions, feedback, costs, settings, push subscriptions), copied consistently while the services run | `snapshots/<date>/db.sqlite.gz` | `keep_days` (30) |
| The clips of the last `clip_days` (30) days | `clips/YYYY/MM/DD/` | rolling: older days are removed from Drive, never from the SSD |

Not included: the operating system itself and the code (it is on GitHub), the Sync
Module's drive image (`usb.img`, only a cache of clips already archived), clips older
than `clip_days`.

It runs with `rclone`, through a *crypt* remote: Google stores only encrypted files with
encrypted names. rclone only gets the `drive.file` permission, so it sees **only the
files it created**, nothing else in your Drive.

The outcome of each run is shown in **Diagnostica** (Costi section, under the cleanup
line). If no backup succeeds for `alert_after_days` (3) days, a push alert "Problema:
backup fermo" arrives.

## Setup (once, about 20 minutes)

### 1. Your own Google client ID

rclone's shared Google client ID is being retired during 2026 (rclone docs), so create
your own. It is free.

1. Go to <https://console.cloud.google.com/>, create a project (e.g. `blink-backup`).
2. **APIs & Services → Library**: search "Google Drive API", **Enable**.
3. **Google Auth Platform** (OAuth consent screen):
   - **Branding**: app name `blink-backup`, your email;
   - **Audience**: *External*, add your Gmail address as a test user;
   - **Data access**: add the scope `.../auth/drive.file`;
   - **Clients → Create client**: type **Desktop app**. Copy the **client ID** and the
     **client secret**.
   - **Audience → Publish app** (status "In production"). While the app stays in
     "Testing", Google expires the authorization after 7 days and the backup stops.
     Google may warn that the app is not verified: for your own use click
     *Advanced → Go to blink-backup*.

### 2. Install rclone on the Pi

The Debian trixie package is old (1.60, with open security issues): install the official
one. Check the latest version on <https://rclone.org/downloads/> (1.76.1 in December 2026):

```bash
cd /tmp && curl -fsSLO https://downloads.rclone.org/v1.76.1/rclone-v1.76.1-linux-arm64.deb
sudo apt install ./rclone-v1.76.1-linux-arm64.deb
rclone version
```

Install rclone on the gaming PC too (Windows zip from the same page): it is needed once,
for the Google login, because the Pi has no browser.

### 3. Connect Google Drive (remote `blinkdrive`)

```bash
sudo rclone config
```

`n` (new remote), name `blinkdrive`, storage `drive`, then:

- `client_id` / `client_secret`: the ones from step 1;
- `scope`: **drive.file**;
- `service_account_file`: empty; advanced config: `n`;
- "Use web browser to automatically authenticate?": **n**. rclone prints a command like
  `rclone authorize "drive" "eyJ..."`: run it on the PC (in the folder of `rclone.exe`),
  log in with your Google account in the browser, copy the token block it prints and
  paste it on the Pi;
- shared drive: `n`; keep the remote.

### 4. Add the encryption (remote `blinkcrypt`)

Still in `sudo rclone config`: `n`, name `blinkcrypt`, storage `crypt`, then:

- `remote`: `blinkdrive:blink-backup`
- `filename_encryption`: `standard`; `directory_name_encryption`: `true`
- password: `g` (generate), 256 bits, **accept**; salt (password2): `g` again, accept.

**Save in your password manager now**: the two generated passwords **and** the client
ID and secret of step 1. Without the passwords the backup cannot be decrypted; without
the same client ID a new rclone cannot see the files (the `drive.file` permission is
tied to it). They are in `/root/.config/rclone/rclone.conf` only in obscured form, and
that file is on the Pi you would be restoring.

Test:

```bash
sudo rclone mkdir blinkcrypt:test && sudo rclone lsd blinkcrypt: && sudo rclone rmdir blinkcrypt:test
```

### 5. Turn it on

Add the section to `config.yaml` (defaults shown, see `config.example.yaml`):

```yaml
backup:
  remote: "blinkcrypt:"
  keep_days: 30
  clip_days: 30        # 0 = no clips
```

How much space the clips need: about the size of the last 30 days of the archive,

```bash
sudo sh -c 'du -sh /mnt/ssd/blink-describer/clips/2026/*/* | tail -31'
```

(`sh -c`: the archive is readable only by root, so root must expand the `*`;
the free Google account has 15 GB, shared with Gmail and Photos). With less than
`min_free_gb` (2) free on Drive, the clips are skipped and only settings and database go.
To spare the home upload during the first run, set `bwlimit: "2M"`.

Install the units and run the first backup by hand:

```bash
cd /opt/blink-describer && git pull
sudo install -m 755 deploy/blinkctl /usr/local/bin/blinkctl
sudo cp deploy/systemd/blink-backup.service deploy/systemd/blink-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart blink-describer blink-web
sudo blinkctl backup
sudo systemctl enable --now blink-backup.timer
```

`sudo blinkctl backup` shows the last lines of the log; the first run copies up to 30
days of clips and can take a while. In Drive you see a folder `blink-backup` with
unreadable names: that is the encryption.

## Check a backup

```bash
sudo rclone lsf blinkcrypt:snapshots
sudo rclone ls blinkcrypt:snapshots/2026-12-10
```

## Restore (new SD card, new Pi or lost SSD)

1. Install Raspberry Pi OS and the project as in `docs/PHASE1.md` (code from GitHub),
   then rclone (step 2) and the two remotes (steps 3-4) **with the same client ID and
   the same two passwords** from your password manager (at the password prompts answer
   `y` and type them instead of `g`).
2. Download the latest snapshot:

   ```bash
   sudo rclone lsf blinkcrypt:snapshots
   sudo rclone copy blinkcrypt:snapshots/2026-12-10 /root/restore
   sudo mkdir /root/restore/files && sudo tar -xzf /root/restore/files.tar.gz -C /root/restore/files
   ```

   `/root/restore/files` has the original paths (`opt/blink-describer/.env`,
   `etc/systemd/system/cloudflared.service`, ...). Copy back what you need: always
   `config.yaml`, `.env`, `web.env`, the cloudflared unit; `fstab` and the boot files only
   after comparing them with the new ones (a new SSD has a different UUID).
3. Database, with the services stopped:

   ```bash
   sudo blinkctl stop
   sudo rm -f /mnt/ssd/blink-describer/db.sqlite-wal /mnt/ssd/blink-describer/db.sqlite-shm
   sudo sh -c 'gunzip -c /root/restore/db.sqlite.gz > /mnt/ssd/blink-describer/db.sqlite'
   ```

4. Clips (if the SSD was lost): `sudo rclone copy blinkcrypt:clips /mnt/ssd/blink-describer/clips`.
5. Permissions and start: `sudo bash deploy/harden.sh && sudo blinkctl start`. Delete
   `/root/restore` when done: it holds the secrets in clear.

## Optional: a spare SD card

The backup rebuilds the system on a fresh install in about an hour. To be back in
minutes instead, keep a clone of the SD card: shut the Pi down
(`sudo shutdown -h now`), put the card in the PC and save an image of it with Win32 Disk
Imager ("Read"), then write it to a second card. Redo it after big
changes.
