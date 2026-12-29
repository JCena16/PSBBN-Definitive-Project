#!/usr/bin/env python3
#
# Disc cover art installer for the PSBBN Definitive Project
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Copies covers from the PSBBN art database to the PS2 drive and creates the
# database that patch-disc-art.py makes the menu use. Many games have the same
# cover under several IDs, so each image is stored once, named after its checksum:
#   <art dir>/<2 digits>/<14 digits>[f][r].png    f: PS1 frame added, r: 256 colours
#
# Covers already on the drive are skipped, so an interrupted install can be resumed.
#
# Usage:
#   disc-art-covers.py <art dir> <output.sql> --cache <dir> --assets <dir>
#                      [--only <ID>...] [--reduced] [--japanese]
# Exit status: 0 done, 1 failed, 3 not enough space on the PS2 drive

import argparse
import filecmp
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

TREE_URL = "https://api.github.com/repos/CosmicScale/psbbn-art-database/git/trees/main?recursive=1"
ART_URL = "https://raw.githubusercontent.com/CosmicScale/psbbn-art-database/main/art/"

PNG_START = b"\x89PNG\r\n\x1a\n"
PNG_END = b"\0\0\0\0IEND\xaeB`\x82"
FILE_OVERHEAD = 16 * 1024       # space a file takes on the PS2 drive besides its contents
KEEP_FREE = 100 * 1024 * 1024   # left for photos and movies
REDUCED_RATIO = 0.45            # cautious estimate of the size with 256 colours
MIB = 1024 * 1024


def fetch(url, attempts=3):
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return response.read()
        except (OSError, urllib.error.URLError):
            if attempt == attempts - 1:
                raise


def read_titles(assets, japanese):
    """Return {id: title} and the set of PS1 IDs."""
    titles, ps1 = {}, set()
    for name in ("PS2", "PS1"):
        with open(os.path.join(assets, "database", f"TitlesDB_{name}.csv"), encoding="utf-8") as f:
            for line in f:
                fields = line.rstrip("\r\n").split("|")
                if len(fields) < 2 or not fields[0] or not fields[1]:
                    continue
                title = fields[3] if japanese and len(fields) > 3 and fields[3] else fields[1]
                titles.setdefault(fields[0], title)
                if name == "PS1":
                    ps1.add(fields[0])
    return titles, ps1


class Cover:
    def __init__(self, game_id, sha, size, framed):
        self.game_id, self.sha, self.size, self.framed = game_id, sha, size, framed
        self.base = f"{sha[:2]}/{sha[2:16]}" + ("f" if framed else "")

    def name(self, reduced):
        return self.base + ("r" if reduced else "")


def list_covers(tree, titles, ps1):
    """Return {id: Cover}. IDs with the same picture share one Cover."""
    unique, covers = {}, {}
    for entry in tree["tree"]:
        folder, _, file = entry["path"].partition("/")
        game_id, extension = os.path.splitext(file)
        if folder != "art" or extension != ".png" or game_id not in titles:
            continue
        cover = Cover(game_id, entry["sha"], entry["size"], game_id in ps1)
        covers[game_id] = unique.setdefault(cover.base, cover)
    return covers


def complete(path):
    """A copy that was interrupted has no PNG end marker."""
    try:
        with open(path, "rb") as f:
            f.seek(-len(PNG_END), os.SEEK_END)
            return f.read() == PNG_END
    except OSError:
        return False


def on_drive(art_dir, cover, reduced=None):
    """Name of this cover on the drive, or None."""
    for variant in ((False, True) if reduced is None else (reduced,)):
        if complete(os.path.join(art_dir, cover.name(variant) + ".png")):
            return cover.name(variant)
    return None


def prepare(cover, cache, assets, reduced):
    """Download one cover to the cache and convert it if needed."""
    target = os.path.join(cache, cover.name(reduced) + ".png")
    if complete(target):
        return target
    os.makedirs(os.path.dirname(target), exist_ok=True)
    data = fetch(ART_URL + urllib.parse.quote(cover.game_id) + ".png")
    if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != cover.sha:
        raise ValueError("checksum does not match")

    part = target + ".part"
    if data.startswith(PNG_START) and data.endswith(PNG_END) and not cover.framed and not reduced:
        with open(part, "wb") as f:
            f.write(data)
    else:
        command = ["convert"]
        if cover.framed:  # same frame that installed PS1 games use
            command += [os.path.join(assets, "Icon-templates", "PS1-Template.png"),
                        "(", "-", "-resize", "197x197!", ")", "-geometry", "+42+27", "-composite"]
        else:
            command += ["-"]
        if reduced:
            command += ["-colors", "256"]
        command += [("PNG8:" if reduced else "PNG:") + part]
        subprocess.run(command, input=data, check=True, capture_output=True)
    if not complete(part):
        raise ValueError("not a valid picture")
    os.replace(part, target)
    return target


def free_space(path):
    info = os.statvfs(path)
    return info.f_bavail * info.f_frsize


def check_space(art_dir, needed):
    available = free_space(art_dir) - KEEP_FREE
    print(f"  Space needed: {needed // MIB + 1} MB. "
          f"Available: {max(available, 0) // MIB} MB (100 MB is kept free).", flush=True)
    return needed <= available


def progress(label, done, total):
    if done == total or done % 25 == 0:
        print(f"\r  {label}: {done} of {total}", end="\n" if done == total else "", flush=True)


def install(args, covers):
    """Copy the missing covers. Returns the exit status."""
    reduced = args.reduced
    wanted = {c.base: c for i, c in covers.items() if not args.only or i in args.only}
    missing = [c for c in wanted.values() if not on_drive(args.art_dir, c)]
    print(f"  {len(wanted)} covers, {len(wanted) - len(missing)} already on the PS2 drive.", flush=True)
    if not missing:
        return 0

    ratio = REDUCED_RATIO if reduced else 1
    if not check_space(args.art_dir, sum(int(c.size * ratio) + FILE_OVERHEAD for c in missing)):
        return 3

    ready, failed = {}, []
    with ThreadPoolExecutor(8) as pool:
        jobs = {pool.submit(prepare, c, args.cache, args.assets, reduced): c for c in missing}
        try:
            for done, job in enumerate(as_completed(jobs), 1):
                try:
                    ready[jobs[job].base] = job.result()
                except (OSError, ValueError, subprocess.CalledProcessError) as error:
                    failed.append(jobs[job])
                    print(f"{jobs[job].game_id}: {error}", file=sys.stderr)
                progress("Downloading", done, len(missing))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    if not ready:
        print("No covers could be downloaded.", file=sys.stderr)
        return 1

    # The frame changes the size, so check again with the real sizes
    if not check_space(args.art_dir, sum(os.path.getsize(p) + FILE_OVERHEAD for p in ready.values())):
        return 3
    for done, cover in enumerate((c for c in missing if c.base in ready), 1):
        source = ready[cover.base]
        target = os.path.join(args.art_dir, cover.name(reduced) + ".png")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(source, target)
        if not filecmp.cmp(source, target, shallow=False):
            raise OSError(f"{target} was not copied correctly")
        progress("Copying", done, len(ready))
    if failed:
        print(f"  {len(failed)} covers could not be downloaded. Install again to retry them.")
    return 0


def write_sql(path, titles, covers, art_dir):
    def quote(text):
        return "'" + text.replace("'", "''") + "'"

    names = {c.base: on_drive(art_dir, c) or "" for c in covers.values()}
    count = 0
    with open(path, "w", encoding="utf-8") as f:
        f.write("BEGIN;\nCREATE TABLE disc_titles(id VARCHAR PRIMARY KEY, title VARCHAR, art VARCHAR);\n")
        for game_id, title in titles.items():
            art = names[covers[game_id].base] if game_id in covers else ""
            count += bool(art)
            f.write(f"INSERT INTO disc_titles VALUES({quote(game_id)},{quote(title)},{quote(art)});\n")
        f.write("COMMIT;\n")
    print(f"  {len(titles)} titles, {count} of them with a cover.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("art_dir")
    parser.add_argument("sql")
    parser.add_argument("--cache", required=True)
    parser.add_argument("--assets", required=True)
    parser.add_argument("--only", nargs="+", default=[])
    parser.add_argument("--reduced", action="store_true")
    parser.add_argument("--japanese", action="store_true")
    args = parser.parse_args()

    titles, ps1 = read_titles(args.assets, args.japanese)
    tree = json.loads(fetch(TREE_URL))
    if tree.get("truncated"):
        sys.exit("The list of covers is incomplete.")
    covers = list_covers(tree, titles, ps1)
    os.makedirs(args.cache, exist_ok=True)
    os.makedirs(args.art_dir, exist_ok=True)

    status = install(args, covers)
    if status == 0:
        write_sql(args.sql, titles, covers, args.art_dir)
    sys.exit(status)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        sys.exit(f"disc-art-covers.py: {error}")
