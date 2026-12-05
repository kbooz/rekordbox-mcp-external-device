#!/usr/bin/env python
"""
Print the Mac paths of the tracks in a Downtify playlist, one per line.

Downtify (in Docker) writes its M3Us under ``Downloads/`` with entries relative
to the M3U *inside the container* -- ``../track.mp3`` for a download,
``../../library/Artists/...`` for a library track. Those do not resolve on the
Mac. This walks them in container space and maps the mounts back:
``/downloads`` -> ``Music/Downloads``, ``/library/<X>`` -> ``Music/<X>``.

Feed the output to ``to_playlist.py``. Run it BEFORE ``ingest.py --apply``: the
ingest moves downloads out of ``Downloads/``, and to_playlist then matches them
by filename.

Usage:
    uv run python downtify_m3u.py "/Volumes/KBOOZHD/Music/Downloads/Playlists/X.m3u" > paths.txt
    uv run python ingest.py --apply
    uv run python to_playlist.py "X" < paths.txt
    uv run python downtify_m3u.py --selftest
"""

import posixpath
import sys

MUSIC = "/Volumes/KBOOZHD/Music"
HOST_DOWNLOADS = MUSIC + "/Downloads"
# container prefix -> host prefix; keep in sync with docker-compose.override.yml
MOUNTS = {"/downloads": HOST_DOWNLOADS, "/library": MUSIC}


def to_container(host_path: str) -> str:
    if not (host_path == HOST_DOWNLOADS or host_path.startswith(HOST_DOWNLOADS + "/")):
        raise ValueError(f"M3U fora de {HOST_DOWNLOADS}: {host_path}")
    return "/downloads" + host_path[len(HOST_DOWNLOADS):]


def to_host(container_path: str) -> str | None:
    for inside, outside in MOUNTS.items():
        if container_path == inside or container_path.startswith(inside + "/"):
            return outside + container_path[len(inside):]
    return None


def resolve(m3u_host_path: str, text: str) -> tuple[list[str], list[str]]:
    base = posixpath.dirname(to_container(m3u_host_path))
    found, lost = [], []
    for raw in text.splitlines():
        line = raw.strip().replace("\\", "/")
        if not line or line.startswith("#"):
            continue
        inside = posixpath.normpath(line if line.startswith("/") else posixpath.join(base, line))
        host = to_host(inside)
        (found if host else lost).append(host or line)
    return found, lost


def selftest() -> int:
    m3u = f"{HOST_DOWNLOADS}/Playlists/Set.m3u"
    found, lost = resolve(m3u, "#EXTM3U\n#DOWNTIFY\n../Disco/a.mp3\n../../library/Artists/Modjo/b.mp3\n/etc/passwd\n")
    assert found == [f"{HOST_DOWNLOADS}/Disco/a.mp3", f"{MUSIC}/Artists/Modjo/b.mp3"], found
    assert lost == ["/etc/passwd"], lost
    assert resolve(f"{HOST_DOWNLOADS}/x.m3u", "y.mp3")[0] == [f"{HOST_DOWNLOADS}/y.mp3"]
    try:
        resolve("/tmp/x.m3u", "")
        raise AssertionError("M3U fora de Downloads deveria falhar")
    except ValueError:
        pass
    print("selftest ok")
    return 0


def main() -> int:
    if sys.argv[1:] == ["--selftest"]:
        return selftest()
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    path = sys.argv[1]
    with open(path, encoding="utf-8-sig") as f:
        found, lost = resolve(path, f.read())
    print("\n".join(found))
    for line in lost:
        print(f"fora dos mounts, ignorada: {line}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
