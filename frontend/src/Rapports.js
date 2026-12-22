import React, { useState, useEffect, useCallback, useRef } from 'react';
import axios from 'axios';
import toast from 'react-hot-toast';
import './Rapports.css';

const API = process.env.REACT_APP_API_URL || 'http://localhost:8000';
const KEY = process.env.REACT_APP_API_SECRET_KEY || '';

const mur = (n) => new Intl.NumberFormat('fr-FR').format(Math.round(n || 0)) + ' MUR';
const nb  = (n) => new Intl.NumberFormat('fr-FR').format(n || 0);

const PALETTE = ['#5A3218', '#C8873F', '#E3B97A', '#8F6B4A', '#B9A58F', '#D9822B', '#4C8C4A', '#3F6FA8'];

// Graphique en barres (SVG) : CA par mois
function GraphiqueMois({ mois }) {
  const L = 680, H = 235, mg = { g: 46, d: 10, h: 22, b: 28 };
  const max = Math.max(...mois.map(m => m.ca), 1);
  let pas = Math.pow(10, Math.floor(Math.log10(max)));
  for (const k of [1, 2, 2.5, 5, 10]) { if (max / (pas * k) <= 4) { pas *= k; break; } }
  const plafond = pas * Math.ceil(max / pas);
  const graduations = [];
  for (let v = 0; v <= plafond + 1; v += pas) graduations.push(v);
  const largeurCol = (L - mg.g - mg.d) / 12;
  const y = (v) => H - mg.b - ((H - mg.b - mg.h) * v) / plafond;
  const court = (v) => (v >= 1000 ? `${Math.round(v / 1000)} k` : `${v}`);
  return (
    <svg viewBox={`0 0 ${L} ${H}`} className="rap-svg" role="img" aria-label="Chiffre d'affaires par mois">
      {graduations.map(v => (
        <g key={v}>
          <line x1={mg.g} x2={L - mg.d} y1={y(v)} y2={y(v)} stroke={v ? '#E8DCCB' : '#8A7561'} strokeWidth="1" />
          <text x={mg.g - 6} y={y(v) + 3} textAnchor="end" fontSize="10" fill="#8A7561">{court(v)}</text>
        </g>
      ))}
      {mois.map((m, i) => {
        const bw = largeurCol * 0.6;
        const x = mg.g + i * largeurCol + (largeurCol - bw) / 2;
        const h = (H - mg.b - mg.h) * m.ca / plafond;
        return (
          <g key={m.mois}>
            <title>{`${m.nom} : ${mur(m.ca)} (${m.commandes} commande(s))`}</title>
            {m.ca > 0 && <rect x={x} y={y(m.ca)} width={bw} height={h} rx="3" fill="#C8873F" />}
            {m.ca > 0 && <text x={x + bw / 2} y={y(m.ca) - 5} textAnchor="middle" fontSize="10" fontWeight="700" fill="#5A3218">{court(m.ca)}</text>}
            <text x={x + bw / 2} y={H - 10} textAnchor="middle" fontSize="10.5" fill="#8A7561">{m.nom.slice(0, 3)}</text>
          </g>
        );
      })}
    </svg>
  );
}

// Anneau (SVG) + légende
function Anneau({ donnees }) {
  const total = donnees.reduce((a, d) => a + d.valeur, 0);
  const R = 52, C = 2 * Math.PI * R;
  let cumul = 0;
  if (!total) return <p className="rap-note">Aucune donnée</p>;
  return (
    <div className="rap-anneau">
      <svg viewBox="0 0 140 140" className="rap-anneau-svg" role="img" aria-label="Unités par grammage">
        <g transform="rotate(-90 70 70)">
          {donnees.map((d, i) => {
            const len = (d.valeur / total) * C;
            const el = <circle key={d.libelle} cx="70" cy="70" r={R} fill="none" stroke={PALETTE[i % PALETTE.length]}
                               strokeWidth="26" strokeDasharray={`${len} ${C - len}`} strokeDashoffset={-cumul} />;
            cumul += len;
            return el;
          })}
        </g>
        <text x="70" y="68" textAnchor="middle" fontSize="19" fontWeight="700" fill="#5A3218">{nb(total)}</text>
        <text x="70" y="84" textAnchor="middle" fontSize="10" fill="#8A7561">unités</text>
      </svg>
      <ul className="rap-legende">
        {donnees.map((d, i) => (
          <li key={d.libelle}>
            <span className="rap-puce" style={{ background: PALETTE[i % PALETTE.length] }} />
            <div><b>{d.libelle}</b><div className="rap-note">{nb(d.valeur)} u. · {String(d.part).replace('.', ',')} %</div></div>
          </li>
        ))}
      </ul>
    </div>
  );
}

// Classement en barres horizontales (top produits)
function Classement({ lignes }) {
  const max = Math.max(...lignes.map(l => l.valeur), 1);
  if (!lignes.length) return <p className="rap-note">Aucune vente enregistrée sur la période.</p>;
  return (
    <div className="rap-classement">
      {lignes.map((l, i) => (
        <div className="rap-classement-ligne" key={l.libelle} title={l.libelle}>
          <div className="rap-classement-nom"><span className="rap-rang">{i + 1}</span>{l.libelle}</div>
          <div className="rap-classement-piste">
            <div className="rap-classement-barre" style={{ width: `${Math.max(2, (l.valeur / max) * 100)}%`, background: i === 0 ? '#5A3218' : '#C8873F' }} />
          </div>
          <div className="rap-classement-val">{nb(l.valeur)}</div>
        </div>
      ))}
    </div>
  );
}

// Barres de répartition en pourcentage
function Barres({ lignes }) {
  if (!lignes.length) return <p className="rap-note">Aucune donnée</p>;
  return (
    <div className="rap-barres">
      {lignes.map(l => (
        <div key={l.libelle} className="rap-barres-ligne">
          <div className="rap-barres-tete"><b>{l.libelle}</b><b className="rap-brun">{String(l.part).replace('.', ',')} %</b></div>
          <div className="rap-barres-piste"><div style={{ width: `${Math.max(1.5, l.part)}%`, background: l.couleur }} /></div>
          <div className="rap-note">{l.detail}</div>
        </div>
      ))}
    </div>
  );
}

export default function Rapports() {
  const anneeCourante = new Date().getFullYear();
  const [annee, setAnnee]           = useState(anneeCourante);
  const [rapport, setRapport]       = useState(null);
  const [chargement, setChargement] = useState(true);
  const [telechargement, setTelechargement] = useState(false);   // false | 'excel' | 'pdf'

  const [repasse, setRepasse] = useState({ etat: 'inactif', message: '', resultat: null });
  const timer = useRef(null);
  const [selection, setSelection] = useState([]);   // numéros cochés à importer
  const [enCours, setEnCours] = useState(false);

  // ── Rapport de performance ──
  const chargerRapport = useCallback(async () => {
    try {
      setChargement(true);
      const res = await axios.get(`${API}/rapports/performance?annee=${annee}&key=${KEY}`);
      setRapport(res.data);
    } catch (e) {
      toast.error('Impossible de charger le rapport');
    } finally {
      setChargement(false);
    }
  }, [annee]);

  useEffect(() => { chargerRapport(); }, [chargerRapport]);

  const telecharger = async (format) => {
    const ext = format === 'pdf' ? 'pdf' : 'xlsx';
    try {
      setTelechargement(format);
      const res = await axios.get(`${API}/rapports/performance/${format}?annee=${annee}&key=${KEY}`,
        { responseType: 'blob' });
      const url = window.URL.createObjectURL(new Blob([res.data]));
      const a = document.createElement('a');
      a.href = url;
      a.download = `Rapport_performance_${annee}.${ext}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.URL.revokeObjectURL(url);
      toast.success('Rapport téléchargé');
    } catch (e) {
      toast.error('Téléchargement impossible');
    } finally {
      setTelechargement(false);
    }
  };

  // ── Repasse annuelle ──
  const lireStatut = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/rapports/repasse/statut?key=${KEY}`);
      setRepasse(res.data);
      return res.data;
    } catch (e) {
      return null;
    }
  }, []);

  useEffect(() => { lireStatut(); }, [lireStatut]);

  // tant que la repasse est en cours, on interroge le serveur toutes les 3 secondes
  useEffect(() => {
    if (repasse.etat === 'en_cours') {
      timer.current = setInterval(async () => {
        const s = await lireStatut();
        if (s && s.etat !== 'en_cours') {
          clearInterval(timer.current);
          if (s.etat === 'termine') { toast.success('Repasse terminée'); chargerRapport(); }
          if (s.etat === 'erreur')  { toast.error(s.message); }
        }
      }, 3000);
    }
    return () => clearInterval(timer.current);
  }, [repasse.etat, lireStatut, chargerRapport]);

  const lancerRepasse = async () => {
    try {
      setSelection([]);
      const res = await axios.post(`${API}/rapports/repasse?annee=${annee}&key=${KEY}`);
      setRepasse(res.data);
    } catch (e) {
      toast.error(e.response?.data?.detail || 'Impossible de lancer la repasse');
    }
  };

  const importerSelection = async () => {
    if (selection.length === 0) return;
    if (!window.confirm(`Importer ${selection.length} commande(s) dans le logiciel ?\nLes autres ne seront pas touchées.`)) return;
    try {
      setEnCours(true);
      const res = await axios.post(`${API}/rapports/repasse/importer?key=${KEY}`, { numeros: selection });
      setRepasse(prev => ({ ...prev, resultat: res.data.resultat }));
      setSelection([]);
      toast.success(`${res.data.importees} commande(s) importée(s)`);
      chargerRapport();
    } catch (e) {
      toast.error(e.response?.data?.detail || "Échec de l'import");
    } finally {
      setEnCours(false);
    }
  };

  const corrigerTotaux = async () => {
    if (!window.confirm('Renseigner le total des commandes qui n\'en ont pas, d\'après leur PDF ?')) return;
    try {
      setEnCours(true);
      const res = await axios.post(`${API}/rapports/repasse/corriger-totaux?key=${KEY}`);
      setRepasse(prev => ({ ...prev, resultat: res.data.resultat }));
      toast.success(`${res.data.corriges} total(aux) corrigé(s)`);
      chargerRapport();
    } catch (e) {
      toast.error(e.response?.data?.detail || 'Échec de la correction');
    } finally {
      setEnCours(false);
    }
  };

  const supprimer = async (reference, libelle, statut) => {
    const avert = statut === 'livre'
      ? '\n\n⚠️ Cette commande est déjà livrée : le stock a déjà été déduit et ne sera pas remis.' : '';
    if (!window.confirm(`Supprimer définitivement ${reference} (${libelle}) ?\nCette action est irréversible.${avert}`)) return;
    try {
      setEnCours(true);
      const res = await axios.delete(`${API}/rapports/commandes/${reference}?key=${KEY}`);
      if (res.data.resultat) setRepasse(prev => ({ ...prev, resultat: res.data.resultat }));
      toast.success(`${reference} supprimée`);
      chargerRapport();
    } catch (e) {
      toast.error(e.response?.data?.detail || 'Suppression impossible');
    } finally {
      setEnCours(false);
    }
  };

  const STATUTS = { recu: 'Reçue', production: 'En production', livraison: 'En livraison', livre: 'Livrée' };

  const basculer = (numero) =>
    setSelection(sel => sel.includes(numero) ? sel.filter(n => n !== numero) : [...sel, numero]);

  const r  = rapport?.resume;
  const rp = repasse.resultat;
  const evolution = (r && r.ca_annee_precedente)
    ? (() => { const e = Math.round(1000 * (r.ca - r.ca_annee_precedente) / r.ca_annee_precedente) / 10;
               return `${e >= 0 ? '+' : ''}${String(e).replace('.', ',')} %`; })()
    : null;
  const annees = [anneeCourante, anneeCourante - 1, anneeCourante - 2];

  return (
    <div className="rapports">
      <div className="rap-header">
        <div>
          <h2 className="rap-title">📑 Rapports</h2>
          <div className="rap-soustitre">Tableau de bord de performance · {annee}</div>
        </div>
        <div className="rap-actions">
          <select className="rap-select" value={annee} onChange={(e) => setAnnee(Number(e.target.value))}>
            {annees.map(a => <option key={a} value={a}>{a}</option>)}
          </select>
          <button className="rap-btn rap-btn-principal" onClick={() => telecharger('pdf')} disabled={!!telechargement}>
            {telechargement === 'pdf' ? 'Préparation…' : '📄 Télécharger en PDF'}
          </button>
          <button className="rap-btn" onClick={() => telecharger('excel')} disabled={!!telechargement}>
            {telechargement === 'excel' ? 'Préparation…' : '📊 Télécharger en Excel'}
          </button>
        </div>
      </div>

      {/* ───────── TABLEAU DE BORD ───────── */}
      {chargement && <div className="rap-chargement">Chargement du tableau de bord…</div>}

      {!chargement && rapport && (
        <>
          <div className="rap-kpis">
            {[
              { cls: 'brun',    lib: "Chiffre d'affaires", val: mur(r.ca), sub: evolution ? <span className={evolution.startsWith('+') ? 'rap-up' : 'rap-down'}>{evolution} vs {annee - 1}</span> : `${r.nb_clients} client(s)` },
              { cls: 'vert',    lib: 'Commandes', val: nb(r.nb_commandes), sub: `${r.nb_livrees} livrée(s)` },
              { cls: 'bleu',    lib: 'Panier moyen', val: mur(r.panier_moyen), sub: 'par commande avec montant' },
              { cls: 'orange',  lib: 'Unités vendues', val: nb(r.unites_vendues), sub: `${new Intl.NumberFormat('fr-FR').format(r.poids_total_kg)} kg au total` },
              { cls: 'caramel', lib: 'Taux de livraison', val: `${String(r.taux_livraison).replace('.', ',')} %`, sub: r.delai_moyen_jours != null ? `délai moyen ${String(r.delai_moyen_jours).replace('.', ',')} j` : 'délai : n/a' },
            ].map(k => (
              <div className={`rap-kpi rap-kpi-${k.cls}`} key={k.lib}>
                <div className="rap-kpi-lib">{k.lib}</div>
                <div className="rap-kpi-val">{k.val}</div>
                <div className="rap-kpi-sub">{k.sub}</div>
              </div>
            ))}
          </div>

          <div className="rap-grille rap-grille-3">
            <div className="rap-carte rap-large">
              <div className="rap-carte-tete"><h3>Chiffre d'affaires par mois</h3><span>Total {mur(r.ca)}</span></div>
              <GraphiqueMois mois={rapport.ca_par_mois} />
            </div>
            <div className="rap-carte">
              <div className="rap-carte-tete"><h3>Unités par grammage</h3></div>
              <Anneau donnees={rapport.grammages.map(g => ({ libelle: g.grammage ? `${g.grammage} g` : 'Non précisé', valeur: g.unites, part: g.part_unites }))} />
            </div>
          </div>

          <div className="rap-grille rap-grille-3">
            <div className="rap-carte rap-large">
              <div className="rap-carte-tete"><h3>🏆 Les 10 produits les plus vendus</h3><span>unités</span></div>
              <Classement lignes={rapport.produits.slice(0, 10).map(p => ({ libelle: p.produit, valeur: p.unites, detail: p.grammage ? `${p.grammage} g` : '' }))} />
              {rapport.produits.length > 10 && <p className="rap-note">Classement complet dans le PDF et le fichier Excel.</p>}
            </div>
            <div className="rap-colonne">
              <div className="rap-carte">
                <div className="rap-carte-tete"><h3>Catégories</h3></div>
                <Barres lignes={rapport.categories.map((c, i) => ({ libelle: c.categorie, part: c.part_unites, detail: `${nb(c.unites)} unités · ${String(c.poids_kg).replace('.', ',')} kg`, couleur: PALETTE[i % PALETTE.length] }))} />
              </div>
              <div className="rap-carte">
                <div className="rap-carte-tete"><h3>Clients</h3><span>part du CA</span></div>
                <Barres lignes={rapport.clients.slice(0, 5).map((c, i) => ({ libelle: c.client, part: c.part_ca, detail: `${mur(c.ca)} · ${c.commandes} commande(s)`, couleur: i === 0 ? PALETTE[0] : PALETTE[1] }))} />
              </div>
            </div>
          </div>

          <div className="rap-carte">
            <div className="rap-carte-tete"><h3>💡 Points clés</h3></div>
            <ul className="rap-points">
              {rapport.points_cles.map((p, i) => <li key={i}>{p}</li>)}
            </ul>
          </div>

          <details className="rap-carte rap-details">
            <summary>🧮 Chaque produit par grammage (unités)</summary>
            <div className="rap-tableau-scroll">
              <table className="rap-table">
                <thead><tr><th>Produit</th>{rapport.matrice.grammages.map(g => <th key={g} className="rap-num">{g ? `${g} g` : 'Non précisé'}</th>)}<th className="rap-num">Total</th></tr></thead>
                <tbody>
                  {rapport.matrice.lignes.map(l => (
                    <tr key={l.produit}><td>{l.produit}</td>
                      {rapport.matrice.grammages.map(g => <td key={g} className="rap-num">{l.valeurs[String(g)] ? nb(l.valeurs[String(g)]) : '–'}</td>)}
                      <td className="rap-num"><b>{nb(l.total)}</b></td></tr>
                  ))}
                  {rapport.matrice.lignes.length === 0 && <tr><td colSpan="3">Aucune donnée</td></tr>}
                </tbody>
              </table>
            </div>
          </details>
        </>
      )}

      {/* ───────── COMMANDES ENREGISTRÉES (avec suppression) ───────── */}
      {!chargement && rapport && (
        <details className="rap-carte rap-details">
          <summary>🗂️ Commandes enregistrées en {annee} ({rapport.commandes.length}) — vérifier / supprimer</summary>
          <p className="rap-note">Si une commande n'a rien à voir (essai, autre client…), supprime-la ici : elle sort du CA et des statistiques.</p>
          <div className="rap-tableau-scroll">
            <table className="rap-table">
              <thead><tr><th>Réf.</th><th>N° bon</th><th>Client</th><th>Date</th><th>Total</th><th>Statut</th><th></th></tr></thead>
              <tbody>
                {rapport.commandes.map(c => (
                  <tr key={c.reference} className={c.autre_client ? 'rap-ligne-autre' : ''}>
                    <td>{c.reference}</td>
                    <td>{c.numero || '—'}</td>
                    <td>{c.client}{c.autre_client && <span className="rap-badge">pas Saint Aubin ?</span>}</td>
                    <td>{c.date}</td>
                    <td>{c.montant ? mur(c.montant) : <i>sans total</i>}</td>
                    <td>{STATUTS[c.statut] || c.statut}</td>
                    <td><button className="rap-suppr" disabled={enCours} onClick={() => supprimer(c.reference, c.numero || c.client, c.statut)}>🗑️</button></td>
                  </tr>
                ))}
                {rapport.commandes.length === 0 && <tr><td colSpan="7">Aucune commande</td></tr>}
              </tbody>
            </table>
          </div>
        </details>
      )}

      {/* ───────── REPASSE ANNUELLE ───────── */}
      <div className="rap-carte rap-repasse">
        <h3>🔁 Repasse annuelle {annee}</h3>
        <p className="rap-note">
          À faire une fois par an, en fin d'année. Le logiciel relit <b>tous les mails de {annee}</b> avec un PDF,
          les compare aux commandes enregistrées, signale celles qui manquent et vérifie le CA.
          Le premier passage est en <b>lecture seule</b> : rien n'est modifié sans ton accord.
        </p>

        <button className="rap-btn rap-btn-principal" disabled={repasse.etat === 'en_cours'}
                onClick={lancerRepasse}>
          {repasse.etat === 'en_cours' ? '⏳ Repasse en cours…' : '🔍 Lancer la vérification'}
        </button>
        {repasse.etat === 'en_cours' && <span className="rap-statut"> {repasse.message}</span>}
        {repasse.etat === 'erreur' && <div className="rap-erreur">{repasse.message}</div>}

        {repasse.etat === 'termine' && rp && (
          <div className="rap-resultat">
            <p className="rap-note">Repasse {rp.annee} terminée le {rp.termine_le} — {rp.nb_mails} mail(s), {rp.nb_pdf} PDF analysé(s).</p>

            <div className="rap-kpis rap-kpis-petits">
              <div className="rap-kpi"><div className="rap-kpi-val">{rp.commandes_uniques_gmail}</div><div className="rap-kpi-lib">Commandes trouvées dans Gmail</div></div>
              <div className="rap-kpi"><div className="rap-kpi-val">{rp.deja_en_base}</div><div className="rap-kpi-lib">Déjà dans le logiciel</div></div>
              <div className={`rap-kpi ${rp.manquantes.length ? 'rap-alerte' : 'rap-ok'}`}><div className="rap-kpi-val">{rp.manquantes.length}</div><div className="rap-kpi-lib">Manquantes</div></div>
              <div className="rap-kpi"><div className="rap-kpi-val">{rp.autres_pdf.length}</div><div className="rap-kpi-lib">PDF ignorés</div></div>
            </div>

            <div className="rap-ca">
              <div>CA enregistré dans le logiciel : <b>{mur(rp.ca.base)}</b></div>
              <div>CA calculé d'après les PDF de Gmail : <b>{mur(rp.ca.gmail_pdf)}</b></div>
              {rp.ca.ecart === 0
                ? <div className="rap-ok-txt">✅ Les deux chiffres sont identiques.</div>
                : <div className="rap-note">Écart : {mur(Math.abs(rp.ca.ecart))} — normal si certaines commandes ne sont pas arrivées par mail ou si un PDF a été ignoré (voir ci-dessous).</div>}
            </div>

            {rp.importees.length > 0 && (
              <div className="rap-bloc rap-ok-bloc"><b>✅ {rp.importees.length} commande(s) importée(s) :</b>
                <ul>{rp.importees.map(c => <li key={c.reference}>{c.reference} — {c.numero} — {c.client} — {mur(c.montant_total)}</li>)}</ul></div>
            )}
            {rp.totaux_corriges.length > 0 && (
              <div className="rap-bloc rap-ok-bloc"><b>✅ {rp.totaux_corriges.length} total(aux) corrigé(s) :</b>
                <ul>{rp.totaux_corriges.map(c => <li key={c.reference}>{c.reference} — {c.numero} — {mur(c.montant_total)}</li>)}</ul></div>
            )}

            {rp.manquantes.length > 0 && (
              <div className="rap-bloc rap-alerte-bloc">
                <b>⚠️ {rp.manquantes.length} bon(s) de commande Saint Aubin reçu(s) par mail mais absent(s) du logiciel.</b>
                <p className="rap-note">Coche uniquement ceux que tu veux importer. Les autres ne seront pas touchés.</p>
                <div className="rap-selection-actions">
                  <button className="rap-lien" onClick={() => setSelection(rp.manquantes.filter(m => !m.suspect_test).map(m => m.numero))}>Tout cocher (sauf essais)</button>
                  <button className="rap-lien" onClick={() => setSelection([])}>Tout décocher</button>
                </div>
                <ul className="rap-liste-cases">
                  {rp.manquantes.map(m => (
                    <li key={m.numero}>
                      <label>
                        <input type="checkbox" checked={selection.includes(m.numero)} onChange={() => basculer(m.numero)} />
                        <span>
                          <b>{m.numero}</b> — {m.date} — {m.nb_produits} produits — {m.montant_total ? mur(m.montant_total) : 'sans total'}
                          <span className="rap-note"> · {m.fichier}</span>
                          {m.suspect_test && <span className="rap-badge">échantillon / essai ?</span>}
                        </span>
                      </label>
                    </li>
                  ))}
                </ul>
                <button className="rap-btn rap-btn-principal" disabled={selection.length === 0 || enCours} onClick={importerSelection}>
                  ➕ Importer la sélection ({selection.length})
                </button>
              </div>
            )}
            {rp.totaux_a_corriger.length > 0 && (
              <div className="rap-bloc rap-alerte-bloc">
                <b>⚠️ {rp.totaux_a_corriger.length} commande(s) sans total dans le logiciel (le PDF contient le total) :</b>
                <ul className="rap-liste-suppr">{rp.totaux_a_corriger.map(c => <li key={c.reference}><span>{c.reference} — {c.numero} — {mur(c.montant_total)}</span> <button className="rap-suppr" disabled={enCours} onClick={() => supprimer(c.reference, c.numero)}>🗑️ Supprimer cette commande</button></li>)}</ul>
                <button className="rap-btn" disabled={enCours} onClick={corrigerTotaux}>
                  🛠️ Corriger ces totaux</button>
              </div>
            )}
            {rp.ecarts_montant.length > 0 && (
              <div className="rap-bloc rap-alerte-bloc"><b>⚠️ Montants différents entre le logiciel et le PDF (à vérifier à la main) :</b>
                <ul>{rp.ecarts_montant.map(e => <li key={e.reference}>{e.reference} — {e.numero} — logiciel : {mur(e.montant_base)} / PDF : {mur(e.montant_pdf)}</li>)}</ul></div>
            )}
            {rp.autres_pdf.length > 0 && (
              <div className="rap-bloc"><b>ℹ️ {rp.autres_pdf.length} PDF ignoré(s)</b> (pas un bon de commande Saint Aubin lisible : autre client, autre document, scan ou photo) :
                <ul>{rp.autres_pdf.map((p, i) => <li key={i}>{p.date} — {p.fichier} — {p.expediteur}</li>)}</ul>
                <p className="rap-note">S'il s'agit d'un bon Saint Aubin scanné, demande un PDF numérique : son montant n'est pas dans le CA.</p></div>
            )}
            {rp.en_base_hors_gmail.length > 0 && (
              <div className="rap-bloc"><b>ℹ️ {rp.en_base_hors_gmail.length} commande(s) du logiciel sans mail correspondant dans Gmail</b> (créées à la main, tests, ou supprimées de Gmail) :
                <ul className="rap-liste-suppr">{rp.en_base_hors_gmail.map(c => <li key={c.reference}><span>{c.reference} — {c.numero || 'sans n°'} — {c.client}</span> <button className="rap-suppr" disabled={enCours} onClick={() => supprimer(c.reference, c.numero || c.client)}>🗑️ Supprimer</button></li>)}</ul></div>
            )}
            {rp.doublons.length > 0 && (
              <div className="rap-bloc"><b>ℹ️ {rp.doublons.length} mail(s) en double</b> (même bon de commande reçu plusieurs fois, compté une seule fois).</div>
            )}
            {rp.manquantes.length === 0 && rp.totaux_a_corriger.length === 0 && rp.ecarts_montant.length === 0 && (
              <div className="rap-bloc rap-ok-bloc"><b>✅ Tout est en ordre : aucune commande manquante, aucun total manquant.</b></div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}