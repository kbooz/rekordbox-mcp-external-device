#!/usr/bin/env python
"""
Faz a linha criada pelo ingest.py ficar igual a que o rekordbox cria, para o
deck aceitar carregar a faixa.

O diagnostico veio de um par controlado -- 'Rapadura - Meu Ceara', duas linhas
apontando para o MESMO arquivo:

    ID 266864494  add_content()  ContentLink=4140558  0 cues  DJPlayCount=NULL
    ID 218883430  rekordbox      ContentLink=3999246  6 cues  DJPlayCount=0

Dar Load na primeira nao reage; o rekordbox resolve o arquivo para a segunda e
carrega ela, com os hotcues. Faixa que so tem a linha do add_content (dez a dez,
Nego Gallo) nao carrega de jeito nenhum -- nao ha gemea para onde cair.

Comparando as duas linhas, o add_content deixa ~24 colunas em NULL onde o
rekordbox grava um default ('', 0, 0.0, 'on', 'null'), e erra o ContentLink.
Este script preenche esses defaults.

NAO se sabe QUAL coluna e a que trava o Load -- pode ser ContentLink, pode ser
DeliveryControl, pode ser o conjunto. Por isso: teste em UMA faixa antes.

    uv run python fix_loadable.py                    # relatorio
    uv run python fix_loadable.py --apply            # so a faixa de teste
    uv run python fix_loadable.py --all --apply      # todas as 1742
    uv run python fix_loadable.py --rollback --apply # desfaz

Rekordbox FECHADO para qualquer --apply.
"""

import argparse
import os
import json
import shutil
import subprocess
import sys
from datetime import date

from pyrekordbox import Rekordbox6Database

DB_DIR = os.path.expanduser("~/Library/Pioneer/rekordbox")
BACKUP_DIR = "/Volumes/KBOOZHD/Music"
ANTES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fix_loadable_antes.json")

# Faixa de teste: 'Nego Gallo - Downtown'. So tem a linha do ingest, entao o
# Load nao reage -- se ela passar a carregar, o conserto e esse.
TESTE = "242159735"

# ContentLink que o rekordbox usa nas linhas que ele proprio cria hoje.
CONTENT_LINK_BOM = 3999246

# Coluna -> default que o rekordbox grava. Tirado da linha 218883430.
DEFAULTS = {
    "FileNameS": "", "Commnt": "", "Rating": 0, "ReleaseYear": 0, "ColorID": 0,
    "DJPlayCount": 0, "DiscNo": 0, "TrackNo": 0, "Subtitle": "", "ReleaseDate": "",
    "ModifiedByRBM": "", "DeliveryControl": "on", "DeliveryComment": "",
    "Lyricist": "", "ISRC": "", "SamplerTrackInfo": 0, "SamplerPlayOffset": 0,
    "SamplerGain": 0.0, "VideoAssociate": 0, "LyricStatus": 0, "ServiceID": 0,
    "OrgFolderPath": "", "Reserved1": "", "ExtInfo": "null",
    "ContentLink": CONTENT_LINK_BOM,
}


def rekordbox_aberto() -> bool:
    return subprocess.run(["pgrep", "-f", "rekordbo[x][.]app"],
                          capture_output=True).returncode == 0


def backup(etapa: str) -> str:
    dest = os.path.join(BACKUP_DIR, f"_Backup-master.db-{date.today()}-{etapa}")
    shutil.copy2(os.path.join(DB_DIR, "master.db"), dest)
    return dest


def alvos(cur, todas: bool) -> list[str]:
    if not todas:
        return [TESTE]
    cur.execute("""SELECT ID FROM djmdContent
                   WHERE rb_local_deleted=0 AND ContentLink=? AND DeliveryControl IS NULL""",
                (4140558,))
    return [r[0] for r in cur.fetchall()]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="grava; senao dry-run")
    ap.add_argument("--all", action="store_true", help="todas, nao so a faixa de teste")
    ap.add_argument("--rollback", action="store_true", help="desfaz usando o snapshot")
    args = ap.parse_args()

    if args.apply and rekordbox_aberto():
        print("rekordbox esta ABERTO -- feche antes.")
        return 1

    db = Rekordbox6Database(db_dir=DB_DIR)
    con = db.engine.raw_connection()
    cur = con.cursor()
    cols = list(DEFAULTS)

    if args.rollback:
        if not os.path.exists(ANTES):
            print(f"nada a desfazer: {ANTES} nao existe")
            return 1
        antes = json.load(open(ANTES))
        print(f"desfazendo {len(antes)} linhas")
        if not args.apply:
            print("\n(rollback tambem precisa de --apply)")
            return 0
        print("backup:", backup("pre-rollback-loadable"))
        for cid, valores in antes.items():
            cur.execute(f"UPDATE djmdContent SET {','.join(c+'=?' for c in cols)} WHERE ID=?",
                        [valores[c] for c in cols] + [cid])
        con.commit()
        print("revertidas.")
        return 0

    ids = alvos(cur, args.all)
    print(f"linhas a reparar: {len(ids)}")
    for cid in ids[:3]:
        cur.execute("SELECT Title FROM djmdContent WHERE ID=?", (cid,))
        print(f"    {cid}  {cur.fetchone()[0]!r}")
    if len(ids) > 3:
        print(f"    ... e mais {len(ids)-3}")
    print(f"\ncolunas a preencher: {len(cols)}")

    if not args.apply:
        print("\n(dry-run - nada gravado. rode com --apply)")
        return 0

    print("backup:", backup("pre-loadable"))
    antes = {}
    for cid in ids:
        cur.execute(f"SELECT {','.join(cols)} FROM djmdContent WHERE ID=?", (cid,))
        antes[cid] = dict(zip(cols, cur.fetchone()))
    with open(ANTES, "w") as f:
        json.dump(antes, f, indent=1)
    print(f"estado anterior salvo em {ANTES}")

    for cid in ids:
        cur.execute(f"UPDATE djmdContent SET {','.join(c+'=?' for c in cols)} WHERE ID=?",
                    [DEFAULTS[c] for c in cols] + [cid])
    con.commit()
    print(f"reparadas: {len(ids)}")
    print("\nabra o rekordbox e tente carregar a faixa.")
    print("nao resolveu? uv run python fix_loadable.py --rollback --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
