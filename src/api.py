"""Poslužitelj: prima fotografiju i uvjete uzgoja, vraća stanje biljke i preporuku o njezi."""
import io
import json
import threading
import time
from collections import defaultdict, deque

import numpy as np
import torch
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from PIL import Image, ImageOps

import config as c
import model as M
import preporuke as P
from k01_manifest import KVALITETA_JPEG, MAX_STRANICA

NAJVISE_BAJTOVA = 10 * 1024 * 1024
NAJVISE_PIKSELA = 50_000_000
ZAHTJEVA_U_MINUTI = 10

NAZIV_MODELA = json.loads((c.REZULTATI / "odabrani_model.json").read_text())["naziv"]
POSTAVKE = json.loads((c.REZULTATI / f"evaluacija_{NAZIV_MODELA}.json").read_text())
TEMPERATURA, PRAG = POSTAVKE["temperatura"], POSTAVKE["prag"]

uredaj = M.uredaj()
mreza, _ = M.ucitaj_model(c.MODELI / f"{NAZIV_MODELA}.pt", uredaj)
transformacija = M.transformacija_evaluacija()
_zahtjevi, _brava = defaultdict(deque), threading.Lock()
_brava_modela = threading.Lock()

app = FastAPI(title="Njega biljaka")


def ogranici(adresa):
    sada = time.monotonic()
    with _brava:
        red = _zahtjevi[adresa]
        while red and sada - red[0] > 60:
            red.popleft()
        if len(red) >= ZAHTJEVA_U_MINUTI:
            raise HTTPException(429, "Previše zahtjeva. Pokušajte ponovno za minutu.")
        red.append(sada)


def pripremi_sliku(podaci):
    with Image.open(io.BytesIO(podaci)) as im:
        if im.width * im.height > NAJVISE_PIKSELA:
            raise ValueError("prevelika površina")
        im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((MAX_STRANICA, MAX_STRANICA), Image.LANCZOS)
    kopija = io.BytesIO()
    im.save(kopija, format="JPEG", quality=KVALITETA_JPEG)
    with Image.open(kopija) as jpg:
        return jpg.convert("RGB")


def klasificiraj(slika):
    x = transformacija(slika).unsqueeze(0)
    with _brava_modela, torch.no_grad():
        z = mreza(x.to(uredaj))[0].float().cpu().numpy() / TEMPERATURA
    p = np.exp(z - z.max())
    p = p / p.sum()
    pouzdanost = float(p.max())
    stanje = c.RAZREDI[int(p.argmax())] if pouzdanost >= PRAG else "nesigurno"
    return stanje, pouzdanost, float(p[1])


@app.get("/api/vrste")
def vrste():
    return {"vrste": P.VRSTE, "prag": PRAG, "model": NAZIV_MODELA}


@app.post("/api/analiza")
def analiza(zahtjev: Request, slika: UploadFile = File(...), vrsta: str = Form(""), svjetlo: str = Form(""),
            zalijevanje: str = Form(""), prostorija: str = Form(""), preporuka: bool = Form(True)):
    ogranici(zahtjev.client.host if zahtjev.client else "nepoznato")
    podaci = slika.file.read(NAJVISE_BAJTOVA + 1)
    if len(podaci) > NAJVISE_BAJTOVA:
        raise HTTPException(413, "Slika je prevelika (najviše 10 MB).")
    vrsta = vrsta.strip() or None
    if vrsta is not None and vrsta not in P.VRSTE:
        raise HTTPException(400, "Nepoznata vrsta.")
    try:
        im = pripremi_sliku(podaci)
    except Exception:
        raise HTTPException(400, "Datoteka nije čitljiva slika.")
    stanje, pouzdanost, p_nezdrava = klasificiraj(im)
    odgovor = dict(stanje=stanje, pouzdanost=pouzdanost, vjerojatnost_nezdrave=p_nezdrava, prag=PRAG)
    if preporuka:
        try:
            r = P.preporuka(vrsta, stanje, pouzdanost,
                            {"svjetlo": svjetlo, "zalijevanje": zalijevanje, "prostorija": prostorija})
            odgovor.update(preporuka=dict(tekst=r["tekst"], dijelovi=r["dijelovi"], izvori=r["izvori"]))
        except Exception as e:
            odgovor.update(preporuka=None, greska=f"Preporuka nije dostupna ({type(e).__name__}).")
    return odgovor
