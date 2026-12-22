"""
rapports.py — Rapport de performance + Repasse annuelle

Fichier AUTONOME : il s'ajoute au projet sans modifier le reste du code.
Il est branché dans main.py avec 2 lignes (voir les instructions).

Routes créées :
  GET  /rapports/performance?annee=2026          -> chiffres du rapport (JSON)
  GET  /rapports/performance/excel?annee=2026    -> rapport téléchargeable (.xlsx)
  POST /rapports/repasse?annee=2026              -> lance la repasse annuelle (lecture seule, en arrière-plan)
  GET  /rapports/repasse/statut                  -> résultat / avancement de la repasse
  POST /rapports/repasse/importer                -> importe SEULEMENT les commandes cochées
  POST /rapports/repasse/corriger-totaux         -> renseigne les totaux manquants d'après les PDF
"""
import email
import imaplib
import io
import logging
import os
import re
import tempfile
import threading
from collections import defaultdict
from datetime import datetime
from email.header import decode_header
from email.utils import parseaddr, parsedate_to_datetime

from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from . import crud, database, schemas
from .database import get_db
from .pdf_parser import extraire_commande

log = logging.getLogger(__name__)
router = APIRouter(prefix="/rapports", tags=["Rapports"])

MOIS_FR = ["Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
           "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre"]


# ══════════════════════════════════════════════════════════════
#  OUTILS : grammage et noms de produits
# ══════════════════════════════════════════════════════════════
_RE_GRAMMAGE = re.compile(r'(\d+(?:[.,]\d+)?)\s*(KG|GM|GR|G)\b', re.IGNORECASE)


def extraire_grammage(nom: str):
    """'MDS PATE DE FRUITS MANGO 200 GM' -> 200   |   '... 1 KG' -> 1000   |   sinon None"""
    m = _RE_GRAMMAGE.search(nom or "")
    if not m:
        return None
    valeur = float(m.group(1).replace(",", "."))
    if m.group(2).upper() == "KG":
        valeur *= 1000
    return int(round(valeur))


def nom_sans_grammage(nom: str) -> str:
    """'MDS PATE DE FRUITS MANGO 200 GM' -> 'PATE DE FRUITS MANGO' (regroupe 100 g + 200 g)."""
    n = _RE_GRAMMAGE.sub("", nom or "")
    n = re.sub(r"^\s*MDS\s+", "", n, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", n).strip().upper()


def nom_propre(nom: str) -> str:
    return re.sub(r"\s+", " ", (nom or "")).strip().upper()


def _montant(c) -> int:
    return int(getattr(c, "montant_total", None) or 0)


# ══════════════════════════════════════════════════════════════
#  1. RAPPORT DE PERFORMANCE
# ══════════════════════════════════════════════════════════════
RE_SAINT_AUBIN = re.compile(r"^SAD\d+$", re.IGNORECASE)


def _autre_client(c) -> bool:
    """Vrai si la commande n'est pas un bon Saint Aubin (numéro SAD…)."""
    return not RE_SAINT_AUBIN.match((c.numero_commande or "").strip())


def construire_rapport(db: Session, annee: int) -> dict:
    toutes = db.query(database.Commande).all()
    commandes = [c for c in toutes if c.date_reception and c.date_reception.year == annee]
    precedentes = [c for c in toutes if c.date_reception and c.date_reception.year == annee - 1]

    nb_commandes = len(commandes)
    ca = sum(_montant(c) for c in commandes)
    ca_prec = sum(_montant(c) for c in precedentes)
    sans_montant = [c for c in commandes if not _montant(c)]
    nb_avec_montant = nb_commandes - len(sans_montant)
    panier_moyen = round(ca / nb_avec_montant) if nb_avec_montant else 0

    livrees = [c for c in commandes if c.statut == "livre"]
    delais = []
    for c in livrees:
        if c.date_statut and c.date_reception:
            delais.append((c.date_statut - c.date_reception).total_seconds() / 86400)
    delai_moyen = round(sum(delais) / len(delais), 1) if delais else None

    # ── CA par mois ──
    mois = [{"mois": i + 1, "nom": MOIS_FR[i], "ca": 0, "commandes": 0} for i in range(12)]
    for c in commandes:
        m = mois[c.date_reception.month - 1]
        m["ca"] += _montant(c)
        m["commandes"] += 1
    mois_actifs = [m for m in mois if m["commandes"] > 0]
    meilleur_mois = max(mois_actifs, key=lambda m: m["ca"]) if mois_actifs else None

    # ── Clients ──
    clients = {}
    for c in commandes:
        k = (c.client or "Inconnu").strip()
        d = clients.setdefault(k, {"client": k, "ca": 0, "commandes": 0})
        d["ca"] += _montant(c)
        d["commandes"] += 1
    liste_clients = sorted(clients.values(), key=lambda x: (x["ca"], x["commandes"]), reverse=True)
    for d in liste_clients:
        d["part_ca"] = round(100 * d["ca"] / ca, 1) if ca else 0

    # ── Produits ──
    par_produit = {}
    par_saveur = {}
    par_grammage = {}
    unites_total = 0
    poids_total_g = 0
    for c in commandes:
        for p in c.produits:
            qte = int(p.quantite or 0)
            nom = nom_propre(p.nom)
            gram = extraire_grammage(p.nom)
            poids_g = qte * (gram or 0)
            unites_total += qte
            poids_total_g += poids_g

            d = par_produit.setdefault(nom, {"produit": nom, "grammage": gram, "unites": 0,
                                             "poids_kg": 0.0, "_cmd": set()})
            d["unites"] += qte
            d["poids_kg"] += poids_g / 1000
            d["_cmd"].add(c.id)

            s = nom_sans_grammage(p.nom)
            d2 = par_saveur.setdefault(s, {"produit": s, "unites": 0, "poids_kg": 0.0})
            d2["unites"] += qte
            d2["poids_kg"] += poids_g / 1000

            cle = gram or 0
            d3 = par_grammage.setdefault(cle, {"grammage": cle, "unites": 0, "poids_kg": 0.0, "references": set()})
            d3["unites"] += qte
            d3["poids_kg"] += poids_g / 1000
            d3["references"].add(nom)

    liste_produits = []
    for d in par_produit.values():
        liste_produits.append({"produit": d["produit"], "grammage": d["grammage"], "unites": d["unites"],
                               "poids_kg": round(d["poids_kg"], 2), "commandes": len(d["_cmd"])})
    liste_produits.sort(key=lambda x: x["unites"], reverse=True)

    liste_saveurs = sorted(
        [{"produit": d["produit"], "unites": d["unites"], "poids_kg": round(d["poids_kg"], 2)}
         for d in par_saveur.values()], key=lambda x: x["unites"], reverse=True)

    liste_grammages = sorted(
        [{"grammage": d["grammage"], "unites": d["unites"], "poids_kg": round(d["poids_kg"], 2),
          "references": len(d["references"])} for d in par_grammage.values()],
        key=lambda x: x["unites"], reverse=True)
    for d in liste_grammages:
        d["part_unites"] = round(100 * d["unites"] / unites_total, 1) if unites_total else 0

    # ── Points clés (phrases automatiques) ──
    points = []
    if nb_commandes == 0:
        points.append(f"Aucune commande enregistrée en {annee}.")
    else:
        points.append(f"{nb_commandes} commandes reçues en {annee} pour un CA de {ca:,} MUR.".replace(",", " "))
        if ca_prec:
            evo = round(100 * (ca - ca_prec) / ca_prec, 1)
            signe = "+" if evo >= 0 else ""
            points.append(f"Évolution du CA vs {annee - 1} : {signe}{evo} %.")
        if meilleur_mois and meilleur_mois["ca"]:
            points.append(f"Meilleur mois : {meilleur_mois['nom']} ({meilleur_mois['ca']:,} MUR).".replace(",", " "))
        if liste_produits:
            points.append(f"Produit le plus vendu : {liste_produits[0]['produit']} ({liste_produits[0]['unites']} unités).")
        if liste_clients and liste_clients[0]["part_ca"]:
            t = liste_clients[0]
            points.append(f"Client n°1 : {t['client']} ({t['part_ca']} % du CA).")
            if t["part_ca"] >= 60:
                points.append("⚠️ Forte dépendance : un seul client représente plus de 60 % du CA.")
        if sans_montant:
            points.append(f"⚠️ {len(sans_montant)} commande(s) sans montant : le CA réel est probablement plus élevé.")
        if delai_moyen is not None:
            points.append(f"Délai moyen entre réception et livraison : {delai_moyen} jours (approximatif).")

    return {
        "annee": annee,
        "genere_le": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "resume": {
            "ca": ca, "ca_annee_precedente": ca_prec,
            "nb_commandes": nb_commandes, "panier_moyen": panier_moyen,
            "nb_clients": len(clients), "nb_livrees": len(livrees),
            "taux_livraison": round(100 * len(livrees) / nb_commandes, 1) if nb_commandes else 0,
            "delai_moyen_jours": delai_moyen,
            "unites_vendues": unites_total, "poids_total_kg": round(poids_total_g / 1000, 1),
            "nb_sans_montant": len(sans_montant),
        },
        "points_cles": points,
        "ca_par_mois": mois,
        "clients": liste_clients,
        "produits": liste_produits,
        "saveurs": liste_saveurs,
        "grammages": liste_grammages,
        "commandes": [
            {"reference": c.reference, "numero": c.numero_commande, "client": c.client,
             "date": c.date_reception.strftime("%d/%m/%Y"), "montant": _montant(c),
             "statut": c.statut, "autre_client": _autre_client(c)}
            for c in sorted(commandes, key=lambda x: x.date_reception, reverse=True)],
        "commandes_sans_montant": [
            {"reference": c.reference, "numero": c.numero_commande, "client": c.client,
             "date": c.date_reception.strftime("%d/%m/%Y")} for c in sans_montant],
    }


def rapport_excel(r: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    BRUN = "7B4A1E"
    entete_font = Font(bold=True, color="FFFFFF")
    entete_fill = PatternFill("solid", fgColor=BRUN)
    titre_font = Font(bold=True, size=16, color=BRUN)
    FMT_MUR = '#,##0" MUR"'
    FMT_INT = '#,##0'

    wb = Workbook()

    def feuille(titre, colonnes, lignes, formats=None, largeurs=None):
        ws = wb.create_sheet(titre)
        ws.append(colonnes)
        for cell in ws[1]:
            cell.font, cell.fill = entete_font, entete_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for l in lignes:
            ws.append(l)
        for i, col in enumerate(colonnes, start=1):
            lettre = get_column_letter(i)
            ws.column_dimensions[lettre].width = (largeurs or {}).get(i, max(14, len(col) + 4))
            if formats and i in formats:
                for row in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                    for cell in row:
                        cell.number_format = formats[i]
        ws.freeze_panes = "A2"
        return ws

    # ── Résumé ──
    ws = wb.active
    ws.title = "Résumé"
    s = r["resume"]
    ws["A1"] = f"Rapport de performance {r['annee']} — Mau Dodo Sucrée"
    ws["A1"].font = titre_font
    ws["A2"] = f"Généré le {r['genere_le']}"
    ws["A2"].font = Font(italic=True, color="666666")
    lignes = [
        ("Chiffre d'affaires", s["ca"], FMT_MUR),
        (f"CA {r['annee'] - 1}", s["ca_annee_precedente"], FMT_MUR),
        ("Nombre de commandes", s["nb_commandes"], FMT_INT),
        ("Panier moyen (commandes avec montant)", s["panier_moyen"], FMT_MUR),
        ("Nombre de clients", s["nb_clients"], FMT_INT),
        ("Commandes livrées", s["nb_livrees"], FMT_INT),
        ("Taux de livraison (%)", s["taux_livraison"], '0.0'),
        ("Délai moyen réception → livraison (jours)", s["delai_moyen_jours"] if s["delai_moyen_jours"] is not None else "n/a", '0.0'),
        ("Unités vendues", s["unites_vendues"], FMT_INT),
        ("Poids total vendu (kg)", s["poids_total_kg"], '#,##0.0'),
        ("Commandes sans montant", s["nb_sans_montant"], FMT_INT),
    ]
    ligne = 4
    for libelle, valeur, fmt in lignes:
        ws.cell(row=ligne, column=1, value=libelle).font = Font(bold=True)
        c = ws.cell(row=ligne, column=2, value=valeur)
        c.number_format = fmt
        c.alignment = Alignment(horizontal="right")
        ligne += 1
    ligne += 1
    ws.cell(row=ligne, column=1, value="Points clés").font = Font(bold=True, size=13, color=BRUN)
    for p in r["points_cles"]:
        ligne += 1
        ws.cell(row=ligne, column=1, value="• " + p)
    ws.column_dimensions["A"].width = 52
    ws.column_dimensions["B"].width = 22

    # ── CA par mois (+ graphique) ──
    ws1 = feuille("CA par mois", ["Mois", "CA (MUR)", "Commandes"],
                  [[m["nom"], m["ca"], m["commandes"]] for m in r["ca_par_mois"]],
                  formats={2: FMT_INT})
    ch = BarChart()
    ch.title, ch.y_axis.title, ch.height, ch.width = "CA par mois", "MUR", 8, 18
    ch.add_data(Reference(ws1, min_col=2, min_row=1, max_row=13), titles_from_data=True)
    ch.set_categories(Reference(ws1, min_col=1, min_row=2, max_row=13))
    ch.legend = None
    ch.x_axis.delete = False
    ch.y_axis.delete = False
    ws1.add_chart(ch, "E2")

    # ── Produits ──
    prod = r["produits"]
    ws2 = feuille("Produits vendus", ["Rang", "Produit", "Grammage (g)", "Unités vendues", "Poids (kg)", "Nb commandes"],
                  [[i + 1, p["produit"], p["grammage"] if p["grammage"] else "n/a", p["unites"], p["poids_kg"], p["commandes"]]
                   for i, p in enumerate(prod)],
                  formats={4: FMT_INT, 5: '#,##0.0'}, largeurs={2: 46})
    if prod:
        n = min(10, len(prod))
        ch2 = BarChart()
        ch2.type = "bar"
        ch2.title, ch2.height, ch2.width = "Top 10 produits (unités)", 9, 18
        ch2.add_data(Reference(ws2, min_col=4, min_row=1, max_row=n + 1), titles_from_data=True)
        ch2.set_categories(Reference(ws2, min_col=2, min_row=2, max_row=n + 1))
        ch2.y_axis.scaling.orientation = "minMax"
        ch2.x_axis.scaling.orientation = "maxMin"
        ch2.legend = None
        ch2.x_axis.delete = False
        ch2.y_axis.delete = False
        ws2.add_chart(ch2, "H2")

    feuille("Par saveur", ["Rang", "Produit (tous grammages)", "Unités vendues", "Poids (kg)"],
            [[i + 1, p["produit"], p["unites"], p["poids_kg"]] for i, p in enumerate(r["saveurs"])],
            formats={3: FMT_INT, 4: '#,##0.0'}, largeurs={2: 46})

    feuille("Par grammage", ["Grammage", "Unités vendues", "Part des unités (%)", "Poids (kg)", "Nb références"],
            [[f"{g['grammage']} g" if g["grammage"] else "Non précisé", g["unites"], g["part_unites"], g["poids_kg"], g["references"]]
             for g in r["grammages"]],
            formats={2: FMT_INT, 4: '#,##0.0'}, largeurs={1: 18})

    feuille("Clients", ["Rang", "Client", "CA (MUR)", "Part du CA (%)", "Commandes"],
            [[i + 1, c["client"], c["ca"], c["part_ca"], c["commandes"]] for i, c in enumerate(r["clients"])],
            formats={3: FMT_INT}, largeurs={2: 42})

    feuille("Qualité des données", ["Référence", "N° bon de commande", "Client", "Date de réception"],
            [[c["reference"], c["numero"], c["client"], c["date"]] for c in r["commandes_sans_montant"]]
            or [["Aucune commande sans montant ✔", "", "", ""]],
            largeurs={1: 28, 2: 24, 3: 42})

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.get("/performance")
def rapport_performance(annee: int = Query(default_factory=lambda: datetime.now().year),
                        db: Session = Depends(get_db)):
    return construire_rapport(db, annee)


@router.get("/performance/excel")
def rapport_performance_excel(annee: int = Query(default_factory=lambda: datetime.now().year),
                              db: Session = Depends(get_db)):
    try:
        contenu = rapport_excel(construire_rapport(db, annee))
    except ImportError:
        raise HTTPException(status_code=500, detail="openpyxl manquant : ajouter 'openpyxl' dans requirements.txt")
    nom = f"Rapport_performance_{annee}.xlsx"
    return StreamingResponse(
        io.BytesIO(contenu),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nom}"'})


# ══════════════════════════════════════════════════════════════
#  2. REPASSE ANNUELLE (re-lecture de tous les mails de l'année)
#     Plateforme réservée à Saint Aubin : seuls les bons "SAD…" sont retenus.
# ══════════════════════════════════════════════════════════════
EXPEDITEURS_IGNORES = ["noreply-apps-scripts", "noreply@", "no-reply@", "donotreply@"]
RE_NUMERO_SAINT_AUBIN = re.compile(r"^SAD\d+$")      # numéros de bon Saint Aubin
MOTS_TEST = ("SAMPLE", "NOT TO DELIVER", "TEST")      # fichiers qui ressemblent à des essais

_verrou = threading.Lock()
_etat = {"etat": "inactif", "message": "Aucune repasse lancée.", "resultat": None}
_cache = {"annee": None, "lus": {}, "autres": [], "doublons": [], "nb_mails": 0, "nb_pdf": 0,
          "dossier": None, "importees": [], "corriges": []}


def _decoder(valeur):
    if not valeur:
        return ""
    texte = ""
    for partie, enc in decode_header(valeur):
        texte += partie.decode(enc or "utf-8", errors="ignore") if isinstance(partie, bytes) else partie
    return texte


def _norm_numero(n):
    return (n or "").strip().upper() or None


def _dossier_tous_les_messages(mail):
    """Cherche le dossier Gmail 'Tous les messages' (son nom dépend de la langue du compte)."""
    try:
        _, lignes = mail.list()
        for l in lignes or []:
            s = l.decode(errors="ignore") if isinstance(l, bytes) else str(l)
            if "\\All" in s:
                m = re.search(r'"([^"]+)"\s*$', s)
                if m:
                    return m.group(1)
    except Exception as e:
        log.error(f"Repasse: dossier 'Tous les messages' introuvable : {e}")
    return None


def _ids_mails_avec_pdf(mail, annee):
    debut, fin = f"{annee - 1}/12/30", f"{annee + 1}/01/02"
    try:
        typ, data = mail.search(None, "X-GM-RAW", f'"has:attachment filename:pdf after:{debut} before:{fin}"')
        if typ == "OK":
            return data[0].split()
    except Exception as e:
        log.error(f"Repasse: recherche Gmail avancée impossible ({e}), recherche standard.")
    typ, data = mail.search(None, "SINCE", f"30-Dec-{annee - 1}", "BEFORE", f"02-Jan-{annee + 1}")
    return data[0].split() if typ == "OK" else []


def _lire_pdf(contenu: bytes):
    chemin = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as t:
            t.write(contenu)
            chemin = t.name
        return extraire_commande(chemin)
    except Exception as e:
        log.error(f"Repasse: PDF illisible : {e}")
        return None
    finally:
        if chemin and os.path.exists(chemin):
            os.remove(chemin)


def _ca_base(db, annee):
    return sum(_montant(c) for c in db.query(database.Commande).all()
               if c.date_reception and c.date_reception.year == annee)


def _construire_resultat(db, annee):
    """Compare ce qui a été lu dans Gmail (cache) avec la base. Rapide, sans toucher à Gmail."""
    c0 = _cache
    en_base = {}
    for c in db.query(database.Commande).all():
        n = _norm_numero(c.numero_commande)
        if n and n not in en_base:
            en_base[n] = c

    manquantes, a_corriger, ecarts, deja = [], [], [], 0
    for p in c0["lus"].values():
        c = en_base.get(p["numero"])
        if c is None:
            manquantes.append(p)
            continue
        deja += 1
        mp = p["montant_total"]
        if mp:
            if not _montant(c):
                a_corriger.append((c, p))
            elif _montant(c) != mp:
                ecarts.append({"reference": c.reference, "numero": p["numero"],
                               "montant_base": _montant(c), "montant_pdf": mp})

    numeros_gmail = {p["numero"] for p in c0["lus"].values()}
    hors_gmail = [{"reference": c.reference, "numero": c.numero_commande, "client": c.client}
                  for c in db.query(database.Commande).all()
                  if c.date_reception and c.date_reception.year == annee
                  and _norm_numero(c.numero_commande) not in numeros_gmail]

    def vue(p):
        return {"numero": p["numero"], "client": p["client"], "montant_total": p["montant_total"],
                "nb_produits": p["nb_produits"], "fichier": p["fichier"],
                "date": p["date_mail"].strftime("%d/%m/%Y"), "suspect_test": p["suspect_test"]}

    ca_gmail = sum(int(p["montant_total"] or 0) for p in c0["lus"].values())
    ca_base = _ca_base(db, annee)
    return {
        "annee": annee, "termine_le": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "dossier_gmail": c0["dossier"],
        "nb_mails": c0["nb_mails"], "nb_pdf": c0["nb_pdf"],
        "commandes_uniques_gmail": len(c0["lus"]), "deja_en_base": deja,
        "manquantes": [vue(p) for p in manquantes],
        "importees": c0["importees"], "totaux_corriges": c0["corriges"],
        "totaux_a_corriger": [{"reference": c.reference, "numero": p["numero"], "client": c.client,
                               "montant_total": p["montant_total"]} for c, p in a_corriger],
        "ecarts_montant": ecarts,
        "autres_pdf": c0["autres"],
        "doublons": c0["doublons"],
        "en_base_hors_gmail": hors_gmail,
        "ca": {"base": ca_base, "gmail_pdf": ca_gmail, "ecart": ca_gmail - ca_base},
    }


def executer_repasse(annee: int):
    """LECTURE SEULE : relit Gmail, ne modifie jamais la base."""
    db = database.SessionLocal()
    try:
        adresse = (os.getenv("GMAIL_ADDRESS") or "").lower()
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(os.getenv("GMAIL_ADDRESS"), os.getenv("GMAIL_APP_PASSWORD"))

        dossier = _dossier_tous_les_messages(mail)
        ok = False
        if dossier:
            ok = mail.select(f'"{dossier}"', readonly=True)[0] == "OK"
        if not ok:
            dossier = "INBOX"
            mail.select("INBOX", readonly=True)

        ids = _ids_mails_avec_pdf(mail, annee)
        _etat["message"] = f"{len(ids)} mails avec PDF à analyser…"

        lus, autres, doublons, nb_pdf = {}, [], [], 0
        for n, num in enumerate(ids, start=1):
            _etat["message"] = f"Analyse du mail {n}/{len(ids)}…"
            try:
                _, data = mail.fetch(num, "(BODY.PEEK[])")
                msg = email.message_from_bytes(data[0][1])
            except Exception as e:
                log.error(f"Repasse: mail {num} illisible : {e}")
                continue
            expediteur = _decoder(msg.get("From", ""))
            adr_exp = parseaddr(expediteur)[1].lower()
            if any(x in expediteur.lower() for x in EXPEDITEURS_IGNORES) or (adresse and adr_exp == adresse):
                continue
            try:
                date_mail = parsedate_to_datetime(msg.get("Date")).astimezone().replace(tzinfo=None)
            except Exception:
                date_mail = None
            if not date_mail or date_mail.year != annee:
                continue

            for partie in msg.walk():
                if partie.get_content_maintype() == "multipart" or partie.get("Content-Disposition") is None:
                    continue
                nom_fichier = _decoder(partie.get_filename() or "")
                if not nom_fichier.lower().endswith(".pdf"):
                    continue
                contenu = partie.get_payload(decode=True)
                if not contenu:
                    continue
                nb_pdf += 1
                d = _lire_pdf(contenu)
                numero = _norm_numero((d or {}).get("numero_commande"))
                date_txt = date_mail.strftime("%d/%m/%Y")

                # Plateforme Saint Aubin : on ne garde que les bons "SAD…" lisibles
                if not d or not d.get("client") or not d.get("produits") or not numero \
                        or not RE_NUMERO_SAINT_AUBIN.match(numero):
                    autres.append({"fichier": nom_fichier, "expediteur": expediteur, "date": date_txt})
                    continue
                if numero in lus:
                    doublons.append({"numero": numero, "fichier": nom_fichier, "date": date_txt})
                    continue
                lus[numero] = {"numero": numero, "client": d["client"], "montant_total": d.get("montant_total"),
                               "nb_produits": len(d["produits"]), "fichier": nom_fichier,
                               "suspect_test": any(m in nom_fichier.upper() for m in MOTS_TEST),
                               "date_mail": date_mail, "data": d}
        try:
            mail.logout()
        except Exception:
            pass

        _etat["message"] = "Comparaison avec la base de données…"
        _cache.update({"annee": annee, "lus": lus, "autres": autres, "doublons": doublons,
                       "nb_mails": len(ids), "nb_pdf": nb_pdf, "dossier": dossier,
                       "importees": [], "corriges": []})
        _etat.update({"etat": "termine", "message": "Repasse terminée.",
                      "resultat": _construire_resultat(db, annee)})
    except Exception as e:
        log.exception("Repasse: erreur")
        _etat.update({"etat": "erreur", "message": f"Erreur : {e}", "resultat": None})
    finally:
        db.close()


@router.post("/repasse")
def lancer_repasse(annee: int = Query(default_factory=lambda: datetime.now().year)):
    if not os.getenv("GMAIL_ADDRESS") or not os.getenv("GMAIL_APP_PASSWORD"):
        raise HTTPException(status_code=400,
                            detail="GMAIL_ADDRESS / GMAIL_APP_PASSWORD absents de l'environnement du service web Render")
    with _verrou:
        if _etat["etat"] == "en_cours":
            raise HTTPException(status_code=409, detail="Une repasse est déjà en cours")
        _etat.update({"etat": "en_cours", "message": "Connexion à Gmail…", "resultat": None,
                      "annee": annee, "demarre_le": datetime.now().strftime("%d/%m/%Y %H:%M")})
    threading.Thread(target=executer_repasse, args=(annee,), daemon=True).start()
    return _etat


@router.get("/repasse/statut")
def statut_repasse():
    return _etat


class SelectionImport(BaseModel):
    numeros: List[str]


@router.post("/repasse/importer")
def importer_selection(sel: SelectionImport, db: Session = Depends(get_db)):
    """Importe UNIQUEMENT les commandes dont le numéro est dans la sélection."""
    if _etat.get("etat") != "termine" or not _cache["lus"]:
        raise HTTPException(status_code=400, detail="Lance d'abord la vérification")
    voulus = {_norm_numero(n) for n in sel.numeros}
    deja = {_norm_numero(c.numero_commande) for c in db.query(database.Commande).all()}
    nb = 0
    for numero in voulus:
        p = _cache["lus"].get(numero)
        if not p or numero in deja:
            continue
        d = p["data"]
        nouvelle = crud.creer_commande(db, schemas.CommandeCreate(
            client=d["client"], email_client=d.get("email_client"),
            telephone_client=d.get("telephone_client"), numero_commande=d.get("numero_commande"),
            date_commande=d.get("date_commande"), date_livraison=d.get("date_livraison"),
            montant_total=d.get("montant_total"),
            produits=[schemas.ProduitCreate(**x) for x in d["produits"]]))
        nouvelle.pdf_nom = p["fichier"]
        nouvelle.date_reception = p["date_mail"]      # date réelle du mail, pas celle d'aujourd'hui
        db.commit()
        _cache["importees"].append({"reference": nouvelle.reference, "numero": numero,
                                    "client": p["client"], "montant_total": p["montant_total"]})
        nb += 1
    _etat["resultat"] = _construire_resultat(db, _cache["annee"])
    return {"importees": nb, "resultat": _etat["resultat"]}


@router.post("/repasse/corriger-totaux")
def corriger_totaux(db: Session = Depends(get_db)):
    """Renseigne le total des commandes qui n'en ont pas, d'après le PDF trouvé dans Gmail."""
    if _etat.get("etat") != "termine" or not _cache["lus"]:
        raise HTTPException(status_code=400, detail="Lance d'abord la vérification")
    nb = 0
    for c in db.query(database.Commande).all():
        p = _cache["lus"].get(_norm_numero(c.numero_commande))
        if p and p["montant_total"] and not _montant(c):
            c.montant_total = p["montant_total"]
            _cache["corriges"].append({"reference": c.reference, "numero": p["numero"],
                                       "client": c.client, "montant_total": p["montant_total"]})
            nb += 1
    db.commit()
    _etat["resultat"] = _construire_resultat(db, _cache["annee"])
    return {"corriges": nb, "resultat": _etat["resultat"]}


@router.delete("/commandes/{reference}")
def supprimer_commande(reference: str, db: Session = Depends(get_db)):
    """Supprime une commande (et ses produits). Rafraîchit le résultat de la repasse s'il existe."""
    c = crud.get_commande(db, reference)
    if not c:
        raise HTTPException(status_code=404, detail="Commande introuvable")
    db.query(database.Produit).filter(database.Produit.commande_id == c.id).delete()
    db.delete(c)
    db.commit()
    if _etat.get("etat") == "termine" and _cache.get("annee"):
        _etat["resultat"] = _construire_resultat(db, _cache["annee"])
    return {"supprimee": reference, "resultat": _etat.get("resultat")}