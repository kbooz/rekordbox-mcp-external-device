#!/usr/bin/env python
"""Clona playlists do rekordbox para o Serato: hotcues, grade e crates.

  uv run python rb2serato.py                  # relatório, não grava nada
  uv run python rb2serato.py --apply          # grava as tags Serato nos mp3
  uv run python rb2serato.py --apply --crates # + espelha as playlists no location.sqlite
  uv run python rb2serato.py --rollback <json>
  uv run python rb2serato.py --selftest

Cues e grade do Serato moram SÓ na tag do arquivo (GEOB "Serato Markers2" e
"Serato BeatGrid") — dj_asset_metadata não guarda nada disso. Então a conversão
é: ler djmdCue + a grade do ANLZ do rekordbox e escrever esses dois GEOB.

Posição bate 1:1: rekordbox InMsec == posição do Serato em ms (conferido em
faixa que já tinha os dois lados). Não há offset de encoder a corrigir.

Memory cue vira hotcue: os que coincidem com um hotcue existente (±15 ms) são
descartados — o rekordbox duplica cada hotcue como memory —, o resto ocupa os
slots livres em ordem de tempo, até os 8 do Serato.

BPMLOCK vai ligado por padrão: sem ele a análise do Serato reescreve a grade
(é a armadilha 7 do AGENTS.md do outro lado da cerca). --no-lock desliga.
"""

import argparse
import base64
import json
import os
import shutil
import struct
import sqlite3
import subprocess
import sys
import unicodedata
from datetime import datetime

import construct.core as _cc

_orig_const_parse = _cc.Const._parse


def _lenient_const(self, stream, context, path):
    try:
        return _orig_const_parse(self, stream, context, path)
    except _cc.ConstError:
        return self.value


_cc.Const._parse = _lenient_const

from mutagen.id3 import ID3, GEOB, TKEY  # noqa: E402
from pyrekordbox import Rekordbox6Database  # noqa: E402
from pyrekordbox.anlz import AnlzFile  # noqa: E402
from sqlalchemy import text  # noqa: E402

RB_DIR = os.path.expanduser("~/Library/Pioneer/rekordbox")
SHARE = os.path.join(RB_DIR, "share")
VOLUME = "/Volumes/KBOOZHD"
SERATO_DB = VOLUME + "/_Serato_/Library/location.sqlite"
BACKUP_DIR = VOLUME + "/Music"
HIPHOP_FOLDER = "67134214"

# djmdCue.Kind pula o 4 (AGENTS.md, armadilha 8); slot do Serato é 0-based.
KIND2SLOT = {1: 0, 2: 1, 3: 2, 5: 3, 6: 4, 7: 5, 8: 6, 9: 7}
MEM_TOLERANCE_MS = 15

# Colhido dos 382 mp3 que já tinham Markers2 escrito pelo Serato, casando a
# posição do cue com o ColorTableIndex do rekordbox. O resto veio da tabela
# RGB do ANLZ (RGB2CTI do restore_from_usb.py), invertida.
CTI2RGB = {
    1: (0x00, 0x00, 0xCC), 8: (0x45, 0xAC, 0xDB), 19: (0x30, 0xD2, 0x6E),
    21: (0x00, 0xFF, 0x00), 23: (0x7D, 0xC1, 0x3D), 32: (0xFF, 0xE8, 0x00),
    36: (0xFF, 0x8C, 0x00), 38: (0xFF, 0x5E, 0x00), 43: (0xFF, 0x37, 0x6F),
    60: (0xAA, 0x72, 0xFF),
}
# Paleta padrão do Serato, usada quando o rekordbox não gravou cor.
SLOT_RGB = [(0xCC, 0x00, 0x00), (0xCC, 0x44, 0x00), (0xCC, 0x88, 0x00),
            (0xCC, 0xCC, 0x00), (0x88, 0xCC, 0x00), (0x44, 0xCC, 0x00),
            (0x00, 0xCC, 0x00), (0x00, 0xCC, 0x44)]


def nfc(s):
    return unicodedata.normalize("NFC", s)


def guard(check_serato=True):
    if check_serato and subprocess.run(
            ["pgrep", "-f", "Serato D[J]"], capture_output=True).returncode == 0:
        sys.exit("Serato está aberto — feche antes de gravar.")


# --------------------------------------------------------------------------
# formato Serato
# --------------------------------------------------------------------------

def b64_decode(raw):
    """base64 do Serato: sem newline garantido e às vezes sem padding."""
    raw = raw.replace(b"\n", b"").rstrip(b"\x00")
    while len(raw) % 4 == 1:
        raw = raw[:-1]
    return base64.b64decode(raw + b"=" * (-len(raw) % 4))


def markers2_entries(payload):
    """[(nome, dados)] das entradas de um payload Markers2 já decodificado."""
    out, i = [], 2
    while i < len(payload):
        j = payload.find(b"\x00", i)
        if j < 0:
            break
        name = payload[i:j]
        if not name:
            break
        ln = int.from_bytes(payload[j + 1:j + 5], "big")
        out.append((name, payload[j + 5:j + 5 + ln]))
        i = j + 5 + ln
    return out


def build_markers2(cues, color=b"\x00\xff\xff\xff", bpmlock=True):
    """cues: [(slot, pos_ms, (r,g,b), nome)]. Devolve o corpo do GEOB."""
    body = bytearray(b"\x01\x01")

    def entry(name, data):
        body.extend(name + b"\x00" + len(data).to_bytes(4, "big") + data)

    entry(b"COLOR", color)
    for slot, pos, rgb, name in sorted(cues):
        entry(b"CUE", bytes([0, slot]) + int(pos).to_bytes(4, "big")
              + b"\x00" + bytes(rgb) + b"\x00\x00"
              + name.encode("utf-8", "replace") + b"\x00")
    entry(b"BPMLOCK", b"\x01" if bpmlock else b"\x00")
    return b"\x01\x01" + base64.b64encode(bytes(body))


def build_beatgrid(markers, final_bpm):
    """markers: [(pos_s, beats_ate_o_proximo)] não-terminais; + o terminal."""
    out = bytearray(b"\x01\x00")
    out.extend((len(markers) + 1).to_bytes(4, "big"))
    for pos, beats in markers:
        out.extend(struct.pack(">fI", pos, beats))
    out.extend(struct.pack(">ff", final_bpm[0], final_bpm[1]))
    out.append(0)
    return bytes(out)


# --------------------------------------------------------------------------
# lado rekordbox
# --------------------------------------------------------------------------

def grid_from_anlz(path):
    """(markers_nao_terminais, (pos_s_final, bpm_final)) a partir do PQTZ.

    Marcador do Serato tem que cair em downbeat; o rekordbox marca isso em
    `beat == 1`. A primeira entrada do PQTZ nem sempre é downbeat (219 das 662
    faixas começam em 2, 3 ou 4), então procuro o primeiro beat 1.
    """
    entries = None
    for tag in AnlzFile.parse_file(path).tags:
        if type(tag).__name__ == "PQTZAnlzTag":
            entries = tag.content.entries
    if not entries:
        return None
    downs = [i for i, e in enumerate(entries) if e.beat == 1]
    if not downs:
        return None
    start = downs[0]
    beats = entries[start:]
    # fronteiras de tempo, sempre puxadas para o downbeat seguinte
    bounds = [0]
    for i in range(1, len(beats)):
        if beats[i].tempo != beats[i - 1].tempo:
            j = i
            while j < len(beats) and beats[j].beat != 1:
                j += 1
            if j < len(beats) and j != bounds[-1]:
                bounds.append(j)
    markers = []
    for a, b in zip(bounds, bounds[1:]):
        markers.append((beats[a].time / 1000.0, b - a))
    last = bounds[-1]
    return markers, (beats[last].time / 1000.0, beats[last].tempo / 100.0)


def cues_for(rows, keep_names):
    """djmdCue -> [(slot, pos_ms, rgb, nome)] com memory cue virando hotcue."""
    hot, mem = [], []
    for kind, ms, cti, comment in rows:
        if ms is None or ms < 0:
            continue
        name = (comment or "") if keep_names else ""
        if kind in KIND2SLOT:
            hot.append((KIND2SLOT[kind], int(ms), cti, name))
        elif kind == 0:
            mem.append((int(ms), cti, name))
    hot.sort()
    used = {h[0] for h in hot}
    taken = sorted(h[1] for h in hot)
    out = [(s, ms, CTI2RGB.get(cti) or SLOT_RGB[s], nm) for s, ms, cti, nm in hot]
    free = [s for s in range(8) if s not in used]
    promoted = 0
    for ms, cti, nm in sorted(mem):
        if not free:
            break
        if any(abs(ms - t) <= MEM_TOLERANCE_MS for t in taken):
            continue
        s = free.pop(0)
        taken.append(ms)
        out.append((s, ms, CTI2RGB.get(cti) or SLOT_RGB[s], nm))
        promoted += 1
    return out, promoted, len(mem)


def playlist_subtree(db, root):
    rows = db.session.execute(text(
        "select ID,Name,ParentID,Attribute from djmdPlaylist "
        "where rb_local_deleted=0")).fetchall()
    kids = {}
    for r in rows:
        kids.setdefault(str(r[2]), []).append(r)

    def walk(pid, depth):
        out = []
        for r in sorted(kids.get(pid, []), key=lambda x: x[1]):
            out.append({"id": str(r[0]), "name": r[1],
                        "folder": bool(r[3]), "depth": depth, "parent": pid})
            out += walk(str(r[0]), depth + 1)
        return out

    return walk(root, 0)


def collect(db, root):
    tree = playlist_subtree(db, root)
    pls = [p for p in tree if not p["folder"]]
    ids = ",".join(p["id"] for p in pls)
    if not ids:
        sys.exit("nenhuma playlist sob esse ID.")
    for p in pls:
        p["tracks"] = [str(r[0]) for r in db.session.execute(text(
            "select ContentID from djmdSongPlaylist where PlaylistID=:p "
            "and rb_local_deleted=0 order by TrackNo"), {"p": p["id"]})]
    content = {}
    for r in db.session.execute(text(
            "select distinct c.ID,c.FolderPath,c.AnalysisDataPath,c.BPM,c.Title,"
            "c.Length,c.FileSize,k.ScaleName from djmdSongPlaylist sp "
            "join djmdContent c on c.ID=sp.ContentID "
            "left join djmdKey k on k.ID=c.KeyID "
            f"where sp.PlaylistID in ({ids}) and sp.rb_local_deleted=0 "
            "and c.rb_local_deleted=0")):
        content[str(r[0])] = {"path": r[1], "anlz": r[2], "bpm": r[3],
                              "title": r[4], "length": r[5], "size": r[6],
                              "key": r[7] or ""}
    cues = {}
    for r in db.session.execute(text(
            "select ContentID,Kind,InMsec,ColorTableIndex,Comment from djmdCue "
            f"where rb_local_deleted=0 and ContentID in ({','.join(content)})")):
        cues.setdefault(str(r[0]), []).append((r[1], r[2], r[3], r[4]))

    # Duas linhas do rekordbox podem apontar para o mesmo arquivo — é a duplicata
    # NFC/NFD da armadilha 11 do AGENTS.md, e os cues moram só numa delas. Sem
    # colapsar, a linha vazia grava por último e apaga o que a outra escreveu.
    best = {}
    for cid, c in content.items():
        k = nfc(c["path"])
        if k not in best or len(cues.get(cid, [])) > len(cues.get(best[k], [])):
            best[k] = cid
    keep = set(best.values())
    dropped = len(content) - len(keep)
    # a playlist ainda aponta para o ID descartado; redireciono para o gêmeo
    alias = {cid: best[nfc(c["path"])] for cid, c in content.items()
             if cid not in keep}
    content = {cid: c for cid, c in content.items() if cid in keep}
    return tree, pls, content, cues, dropped, alias


# --------------------------------------------------------------------------
# escrita das tags
# --------------------------------------------------------------------------

# Markers_ é o formato antigo; o Serato prefere o Markers2 quando há os dois,
# mas 9 arquivos aqui carregam os dois e não vale deixar cue velho pendurado.
TOUCHED = ("Serato Markers2", "Serato BeatGrid", "Serato Autotags",
           "Serato Markers_")


def write_tags(path, markers2, beatgrid, bpm, key, undo):
    tag = ID3(path)
    prev = {}
    for k, v in list(tag.items()):
        if k.startswith("GEOB") and v.desc in TOUCHED:
            prev[v.desc] = base64.b64encode(v.data).decode()
    if tag.get("TKEY") is not None:
        prev["#TKEY"] = str(tag["TKEY"])
    undo[path] = prev

    # O Serato lê a key do frame TKEY e guarda a string crua, sem converter
    # notação. O rekordbox guarda a dele no djmdKey e não escreve no arquivo,
    # então 336 das 661 faixas de hiphop chegavam no Serato sem key nenhuma —
    # e as que tinham vinham em notação clássica, discordando do Camelot que o
    # rekordbox mostra. Escrever a do rekordbox alinha os dois lados.
    if key:
        tag.delall("TKEY")
        tag.add(TKEY(encoding=3, text=key))

    def put(desc, data):
        tag.delall("GEOB:" + desc)
        tag.add(GEOB(encoding=0, mime="application/octet-stream",
                     desc=desc, data=data))

    tag.delall("GEOB:Serato Markers_")
    put("Serato Markers2", markers2)
    put("Serato BeatGrid", beatgrid)
    if "Serato Autotags" in prev:  # só corrijo o BPM se o Serato já criou
        old = base64.b64decode(prev["Serato Autotags"])
        parts = old[2:].split(b"\x00")
        parts[0] = f"{bpm:.2f}".encode()
        put("Serato Autotags", b"\x01\x01" + b"\x00".join(parts))
    tag.save(path)


def rollback(path_json):
    undo = json.load(open(path_json))
    for path, prev in undo.items():
        tag = ID3(path)
        for desc in TOUCHED:
            tag.delall("GEOB:" + desc)
            if desc in prev:
                tag.add(GEOB(encoding=0, mime="application/octet-stream",
                             desc=desc, data=base64.b64decode(prev[desc])))
        tag.delall("TKEY")
        if "#TKEY" in prev:
            tag.add(TKEY(encoding=3, text=prev["#TKEY"]))
        tag.save(path)
    print(f"revertidos {len(undo)} arquivos")


# --------------------------------------------------------------------------
# crates no location.sqlite
# --------------------------------------------------------------------------

def portable(path):
    return path[len(VOLUME) + 1:]


def sync_crates(tree, pls, content, alias, root_name="Hip Hop"):
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    shutil.copy2(SERATO_DB, f"{BACKUP_DIR}/_Backup-location.sqlite-{stamp}")
    con = sqlite3.connect(SERATO_DB)
    con.execute("PRAGMA foreign_keys=ON")
    rev = con.execute("select revision from serato").fetchone()[0] + 1

    # o índice de portable_id é NOCASE, e o macOS grava acento em NFD
    known = {nfc(p).lower(): i for i, p in
             con.execute("select id,portable_id from asset")}
    space = con.execute("select id from space limit 1").fetchone()[0]
    next_sa = (con.execute("select coalesce(max(id),0) from space_asset")
               .fetchone()[0])
    next_c = con.execute("select coalesce(max(id),0) from container").fetchone()[0]

    asset_id = {}
    added = 0
    fixed = 0
    for cid, c in content.items():
        pid = portable(c["path"])
        hit = known.get(nfc(pid).lower())
        if hit:
            asset_id[cid] = hit
            # o BPM que a lista do Serato mostra vem daqui, não da tag: sem isso
            # as faixas que já estavam no acervo continuam exibindo o BPM que a
            # análise do Serato errou, mesmo com a grade nova no arquivo.
            con.execute("update asset set bpm=?,key=?,revision=? where id=?",
                        ((c["bpm"] or 0) / 100.0, c["key"], rev, hit))
            fixed += 1
            continue
        cur = con.execute(
            "insert into asset (revision,portable_id,file_name,file_size,type,"
            "format,artist,name,key,bpm,length_ms,length_sec) "
            "values (?,?,?,?,'audio','mp3','',?,?,?,?,?)",
            (rev, pid, os.path.basename(pid),
             os.path.getsize(c["path"]), c["title"] or "", c["key"],
             (c["bpm"] or 0) / 100.0, c["length"] * 1000 if c["length"] else 0,
             c["length"] or 0))
        asset_id[cid] = cur.lastrowid
        next_sa += 1
        con.execute("insert into space_asset (id,asset_id,space_id) values (?,?,?)",
                    (next_sa, cur.lastrowid, space))
        added += 1

    sa = {a: s for s, a in con.execute("select id,asset_id from space_asset")}
    # chaveado por (pai, nome): há duas playlists "01" na árvore de hiphop,
    # uma em cada OnTop, e por nome só elas viravam a mesma crate.
    containers = {(c[2], c[1]): c[0] for c in
                  con.execute("select id,name,parent_id from container")}

    def crate(name, parent):
        nonlocal next_c
        name = name.replace("/", "-")
        if (parent, name) in containers:
            return containers[(parent, name)]
        next_c += 1
        order = con.execute("select coalesce(max(list_order),0)+1 from container "
                            "where parent_id=?", (parent,)).fetchone()[0]
        con.execute("insert into container (id,revision,parent_id,name,type,"
                    "list_order,space_id,time_added,expanded) "
                    "values (?,?,?,?,1,?,?,strftime('%s','now'),0)",
                    (next_c, rev, parent, name, order, space))
        containers[(parent, name)] = next_c
        return next_c

    root = crate(root_name, con.execute(
        "select id from container where type=0 and parent_id is not null"
    ).fetchone()[0])

    by_rb = {}
    linked = 0
    for node in tree:
        parent = by_rb.get(node["parent"], root)
        by_rb[node["id"]] = crate(node["name"], parent)
    for p in pls:
        cont = by_rb[p["id"]]
        have = {r[0] for r in con.execute(
            "select space_asset_id from container_asset where container_id=?",
            (cont,))}
        order = con.execute("select coalesce(max(list_order),0) from "
                            "container_asset where container_id=?",
                            (cont,)).fetchone()[0]
        for cid in p["tracks"]:
            aid = asset_id.get(alias.get(cid, cid))
            if aid is None or sa.get(aid) is None or sa[aid] in have:
                continue
            order += 1
            con.execute("insert into container_asset (revision,container_id,"
                        "space_asset_id,list_order) values (?,?,?,?)",
                        (rev, cont, sa[aid], order))
            have.add(sa[aid])
            linked += 1

    con.execute("update serato set revision=?", (rev,))
    con.commit()
    con.close()
    print(f"crates: {added} faixas novas no acervo, {fixed} BPM realinhados, "
          f"{linked} vínculos, backup em _Backup-location.sqlite-{stamp}")


# --------------------------------------------------------------------------

def selftest():
    # memory cue que coincide com hotcue é descartado; o resto sobe de slot
    rows = [(1, 100, 43, "A"), (2, 5000, 8, ""), (0, 100, None, ""),
            (0, 108, None, ""), (0, 9000, None, ""), (0, 12000, None, "")]
    out, promoted, total = cues_for(rows, True)
    assert total == 4 and promoted == 2, (promoted, total)
    slots = sorted(o[0] for o in out)
    assert slots == [0, 1, 2, 3], slots
    assert dict((o[0], o[1]) for o in out) == {0: 100, 1: 5000, 2: 9000, 3: 12000}
    assert out[0][2] == CTI2RGB[43]

    # cor ausente cai na paleta do Serato
    out, _, _ = cues_for([(1, 0, None, "")], True)
    assert out[0][2] == SLOT_RGB[0]

    # tolerância: 15 ms casa, 16 ms não
    assert cues_for([(1, 100, None, ""), (0, 115, None, "")], True)[1] == 0
    assert cues_for([(1, 100, None, ""), (0, 116, None, "")], True)[1] == 1

    # nunca passa de 8 slots
    rows = [(0, i * 1000, None, "") for i in range(1, 20)]
    assert len(cues_for(rows, True)[0]) == 8

    # round-trip do Markers2 contra o byte a byte que o Serato escreveu
    real = (b"\x01\x01COLOR\x00\x00\x00\x00\x04\x00\xff\xff\xff"
            b"CUE\x00\x00\x00\x00\x12\x00\x00\x00\x00\x00\x22\x00\xff\x37\x6f"
            b"\x00\x00Cue 1\x00BPMLOCK\x00\x00\x00\x00\x01\x00")
    mine = build_markers2([(0, 34, (0xFF, 0x37, 0x6F), "Cue 1")], bpmlock=False)
    assert b64_decode(mine[2:]) == real, b64_decode(mine[2:])
    ents = markers2_entries(real)
    assert [e[0] for e in ents] == [b"COLOR", b"CUE", b"BPMLOCK"]

    # grade de tempo único, conferida contra o GEOB real de Can I Kick It
    assert build_beatgrid([], (34 / 1000.0, 9700 / 100.0)) == \
        b"\x01\x00\x00\x00\x00\x01=\x0bC\x96B\xc2\x00\x00\x00"
    g = build_beatgrid([(1.0, 64)], (33.0, 174.0))
    assert g[:6] == b"\x01\x00\x00\x00\x00\x02" and len(g) == 2 + 4 + 8 + 8 + 1
    print("selftest ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder", default=HIPHOP_FOLDER,
                    help="ID da pasta de playlists no rekordbox")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--crates", action="store_true",
                    help="espelha a árvore de playlists no location.sqlite")
    ap.add_argument("--no-lock", action="store_true",
                    help="não trava a grade (o Serato pode reanalisar e perdê-la)")
    ap.add_argument("--no-key", action="store_true",
                    help="não escreve a key do rekordbox no TKEY")
    ap.add_argument("--no-names", action="store_true",
                    help="não copia o comentário do cue como nome")
    ap.add_argument("--rollback", metavar="JSON")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if args.rollback:
        guard()
        return rollback(args.rollback)

    db = Rekordbox6Database(db_dir=RB_DIR)
    tree, pls, content, cues, dropped, alias = collect(db, args.folder)
    print(f"{len(pls)} playlists, {len(content)} faixas únicas"
          + (f" ({dropped} linhas duplicadas colapsadas)" if dropped else ""))

    if args.apply:
        guard()
    undo, stats = {}, {"cues": 0, "prom": 0, "mem": 0, "semcue": 0,
                       "semgrid": 0, "multi": 0, "erro": 0, "faltando": 0}
    for cid, c in sorted(content.items(), key=lambda x: x[1]["path"]):
        if not os.path.exists(c["path"]):
            stats["faltando"] += 1
            continue
        cue_list, prom, mem = cues_for(cues.get(cid, []), not args.no_names)
        stats["cues"] += len(cue_list)
        stats["prom"] += prom
        stats["mem"] += mem
        if not cue_list:
            stats["semcue"] += 1
        grid = grid_from_anlz(SHARE + c["anlz"]) if c["anlz"] else None
        if not grid:
            stats["semgrid"] += 1
            continue
        if grid[0]:
            stats["multi"] += 1
        if not args.apply:
            continue
        try:
            write_tags(c["path"],
                       build_markers2(cue_list, bpmlock=not args.no_lock),
                       build_beatgrid(*grid), (c["bpm"] or 0) / 100.0,
                       "" if args.no_key else c["key"], undo)
        except Exception as exc:
            stats["erro"] += 1
            print(f"  ERRO {os.path.basename(c['path'])}: {exc}")

    print(f"  {stats['cues']} hotcues gravados "
          f"({stats['prom']} promovidos de {stats['mem']} memory cues)")
    print(f"  {stats['semcue']} faixas sem cue nenhum, "
          f"{stats['semgrid']} sem grade, {stats['multi']} com tempo variável")
    if stats["faltando"]:
        print(f"  {stats['faltando']} arquivos ausentes no disco")

    if args.apply:
        stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
        out = f"{BACKUP_DIR}/_Backup-serato-tags-{stamp}.json"
        json.dump(undo, open(out, "w"))
        print(f"  {len(undo)} arquivos gravados, {stats['erro']} erros")
        print(f"  rollback: uv run python rb2serato.py --rollback {out}")
        if args.crates:
            sync_crates(tree, pls, content, alias)
    else:
        print("\nrelatório apenas. --apply grava as tags, "
              "--apply --crates cria também as crates.")


if __name__ == "__main__":
    main()
