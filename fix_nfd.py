#!/usr/bin/env python
"""
Conserta faixas registradas com caminho NFD (armadilha 4 + 11 do AGENTS.md).

O rekordbox procura a faixa pelo caminho em NFC. Uma linha gravada em NFD aparece
no browser com os cues, mas no Load ele cria uma gêmea NFC e carrega ela, vazia.

    sem gêmea  -> reescreve FolderPath/FileNameL da linha em NFC
    com gêmea  -> leva para a gêmea (a linha que o Load usa) o que só a NFD tem:
                  cues (se a gêmea não tiver nenhum) e vínculos de playlist;
                  depois apaga a linha NFD

Usage:
    uv run --frozen python fix_nfd.py            # relatório
    uv run --frozen python fix_nfd.py --apply    # rekordbox FECHADO; faz backup
"""

import os
import shutil
import subprocess
import sys
import unicodedata
from collections import defaultdict
from datetime import date

from pyrekordbox.db6 import Rekordbox6Database

DB_DIR = os.path.expanduser("~/Library/Pioneer/rekordbox")
nfc = lambda s: unicodedata.normalize("NFC", s or "")


def plan(db):
    rows = [c for c in db.get_content() if not c.rb_local_deleted and c.FolderPath]
    by = defaultdict(list)
    for c in rows:
        by[nfc(c.FolderPath)].append(c)
    rename, merge = [], []
    for path, group in by.items():
        bad = [c for c in group if c.FolderPath != path]
        good = [c for c in group if c.FolderPath == path]
        if not bad:
            continue
        if not good:
            rename.append(bad[0])
            merge += [(b, bad[0]) for b in bad[1:]]  # duas NFD do mesmo arquivo: junta na primeira
        else:
            merge += [(b, good[0]) for b in bad]
    return rename, merge


def main() -> int:
    apply = "--apply" in sys.argv
    db = Rekordbox6Database(db_dir=DB_DIR)
    rename, merge = plan(db)
    cues_moved = links_moved = 0
    for src, dst in merge:
        n_src = db.get_cue(ContentID=src.ID).count()
        n_dst = db.get_cue(ContentID=dst.ID).count()
        pls = [s.PlaylistID for s in db.get_playlist_songs(ContentID=src.ID)]
        print(f"  junta {src.Title[:40]:40} cues {n_src}->{n_dst} na gêmea, playlists {len(pls)}")
        cues_moved += n_src if not n_dst else 0
        links_moved += len(pls)
    print(f"\nrenomear p/ NFC: {len(rename)}   juntar em gêmea: {len(merge)}"
          f"   cues a mover: {cues_moved}   vínculos de playlist a mover: {links_moved}")
    if not apply:
        print("(relatório -- rode com --apply, rekordbox fechado)")
        return 0
    if subprocess.run(["pgrep", "-f", "rekordbo[x][.]app"], capture_output=True).returncode == 0:
        print("rekordbox ABERTO -- feche antes")
        return 1
    bak = f"/Volumes/KBOOZHD/Music/_Backup-master.db-{date.today()}-pre-fix-nfd"
    shutil.copy2(os.path.join(DB_DIR, "master.db"), bak)
    for c in rename:
        c.FolderPath, c.FileNameL = nfc(c.FolderPath), nfc(c.FileNameL)
    for src, dst in merge:
        if not db.get_cue(ContentID=dst.ID).count():
            for q in db.get_cue(ContentID=src.ID):
                q.ContentID, q.ContentUUID = str(dst.ID), dst.UUID
        have = {s.PlaylistID for s in db.get_playlist_songs(ContentID=dst.ID)}
        for s in list(db.get_playlist_songs(ContentID=src.ID)):
            if s.PlaylistID in have:
                db.delete(s)
            else:
                s.ContentID = str(dst.ID)
        for q in db.get_cue(ContentID=src.ID):  # sobrou: a gêmea já tinha cues próprios
            db.delete(q)
        db.delete(src)
    db.commit()
    print(f"feito. backup: {bak}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
