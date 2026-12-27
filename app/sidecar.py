"""Posizionamento automatico delle foto da un file ``wedge.json``.

Il file arriva da CantiereBoard (esportazione "per Wedge") o dall'app per
telefono CantiereBoard Foto, e sta nella cartella delle foto del progetto,
accanto alle foto che descrive. A ogni sincronizzazione Wedge lo legge e
posiziona le foto **ancora da posizionare**: chi ha già sistemato o saltato
una foto a mano non se la vede cambiare.

Ogni foto viene applicata una volta sola (tabella ``sidecar_applied``): se
dopo un'importazione si fa "reset" di una foto in Wedge, il file non la
riposiziona alla sincronizzazione successiva.

Wedge continua a non scrivere nelle cartelle del progetto: ``wedge.json`` si
legge e basta, come le foto.

Formato (versione 1), per ogni voce di ``foto``:

- ``file``: percorso della foto relativo alla cartella di ``wedge.json``;
- ``planimetria``: nome del file nella cartella ``plans/`` del progetto;
- la posizione, in uno di due modi:
  - ``u``, ``v``: 0–1 sulla prima pagina, origine in alto a sinistra
    (li scrive l'app del telefono);
  - ``cantiereboard.x``, ``cantiereboard.y``: coordinate del disegno di
    CantiereBoard per i PDF (punti tipografici, Y in su, pagine in colonna
    centrate sulla più larga, staccate di 24 pt: vedi MotorePdf.js);
- ``angolo``: gradi in convenzione Wedge (0 = destra, orario);
- ``apertura``: ampiezza del cono in gradi.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Callable, Optional

NOME_FILE = "wedge.json"
FORMATO = "wedge-posizioni"
VERSIONI = {1}

# Lo spazio fra le pagine di un PDF in CantiereBoard (MotorePdf.STACCO).
STACCO_PAGINE_PT = 24.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS sidecar_files (
    project_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    PRIMARY KEY (project_id, path)
);
CREATE TABLE IF NOT EXISTS sidecar_applied (
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (project_id, name)
);
"""


def trova_sidecar(photos_dir: Path) -> list[Path]:
    """Tutti i ``wedge.json`` sotto la cartella delle foto, con le stesse
    regole di ``list_dir_recursive`` (niente cartelle nascoste o di servizio)."""
    trovati = []
    if not photos_dir.exists():
        return trovati
    for root, dirs, files in os.walk(photos_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not d.startswith("@"))
        if NOME_FILE in files:
            trovati.append(Path(root) / NOME_FILE)
    return trovati


def _pagine_pdf(src: Path) -> list[tuple[float, float]]:
    """Larghezza e altezza di ogni pagina, in punti, come le vede pdf.js
    (``getViewport({scale: 1})``): con il ritaglio e la rotazione applicati.
    È quello che restituisce anche ``page.rect`` di PyMuPDF."""
    import fitz  # PyMuPDF, già usato per rasterizzare le planimetrie

    doc = fitz.open(src)
    try:
        return [(p.rect.width, p.rect.height) for p in doc]
    finally:
        doc.close()


def _dimensioni_raster(plan_src: Path, pagine: Optional[list[tuple[float, float]]]) -> tuple[float, float]:
    """Dimensioni dell'immagine su cui Wedge disegna i coni: per i PDF il PNG
    largo 2000 px della prima pagina (``render_pdf_plan``), per le immagini la
    loro dimensione naturale."""
    if plan_src.suffix.lower() == ".pdf":
        w, h = pagine[0]
        return 2000.0, 2000.0 * h / w
    from PIL import Image

    with Image.open(plan_src) as im:
        return float(im.width), float(im.height)


def _uv_da_cantiereboard(pagine: list[tuple[float, float]], x: float, y: float) -> Optional[tuple[float, float]]:
    """Da coordinate del disegno di CantiereBoard a u, v sulla prima pagina.

    In CantiereBoard la prima pagina occupa x ∈ [(Lmax − L)/2, (Lmax + L)/2]
    e y ∈ [−H, 0], con Lmax la pagina più larga. Fuori dalla prima pagina
    restituisce None: Wedge mostra solo quella."""
    larghezza_max = max(w for w, _ in pagine)
    w, h = pagine[0]
    x0 = (larghezza_max - w) / 2.0
    u = (x - x0) / w
    v = -y / h
    if not (0.0 <= u <= 1.0 and 0.0 <= v <= 1.0):
        return None
    return u, v


def _trova_planimetria(nome: str, piante: list[str]) -> Optional[str]:
    """Il file di planimetria di nome ``nome``: uguale, poi senza badare alle
    maiuscole, poi con lo stesso nome a meno dell'estensione."""
    if nome in piante:
        return nome
    basso = nome.casefold()
    for p in piante:
        if p.casefold() == basso:
            return p
    radice = Path(nome).stem.casefold()
    for p in piante:
        if Path(p).stem.casefold() == radice:
            return p
    return None


def applica_sidecar(
    conn: sqlite3.Connection,
    project: sqlite3.Row,
    piante: list[str],
    nuove_foto: bool,
    log: Callable[[str], None] = print,
) -> int:
    """Legge i ``wedge.json`` del progetto e posiziona le foto da posizionare.

    Si rilegge un file solo se è cambiato o se sono arrivate foto nuove (che
    il file potrebbe descrivere). Restituisce quante foto ha posizionato.
    Non solleva eccezioni: un file sbagliato non deve rompere ``/state``."""
    conn.executescript(SCHEMA)
    photos_dir = Path(project["photos_path"])
    plans_dir = Path(project["plans_path"])
    posizionate = 0
    cache_pagine: dict[str, Optional[list[tuple[float, float]]]] = {}

    for sidecar in trova_sidecar(photos_dir):
        rel = sidecar.relative_to(photos_dir).as_posix()
        try:
            mtime = sidecar.stat().st_mtime_ns
        except OSError:
            continue
        visto = conn.execute(
            "SELECT mtime_ns FROM sidecar_files WHERE project_id=? AND path=?",
            (project["id"], rel),
        ).fetchone()
        if visto and visto["mtime_ns"] == mtime and not nuove_foto:
            continue

        try:
            dati = json.loads(sidecar.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001 - qualunque errore di lettura va solo segnalato
            log(f"[wedge.json] {rel}: illeggibile ({e})")
            continue
        if dati.get("formato") != FORMATO or dati.get("versione") not in VERSIONI:
            log(f"[wedge.json] {rel}: formato o versione non riconosciuti")
            continue

        cartella = Path(rel).parent
        for voce in dati.get("foto") or []:
            try:
                if _applica_voce(conn, project, plans_dir, piante, cartella, voce, cache_pagine):
                    posizionate += 1
            except Exception as e:  # noqa: BLE001
                log(f"[wedge.json] {rel}: voce {voce.get('file')!r} saltata ({e})")

        conn.execute(
            "INSERT INTO sidecar_files(project_id, path, mtime_ns) VALUES(?, ?, ?) "
            "ON CONFLICT(project_id, path) DO UPDATE SET mtime_ns=excluded.mtime_ns",
            (project["id"], rel, mtime),
        )

    conn.commit()
    return posizionate


def _applica_voce(conn, project, plans_dir, piante, cartella, voce, cache_pagine) -> bool:
    file = voce.get("file")
    if not isinstance(file, str) or not file:
        return False
    name = (cartella / file).as_posix()
    if name.startswith("./"):
        name = name[2:]

    riga = conn.execute(
        "SELECT status FROM media WHERE project_id=? AND name=?", (project["id"], name)
    ).fetchone()
    # La foto non è (ancora) nella cartella, o qualcuno l'ha già sistemata a mano.
    if not riga or riga["status"] != "unplaced":
        return False
    if conn.execute(
        "SELECT 1 FROM sidecar_applied WHERE project_id=? AND name=?", (project["id"], name)
    ).fetchone():
        return False

    pianta = _trova_planimetria(str(voce.get("planimetria") or ""), piante)
    if not pianta:
        return False
    src = plans_dir / pianta
    if pianta not in cache_pagine:
        cache_pagine[pianta] = _pagine_pdf(src) if src.suffix.lower() == ".pdf" else None
    pagine = cache_pagine[pianta]

    # Prima le coordinate normalizzate, poi quelle di CantiereBoard (solo PDF).
    uv = None
    if isinstance(voce.get("u"), (int, float)) and isinstance(voce.get("v"), (int, float)):
        uv = (float(voce["u"]), float(voce["v"]))
    elif pagine:
        cb = voce.get("cantiereboard") or {}
        if isinstance(cb.get("x"), (int, float)) and isinstance(cb.get("y"), (int, float)):
            uv = _uv_da_cantiereboard(pagine, float(cb["x"]), float(cb["y"]))
    if uv is None:
        return False

    larghezza, altezza = _dimensioni_raster(src, pagine)
    angolo = float(voce.get("angolo") or 0.0)
    apertura = float(voce.get("apertura") or 60.0)
    apertura = min(max(apertura, 1.0), 179.0)

    conn.execute(
        """UPDATE media SET status='placed', plan=?, x=?, y=?, angle=?, fov=?,
           updated_at=datetime('now')
           WHERE project_id=? AND name=? AND status='unplaced'""",
        (pianta, uv[0] * larghezza, uv[1] * altezza, angolo, apertura, project["id"], name),
    )
    conn.execute(
        "INSERT OR IGNORE INTO sidecar_applied(project_id, name) VALUES(?, ?)",
        (project["id"], name),
    )
    return True
