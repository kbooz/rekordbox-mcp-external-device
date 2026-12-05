#!/usr/bin/env python
"""
Export every rekordbox playlist as an M3U8 that Downtify can import.

Read-only on the rekordbox side -- it may stay open. Writes one flat
``<Folder> - <Sub> - <Name>.m3u8`` per playlist into ``Music/Playlists/``, and
wipes the M3U8s it wrote last time first, so a deleted playlist goes away.

Entries are paths relative to the M3U8. Downtify sees the HD through
``Music/<X>`` -> ``/library/<X>`` mounts, so ``../Artists/a/b.mp3`` resolves on
the Mac and inside the container alike. A track outside ``Music/`` (the old
``/Contents/...`` rows, say) cannot be reached from the container and is left
out, counted in the report.

Usage:
    uv run python rb2m3u.py            # report, writes nothing
    uv run python rb2m3u.py --apply
    uv run python rb2m3u.py --selftest
"""

import argparse
import collections
import os
import re
import sys

from pyrekordbox.db6 import Rekordbox6Database

DB_DIR = os.path.expanduser("~/Library/Pioneer/rekordbox")
MUSIC = "/Volumes/KBOOZHD/Music"
OUT = os.path.join(MUSIC, "Playlists")
FOLDER, SMART = 1, 4
UNSAFE = re.compile(r'[/\\:*?"<>|\x00-\x1f]')


def safe(name: str) -> str:
    return UNSAFE.sub("-", (name or "").strip()).strip(". ") or "sem nome"


def file_name(chain: list[str]) -> str:
    return " - ".join(safe(n) for n in chain) + ".m3u8"


def entry(track_path: str) -> str | None:
    """Relative path from OUT, or None when the container cannot reach it."""
    real = os.path.normpath(track_path)
    if not real.startswith(MUSIC + os.sep) or real.startswith(OUT + os.sep):
        return None
    return os.path.relpath(real, OUT)


def build(db: Rekordbox6Database) -> tuple[dict[str, list[str]], collections.Counter]:
    nodes = {str(p.ID): p for p in db.get_playlist()}
    stats: collections.Counter = collections.Counter()
    files: dict[str, list[str]] = {}

    def chain(p) -> list[str]:
        out = []
        while p is not None:
            out.append(p.Name)
            p = nodes.get(str(p.ParentID))
        return out[::-1]

    for p in nodes.values():
        if p.Attribute == FOLDER:
            continue
        if p.Attribute == SMART:
            stats["smart (pulada)"] += 1
            continue
        songs = sorted(db.get_playlist_songs(PlaylistID=p.ID), key=lambda s: s.TrackNo or 0)
        lines = []
        for s in songs:
            c = s.Content
            if c is None or c.rb_local_deleted:
                stats["entrada orfa"] += 1
                continue
            rel = entry(c.FolderPath or "")
            if rel is None or not os.path.exists(c.FolderPath):
                stats["fora do HD / inexistente"] += 1
                continue
            lines.append(rel)
        name = file_name(chain(p))
        if name in files:  # same chain twice: keep both, never merge two sets
            name = name[:-5] + f" ({p.ID}).m3u8"
        files[name] = lines
        stats["faixas"] += len(lines)
    return files, stats


def write(files: dict[str, list[str]]) -> None:
    os.makedirs(OUT, exist_ok=True)
    for old in os.listdir(OUT):
        if old.endswith(".m3u8"):
            os.remove(os.path.join(OUT, old))
    for name, lines in files.items():
        with open(os.path.join(OUT, name), "w", encoding="utf-8", newline="\n") as f:
            f.write("#EXTM3U\n" + "".join(line + "\n" for line in lines))


def selftest() -> int:
    assert entry(f"{MUSIC}/Artists/Modjo/x.mp3") == "../Artists/Modjo/x.mp3"
    assert entry(f"{MUSIC}/Tools/Acapellas/y.mp3") == "../Tools/Acapellas/y.mp3"
    assert entry("/Contents/Little Simz/z.mp3") is None
    assert entry(f"{MUSIC}/../elsewhere.mp3") is None
    assert entry(f"{OUT}/loop.mp3") is None
    # the same relative path lands on the container mount
    assert os.path.normpath("/library/Playlists/../Artists/Modjo/x.mp3") == "/library/Artists/Modjo/x.mp3"
    assert file_name(["Hip Hop", "HipHop/RnB"]) == "Hip Hop - HipHop-RnB.m3u8"
    assert file_name(["Warmup BK #4"]) == "Warmup BK #4.m3u8"
    print("selftest ok")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not os.path.isdir(MUSIC):
        print(f"HD nao montado: {MUSIC}")
        return 1
    files, stats = build(Rekordbox6Database(db_dir=DB_DIR))
    print(f"playlists : {len(files)}  (vazias: {sum(not v for v in files.values())})")
    for k, v in stats.most_common():
        print(f"    {v:6}  {k}")
    if not args.apply:
        print(f"\n(dry-run -- nada gravado em {OUT}. rode com --apply)")
        return 0
    write(files)
    print(f"\ngravado em {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
