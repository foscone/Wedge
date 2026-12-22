"""Generazione del PDF di stampa: planimetria con i coni ottici delle foto
selezionate + le foto stesse, raggruppate per planimetria.

La geometria dei coni replica esattamente quella del canvas frontend
(app/static/app.js): x,y in pixel ORIGINALI della planimetria (origine in
alto a sinistra, y verso il basso), angolo in gradi con atan2(dy,dx) in
spazio schermo, lunghezza del cono = 12% del lato maggiore della planimetria.
La planimetria può essere declassata (downscale) per tenere il PDF leggero,
ma la mappatura dei coni usa SEMPRE le dimensioni originali, altrimenti i
coni finiscono fuori posto.
"""

import io
import math
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps
from reportlab import rl_config
from reportlab.lib.pagesizes import A3, A4, landscape, portrait
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as pdfcanvas

# niente codifica ASCII85 degli stream binari: le immagini pesano ~25% in meno
rl_config.useA85 = 0

PAGE_SIZES = {"A4": A4, "A3": A3}

# Qualità delle foto nel PDF: (lato massimo in pixel | None = originale,
# qualità JPEG). Le foto vengono ricompresse in JPEG e incorporate così.
IMAGE_QUALITY = {
    "original": (None, 92),
    "high": (2400, 85),
    "medium": (1600, 80),
    "low": (1000, 70),
}
DEFAULT_IMAGE_QUALITY = "medium"

MARGIN = 1.2 * cm              # margini laterali del contenuto
EDGE = 0.55 * cm              # distanza intestazione/piè dal bordo
GUTTER = 0.4 * cm             # spazio tra le foto
MIN_PHOTO_H = 4.5 * cm        # altezza minima di una foto (sotto: si passa a nuova pagina)
MAX_PHOTO_H_PAGE = 14 * cm    # altezza massima di una foto
MAX_PER_PAGE = 12             # foto massime per pagina
MAX_ROWS = 5                  # righe massime per pagina
CONE_FRAC = 0.08              # lunghezza cono = % del lato maggiore (più corto del frontend per leggibilità in stampa)
PLAN_MAX_HEIGHT_FRAC = 0.55   # quota massima dell'area contenuto per la planimetria
MAX_IMG_PX = 1800            # downscale delle immagini per tenere il PDF leggero

# Colori coni (coerenti con il frontend, versione non-evidenziata)
COL_PHOTO = (76 / 255, 200 / 255, 140 / 255)   # verde
COL_VIDEO = (220 / 255, 150 / 255, 60 / 255)   # arancio
COL_BADGE = (0.16, 0.42, 1.0)                  # blu del numero

HEAD_FONT = ("Helvetica", 9)
LINE_H = 12


def _load_image(path: Path, quality: str = DEFAULT_IMAGE_QUALITY) -> Optional[ImageReader]:
    """Carica una foto, la ridimensiona secondo `quality` e la ricomprime in
    JPEG: l'ImageReader risultante viene incorporato nel PDF così com'è
    (DCT), senza la ricodifica lossless che renderebbe il PDF enorme.
    Il JPEG ricompresso è privo di metadati (EXIF/GPS, XMP, IPTC, commenti,
    profilo ICC, miniature): nel PDF resta solo ciò che si vede."""
    max_px, jpeg_q = IMAGE_QUALITY.get(quality, IMAGE_QUALITY[DEFAULT_IMAGE_QUALITY])
    try:
        im = Image.open(path)
        if max_px:
            im.draft("RGB", (max_px, max_px))  # decodifica JPEG già ridotta (veloce)
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
        if max_px and max(im.size) > max_px:
            im.thumbnail((max_px, max_px), Image.LANCZOS)
        _strip_metadata(im)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=jpeg_q, optimize=True, exif=b"")
        buf.seek(0)
        return ImageReader(buf)
    except Exception:
        return None


def _strip_metadata(im: Image.Image) -> None:
    """Svuota i metadati che Pillow riscriverebbe al salvataggio (in
    particolare il commento JPEG, che viene copiato da `im.info`)."""
    im.info.clear()
    try:
        im.getexif().clear()
    except Exception:
        pass


def _load_plan(path: Path):
    """Ritorna (immagine_per_embed, larghezza_orig, altezza_orig) oppure
    (None, 0, 0). Le dimensioni originali servono per posizionare i coni."""
    try:
        im = Image.open(path)
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
        ow, oh = im.size
        if max(im.size) > MAX_IMG_PX:
            im = im.copy()
            im.thumbnail((MAX_IMG_PX, MAX_IMG_PX))
        _strip_metadata(im)
        return im, ow, oh
    except Exception:
        return None, 0, 0


class _Builder:
    def __init__(self, page_size, header_text: str, footer_text: str):
        self.W, self.H = page_size
        self.header_lines = [l for l in (header_text or "").splitlines() if l.strip()]
        self.footer_lines = [l for l in (footer_text or "").splitlines() if l.strip()]
        self.buf = io.BytesIO()
        self.c = pdfcanvas.Canvas(self.buf, pagesize=page_size)
        # metadati del documento: solo l'indicazione del generatore
        self.c.setCreator("Wedge")
        self.c.setProducer("Wedge")
        self.c.setAuthor("")
        self.c.setTitle("")
        self.c.setSubject("")

        nh, nf = len(self.header_lines), len(self.footer_lines)
        # blocco intestazione: testo (vicino al bordo) + riga separatrice sotto
        self._head_sep_y = self.H - EDGE - nh * LINE_H - 3 if nh else None
        self._foot_sep_y = EDGE + nf * LINE_H + 3 if nf else None

        self.content_x0 = MARGIN
        self.content_w = self.W - 2 * MARGIN
        self.content_top = (self._head_sep_y - 6) if nh else (self.H - EDGE)
        self.content_bottom = (self._foot_sep_y + 6) if nf else (EDGE)
        self.content_h = self.content_top - self.content_bottom

        # area utile della pagina corrente (varia se la pagina è senza
        # intestazione/piè: in quel caso il contenuto può usare tutto il foglio)
        self.cur_top = self.content_top
        self.cur_bottom = self.content_bottom

        self.y = None
        self._started = False

    # -- intestazione / piè di pagina (compatti, riga solo sotto al testo) --
    def _draw_header_footer(self):
        c = self.c
        c.setFont(*HEAD_FONT)
        c.setFillGray(0.25)
        c.setStrokeGray(0.65)
        c.setLineWidth(0.5)
        if self.header_lines:
            y = self.H - EDGE - 9
            maxw = 0.0
            for line in self.header_lines:
                c.drawCentredString(self.W / 2, y, line)
                maxw = max(maxw, c.stringWidth(line, *HEAD_FONT))
                y -= LINE_H
            half = maxw / 2 + 8
            c.line(self.W / 2 - half, self._head_sep_y, self.W / 2 + half, self._head_sep_y)
        if self.footer_lines:
            n = len(self.footer_lines)
            y = EDGE + (n - 1) * LINE_H
            maxw = 0.0
            for line in self.footer_lines:
                c.drawCentredString(self.W / 2, y, line)
                maxw = max(maxw, c.stringWidth(line, *HEAD_FONT))
                y -= LINE_H
            half = maxw / 2 + 8
            c.line(self.W / 2 - half, self._foot_sep_y, self.W / 2 + half, self._foot_sep_y)

    def new_page(self, chrome: bool = True):
        if self._started:
            self.c.showPage()
        if chrome:
            self._draw_header_footer()
            self.cur_top = self.content_top
            self.cur_bottom = self.content_bottom
        else:
            # senza carta intestata: usa tutto il foglio (solo margine)
            self.cur_top = self.H - MARGIN
            self.cur_bottom = MARGIN
        self.y = self.cur_top
        self._started = True

    # -- planimetria + coni ------------------------------------------------
    def draw_plan(self, plan_img: Image.Image, ow: int, oh: int, medias: list[dict],
                  full_page: bool = False):
        plan_aspect = (ow / oh) if oh else 1.0
        page_aspect = self.W / self.H
        # Se la planimetria è a pagina intera e il suo rapporto coincide con
        # quello del foglio (A4/A3 nell'orientamento scelto), riempi tutto il
        # foglio senza alcun margine (full bleed).
        full_bleed = full_page and abs(plan_aspect - page_aspect) <= 0.03 * page_aspect
        if full_bleed:
            x0, y0, draw_w, draw_h = 0.0, 0.0, self.W, self.H
        else:
            max_w = self.content_w
            avail_h = self.y - self.cur_bottom
            max_h = avail_h if full_page else avail_h * PLAN_MAX_HEIGHT_FRAC
            s = min(max_w / ow, max_h / oh)
            draw_w, draw_h = ow * s, oh * s
            x0 = self.content_x0 + (self.content_w - draw_w) / 2
            if full_page:
                y0 = self.cur_bottom + (avail_h - draw_h) / 2  # centrata nella pagina
            else:
                y0 = self.y - draw_h
        self.c.drawImage(ImageReader(plan_img), x0, y0, draw_w, draw_h)

        # px,py in pixel ORIGINALI della planimetria -> coordinate PDF
        sx, sy = draw_w / ow, draw_h / oh

        def to_pdf(px, py):
            return (x0 + px * sx, y0 + (oh - py) * sy)

        cone_len = max(ow, oh) * CONE_FRAC
        for m in medias:
            self._draw_cone(to_pdf, m, cone_len)
        self.y = y0 - 0.5 * cm

    def _draw_cone(self, to_pdf, m: dict, length_px: float):
        if m.get("x") is None or m.get("y") is None or m.get("angle") is None:
            return
        x, y = float(m["x"]), float(m["y"])
        angle = float(m["angle"])
        fov = float(m.get("fov") or 60)
        a = math.radians(angle)
        half = math.radians(fov / 2)
        steps = 28
        pts = [to_pdf(x, y)]
        for k in range(steps + 1):
            t = a - half + (2 * half) * k / steps
            pts.append(to_pdf(x + length_px * math.cos(t), y + length_px * math.sin(t)))

        video = m.get("kind") == "video"
        col = COL_VIDEO if video else COL_PHOTO
        c = self.c
        c.saveState()
        path = c.beginPath()
        path.moveTo(*pts[0])
        for p in pts[1:]:
            path.lineTo(*p)
        path.close()
        c.setFillColorRGB(*col)
        c.setStrokeColorRGB(*col)
        c.setFillAlpha(0.35)
        c.setStrokeAlpha(0.9)
        c.setLineWidth(1.2)
        c.drawPath(path, fill=1, stroke=1)
        c.restoreState()

        ax, ay = pts[0]
        self._badge(ax, ay, m["_num"], r=5)

    def _badge(self, cx, cy, number: int, r: float = 7):
        c = self.c
        font_size = max(5.5, r * 1.1)
        c.saveState()
        c.setFillColorRGB(*COL_BADGE)
        c.setStrokeColorRGB(1, 1, 1)
        c.setLineWidth(0.8)
        c.circle(cx, cy, r, fill=1, stroke=1)
        c.setFillColorRGB(1, 1, 1)
        c.setFont("Helvetica-Bold", font_size)
        c.drawCentredString(cx, cy - font_size * 0.36, str(number))
        c.restoreState()

    # -- foto: layout a righe di altezza uniforme -------------------------
    # Per ogni pagina si sceglie quante foto metterci e come dividerle in
    # righe (mantenendo l'ordine). Tutte le foto della pagina hanno la
    # stessa altezza, così risultano omogenee: l'altezza è la massima che
    # fa stare ogni riga nella larghezza e il blocco nell'altezza
    # disponibile; le righe più corte vengono centrate.
    @staticmethod
    def _compositions(k: int, max_rows: int):
        """Tutte le suddivisioni ordinate di k elementi in al più max_rows righe."""
        if k == 0:
            yield []
            return
        if max_rows == 0:
            return
        for first in range(1, k + 1):
            for rest in _Builder._compositions(k - first, max_rows - 1):
                yield [first] + rest

    def _best_layout(self, aspects: list[float], W: float, H: float):
        """Ritorna (altezza, righe) per le foto date nell'area W x H,
        dove righe = lista di (indici, altezza_riga). None se non ci stanno."""
        k = len(aspects)
        best = None
        for comp in self._compositions(k, MAX_ROWS):
            rows, i = [], 0
            for n in comp:
                rows.append(list(range(i, i + n)))
                i += n
            nr = len(rows)
            h = min(
                MAX_PHOTO_H_PAGE,
                (H - (nr - 1) * GUTTER) / nr,
                *((W - (len(idx) - 1) * GUTTER) / sum(aspects[j] for j in idx)
                  for idx in rows),
            )
            if h < MIN_PHOTO_H:
                continue
            # a parità di altezza preferisce meno righe
            if best is None or h > best[0] + 1e-6:
                best = (h, [(idx, h) for idx in rows])
        return best

    def layout_photos(self, photos: list[tuple]):
        """photos: lista di (ImageReader, numero)."""
        aspects = []
        for im, _ in photos:
            w, h = im.getSize()
            aspects.append((w / h) if h else 1.0)
        pos = 0
        while pos < len(photos):
            W = self.content_w
            if self.y is None or self.y - self.cur_bottom < MIN_PHOTO_H:
                self.new_page()
            H = self.y - self.cur_bottom
            remaining = len(photos) - pos
            # massimo numero di foto che stanno in questa pagina
            kmax, layouts = 0, {}
            for k in range(1, min(remaining, MAX_PER_PAGE) + 1):
                lay = self._best_layout(aspects[pos:pos + k], W, H)
                if lay is None:
                    if kmax:
                        break
                    continue
                kmax, layouts[k] = k, lay
            if kmax == 0:
                if self.y < self.cur_top:  # pagina già in parte occupata
                    self.y = self.cur_bottom
                    continue
                kmax = 1  # ripiego: una foto per pagina
                layouts[1] = (0, [([0], min(H, W / aspects[pos]))])
            k = kmax
            # bilancia le pagine: evita un'ultima pagina con una foto sola
            if remaining > kmax:
                pages = math.ceil(remaining / kmax)
                k = math.ceil(remaining / pages)
                while k not in layouts and k < kmax:
                    k += 1
            _, rows = layouts[k]
            block_h = sum(h for _, h in rows) + (len(rows) - 1) * GUTTER
            top = self.y if self.y < self.cur_top else self.y - (H - block_h) / 2
            for idx, h in rows:
                ws = [h * aspects[pos + j] for j in idx]
                row_w = sum(ws) + (len(idx) - 1) * GUTTER
                x = self.content_x0 + (W - row_w) / 2
                for j, w in zip(idx, ws):
                    img, number = photos[pos + j]
                    iy = top - h
                    self.c.drawImage(img, x, iy, w, h)
                    self.c.setStrokeGray(0.6)
                    self.c.setLineWidth(0.5)
                    self.c.rect(x, iy, w, h, fill=0, stroke=1)
                    self._badge(x + 11, top - 11, number)
                    x += w + GUTTER
                top -= h + GUTTER
            pos += k
            self.y = self.cur_bottom  # pagina piena

    def output(self) -> bytes:
        if self._started:
            self.c.showPage()
        self.c.save()
        return _rebrand(self.buf.getvalue())


def _rebrand(pdf: bytes) -> bytes:
    """Sostituisce i commenti "ReportLab Generated PDF document" che
    reportlab scrive nell'intestazione e in coda al file con "Wedge". Il
    testo sostitutivo ha la stessa lunghezza (riempito di spazi), così gli
    offset della tabella xref restano validi."""
    for old in (b"ReportLab Generated PDF document http://www.reportlab.com",
                b"ReportLab generated PDF document -- digest (http://www.reportlab.com)"):
        new = b"Wedge".ljust(len(old))
        pdf = pdf.replace(old, new, 1)
    return pdf


def build_pdf(
    *,
    groups: list[dict],
    page_size: str = "A4",
    orientation: str = "portrait",
    header_text: str = "",
    footer_text: str = "",
    plan_full_page: bool = False,
    plan_no_chrome: bool = False,
    image_quality: str = DEFAULT_IMAGE_QUALITY,
    plans_first: bool = False,
    continuous_numbering: bool = False,
) -> bytes:
    """`groups`: lista ordinata di dict con:
        - "plan_path": Path | None  (immagine della planimetria, se presente)
        - "medias": lista di dict {name, x, y, angle, fov, kind, embed_path}
    Ogni gruppo inizia su una nuova pagina; la planimetria non viene ripetuta
    sulle pagine successive dello stesso gruppo.
    `orientation`: "portrait" (verticale) o "landscape" (orizzontale).
    `plan_full_page`: la planimetria occupa l'intera pagina (le foto vanno
        nelle pagine successive).
    `plan_no_chrome`: niente intestazione/piè nelle pagine con la planimetria.
    `image_quality`: chiave di IMAGE_QUALITY (ridimensionamento + JPEG delle foto).
    `plans_first`: prima tutte le planimetrie (una per pagina, a pagina intera),
        poi tutte le foto di seguito; la numerazione è sempre continua.
    `continuous_numbering`: numerazione delle foto continua tra i gruppi invece
        di ricominciare da 1 a ogni planimetria.
    """
    pg = PAGE_SIZES.get(page_size, A4)
    pg = landscape(pg) if orientation == "landscape" else portrait(pg)
    b = _Builder(pg, header_text, footer_text)

    if plans_first:
        continuous_numbering = True
    num = 0
    for group in groups:
        if not continuous_numbering:
            num = 0
        for m in group["medias"]:
            num += 1
            m["_num"] = num

    def group_photos(group):
        photos = []
        for m in group["medias"]:
            img = _load_image(m.get("embed_path"), image_quality) if m.get("embed_path") else None
            if img is not None:
                photos.append((img, m["_num"]))
        return photos

    if plans_first:
        # tutte le planimetrie, una per pagina
        for group in groups:
            plan_path = group.get("plan_path")
            plan_img, ow, oh = _load_plan(plan_path) if plan_path else (None, 0, 0)
            if plan_img is None:
                continue
            b.new_page(chrome=not plan_no_chrome)
            b.draw_plan(plan_img, ow, oh, group["medias"], full_page=True)
        # poi tutte le foto, di seguito, a partire da una nuova pagina
        photos = [ph for group in groups for ph in group_photos(group)]
        if photos:
            b.new_page()
            b.layout_photos(photos)
        return b.output()

    for group in groups:
        medias = group["medias"]
        plan_path = group.get("plan_path")
        plan_img, ow, oh = _load_plan(plan_path) if plan_path else (None, 0, 0)
        has_plan = plan_img is not None

        # niente carta intestata solo nelle pagine che contengono la planimetria
        chrome = not (plan_no_chrome and has_plan)
        b.new_page(chrome=chrome)

        if has_plan:
            b.draw_plan(plan_img, ow, oh, medias, full_page=plan_full_page)
            if plan_full_page:
                b.y = b.cur_bottom  # forza le foto sulla pagina successiva
        else:
            b.c.setFont("Helvetica-Oblique", 10)
            b.c.setFillGray(0.4)
            label = group.get("plan_name") or "Foto senza planimetria"
            b.c.drawString(b.content_x0, b.y - 12, label)
            b.y -= 0.9 * cm

        b.layout_photos(group_photos(group))

    return b.output()
