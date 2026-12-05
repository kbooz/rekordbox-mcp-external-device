#!/usr/bin/env python
"""
Hotcues automáticos a partir da análise do rekordbox (grade, frases PSSI, voz PVDI).

A, B e C seguem o sistema do usuário; D-H vêm do djcues:
    A início (primeiro downbeat)   B entrada da voz, no começo da frase
    C saída, N compassos antes do fim, no começo da frase
    D Drop  E Breakdown  F Special  G Outro  H Loop Out   (djcues)

Roda com o venv do djcues (~/web/tmp/djcues), que traz o pyrekordbox >= 0.4.4:
    uv run --frozen --project ~/web/tmp/djcues python autocues.py --eval
    uv run --frozen --project ~/web/tmp/djcues python autocues.py "Playlist" --genre house
    uv run --frozen --project ~/web/tmp/djcues python autocues.py "Playlist" --genre house --apply

--eval mede o acerto contra os cues que o usuário marcou à mão em Hip Hop e House.
Escrita: só em faixa SEM nenhum cue, rekordbox fechado, backup antes.
"""

import argparse
import os
import shutil
import statistics as st
import subprocess
import sys
from datetime import date
from uuid import uuid4

import logging
logging.disable(logging.WARNING)
import warnings
warnings.filterwarnings("ignore")

from djcues.constants import CUE_SYSTEM_BY_PAD
from djcues.db import get_db, load_track
from djcues.strategy import CueStrategy

FRAME_MS = 1024 / 22050 * 1000  # PVDI
# por gênero: tamanho da frase em compassos, e a quantos compassos do fim fica o C
GENRES = {"hiphop": {"phrase": 4, "exit": 28}, "house": {"phrase": 8, "exit": 56}}
HIPHOP_ROOT = "67134214"
HOUSE_FOLDERS = {"House", "Tech House", "Afro House", "Afrohouse"}
# A, B, C: as cores que o usuário já usa
USER_PADS = {"A": (1, 43), "B": (2, 8), "C": (3, 23)}
DJCUES_PADS = "DEFGH"


def downbeats(db, content) -> list[float]:
    """Downbeats (ms) do PQTZ. A primeira batida nem sempre é beat 1."""
    for path, af in db.read_anlz_files(content).items():
        if path.suffix == ".DAT":
            for tag in af.tags:
                if type(tag).__name__ == "PQTZAnlzTag":
                    return [t * 1000 for t, b in zip(tag.get_times(), tag.get_beats()) if b == 1]
    return []


def vocal_onset(vt) -> float | None:
    """Início da primeira região de voz forte com >= 2 s (mesma regra do djcues)."""
    if not vt:
        return None
    need, i = int(2000 / FRAME_MS), 0
    while i < len(vt):
        if vt[i] >= 3:
            s = i
            while i < len(vt) and vt[i] > 0:
                i += 1
            if i - s >= need:
                return s * FRAME_MS
        else:
            i += 1
    return None


def user_abc(bars: list[float], vt, duration_ms: float, genre: str) -> dict[str, float]:
    g, out = GENRES[genre], {}
    if not bars:
        return out
    out["A"] = bars[0]
    bar_ms = (bars[-1] - bars[0]) / max(len(bars) - 1, 1)
    p = g["phrase"]
    v = vocal_onset(vt)
    if v is not None:
        # primeira frase que começa no máximo 1 compasso depois da voz (anacruse)
        k = next((k for k in range(p, len(bars), p) if bars[k] >= v - bar_ms), None)
        if k is not None:
            out["B"] = bars[k]
    # C: começo de frase mais perto de `exit` compassos do fim
    target = duration_ms - g["exit"] * bar_ms
    cands = [bars[k] for k in range(0, len(bars), p)]
    if cands:
        out["C"] = min(cands, key=lambda t: abs(t - target))
    return out


def propose(db, content, genre: str, strategy: CueStrategy) -> dict[str, float]:
    t = load_track(content)
    pos = user_abc(downbeats(db, content), t.vocal_track, t.duration_ms, genre)
    dj = {k: c.position_ms for c in strategy.propose(t).hot_cues
          for k, s in CUE_SYSTEM_BY_PAD.items() if s.kind == c.kind}
    pos.update({p: dj[p] for p in DJCUES_PADS if p in dj})
    return pos


# ---------------------------------------------------------------- avaliação

def ground_truth(db) -> dict[str, set]:
    nodes = {str(p.ID): p for p in db.get_playlist()}

    def chain(p):
        while p is not None:
            yield p
            p = nodes.get(str(p.ParentID))

    out = {"hiphop": set(), "house": set()}
    for p in nodes.values():
        if p.Attribute != 0:
            continue
        anc = list(chain(p))[1:]
        g = ("hiphop" if any(str(a.ID) == HIPHOP_ROOT for a in anc)
             else "house" if any(a.Attribute == 1 and a.Name.strip() in HOUSE_FOLDERS for a in anc)
             else None)
        if g:
            out[g] |= {str(s.ContentID) for s in db.get_playlist_songs(PlaylistID=p.ID)}
    return out


def evaluate() -> int:
    db, strategy = get_db(), CueStrategy()
    for genre, ids in ground_truth(db).items():
        hits = {k: [] for k in "ABC"}
        err = {k: [] for k in "ABC"}
        skipped = 0
        for cid in ids:
            c = db.get_content(ID=cid)
            truth = {q.Kind: q.InMsec for q in db.get_cue(ContentID=cid) if q.Kind in (1, 2, 3)}
            if c is None or not truth or not c.BPM:
                continue
            try:
                t = load_track(c)
                pred = user_abc(downbeats(db, c), t.vocal_track, t.duration_ms, genre)
            except Exception:
                skipped += 1
                continue
            beat = 60000 / (c.BPM / 100)
            for pad, (kind, _) in USER_PADS.items():
                if kind in truth:
                    d = abs(pred[pad] - truth[kind]) if pad in pred else None
                    hits[pad].append(d is not None and d <= beat)
                    if d is not None:
                        err[pad].append(d / (4 * beat))
        print(f"\n{genre}  (puladas por erro de ANLZ: {skipped})")
        for pad in "ABC":
            h, e = hits[pad], err[pad]
            if h:
                print(f"  {pad}: {sum(h)}/{len(h)} ({100 * sum(h) / len(h):.0f}%) a até 1 batida;"
                      f" erro mediano {st.median(e):.1f} compassos" if e else "")
    return 0


# ---------------------------------------------------------------- escrita

def apply(db, content, pos: dict[str, float]) -> int:
    from pyrekordbox.db6 import tables
    n = 0
    for pad, ms in pos.items():
        if pad in USER_PADS:
            kind, cti = USER_PADS[pad]
            color, label = -1, ""
        else:
            s = CUE_SYSTEM_BY_PAD[pad]
            kind, cti, color, label = s.kind, s.hot_cue_color_table_index, s.hot_cue_color, s.hot_cue_label
        ms = int(ms)
        db.add(tables.DjmdCue.create(
            ID=str(db.generate_unused_id(tables.DjmdCue)), ContentID=str(content.ID),
            ContentUUID=content.UUID, UUID=str(uuid4()), Kind=kind,
            InMsec=ms, InFrame=int(ms * 0.15), InMpegFrame=0, InMpegAbs=0,
            OutMsec=-1, OutFrame=-1, OutMpegFrame=-1, OutMpegAbs=-1,
            Color=color, ColorTableIndex=cti, ActiveLoop=-1, Comment=label,
            BeatLoopSize=0, CueMicrosec=0))
        n += 1
    return n


def selftest() -> int:
    bars = [i * 2000.0 for i in range(100)]  # 120 BPM, compasso de 2 s
    vt = [0] * int(33000 / FRAME_MS) + [4] * 100  # voz entra em ~33 s
    r = user_abc(bars, vt, 200000, "hiphop")
    assert r["A"] == 0 and r["B"] == 32000, r  # compasso 16 (frase de 4), 1 compasso de folga
    assert r["C"] == 144000, r  # 200 s - 28 compassos = 144 s, compasso 72 (múltiplo de 4)
    assert user_abc(bars, None, 200000, "house").keys() == {"A", "C"}
    print("selftest ok")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("playlist", nargs="?")
    ap.add_argument("--genre", choices=GENRES)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--eval", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if a.eval:
        return evaluate()
    if not (a.playlist and a.genre):
        ap.error("informe a playlist e --genre")
    db, strategy = get_db(), CueStrategy()
    pl = next((p for p in db.get_playlist() if p.Name == a.playlist and p.Attribute == 0), None)
    if pl is None:
        print(f"playlist não encontrada: {a.playlist}")
        return 1
    plan, notes = [], {"já tem cue": 0, "sem análise": 0}
    for s in db.get_playlist_songs(PlaylistID=pl.ID):
        c = s.Content
        if c is None:
            continue
        if db.get_cue(ContentID=c.ID).count():
            notes["já tem cue"] += 1
            continue
        try:
            pos = propose(db, c, a.genre, strategy)
        except Exception:
            pos = {}
        if not pos:
            notes["sem análise"] += 1
            continue
        plan.append((c, pos))
        print(f"  {c.Title[:40]:40} " + " ".join(f"{p}={v / 1000:.1f}" for p, v in sorted(pos.items())))
    print(f"\na marcar: {len(plan)}  " + "  ".join(f"{k}: {v}" for k, v in notes.items()))
    if not a.apply or not plan:
        return 0
    if subprocess.run(["pgrep", "-f", "rekordbo[x][.]app"], capture_output=True).returncode == 0:
        print("rekordbox ABERTO -- feche antes de gravar")
        return 1
    src = os.path.join(str(db.db_directory), "master.db")
    bak = f"/Volumes/KBOOZHD/Music/_Backup-master.db-{date.today()}-pre-autocues"
    shutil.copy2(src, bak)
    total = sum(apply(db, c, pos) for c, pos in plan)
    db.commit()
    print(f"gravados {total} cues em {len(plan)} faixas. backup: {bak}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
