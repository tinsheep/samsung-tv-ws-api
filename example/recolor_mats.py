"""
Randomly recolor the mats on a Samsung Frame TV's "My Photos".

1. Discovers Frame TVs on the local network (SSDP, then a /24 port scan fallback).
2. Lets you pick one.
3. For every photo in My Photos that has a mat, picks a random color from
   black, neutral (grey), sand and sage, keeping the mat style
   (e.g. shadowbox_polar -> shadowbox_sage). Photos with no mat are skipped.
4. Sets the slideshow to shuffle My Photos every 60 minutes and turns off
   sleep after no motion (the motion timer).

Usage:
    python example/recolor_mats.py               # discover, pick, apply
    python example/recolor_mats.py --dry-run     # show what would change
    python example/recolor_mats.py --host 192.168.1.50
    python example/recolor_mats.py --list-colors # show the TV's mat colors
    python example/recolor_mats.py --colors black,navy
    python example/recolor_mats.py --settings-only        # skip the mats
    python example/recolor_mats.py --slideshow-minutes 30 # or 0 to leave as is
    python example/recolor_mats.py --keep-sleep           # leave motion timer

The first connection to each TV may pop up an "Allow" prompt on the TV. If the
TV issues a token, it is saved to tokens/<ip>.txt next to this script.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import logging
from pathlib import Path
import random
import re
import socket
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from samsungtvws import SamsungTVWS  # noqa: E402
from samsungtvws.rest import SamsungTVRest  # noqa: E402

MY_PHOTOS = "MY-C0002"
DEFAULT_COLORS = ["black", "neutral", "sand", "sage"]  # "neutral" is grey
TOKEN_DIR = Path(__file__).resolve().parent / "tokens"


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------
def ssdp_candidates(timeout: float = 3.0) -> set[str]:
    """Return IPs that answer an SSDP search for Samsung TVs."""
    msg = "\r\n".join(
        [
            "M-SEARCH * HTTP/1.1",
            "HOST: 239.255.255.250:1900",
            'MAN: "ssdp:discover"',
            "MX: 2",
            "ST: urn:samsung.com:device:RemoteControlReceiver:1",
            "",
            "",
        ]
    ).encode()
    found: set[str] = set()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.settimeout(timeout)
    try:
        for _ in range(2):
            sock.sendto(msg, ("239.255.255.250", 1900))
        while True:
            _, (ip, _) = sock.recvfrom(65507)
            found.add(ip)
    except (socket.timeout, OSError):
        pass
    finally:
        sock.close()
    return found


def local_subnet() -> list[str]:
    """Return every host address in this machine's /24."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # no packets sent; just picks the LAN interface
        my_ip = s.getsockname()[0]
    finally:
        s.close()
    net = ipaddress.ip_network(f"{my_ip}/24", strict=False)
    return [str(h) for h in net.hosts()]


def port_open(ip: str, port: int = 8001, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_frame(ip: str) -> dict | None:
    """Return {'ip', 'name', 'model'} if ip is a Frame TV, else None."""
    try:
        info = SamsungTVRest(ip, port=8001, timeout=3).rest_device_info()
    except Exception:
        return None
    device = info.get("device", {})
    if str(device.get("FrameTVSupport")).lower() != "true":
        return None
    return {
        "ip": ip,
        "name": device.get("name") or info.get("name") or "Samsung TV",
        "model": device.get("modelName", "?"),
    }


def discover_frames() -> list[dict]:
    print("Searching for Frame TVs (SSDP)...")
    candidates = ssdp_candidates()
    if not candidates:
        print("No SSDP replies; scanning the local /24 on port 8001...")
        with ThreadPoolExecutor(max_workers=64) as pool:
            hosts = local_subnet()
            candidates = {
                ip for ip, ok in zip(hosts, pool.map(port_open, hosts)) if ok
            }
    with ThreadPoolExecutor(max_workers=16) as pool:
        frames = [f for f in pool.map(probe_frame, sorted(candidates)) if f]
    return sorted(frames, key=lambda f: ipaddress.ip_address(f["ip"]))


def choose_frame(frames: list[dict]) -> dict:
    print()
    for i, f in enumerate(frames, 1):
        print(f"  {i}) {f['name']}  [{f['model']}]  {f['ip']}")
    while True:
        choice = input(f"\nSelect a TV (1-{len(frames)}): ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(frames):
            return frames[int(choice) - 1]
        print("Invalid choice.")


# --------------------------------------------------------------------------
# Mats
# --------------------------------------------------------------------------
def split_matte(matte_id: str | None) -> tuple[str, str] | None:
    """'shadowbox_polar' -> ('shadowbox', 'polar'); 'none'/empty -> None."""
    if not matte_id or matte_id == "none" or "_" not in matte_id:
        return None
    style, color = matte_id.rsplit("_", 1)
    return style, color


def tv_colors(art) -> list[str]:
    colors = art.get_matte_list().get("matte_colors", [])
    return [c["color"] if isinstance(c, dict) else str(c) for c in colors]


def recolor(art, colors: list[str], dry_run: bool) -> None:
    photos = art.available(category=MY_PHOTOS)
    print(f"\nFound {len(photos)} photo(s) in My Photos.\n")

    changed = skipped = failed = 0
    for photo in photos:
        cid = photo["content_id"]
        landscape = photo.get("matte_id")
        portrait = photo.get("portrait_matte_id")

        land_parts = split_matte(landscape)
        port_parts = split_matte(portrait)

        if not (land_parts or port_parts):
            print(f"  {cid}: no mat, skipped")
            skipped += 1
            continue

        new_color = random.choice(colors)
        new_land = f"{land_parts[0]}_{new_color}" if land_parts else landscape
        new_port = f"{port_parts[0]}_{new_color}" if port_parts else None

        if new_land == landscape and new_port in (None, portrait):
            print(f"  {cid}: {landscape} - already {new_color}, unchanged")
            skipped += 1
            continue

        desc = f"{landscape} -> {new_land}"
        if new_port:
            desc += f"  (portrait {portrait} -> {new_port})"

        if dry_run:
            print(f"  {cid}: would change {desc}")
            changed += 1
            continue

        try:
            art.change_matte(cid, new_land, portrait_matte=new_port)
            print(f"  {cid}: changed {desc}")
            changed += 1
        except Exception as exc:  # keep going on a single bad item
            print(f"  {cid}: FAILED {desc} - {exc}")
            failed += 1

    verb = "would change" if dry_run else "changed"
    print(f"\nDone: {changed} {verb}, {skipped} skipped, {failed} failed.")


def motion_timer(art) -> str | None:
    data = art.get_artmode_settings().get("data")
    items = json.loads(data) if isinstance(data, str) else []
    return next((i["value"] for i in items if i.get("item") == "motion_timer"), None)


def apply_settings(art, slideshow_minutes: int, sleep_off: bool, dry_run: bool) -> None:
    print()
    if sleep_off:
        before = motion_timer(art)
        if before == "off":
            print("Sleep after no motion: already off")
        elif dry_run:
            print(f"Sleep after no motion: would turn off (now {before})")
        else:
            art.set_motion_timer("off")
            print(f"Sleep after no motion: turned off (was {before}, now {motion_timer(art)})")

    # The TV does not report its slideshow setting, so it is always (re)applied.
    if slideshow_minutes > 0:
        if dry_run:
            print(f"Slideshow: would set shuffle My Photos every {slideshow_minutes} min")
        else:
            r = art.set_slideshow_status(
                duration=slideshow_minutes, type=True, category_id=MY_PHOTOS
            )
            print(
                f"Slideshow: set {r.get('type')} {r.get('category_id')}"
                f" every {r.get('value')} min"
            )


# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", help="TV IP address (skips discovery)")
    parser.add_argument("--dry-run", action="store_true", help="change nothing")
    parser.add_argument(
        "--colors",
        default=",".join(DEFAULT_COLORS),
        help="comma-separated colors to pick from (default: black,neutral,sand,sage)",
    )
    parser.add_argument(
        "--list-colors", action="store_true", help="print the TV's mat colors"
    )
    parser.add_argument(
        "--settings-only",
        action="store_true",
        help="apply slideshow/sleep settings without recoloring mats",
    )
    parser.add_argument(
        "--slideshow-minutes",
        type=int,
        default=60,
        help="shuffle My Photos every N minutes (default 60; 0 = leave as is)",
    )
    parser.add_argument(
        "--keep-sleep",
        action="store_true",
        help="leave the sleep-after-no-motion timer unchanged",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)

    if args.host:
        frame = probe_frame(args.host)
        if not frame:
            print(f"{args.host} is not reachable or is not a Frame TV.")
            return 1
    else:
        frames = discover_frames()
        if not frames:
            print("No Frame TVs found. Try --host <ip>.")
            return 1
        frame = frames[0] if len(frames) == 1 else choose_frame(frames)

    print(f"\nConnecting to {frame['name']} ({frame['ip']})...")
    print("If the TV shows an 'Allow' prompt, accept it with the remote.")
    TOKEN_DIR.mkdir(exist_ok=True)
    tv = SamsungTVWS(
        frame["ip"],
        port=8002,
        token_file=str(TOKEN_DIR / f"{frame['ip']}.txt"),
        timeout=30,
        name="MatRecolor",
    )
    art = tv.art()

    if args.list_colors:
        print("Mat colors on this TV:", ", ".join(tv_colors(art)))
        return 0

    if not args.settings_only:
        available_colors = tv_colors(art)
        colors = [c.strip() for c in re.split(r"[,\s]+", args.colors) if c.strip()]
        unknown = [c for c in colors if available_colors and c not in available_colors]
        if unknown:
            print(f"Unknown color(s) {unknown}. TV supports: {available_colors}")
            return 1
        recolor(art, colors, args.dry_run)

    apply_settings(art, args.slideshow_minutes, not args.keep_sleep, args.dry_run)
    art.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
