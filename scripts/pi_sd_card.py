"""Make a ready-to-boot Raspberry Pi SD card for STG - from Windows, no Raspberry Pi Imager needed.

  Step 1 - as administrator (it ERASES the card):
      python scripts/pi_sd_card.py flash --disk 1 --expect "MXT-USB" --image raspios-lite.img.xz --sha256 <hash>
  Step 2 - normal user, once Windows shows the card's "bootfs" drive:
      python scripts/pi_sd_card.py prepare --wifi "MyWiFi-2.4G" --ssh-key ~/.ssh/id_ed25519_stg_pi.pub

`flash` refuses anything that isn't a USB/SD disk between 4 and 260 GB (and the name you expect), checks the
image's SHA-256, and reads back what it wrote. `prepare` writes cloud-init's user-data / network-config
(user, password, SSH key, Wi-Fi, hostname) and copies this project plus scripts/pi/install.sh onto the
card; on the first boot the Pi joins the Wi-Fi and installs everything by itself (~30 min, log in
stg-setup-log.txt on the card). Standard library only, so it runs anywhere.
"""
import argparse
import hashlib
import json
import lzma
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHUNK = 4 * 1024 * 1024  # the Pi image's first partition starts at 4 MiB: this first chunk is only the MBR
LOG = None


def say(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def ps(cmd: str) -> str:
    return subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True,
                          check=True).stdout.strip()


# ------------------------------------------------------------------ flash
def check_disk(n: int, expect: str) -> dict:
    d = json.loads(ps(f"Get-Disk -Number {n} | Select-Object Number,FriendlyName,"
                      "@{n='Bus';e={[string]$_.BusType}},Size,IsBoot,IsSystem | ConvertTo-Json"))
    gb = d["Size"] / 1e9
    problems = []
    if n == 0 or d["IsBoot"] or d["IsSystem"]:
        problems.append("it's the Windows disk")
    if d["Bus"] not in ("USB", "SD", "MMC"):
        problems.append(f"bus is {d['Bus']}, not USB/SD")
    if not 4 <= gb <= 260:
        problems.append(f"size {gb:.1f} GB isn't SD-card sized")
    if not expect or expect.lower() not in d["FriendlyName"].lower():
        problems.append(f"name {d['FriendlyName']!r} doesn't contain --expect {expect!r}")
    if problems:
        sys.exit(f"REFUSING to touch disk {n}: " + "; ".join(problems))
    say(f"Disk {n}: {d['FriendlyName']} ({d['Bus']}, {gb:.1f} GB) - OK to erase")
    return d


def diskpart(lines: list[str]):
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("\n".join(lines) + "\n")
    try:
        r = subprocess.run(["diskpart", "/s", f.name], capture_output=True, text=True)
    finally:
        os.unlink(f.name)
    say("diskpart: " + " | ".join(ln.strip() for ln in r.stdout.splitlines()[-3:] if ln.strip()))
    if r.returncode:
        sys.exit(f"diskpart failed ({r.returncode}): {r.stdout[-500:]}")


def image_blocks(image: Path):
    """The decompressed image in CHUNK-sized blocks (last one padded to a whole sector)."""
    opener = lzma.open if image.suffix == ".xz" else open
    with opener(image, "rb") as f:
        while True:
            buf = bytearray()
            while len(buf) < CHUNK:
                part = f.read(CHUNK - len(buf))
                if not part:
                    break
                buf += part
            if not buf:
                return
            if len(buf) % 512:
                buf += b"\0" * (512 - len(buf) % 512)
            yield bytes(buf)
            if len(buf) < CHUNK:
                return


def readback(dev, offset: int, length: int) -> str:
    h = hashlib.sha256()
    dev.seek(offset)
    left = length
    while left:
        n = min(CHUNK, left)
        data = dev.read(n)
        if len(data) != n:
            raise IOError(f"short read at {offset + length - left}")
        h.update(data)
        left -= n
    return h.hexdigest()


def flash(a):
    import ctypes
    if not ctypes.windll.shell32.IsUserAnAdmin():
        sys.exit("flash needs administrator rights (it writes the raw disk)")
    image = Path(a.image)
    check_disk(a.disk, a.expect)
    if a.sha256:
        say("Checking the image's SHA-256...")
        h = hashlib.sha256()
        with open(image, "rb") as f:
            for part in iter(lambda: f.read(1 << 22), b""):
                h.update(part)
        if h.hexdigest().lower() != a.sha256.lower():
            sys.exit(f"Image checksum mismatch: {h.hexdigest()} != {a.sha256}")
        say("Image checksum OK")
    say("Erasing the card's partition table...")
    diskpart([f"select disk {a.disk}", "clean"])
    time.sleep(2)
    # Write everything except the first 4 MiB (the partition table) first: while there's no partition
    # table Windows has no volume to mount, so it can't block writes. Then verify, then the table last.
    first, rest_hash, total, t0 = None, hashlib.sha256(), 0, time.time()
    with open(rf"\\.\PhysicalDrive{a.disk}", "r+b", buffering=0) as dev:
        dev.seek(CHUNK)
        for i, block in enumerate(image_blocks(image)):
            if i == 0:
                first = block
                continue
            if dev.write(block) != len(block):
                sys.exit("short write")
            rest_hash.update(block)
            total += len(block)
            if i % 64 == 0:
                mb = total / 1e6
                say(f"  written {mb:,.0f} MB ({mb / max(time.time() - t0, 1e-3):.1f} MB/s)")
        os.fsync(dev.fileno())
        say(f"Wrote {total / 1e6:,.0f} MB in {time.time() - t0:.0f} s - reading it back to verify...")
        if readback(dev, CHUNK, total) != rest_hash.hexdigest():
            sys.exit("VERIFY FAILED: the card doesn't hold what was written (bad card or reader?)")
        dev.seek(0)
        dev.write(first)
        os.fsync(dev.fileno())
        if readback(dev, 0, len(first)) != hashlib.sha256(first).hexdigest():
            sys.exit("VERIFY FAILED on the partition table")
    say("Verified. Asking Windows to re-read the card...")
    diskpart(["rescan"])
    say("FLASH OK")


# ------------------------------------------------------------------ prepare
def find_boot() -> Path:
    for _ in range(30):
        letter = ps("Get-Volume | Where-Object FileSystemLabel -eq 'bootfs' | "
                    "Select-Object -First 1 -ExpandProperty DriveLetter")
        if letter:
            p = Path(f"{letter}:/")
            if (p / "config.txt").exists():
                return p
        time.sleep(2)
    sys.exit("Couldn't find the card's 'bootfs' drive - unplug and replug the card, then use --boot X:")


def wifi_password_from_windows(ssid: str) -> str:
    out = subprocess.run(["netsh", "wlan", "show", "profile", f"name={ssid}", "key=clear"],
                         capture_output=True, text=True).stdout
    m = re.search(r"Key Content\s*:\s*(.+)", out)
    if not m:
        sys.exit(f"No saved password for Wi-Fi {ssid!r} on this PC - pass --wifi-password")
    return m.group(1).strip()


def password_hash(pw: str) -> str:
    exe = shutil.which("openssl")
    if not exe:
        sys.exit("Need openssl (comes with Git for Windows) to hash the Pi password")
    return subprocess.run([exe, "passwd", "-6", "-stdin"], input=pw, capture_output=True, text=True,
                          check=True).stdout.strip()


def q(s: str) -> str:
    """A YAML double-quoted string (JSON strings are valid YAML)."""
    return json.dumps(s)


SKIP_DIRS = {".venv", ".venv-train", "training", "logs", "__pycache__", ".pytest_cache", ".git", "data"}


def stage_project(dst: Path, pin: str):
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(ROOT, dst, ignore=lambda d, names: [n for n in names if n in SKIP_DIRS or n.endswith(".pyc")])
    (dst / "data").mkdir()
    for name in ("settings.json", "lists.json", "memory.json"):  # your dashboard settings, lists and memories
        if (ROOT / "data" / name).exists():
            shutil.copy2(ROOT / "data" / name, dst / "data" / name)
    cfg = (ROOT / "config.toml").read_text(encoding="utf-8")
    web = re.search(r"(?ms)^\[web\]\n.*?(?=^\[)", cfg)
    if not web:
        sys.exit("config.toml has no [web] section")
    sect = web.group(0)
    new = re.sub(r'(?m)^host = "[^"]*"', 'host = "0.0.0.0"', sect, count=1)  # reachable from your phone
    new = re.sub(r'(?m)^pin = "[^"]*"', f'pin = "{pin}"', new, count=1)
    new = re.sub(r"(?m)^https = \w+", "https = true", new, count=1)    # phone mic needs https
    (dst / "config.toml").write_bytes(cfg.replace(sect, new).replace("\r\n", "\n").encode("utf-8"))
    return sum(1 for _ in dst.rglob("*") if _.is_file())


def write_lf(path: Path, text: str):
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


def prepare(a):
    boot = Path(a.boot + ("/" if a.boot.endswith(":") else "")) if a.boot else find_boot()
    for f in ("config.txt", "cmdline.txt"):
        if not (boot / f).exists():
            sys.exit(f"{boot} doesn't look like a Raspberry Pi OS boot partition (no {f})")
    say(f"Boot partition: {boot}")
    pubkey = Path(os.path.expanduser(a.ssh_key)).read_text().strip() if a.ssh_key else ""
    wifi_pw = a.wifi_password or wifi_password_from_windows(a.wifi)
    pw = a.password or "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(10))
    pin = a.pin or f"{secrets.randbelow(10000):04d}"

    keys = f"    ssh_authorized_keys:\n      - {q(pubkey)}\n" if pubkey else ""
    write_lf(boot / "user-data", f"""#cloud-config
# Written by diy-alexa/scripts/pi_sd_card.py - first boot: create the user, then hand over to
# stg-setup/install.sh, which installs the STG voice assistant (log: stg-setup-log.txt on this drive).
hostname: {a.hostname}
manage_etc_hosts: true
timezone: {a.timezone}
users:
  - name: {a.user}
    groups: users,adm,dialout,audio,netdev,video,plugdev,cdrom,games,input,gpio,spi,i2c,render,sudo
    shell: /bin/bash
    lock_passwd: false
    passwd: {q(password_hash(pw))}
{keys}    sudo: ALL=(ALL) NOPASSWD:ALL
enable_ssh: true
ssh_pwauth: true
runcmd:
  - [cp, /boot/firmware/stg-setup/stg-setup.service, /etc/systemd/system/stg-setup.service]
  - [systemctl, daemon-reload]
  - [systemctl, enable, stg-setup.service]
  - [systemctl, start, --no-block, stg-setup.service]
""")
    write_lf(boot / "network-config", f"""network:
  version: 2
  wifis:
    renderer: NetworkManager
    wlan0:
      dhcp4: true
      regulatory-domain: {q(a.country)}
      access-points:
        {q(a.wifi)}:
          password: {q(wifi_pw)}
      optional: true
""")
    setup = boot / "stg-setup"
    setup.mkdir(exist_ok=True)
    for f in ("install.sh", "stg-setup.service"):
        write_lf(setup / f, (ROOT / "scripts" / "pi" / f).read_text(encoding="utf-8"))
    write_lf(setup / "settings.env", f"PI_USER={a.user}\nWIFI_COUNTRY={a.country}\n")
    n = stage_project(setup / "diy-alexa", pin)
    if not (setup / "diy-alexa" / ".env").exists():
        say("WARNING: no .env copied - the Pi will have no API keys")
    say(f"Copied the assistant ({n} files) + first-boot installer")
    free = shutil.disk_usage(boot).free / 1e6
    say(f"Card ready ({free:.0f} MB free on bootfs).  Wi-Fi: {a.wifi}  host: {a.hostname}  user: {a.user}")
    print(json.dumps({"user": a.user, "password": pw, "pin": pin, "hostname": a.hostname}))


def add_wifi(a):
    """A set-up card (bootfs from an installed Pi): drop wifi.txt; scripts/pi/stg-wifi.sh saves it on next boot."""
    boot = Path(a.boot + ("/" if a.boot.endswith(":") else "")) if a.boot else find_boot()
    if not (boot / "config.txt").exists():
        sys.exit(f"{boot} doesn't look like the Pi's boot drive")
    lines = []
    for ssid in a.wifi:
        pw = wifi_password_from_windows(ssid) if not a.wifi_password else a.wifi_password
        if not 8 <= len(pw) <= 63:
            sys.exit(f"The password for {ssid!r} isn't 8-63 characters - check it")
        lines += [f"name: {ssid}", f"password: {pw}"]
    write_lf(boot / "wifi.txt", "\n".join(lines) + "\n")
    say(f"wifi.txt written to {boot} for: {', '.join(a.wifi)} - put the card back in the Pi and switch it on")


def main():
    global LOG
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--log", help="also append progress to this file")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("flash", help="write Raspberry Pi OS onto the card (admin; ERASES it)")
    f.add_argument("--disk", type=int, required=True, help="disk number (PowerShell: Get-Disk)")
    f.add_argument("--expect", required=True, help="part of the card's name, as a safety check")
    f.add_argument("--image", required=True, help=".img or .img.xz")
    f.add_argument("--sha256", help="expected SHA-256 of the image file")
    r = sub.add_parser("prepare", help="put Wi-Fi, login and the assistant on a freshly flashed card")
    r.add_argument("--boot", help="the card's boot drive, e.g. E: (default: find the 'bootfs' volume)")
    r.add_argument("--wifi", required=True, help="2.4 GHz network name (a Pi 3B can't see 5 GHz)")
    r.add_argument("--wifi-password", help="default: the password Windows saved for that network")
    r.add_argument("--country", default="IN", help="Wi-Fi country code")
    r.add_argument("--hostname", default="stg")
    r.add_argument("--user", default="stg")
    r.add_argument("--password", help="default: a random one (printed at the end)")
    r.add_argument("--pin", help="dashboard PIN (default: random 4 digits)")
    r.add_argument("--ssh-key", help="public key file to log in with (ssh without a password)")
    r.add_argument("--timezone", default="Asia/Kolkata")
    w = sub.add_parser("wifi", help="add Wi-Fi network(s) to an already set-up card (picked up on next boot)")
    w.add_argument("--boot", help="the card's boot drive, e.g. E: (default: find the 'bootfs' volume)")
    w.add_argument("--wifi", action="append", required=True, help="network name (repeat for several)")
    w.add_argument("--wifi-password", help="default: the password Windows saved for that network")
    a = p.parse_args()
    LOG = a.log
    try:
        {"flash": flash, "prepare": prepare, "wifi": add_wifi}[a.cmd](a)
    except SystemExit as e:
        if e.code not in (0, None):
            say(f"ERROR: {e.code}")
        raise
    except Exception as e:
        say(f"ERROR: {type(e).__name__}: {e}")
        raise


if __name__ == "__main__":
    main()
