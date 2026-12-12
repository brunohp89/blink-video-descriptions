# Phase 0b: Raspberry Pi 4 as the Sync Module 2 USB drive

Goal: prove that the Sync Module 2 (SM2) accepts the Pi 4 as its Local Storage USB drive, writes clips into the backing image on the SSD, and that the Pi can read them reliably. No public report of Pi 4 + SM2 exists, so this is a go/no-go test.

Steps marked **(destructive)** erase data: read them twice.

## Findings (2026-12-07 to 2026-12-10, phase closed)

- **The SM2 accepts the Pi 4 gadget.** With an empty, unpartitioned sparse image the Blink app asked to format the drive and, after the fixes below, formatted it: Local Storage shows "USB drive connected" for 4 cameras.
- **Cable:** the first USB-C to USB-A cable was charge-only; nothing enumerated. `cat /sys/class/udc/*/state` is the quickest check: `configured` means the SM2 sees the Pi.
- **Samsung T7 SSD dropped offline under the formatting load** (`device offline error, dev sda`, `JBD2: I/O error`, `USB disconnect`), with no under-voltage (`get_throttled=0x0`). Fixed by disabling UAS for the T7: append `usb-storage.quirks=<VID>:<PID>:u` (from `lsusb`) to `/boot/firmware/cmdline.txt`, reboot, check `dmesg` for "UAS is ignored". After an SSD drop, delete and recreate the backing image before retrying.
- **Blink app "Codice stato: 0"** during formatting was the visible symptom of the SSD dropping, not an app problem.
- **Clip path format and UTC confirmed** on real clips: `blink/26-12/26-12-08/01-27-06_Garage_001.mp4` was recorded at 20:27 local time (EST), so file names carry UTC; sequence numbers restart at 001 on a new drive.
- **Latency (2 clips, Garage, 3 s scan interval):** clip first visible 15-17 s after the recording start, complete and readable (`STABLE`) 18.5-21 s after it, i.e. 13-17 s after the clip ends. The SM2 writes each clip after it finishes recording. Well under the 60 s criterion.
- **Robustness, Pi reboot: passed** (2026-12-08). With `blink-gadget.service` enabled, the gadget came back by itself after `sudo reboot`; the Blink app showed the drive connected without a format prompt and new clips arrived.
- **Robustness, gadget down/up: passed** (2026-12-08). After `gadget down`, 30 s, `gadget up`, the SM2 saw the drive again without a format prompt and new clips arrived. While the gadget was down the Blink app showed "Insert USB drive", exactly as with no drive plugged in. **Clips recorded while the gadget is down are lost**: tested by triggering a camera during a 1-minute `gadget down`; the clip never appeared after `gadget up`. The SM2 does not buffer them.
- **Robustness, SM2 power cycle: passed** (2026-12-08). After 10 s without power the SM2 came back with the drive connected, no format prompt, new clips arriving.
- **Robustness, cleanup cycle: passed** (2026-12-08). `gadget down`, read-write loop mount, one clip deleted, `fsck.exfat -n`, `gadget up`: no format prompt, the deleted clip disappeared from the app, new clips arrived. Stop the monitor before writing to the image. `fsck.exfat -n` reported `clean. directories 7, files 8` after the delete.
- **Sequence numbers are not unique per camera.** Deck clips went `_003` ... `_007`, then restarted at `_001` after the SM2 power cycle; `_001`/`_002` of the first run never appeared (likely recorded during gadget-down tests). Hypothesis to confirm: the SM2 keeps the counter in RAM and increments it even when the clip cannot be written, so gaps may reveal lost clips until the next SM2 restart. The ingest ledger must key clips by full relative path plus size and mtime (as planned), never by camera and sequence alone.
- **24 h soak (2026-12-08/09): one SSD dropout.** Power stayed clean for the whole run (`get_throttled=0x0` after 24 h uptime) and the monitor CSV (9 clips) gave a stable delay of median 17 s, p95 18 s, max 21 s. But at 15:15 on 2026-12-08, about 6 h into the run and with UAS already disabled, the T7 dropped (`Buffer I/O error on dev sda1`, `JBD2: I/O error`, USB re-enumeration 11 s later); systemd stopped the gadget, the pipeline and the web app with the mount, and nothing restarted them until a manual start at 15:22 (clips of those 7 minutes lost). The T7 was on a USB 2 port (480M). No further error in the following 18 h. Mitigations: `blink-watchdog.timer` (restarts everything within ~15 s once the disk is back, pushes "Sistema fermo"/"Sistema ripristinato") and moving the T7 to a USB 3 port with the Samsung cable. A final 24 h run after the move closes the item (`sudo .venv/bin/python -m blink_describer.report`: no kernel disk errors, no watchdog interventions).
- **Final run: passed** (2026-12-10). After the reboot of 2026-12-09 10:16, 23 h with `throttled=0x0`, no disk or USB kernel errors, no watchdog intervention, 121 clips on 12-09 (longest daytime gap 2.2 h). The T7 still runs at 480M on a USB 2 cable: a USB 3 cable stays recommended. Phase 0b closed.
- **Watchdog, simulated SSD loss: passed** (2026-12-09). `sudo systemctl stop mnt-ssd.mount` stopped the gadget, the pipeline and the web app; the watchdog remounted the SSD, restarted everything and the phones got "Sistema ripristinato".
- **USB link of the T7 is 480M even in a USB 3 port**: the white cable in use is USB 2 only. Prime suspect for the dropout (not proven with one event); a USB 3.x / 10 Gbps cable is the cheap fix and should show `5000M` on `Bus 002` in `lsusb -t`. **Done 2026-12-12:** USB 3 cable fitted, link at `5000M`. One of the two blue ports would not bring the link up (`usb2-port1: Cannot enable. Maybe the USB cable is bad?`, the disk not seen at all); the other works. Keep the T7 on the working blue port; the Pi health checks alert on disk errors or repeated SSD reconnections.
- Raspberry Pi OS must be 64-bit (`dpkg --print-architecture` = `arm64`); on 32-bit, uv picked an armv7 Python without wheels for compiled dependencies.

## 0. What you need

- Raspberry Pi 4 with Raspberry Pi OS Lite 64-bit on the SD card, network and SSH.
- Samsung SSD on a blue USB 3 port.
- Official 5V/3A USB-C PSU, the GODIYMODULES splitter, a short 3 A USB-C to USB-C cable, a USB-C to USB-A **data** cable.
- A multimeter or a USB power meter.
- The Blink app on the phone; the current USB stick in the SM2.

## 1. Base setup

```bash
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y git ffmpeg exfatprogs
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Log out and back in (for `uv` on the PATH), then install the project in `/opt/blink-describer`:

```bash
sudo mkdir -p /opt/blink-describer && sudo chown "$USER" /opt/blink-describer
git clone https://github.com/brunohp89/blink-video-descriptions.git /opt/blink-describer
cd /opt/blink-describer && uv sync
```

If the repository is private, `git clone` asks for credentials: use a GitHub personal access token as the password, or `gh auth login` first.

## 2. SSD

Find the SSD (look at size and model):

```bash
lsblk -o NAME,SIZE,MODEL,FSTYPE,MOUNTPOINT
```

**(destructive)** Only if the SSD is new or holds nothing you need, format it as ext4. Replace `sdX` with the right device; a wrong letter erases another disk.

```bash
sudo mkfs.ext4 -L blinkssd /dev/sdX
```

Mount it at boot by label, with `nofail` so a missing SSD does not block booting:

```bash
sudo mkdir -p /mnt/ssd
echo 'LABEL=blinkssd /mnt/ssd ext4 defaults,noatime,nofail 0 2' | sudo tee -a /etc/fstab
sudo mount -a && df -h /mnt/ssd
```

Check for UAS errors with this SSD:

```bash
sudo dmesg | grep -iE "uas|reset|error" | tail -20
```

If you see repeated resets, add `usb-storage.quirks=<VID>:<PID>:u` to `/boot/firmware/cmdline.txt` (IDs from `lsusb`) and reboot.

## 3. USB device mode

Append the line in `deploy/boot/config.txt.snippet` to `/boot/firmware/config.txt` under `[all]`, then reboot:

```bash
echo 'dtoverlay=dwc2,dr_mode=peripheral' | sudo tee -a /boot/firmware/config.txt
sudo reboot
```

After the reboot a USB device controller must exist (name like `fe980000.usb`):

```bash
ls /sys/class/udc
```

## 4. Backing image and gadget, without the SM2

```bash
cd /opt/blink-describer
sudo .venv/bin/python -m blink_describer.gadget create-image   # 16 GB sparse file, not formatted
sudo .venv/bin/python -m blink_describer.gadget up
sudo .venv/bin/python -m blink_describer.gadget status
sudo .venv/bin/python -m blink_describer.gadget down
```

`status` must show the UDC and `/mnt/ssd/blink/usb.img`. The script never formats the image: the SM2 does it from the Blink app.

## 5. Splitter safety check

The SM2 must not receive power from the Pi's PSU, and must not feed power to the Pi.

1. Connect only the PSU to the splitter `POWER` port.
2. Measure the voltage on the data-only `HOST/PC` port (or on the USB-A end of the data cable): **it must be about 0 V**. If you read ~5 V, stop: do not connect the SM2.
3. Wiring: PSU -> splitter `POWER`; splitter `DEVICE` -> Pi USB-C (3 A cable); splitter `HOST/PC` -> SM2 USB-A (data cable). Port names vary by brand: follow the board labels.
4. Check that the Pi is powered correctly: `vcgencmd get_throttled` must print `throttled=0x0`.

## 6. First connection to the SM2

1. In the Blink app: Sync Module > Local Storage > **Eject** the current USB stick, wait for confirmation, remove it. Keep the stick: it is the fallback.
2. On the Pi: `sudo .venv/bin/python -m blink_describer.gadget up`.
3. Plug the splitter `HOST/PC` cable into the SM2.
4. In the Blink app, Local Storage should report a new drive and offer to **format** it. Format it from the app.
5. Note: does the app accept the drive, how long does formatting take, does Local Storage show "OK" / free space?

Start the monitor (read-only, it never writes to the image) and leave it running:

```bash
sudo .venv/bin/python -m blink_describer.ingest.watch --interval 3 --copy-to /mnt/ssd/blink-describer/phase0b
```

It prints `NEW` when a clip appears and `STABLE` when it is complete and readable, with the delay from the recording time in the file name, and writes `phase0b_watch.csv`.

## 7. Clips and latency

(The monitor used here, `ingest/watch.py`, was removed after the phase closed; it is in the git history before 2026-12-10.)

Walk in front of each camera a few times. For each event write down the time you moved and the time the Blink notification arrived on the phone. Check:

- the clip appears in the monitor and `name_parsed` is `True` in the CSV (confirms the `blink/YY-MM/YY-MM-DD/HH-MM-SS_<camera>_<seq>.mp4` layout and UTC times);
- the clip plays in the Blink app (Local Storage clip list);
- the copied clip in `/mnt/ssd/blink-describer/phase0b` plays on the PC.

Latency of interest: motion -> phone notification -> `STABLE` in the monitor.

## 8. Robustness

Run each test, then check that new clips still appear and the app shows no format prompt.

| Test | How | Pass if |
|---|---|---|
| SM2 power cycle | unplug the SM2 power for 10 s | drive seen again, no reformat, clips continue |
| Gadget down/up | `gadget down`, wait 30 s, `gadget up` | app recovers, no reformat |
| Pi reboot | `sudo reboot`, then `gadget up` (or the systemd unit, below) | drive seen again, no reformat |
| Cleanup cycle | see below | no reformat prompt afterwards |
| Soak | leave everything running 24 h | no errors in `dmesg`, `get_throttled` still `0x0`, all clips seen |

Gadget at boot (after the manual tests work):

```bash
sudo cp /opt/blink-describer/deploy/systemd/blink-gadget.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now blink-gadget
```

**Cleanup cycle (destructive: deletes one clip).** The Pi must never write to the image while the SM2 can see it, so the gadget goes down first. Keep the `blink/` folder skeleton: deleting it makes the SM2 ask for a reformat.

```bash
sudo .venv/bin/python -m blink_describer.gadget down
LOOP=$(sudo losetup --partscan --find --show /mnt/ssd/blink/usb.img)
sudo mkdir -p /mnt/blinkrw && sudo mount ${LOOP}p1 /mnt/blinkrw
ls -R /mnt/blinkrw/blink | head -40
sudo rm /mnt/blinkrw/blink/<YY-MM>/<YY-MM-DD>/<one old clip>.mp4
sudo umount /mnt/blinkrw
sudo fsck.exfat -n ${LOOP}p1
sudo losetup --detach $LOOP
sudo .venv/bin/python -m blink_describer.gadget up
```

`fsck.exfat -n` only checks, it changes nothing: it must report no errors.

## 9. Go / no-go

| Criterion | Go |
|---|---|
| SM2 accepts and formats the drive | yes |
| Clips written, readable on the Pi, playable in the app | yes |
| Motion -> clip stable on the Pi | under ~60 s |
| No reformat prompt after any robustness test | yes |
| 24 h soak without errors or under-voltage | yes |

If it fails: try another USB-C to USB-A data cable and the splitter port labels first; then the fallbacks in the brief (blinkpy API ingestion, or a Pi Zero 2 W as gadget).

Send back: `phase0b_watch.csv`, your notes with motion and notification times, the outcome of each robustness test, and `sudo dmesg | tail -100` if anything failed.
