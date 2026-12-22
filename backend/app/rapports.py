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


def categorie_produit(nom: str) -> str:
    n = nom_sans_grammage(nom)
    if n.startswith("PATE DE FRUIT"):
        return "Pâtes de fruits"
    if n.startswith("PATE D'EPICE") or n.startswith("PATE D EPICE"):
        return "Pâtes d'épices"
    return "Autres produits"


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
    mois = [{"mois": i + 1, "nom": MOIS_FR[i], "ca": 0, "commandes": 0, "unites": 0, "ca_cumule": 0}
            for i in range(12)]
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
            mois[c.date_reception.month - 1]["unites"] += qte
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

    # ── CA cumulé ──
    cumul = 0
    for m in mois:
        cumul += m["ca"]
        m["ca_cumule"] = cumul

    # ── Catégories (pâtes de fruits / pâtes d'épices…) ──
    cats = {}
    for c in commandes:
        for p in c.produits:
            qte = int(p.quantite or 0)
            d = cats.setdefault(categorie_produit(p.nom), {"categorie": categorie_produit(p.nom), "unites": 0, "poids_kg": 0.0})
            d["unites"] += qte
            d["poids_kg"] += qte * (extraire_grammage(p.nom) or 0) / 1000
    liste_categories = sorted(cats.values(), key=lambda x: x["unites"], reverse=True)
    for d in liste_categories:
        d["poids_kg"] = round(d["poids_kg"], 1)
        d["part_unites"] = round(100 * d["unites"] / unites_total, 1) if unites_total else 0

    # ── Tableau croisé : saveur x grammage ──
    croise = {}
    for c in commandes:
        for p in c.produits:
            g = extraire_grammage(p.nom) or 0
            ligne = croise.setdefault(nom_sans_grammage(p.nom), {})
            ligne[g] = ligne.get(g, 0) + int(p.quantite or 0)
    grammages_cols = sorted({g for l in croise.values() for g in l})
    matrice = {
        "grammages": grammages_cols,
        "lignes": sorted(
            [{"produit": k, "valeurs": {str(g): v.get(g, 0) for g in grammages_cols}, "total": sum(v.values())}
             for k, v in croise.items()], key=lambda x: x["total"], reverse=True),
    }

    # ── Clients : panier moyen et dernière commande ──
    for d in liste_clients:
        cmds = [c for c in commandes if (c.client or "Inconnu").strip() == d["client"]]
        avec = [c for c in cmds if _montant(c)]
        d["panier_moyen"] = round(sum(_montant(c) for c in avec) / len(avec)) if avec else 0
        d["derniere"] = max(c.date_reception for c in cmds).strftime("%d/%m/%Y")

    # ── Rythme des commandes ──
    dates = sorted(c.date_reception for c in commandes)
    ecart_moyen = round(sum((b - a).total_seconds() for a, b in zip(dates, dates[1:])) / 86400 / (len(dates) - 1), 1) \
        if len(dates) >= 2 else None
    avec_montant = [c for c in commandes if _montant(c)]
    plus_grosse = max(avec_montant, key=_montant) if avec_montant else None
    plus_petite = min(avec_montant, key=_montant) if avec_montant else None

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
        if ecart_moyen:
            points.append(f"Rythme : une commande tous les {str(ecart_moyen).replace('.', ',')} jours en moyenne.")
        if plus_grosse:
            points.append(f"Plus grosse commande : {plus_grosse.reference} ({_fr(_montant(plus_grosse))} MUR, {plus_grosse.client}).")
        if liste_categories:
            points.append(f"Catégorie n°1 : {liste_categories[0]['categorie']} ({liste_categories[0]['part_unites']} % des unités).")

    points = [re.sub(r"(\d)\.(\d)", r"\1,\2", p) for p in points]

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
            "jours_entre_commandes": ecart_moyen,
            "plus_grosse_commande": {"montant": _montant(plus_grosse), "reference": plus_grosse.reference,
                                     "client": plus_grosse.client} if plus_grosse else None,
            "plus_petite_commande": {"montant": _montant(plus_petite), "reference": plus_petite.reference,
                                     "client": plus_petite.client} if plus_petite else None,
        },
        "points_cles": points,
        "ca_par_mois": mois,
        "clients": liste_clients,
        "produits": liste_produits,
        "saveurs": liste_saveurs,
        "grammages": liste_grammages,
        "categories": liste_categories,
        "matrice": matrice,
        "produits_moins_vendus": list(reversed(liste_produits[-5:])) if len(liste_produits) > 5 else [],
        "commandes": [
            {"reference": c.reference, "numero": c.numero_commande, "client": c.client,
             "date": c.date_reception.strftime("%d/%m/%Y"), "montant": _montant(c),
             "statut": c.statut, "autre_client": _autre_client(c)}
            for c in sorted(commandes, key=lambda x: x.date_reception, reverse=True)],
        "commandes_sans_montant": [
            {"reference": c.reference, "numero": c.numero_commande, "client": c.client,
             "date": c.date_reception.strftime("%d/%m/%Y")} for c in sans_montant],
    }


# ══════════════════════════════════════════════════════════════
#  EXPORTS : Excel (lisible dans Excel ET Google Sheets) + PDF
# ══════════════════════════════════════════════════════════════
def _fr(n) -> str:
    """534631 -> '534 631'"""
    return f"{int(round(n or 0)):,}".replace(",", " ")


def _barre(valeur, maximum, largeur=17) -> str:
    """Barre de progression en texte (marche partout, contrairement aux graphiques importés)."""
    if not maximum or not valeur:
        return ""
    return "█" * max(1, round(largeur * valeur / maximum))


def _libelle_grammage(g) -> str:
    return f"{g} g" if g else "Non précisé"


def rapport_excel(r: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties  # noqa: F401

    BRUN, CARAMEL, CREME, ZEBRA, GRIS, TEXTE = "5A3218", "C8873F", "FBF6EF", "F7EFE4", "8A7561", "3B2A1A"
    fin = Side(style="thin", color="E6D5C0")
    BORD = Border(left=fin, right=fin, top=fin, bottom=fin)

    def police(**k):
        k.setdefault("color", TEXTE)
        return Font(name="Arial", **k)

    def fond(c):
        return PatternFill("solid", fgColor=c)

    wb = Workbook()
    wb.remove(wb.active)
    sous_titre = f"Mau Dodo Sucrée · Année {r['annee']} · généré le {r['genere_le']}"

    def feuille(titre, largeurs, titre_page):
        """Nouvelle feuille : fond blanc sans quadrillage, bandeau de titre, colonne A = marge."""
        ws = wb.create_sheet(titre)
        ws.sheet_view.showGridLines = False
        ws.column_dimensions["A"].width = 2
        for i, w in enumerate(largeurs, start=2):
            ws.column_dimensions[get_column_letter(i)].width = w
        derniere = get_column_letter(len(largeurs) + 1)
        ws.merge_cells(f"A1:{derniere}1")
        ws["A1"] = "  " + titre_page
        ws["A1"].font = police(bold=True, size=18, color="FFFFFF")
        ws["A1"].fill = fond(BRUN)
        ws["A1"].alignment = Alignment(vertical="center")
        ws.row_dimensions[1].height = 38
        ws.merge_cells(f"A2:{derniere}2")
        ws["A2"] = "  " + sous_titre
        ws["A2"].font = police(italic=True, size=9, color=GRIS)
        ws["A2"].fill = fond(CREME)
        ws.row_dimensions[2].height = 20
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        return ws, 4, len(largeurs) + 1

    def section(ws, ligne, texte, derniere_col):
        ws.cell(row=ligne, column=2, value=texte).font = police(bold=True, size=13, color=BRUN)
        for col in range(2, derniere_col + 1):
            ws.cell(row=ligne, column=col).border = Border(bottom=Side(style="medium", color=CARAMEL))
        ws.row_dimensions[ligne].height = 24
        return ligne + 1

    def tableau(ws, ligne, colonnes, lignes, formats=None, alignements=None, total=None):
        """colonnes : titres ; lignes : listes ; formats/alignements : {index_colonne(0..): ...}"""
        formats, alignements = formats or {}, alignements or {}
        for j, titre in enumerate(colonnes):
            c = ws.cell(row=ligne, column=2 + j, value=titre)
            c.font, c.fill, c.border = police(bold=True, color="FFFFFF", size=10), fond(CARAMEL), BORD
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.row_dimensions[ligne].height = 26
        ligne += 1
        for i, valeurs in enumerate(lignes):
            for j, v in enumerate(valeurs):
                c = ws.cell(row=ligne, column=2 + j, value=v)
                c.font = police(size=10, color=CARAMEL if (isinstance(v, str) and v.startswith("█")) else TEXTE)
                c.border = BORD
                c.alignment = Alignment(horizontal=alignements.get(j, "left"), vertical="center")
                if j in formats:
                    c.number_format = formats[j]
                if i % 2 == 1:
                    c.fill = fond(ZEBRA)
            ws.row_dimensions[ligne].height = 19
            ligne += 1
        if total:
            for j, v in enumerate(total):
                c = ws.cell(row=ligne, column=2 + j, value=v)
                c.font, c.fill, c.border = police(bold=True, size=10, color=BRUN), fond("EAD9C3"), BORD
                c.alignment = Alignment(horizontal=alignements.get(j, "left"), vertical="center")
                if j in formats:
                    c.number_format = formats[j]
            ligne += 1
        return ligne + 1

    def tuile(ws, ligne, col, libelle, valeur, detail=""):
        for k, (texte, f) in enumerate([(libelle, police(size=9, color=GRIS, bold=True)),
                                        (valeur, police(size=17, bold=True, color=BRUN)),
                                        (detail, police(size=9, color=GRIS))]):
            c = ws.cell(row=ligne + k, column=col, value=texte)
            c.font, c.fill = f, fond(CREME)
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            c.border = Border(left=fin, right=fin, top=fin if k == 0 else None, bottom=fin if k == 2 else None)
        ws.row_dimensions[ligne].height = 20
        ws.row_dimensions[ligne + 1].height = 32
        ws.row_dimensions[ligne + 2].height = 18

    s = r["resume"]
    FMT_N = "#,##0"
    FMT_D = "#,##0.0"

    # ═════════ 1. SYNTHÈSE ═════════
    ws, ligne, dc = feuille("Synthèse", [42, 24, 24, 24, 30], f"Rapport de performance {r['annee']}")
    ligne = section(ws, ligne, "Chiffres clés", dc)
    evo = "—"
    if s["ca_annee_precedente"]:
        e = round(100 * (s["ca"] - s["ca_annee_precedente"]) / s["ca_annee_precedente"], 1)
        evo = f"{'+' if e >= 0 else ''}{e} %".replace(".", ",")
    ligne += 0
    tuiles1 = [("CHIFFRE D'AFFAIRES", f"{_fr(s['ca'])} MUR", f"{r['annee'] - 1} : {_fr(s['ca_annee_precedente'])} MUR"),
               ("ÉVOLUTION VS ANNÉE PRÉC.", evo, f"base {r['annee'] - 1}"),
               ("COMMANDES", _fr(s["nb_commandes"]), f"{s['nb_livrees']} livrées ({s['taux_livraison']} %)"),
               ("PANIER MOYEN", f"{_fr(s['panier_moyen'])} MUR", "commandes avec montant"),
               ("CLIENTS", _fr(s["nb_clients"]), "")]
    tuiles2 = [("UNITÉS VENDUES", _fr(s["unites_vendues"]), ""),
               ("POIDS TOTAL VENDU", f"{s['poids_total_kg']:.1f} kg".replace(".", ","), ""),
               ("DÉLAI MOYEN DE LIVRAISON", f"{s['delai_moyen_jours']} j".replace(".", ",") if s["delai_moyen_jours"] is not None else "n/a", "réception → livraison"),
               ("COMMANDE TOUTES LES", f"{s['jours_entre_commandes']} j".replace(".", ",") if s["jours_entre_commandes"] else "n/a", "en moyenne"),
               ("SANS MONTANT", _fr(s["nb_sans_montant"]), "à vérifier" if s["nb_sans_montant"] else "tout est renseigné ✔")]
    for k, t in enumerate(tuiles1):
        tuile(ws, ligne, 2 + k, *t)
    ligne += 4
    for k, t in enumerate(tuiles2):
        tuile(ws, ligne, 2 + k, *t)
    ligne += 4

    ligne = section(ws, ligne, "Points clés", dc)
    for p in r["points_cles"]:
        ws.merge_cells(start_row=ligne, start_column=2, end_row=ligne, end_column=dc)
        c = ws.cell(row=ligne, column=2, value="•  " + p)
        c.font = police(size=10)
        c.alignment = Alignment(vertical="center", wrap_text=True)
        ws.row_dimensions[ligne].height = 20
        ligne += 1
    ligne += 1

    ligne = section(ws, ligne, "Chiffre d'affaires par mois", dc)
    max_ca = max([m["ca"] for m in r["ca_par_mois"]] + [1])
    ligne = tableau(ws, ligne, ["Mois", "CA (MUR)", "Commandes", "CA cumulé (MUR)", "Évolution du mois"],
                    [[m["nom"], m["ca"], m["commandes"], m["ca_cumule"], _barre(m["ca"], max_ca)] for m in r["ca_par_mois"]],
                    formats={1: FMT_N, 3: FMT_N}, alignements={1: "right", 2: "center", 3: "right"},
                    total=["Total", s["ca"], s["nb_commandes"], "", ""])

    ligne = section(ws, ligne, "Répartition par catégorie de produit", dc)
    max_u = max([c["unites"] for c in r["categories"]] + [1])
    ligne = tableau(ws, ligne, ["Catégorie", "Unités", "Part des unités", "Poids (kg)", "Répartition"],
                    [[c["categorie"], c["unites"], c["part_unites"] / 100, c["poids_kg"], _barre(c["unites"], max_u)] for c in r["categories"]],
                    formats={1: FMT_N, 2: "0.0%", 3: FMT_D}, alignements={1: "right", 2: "center", 3: "right"})

    ligne = section(ws, ligne, "Top 5 des produits les plus vendus", dc)
    top = r["produits"][:5]
    max_p = max([p["unites"] for p in top] + [1])
    ligne = tableau(ws, ligne, ["Produit", "Grammage", "Unités vendues", "Poids (kg)", "Classement"],
                    [[p["produit"], _libelle_grammage(p["grammage"]), p["unites"], p["poids_kg"], _barre(p["unites"], max_p)] for p in top],
                    formats={2: FMT_N, 3: FMT_D}, alignements={1: "center", 2: "right", 3: "right"})
    ws.freeze_panes = "A4"

    # ═════════ 2. PRODUITS ═════════
    ws, ligne, dc = feuille("Produits", [7, 46, 12, 14, 12, 12, 12, 28], f"Produits vendus en {r['annee']}")
    ligne = section(ws, ligne, "Classement complet (nombre d'unités vendues)", dc)
    tot_u = max(sum(p["unites"] for p in r["produits"]), 1)
    max_p = max([p["unites"] for p in r["produits"]] + [1])
    ligne = tableau(ws, ligne, ["Rang", "Produit", "Grammage", "Unités vendues", "Part des unités", "Poids (kg)", "Commandes", "Classement"],
                    [[i + 1, p["produit"], _libelle_grammage(p["grammage"]), p["unites"], p["unites"] / tot_u, p["poids_kg"], p["commandes"], _barre(p["unites"], max_p, 19)]
                     for i, p in enumerate(r["produits"])],
                    formats={3: FMT_N, 4: "0.0%", 5: FMT_D}, alignements={0: "center", 2: "center", 3: "right", 4: "center", 5: "right", 6: "center"},
                    total=["", "Total", "", sum(p["unites"] for p in r["produits"]), "", s["poids_total_kg"], "", ""] if r["produits"] else None)
    if r["produits_moins_vendus"]:
        ligne = section(ws, ligne, "5 produits les moins vendus", dc)
        ligne = tableau(ws, ligne, ["", "Produit", "Grammage", "Unités vendues", "", "Poids (kg)", "Commandes", ""],
                        [["", p["produit"], _libelle_grammage(p["grammage"]), p["unites"], "", p["poids_kg"], p["commandes"], ""] for p in r["produits_moins_vendus"]],
                        formats={3: FMT_N, 5: FMT_D}, alignements={2: "center", 3: "right", 5: "right", 6: "center"})
    ws.freeze_panes = "A4"

    # ═════════ 3. GRAMMAGES ═════════
    ncols_g = len(r["matrice"]["grammages"])
    ws, ligne, dc = feuille("Par grammage", [34] + [14] * (max(ncols_g, 4) + 1), f"Unités vendues par grammage · {r['annee']}")
    ligne = section(ws, ligne, "Nombre d'unités vendues par grammage", dc)
    max_g = max([g["unites"] for g in r["grammages"]] + [1])
    ligne = tableau(ws, ligne, ["Grammage", "Unités vendues", "Part", "Poids (kg)", "Références"],
                    [[_libelle_grammage(g["grammage"]), g["unites"], g["part_unites"] / 100, g["poids_kg"], g["references"]] for g in r["grammages"]],
                    formats={1: FMT_N, 2: "0.0%", 3: FMT_D}, alignements={1: "right", 2: "center", 3: "right", 4: "center"},
                    total=["Total", sum(g["unites"] for g in r["grammages"]), "", s["poids_total_kg"], ""] if r["grammages"] else None)
    ligne = section(ws, ligne, "Détail : chaque produit par grammage (unités)", dc)
    cols = [_libelle_grammage(g) for g in r["matrice"]["grammages"]]
    lignes_m = [[l["produit"]] + [l["valeurs"][str(g)] or None for g in r["matrice"]["grammages"]] + [l["total"]] for l in r["matrice"]["lignes"]]
    totaux_col = [sum(l["valeurs"][str(g)] for l in r["matrice"]["lignes"]) for g in r["matrice"]["grammages"]]
    ligne = tableau(ws, ligne, ["Produit"] + cols + ["Total"], lignes_m,
                    formats={j: FMT_N for j in range(1, ncols_g + 2)}, alignements={j: "right" for j in range(1, ncols_g + 2)},
                    total=["Total"] + totaux_col + [sum(totaux_col)] if lignes_m else None)
    ws.freeze_panes = "A4"

    # ═════════ 4. CLIENTS ═════════
    ws, ligne, dc = feuille("Clients", [7, 40, 16, 12, 12, 16, 16, 24], f"Clients · {r['annee']}")
    ligne = section(ws, ligne, "Chiffre d'affaires par client", dc)
    max_c = max([c["ca"] for c in r["clients"]] + [1])
    ligne = tableau(ws, ligne, ["Rang", "Client", "CA (MUR)", "Part du CA", "Commandes", "Panier moyen", "Dernière commande", "CA"],
                    [[i + 1, c["client"], c["ca"], c["part_ca"] / 100, c["commandes"], c["panier_moyen"], c["derniere"], _barre(c["ca"], max_c, 16)]
                     for i, c in enumerate(r["clients"])],
                    formats={2: FMT_N, 3: "0.0%", 5: FMT_N}, alignements={0: "center", 2: "right", 3: "center", 4: "center", 5: "right", 6: "center"})
    ws.freeze_panes = "A4"

    # ═════════ 5. COMMANDES ═════════
    ws, ligne, dc = feuille("Commandes", [14, 20, 38, 14, 16, 16], f"Liste des commandes {r['annee']}")
    ligne = section(ws, ligne, f"{len(r['commandes'])} commande(s) enregistrée(s)", dc)
    statuts = {"recu": "Reçue", "production": "En production", "livraison": "En livraison", "livre": "Livrée"}
    ligne = tableau(ws, ligne, ["Référence", "N° bon de commande", "Client", "Date", "Total (MUR)", "Statut"],
                    [[c["reference"], c["numero"] or "—", c["client"], c["date"], c["montant"] or "sans total", statuts.get(c["statut"], c["statut"])]
                     for c in r["commandes"]],
                    formats={4: FMT_N}, alignements={3: "center", 4: "right", 5: "center"},
                    total=["", "", "Total", "", s["ca"], ""] if r["commandes"] else None)
    ws.freeze_panes = "A4"

    # ═════════ 6. CONTRÔLE ═════════
    ws, ligne, dc = feuille("Contrôle", [16, 22, 40, 16], "Contrôle des données")
    ligne = section(ws, ligne, "Commandes sans montant (non comptées dans le CA)", dc)
    if r["commandes_sans_montant"]:
        ligne = tableau(ws, ligne, ["Référence", "N° bon de commande", "Client", "Date"],
                        [[c["reference"], c["numero"] or "—", c["client"], c["date"]] for c in r["commandes_sans_montant"]],
                        alignements={3: "center"})
    else:
        ws.cell(row=ligne, column=2, value="✔  Toutes les commandes ont un montant.").font = police(size=11, color="2F7A2F", bold=True)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def rapport_pdf(r: dict) -> bytes:
    """Tableau de bord PDF (A4 paysage) aux couleurs de la plateforme Mau Dodo Sucrée."""
    import math
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.utils import ImageReader, simpleSplit
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import Table, TableStyle

    W, H = landscape(A4)
    M, GAP = 24, 10
    hexc = colors.HexColor
    BRUN, CARAMEL = hexc("#5A3218"), hexc("#C8873F")
    FOND, BEIGE, TEXTE, GRIS = hexc("#F1F2F5"), hexc("#E8DCCB"), hexc("#3B2A1A"), hexc("#8A7561")
    VERT, BLEU, ORANGE, ROUGE = hexc("#4C8C4A"), hexc("#3F6FA8"), hexc("#D9822B"), hexc("#B3261E")
    PALETTE = [hexc(x) for x in ("#5A3218", "#C8873F", "#E3B97A", "#8F6B4A", "#B9A58F", "#D9822B", "#4C8C4A", "#3F6FA8")]
    s = r["resume"]

    def propre(t) -> str:
        t = str(t).replace("⚠️", "Attention :").replace("→", "-").replace("✔", "")
        return re.sub(r"[^\x00-\xff\u0152\u0153\u20ac]", "", t)

    def virgule(x) -> str:
        return str(x).replace(".", ",")

    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(W, H))
    c.setTitle(f"Tableau de bord {r['annee']} - Mau Dodo Sucrée")
    c.setAuthor("Mau Dodo Sucrée")

    # ── petits outils de dessin ──
    def txt(x, y, t, taille=9, police="Helvetica", couleur=TEXTE, align="l", largeur_max=None):
        t = propre(t)
        if largeur_max:
            while stringWidth(t, police, taille) > largeur_max and len(t) > 3:
                t = t[:-2].rstrip() + "…" if False else t[:-1]
            # ajoute des points de suspension si on a coupé
        c.setFont(police, taille)
        c.setFillColor(couleur)
        {"l": c.drawString, "r": c.drawRightString, "c": c.drawCentredString}[align](x, y, t)

    def tronque(t, police, taille, largeur):
        t = propre(t)
        if stringWidth(t, police, taille) <= largeur:
            return t
        while stringWidth(t + "...", police, taille) > largeur and len(t) > 1:
            t = t[:-1]
        return t.rstrip() + "..."

    def carte(x, y, w, h, titre=None, sous_titre=None):
        """Carte blanche à coins arrondis (y = bas de la carte)."""
        c.setFillColor(colors.white)
        c.setStrokeColor(BEIGE)
        c.setLineWidth(0.7)
        c.roundRect(x, y, w, h, 8, stroke=1, fill=1)
        if titre:
            txt(x + 12, y + h - 18, titre, 9.5, "Helvetica-Bold", BRUN)
        if sous_titre:
            txt(x + w - 12, y + h - 18, sous_titre, 7.5, "Helvetica", GRIS, "r")

    def fond_page():
        c.setFillColor(FOND)
        c.rect(0, 0, W, H, stroke=0, fill=1)

    def entete(titre, sous):
        fond_page()
        c.setFillColor(colors.white)
        c.setStrokeColor(BEIGE)
        c.roundRect(M, H - M - 52, W - 2 * M, 52, 8, stroke=1, fill=1)
        try:
            logo = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo_mau_dodo.png")
            if os.path.exists(logo):
                c.drawImage(ImageReader(logo), M + 12, H - M - 46, width=52, height=39, mask="auto", preserveAspectRatio=True)
        except Exception as e:
            log.error(f"Logo PDF: {e}")
        txt(M + 78, H - M - 24, titre, 17, "Helvetica-Bold", BRUN)
        txt(M + 78, H - M - 39, sous, 8.5, "Helvetica", GRIS)
        txt(W - M - 14, H - M - 24, f"{r['annee']}", 22, "Helvetica-Bold", CARAMEL, "r")
        txt(W - M - 14, H - M - 39, f"généré le {r['genere_le']}", 8, "Helvetica", GRIS, "r")

    def pied(n):
        txt(M, 12, "Mau Dodo Sucrée  -  Tableau de bord de performance", 7, "Helvetica", GRIS)
        txt(W - M, 12, f"Page {n}", 7, "Helvetica", GRIS, "r")

    # ══════════════ PAGE 1 : TABLEAU DE BORD ══════════════
    entete("Tableau de bord de performance", "Gestion des commandes · Saint Aubin Distribution")
    haut = H - M - 52 - GAP

    # ── 5 tuiles KPI ──
    nb_t = 5
    wt = (W - 2 * M - (nb_t - 1) * GAP) / nb_t
    ht = 60
    evo_txt, evo_col = "", GRIS
    if s["ca_annee_precedente"]:
        e = round(100 * (s["ca"] - s["ca_annee_precedente"]) / s["ca_annee_precedente"], 1)
        evo_txt, evo_col = f"{'+' if e >= 0 else ''}{virgule(e)} % vs {r['annee'] - 1}", (VERT if e >= 0 else ROUGE)
    tuiles = [
        ("CHIFFRE D'AFFAIRES", f"{_fr(s['ca'])} MUR", evo_txt or f"{s['nb_clients']} client(s)", BRUN, evo_col),
        ("COMMANDES", _fr(s["nb_commandes"]), f"{s['nb_livrees']} livrées", VERT, GRIS),
        ("PANIER MOYEN", f"{_fr(s['panier_moyen'])} MUR", "par commande avec montant", BLEU, GRIS),
        ("UNITÉS VENDUES", _fr(s["unites_vendues"]), f"{virgule(s['poids_total_kg'])} kg au total", ORANGE, GRIS),
        ("TAUX DE LIVRAISON", f"{virgule(s['taux_livraison'])} %",
         f"délai moyen {virgule(s['delai_moyen_jours'])} j" if s["delai_moyen_jours"] is not None else "délai : n/a", CARAMEL, GRIS),
    ]
    y_t = haut - ht
    for i, (lib, val, det, accent, col_det) in enumerate(tuiles):
        x = M + i * (wt + GAP)
        carte(x, y_t, wt, ht)
        c.setFillColor(accent)
        c.roundRect(x, y_t, 5, ht, 2.5, stroke=0, fill=1)
        txt(x + 16, y_t + ht - 16, lib, 7, "Helvetica-Bold", GRIS)
        txt(x + 16, y_t + ht - 38, val, 15 if len(val) < 14 else 13, "Helvetica-Bold", BRUN)
        txt(x + 16, y_t + 9, det, 7.5, "Helvetica", col_det)
    haut = y_t - GAP

    # ── Ligne 2 : CA par mois | grammages | catégories ──
    h2 = 178
    y2 = haut - h2
    w_ca = 430
    w_g = (W - 2 * M - w_ca - 2 * GAP) / 2

    # CA par mois
    carte(M, y2, w_ca, h2, "Chiffre d'affaires par mois", f"Total {_fr(s['ca'])} MUR")
    gx0, gx1, gy0, gy1 = M + 38, M + w_ca - 14, y2 + 24, y2 + h2 - 34
    mois = r["ca_par_mois"]
    vmax = max([m["ca"] for m in mois] + [1])
    pas = 10 ** math.floor(math.log10(vmax)) if vmax > 0 else 1
    for mult in (1, 2, 2.5, 5, 10):
        if vmax / (pas * mult) <= 4:
            pas *= mult
            break
    plafond = pas * math.ceil(vmax / pas)
    c.setLineWidth(0.4)
    for k in range(0, int(round(plafond / pas)) + 1):
        v = k * pas
        yy = gy0 + (gy1 - gy0) * v / plafond
        c.setStrokeColor(BEIGE if k else GRIS)
        c.line(gx0, yy, gx1, yy)
        txt(gx0 - 5, yy - 2.5, f"{int(v / 1000)} k" if v else "0", 6.5, "Helvetica", GRIS, "r")
    pas_x = (gx1 - gx0) / 12
    for i, m in enumerate(mois):
        bx = gx0 + i * pas_x + pas_x * 0.2
        bw = pas_x * 0.6
        hh = (gy1 - gy0) * m["ca"] / plafond
        if m["ca"]:
            c.setFillColor(CARAMEL)
            c.roundRect(bx, gy0, bw, hh, 2, stroke=0, fill=1)
            txt(bx + bw / 2, gy0 + hh + 3, f"{m['ca'] / 1000:.0f} k", 6.5, "Helvetica-Bold", BRUN, "c")
        txt(bx + bw / 2, gy0 - 10, m["nom"][:3], 7, "Helvetica", GRIS, "c")

    # Donut grammages
    xg = M + w_ca + GAP
    carte(xg, y2, w_g, h2, "Unités par grammage")
    gram = r["grammages"]
    total_g = sum(g["unites"] for g in gram)
    tot = total_g or 1
    cx, cy, R = xg + 40, y2 + h2 / 2 - 10, 31
    ang = 90
    if total_g:
        for i, g in enumerate(gram):
            ext = -360 * g["unites"] / tot
            c.setFillColor(PALETTE[i % len(PALETTE)])
            c.setStrokeColor(colors.white)
            c.setLineWidth(1)
            c.wedge(cx - R, cy - R, cx + R, cy + R, ang, ext, stroke=1, fill=1)
            ang += ext
    else:
        c.setFillColor(BEIGE)
        c.circle(cx, cy, R, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.circle(cx, cy, R * 0.58, stroke=0, fill=1)
    txt(cx, cy - 1, _fr(total_g), 8.5, "Helvetica-Bold", BRUN, "c")
    txt(cx, cy - 9, "unités", 6, "Helvetica", GRIS, "c")
    ly = y2 + h2 - 44
    for i, g in enumerate(gram[:6]):
        c.setFillColor(PALETTE[i % len(PALETTE)])
        c.roundRect(xg + 82, ly - 1, 7, 7, 1.5, stroke=0, fill=1)
        txt(xg + 94, ly, _libelle_grammage(g["grammage"]), 7.5, "Helvetica-Bold")
        txt(xg + 94, ly - 9, f"{_fr(g['unites'])} u. · {virgule(g['part_unites'])} %", 6.5, "Helvetica", GRIS)
        ly -= 22

    # Catégories
    xc = xg + w_g + GAP
    carte(xc, y2, w_g, h2, "Répartition par catégorie")
    cats = r["categories"]
    ly = y2 + h2 - 52
    for i, ct in enumerate(cats[:5]):
        txt(xc + 12, ly + 12, ct["categorie"], 7.5, "Helvetica-Bold")
        txt(xc + w_g - 12, ly + 12, f"{virgule(ct['part_unites'])} %", 7.5, "Helvetica-Bold", BRUN, "r")
        c.setFillColor(FOND)
        c.roundRect(xc + 12, ly, w_g - 24, 7, 3.5, stroke=0, fill=1)
        c.setFillColor(PALETTE[i % len(PALETTE)])
        c.roundRect(xc + 12, ly, max(4, (w_g - 24) * ct["part_unites"] / 100), 7, 3.5, stroke=0, fill=1)
        txt(xc + 12, ly - 10, f"{_fr(ct['unites'])} unités · {virgule(ct['poids_kg'])} kg", 6.5, "Helvetica", GRIS)
        ly -= 38
    if not cats:
        txt(xc + 12, ly + 12, "Aucune donnée", 8, "Helvetica", GRIS)
    haut = y2 - GAP

    # ── Ligne 3 : top produits | clients | points clés ──
    h3 = haut - 26
    y3 = 26
    w_p = 430
    carte(M, y3, w_p, h3, "Les 10 produits les plus vendus", "unités")
    top = r["produits"][:10]
    if top:
        pas_l = min(19, (h3 - 36) / len(top))
        mx = max(p["unites"] for p in top)
        zone = w_p - 12 - 190 - 40
        ly = y3 + h3 - 34
        for i, p in enumerate(top):
            txt(M + 12, ly, tronque(p["produit"], "Helvetica", 7, 178), 7, "Helvetica")
            bw = max(3, zone * p["unites"] / mx)
            c.setFillColor(PALETTE[0] if i == 0 else CARAMEL)
            c.roundRect(M + 196, ly - 2, bw, 9, 2, stroke=0, fill=1)
            txt(M + 196 + bw + 4, ly, _fr(p["unites"]), 7, "Helvetica-Bold", BRUN)
            ly -= pas_l
    else:
        txt(M + 12, y3 + h3 - 40, "Aucune vente enregistrée sur la période.", 8, "Helvetica", GRIS)

    xcl = M + w_p + GAP
    w_cl = w_g
    carte(xcl, y3, w_cl, h3, "Clients", "part du CA")
    ly = y3 + h3 - 52
    for i, cl in enumerate(r["clients"][:5]):
        txt(xcl + 12, ly + 11, tronque(cl["client"], "Helvetica-Bold", 7.5, w_cl - 70), 7.5, "Helvetica-Bold")
        txt(xcl + w_cl - 12, ly + 11, f"{virgule(cl['part_ca'])} %", 7.5, "Helvetica-Bold", BRUN, "r")
        c.setFillColor(FOND)
        c.roundRect(xcl + 12, ly, w_cl - 24, 6, 3, stroke=0, fill=1)
        c.setFillColor(PALETTE[0] if i == 0 else CARAMEL)
        c.roundRect(xcl + 12, ly, max(3, (w_cl - 24) * cl["part_ca"] / 100), 6, 3, stroke=0, fill=1)
        txt(xcl + 12, ly - 9, f"{_fr(cl['ca'])} MUR · {cl['commandes']} commande(s)", 6.5, "Helvetica", GRIS)
        ly -= 31
    if not r["clients"]:
        txt(xcl + 12, ly + 11, "Aucune donnée", 8, "Helvetica", GRIS)

    xk = xcl + w_cl + GAP
    carte(xk, y3, w_g, h3, "Points clés")
    ly = y3 + h3 - 34
    c.setFont("Helvetica", 7.5)
    for p in r["points_cles"]:
        lignes = simpleSplit(propre(p), "Helvetica", 7.5, w_g - 34)
        if ly - 10 * len(lignes) < y3 + 8:
            break
        c.setFillColor(CARAMEL)
        c.circle(xk + 14, ly + 2.5, 1.8, stroke=0, fill=1)
        for k, l in enumerate(lignes):
            txt(xk + 22, ly - 10 * k, l, 7.5, "Helvetica", TEXTE)
        ly -= 10 * len(lignes) + 5
    pied(1)
    c.showPage()

    # ══════════════ PAGE 2 : DÉTAILS ══════════════
    entete("Détail des ventes", f"Produits, grammages et clients · {r['annee']}")
    haut = H - M - 52 - GAP

    def tab(entetes, lignes, largeurs, aligns, total=None, taille=7.5):
        def cellule(v, j):
            t = propre(v)
            return tronque(t, "Helvetica", taille, largeurs[j] - 8) if aligns[j] == "l" else t
        data = [[propre(h) for h in entetes]] + [[cellule(v, j) for j, v in enumerate(l)] for l in lignes]
        if total:
            data.append([propre(v) for v in total])
        t = Table(data, colWidths=largeurs, rowHeights=[16] + [14.5] * (len(data) - 1))
        st = [("BACKGROUND", (0, 0), (-1, 0), BRUN), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
              ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), taille),
              ("TEXTCOLOR", (0, 1), (-1, -1), TEXTE), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
              ("LINEBELOW", (0, 1), (-1, -1), 0.3, BEIGE)]
        for j, a in enumerate(aligns):
            st.append(("ALIGN", (j, 0), (j, -1), {"l": "LEFT", "r": "RIGHT", "c": "CENTER"}[a]))
        for i in range(2, len(data), 2):
            st.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#FAF6F0")))
        if total:
            st += [("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#EAD9C3")), ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]
        t.setStyle(TableStyle(st))
        return t

    def poser(tbl, x, y_haut, largeur):
        w, h = tbl.wrapOn(c, largeur, 600)
        tbl.drawOn(c, x, y_haut - h)
        return h

    wg = (W - 2 * M - GAP) / 2
    # Classement produits (gauche)
    prods = r["produits"][:18]
    h_g = 24 + 16 + 14.5 * (len(prods) + 1) + 14
    h_g = max(h_g, 90)
    y_g = haut - h_g
    carte(M, y_g, wg, h_g, f"Classement des produits ({len(r['produits'])})")
    tot_u = max(sum(p["unites"] for p in r["produits"]), 1)
    if prods:
        poser(tab(["#", "Produit", "Gramm.", "Unités", "Part", "Poids (kg)"],
                  [[i + 1, p["produit"], _libelle_grammage(p["grammage"]), _fr(p["unites"]), f"{virgule(round(100 * p['unites'] / tot_u, 1))} %", virgule(p["poids_kg"])]
                   for i, p in enumerate(prods)],
                  [18, wg - 24 - 18 - 52 - 48 - 44 - 58, 52, 48, 44, 58], ["c", "l", "c", "r", "r", "r"]), M + 12, y_g + h_g - 28, wg - 24)
    else:
        txt(M + 12, y_g + h_g - 44, "Aucune donnée", 8, "Helvetica", GRIS)

    # Matrice saveur x grammage (droite)
    mt = r["matrice"]
    xd = M + wg + GAP
    lig_m = mt["lignes"][:14]
    ng = max(len(mt["grammages"]), 1)
    h_m = 24 + 16 + 14.5 * (len(lig_m) + 2) + 14
    h_m = max(h_m, 90)
    y_m = haut - h_m
    carte(xd, y_m, wg, h_m, "Chaque produit par grammage (unités)")
    if lig_m and ng <= 6:
        wc = 40
        wl = wg - 24 - wc * (ng + 1)
        tot_cols = [sum(l["valeurs"][str(g)] for l in mt["lignes"]) for g in mt["grammages"]]
        poser(tab(["Produit"] + [_libelle_grammage(g) for g in mt["grammages"]] + ["Total"],
                  [[l["produit"]] + [(_fr(l["valeurs"][str(g)]) if l["valeurs"][str(g)] else "-") for g in mt["grammages"]] + [_fr(l["total"])] for l in lig_m],
                  [wl] + [wc] * (ng + 1), ["l"] + ["r"] * (ng + 1),
                  total=["Total"] + [_fr(v) for v in tot_cols] + [_fr(sum(tot_cols))]), xd + 12, y_m + h_m - 28, wg - 24)
    else:
        txt(xd + 12, y_m + h_m - 44, "Aucune donnée", 8, "Helvetica", GRIS)

    # Clients (bas gauche) + moins vendus + contrôle (bas droite)
    bas = min(y_g, y_m) - GAP
    cl = r["clients"][:8]
    h_c = 24 + 16 + 14.5 * len(cl) + 14
    h_c = max(h_c, 60)
    if bas - h_c < 24:
        h_c = bas - 24
    y_c = bas - h_c
    carte(M, y_c, wg, h_c, "Clients")
    if cl:
        poser(tab(["Client", "CA (MUR)", "Part", "Commandes", "Panier moyen"],
                  [[x["client"], _fr(x["ca"]), f"{virgule(x['part_ca'])} %", x["commandes"], _fr(x["panier_moyen"])] for x in cl],
                  [wg - 24 - 62 - 40 - 52 - 62, 62, 40, 52, 62], ["l", "r", "r", "c", "r"]), M + 12, y_c + h_c - 28, wg - 24)
    carte(xd, y_c, wg, h_c, "À surveiller")
    ly = y_c + h_c - 38
    infos = []
    if s["nb_sans_montant"]:
        infos.append(f"{s['nb_sans_montant']} commande(s) sans montant, non comptée(s) dans le CA : " +
                     ", ".join(x["reference"] for x in r["commandes_sans_montant"][:6]))
    else:
        infos.append("Toutes les commandes ont un montant renseigné.")
    if r["produits_moins_vendus"]:
        infos.append("Produits les moins vendus : " + " ; ".join(f"{p['produit']} ({p['unites']})" for p in r["produits_moins_vendus"][:3]))
    if s["jours_entre_commandes"]:
        infos.append(f"Rythme : une commande tous les {virgule(s['jours_entre_commandes'])} jours en moyenne.")
    for t in infos:
        for k, l in enumerate(simpleSplit(propre(t), "Helvetica", 7.5, wg - 40)):
            if ly < y_c + 6:
                break
            if k == 0:
                c.setFillColor(CARAMEL)
                c.circle(xd + 16, ly + 2.5, 1.8, stroke=0, fill=1)
            txt(xd + 24, ly, l, 7.5, "Helvetica", TEXTE)
            ly -= 10
        ly -= 4
    bas2 = y_c - GAP
    place = int((bas2 - 24 - 24 - 16 - 14) / 14.5)
    cmds = r["commandes"][:min(place, 14)]
    if cmds:
        h_l = 24 + 16 + 14.5 * len(cmds) + 14
        y_l = bas2 - h_l
        carte(M, y_l, W - 2 * M, h_l, f"Dernières commandes ({len(r['commandes'])} au total)")
        statuts = {"recu": "Reçue", "production": "En production", "livraison": "En livraison", "livre": "Livrée"}
        wl = W - 2 * M - 24
        poser(tab(["Référence", "N° bon de commande", "Client", "Date", "Total (MUR)", "Statut"],
                  [[x["reference"], x["numero"] or "-", x["client"], x["date"], _fr(x["montant"]) if x["montant"] else "sans total",
                    statuts.get(x["statut"], x["statut"])] for x in cmds],
                  [80, 110, wl - 80 - 110 - 80 - 90 - 90, 80, 90, 90], ["l", "l", "l", "c", "r", "c"]),
              M + 12, y_l + h_l - 28, wl)
    pied(2)
    c.showPage()
    c.save()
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


@router.get("/performance/pdf")
def rapport_performance_pdf(annee: int = Query(default_factory=lambda: datetime.now().year),
                            db: Session = Depends(get_db)):
    try:
        contenu = rapport_pdf(construire_rapport(db, annee))
    except ImportError:
        raise HTTPException(status_code=500, detail="reportlab manquant : ajouter 'reportlab' dans requirements.txt")
    return StreamingResponse(
        io.BytesIO(contenu), media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="Rapport_performance_{annee}.pdf"'})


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