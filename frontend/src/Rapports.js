import React, { useState, useEffect, useCallback, useRef } from 'react';
import axios from 'axios';
import toast from 'react-hot-toast';
import './Rapports.css';

const API = process.env.REACT_APP_API_URL || 'http://localhost:8000';
const KEY = process.env.REACT_APP_API_SECRET_KEY || '';

const mur = (n) => new Intl.NumberFormat('fr-FR').format(Math.round(n || 0)) + ' MUR';
const nb  = (n) => new Intl.NumberFormat('fr-FR').format(n || 0);

export default function Rapports() {
  const anneeCourante = new Date().getFullYear();
  const [annee, setAnnee]           = useState(anneeCourante);
  const [rapport, setRapport]       = useState(null);
  const [chargement, setChargement] = useState(true);
  const [telechargement, setTelechargement] = useState(false);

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

  const telechargerExcel = async () => {
    try {
      setTelechargement(true);
      const res = await axios.get(`${API}/rapports/performance/excel?annee=${annee}&key=${KEY}`,
        { responseType: 'blob' });
      const url = window.URL.createObjectURL(new Blob([res.data]));
      const a = document.createElement('a');
      a.href = url;
      a.download = `Rapport_performance_${annee}.xlsx`;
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
  const maxMois = rapport ? Math.max(...rapport.ca_par_mois.map(m => m.ca), 1) : 1;
  const maxProd = rapport?.produits?.length ? rapport.produits[0].unites : 1;
  const annees = [anneeCourante, anneeCourante - 1, anneeCourante - 2];

  return (
    <div className="rapports">
      <div className="rap-header">
        <h2 className="rap-title">📑 Rapports</h2>
        <div className="rap-actions">
          <select className="rap-select" value={annee} onChange={(e) => setAnnee(Number(e.target.value))}>
            {annees.map(a => <option key={a} value={a}>{a}</option>)}
          </select>
          <button className="rap-btn rap-btn-principal" onClick={telechargerExcel} disabled={telechargement}>
            {telechargement ? 'Préparation…' : '⬇️ Télécharger le rapport (Excel)'}
          </button>
        </div>
      </div>

      {/* ───────── RAPPORT DE PERFORMANCE ───────── */}
      {chargement && <div className="rap-chargement">Chargement du rapport…</div>}

      {!chargement && rapport && (
        <>
          <div className="rap-kpis">
            <div className="rap-kpi"><div className="rap-kpi-val">{mur(r.ca)}</div><div className="rap-kpi-lib">Chiffre d'affaires {annee}</div>
              {r.ca_annee_precedente > 0 && <div className="rap-kpi-sub">{annee - 1} : {mur(r.ca_annee_precedente)}</div>}</div>
            <div className="rap-kpi"><div className="rap-kpi-val">{nb(r.nb_commandes)}</div><div className="rap-kpi-lib">Commandes</div>
              <div className="rap-kpi-sub">{r.nb_livrees} livrées ({r.taux_livraison} %)</div></div>
            <div className="rap-kpi"><div className="rap-kpi-val">{mur(r.panier_moyen)}</div><div className="rap-kpi-lib">Panier moyen</div>
              <div className="rap-kpi-sub">{r.nb_clients} client(s)</div></div>
            <div className="rap-kpi"><div className="rap-kpi-val">{nb(r.unites_vendues)}</div><div className="rap-kpi-lib">Unités vendues</div>
              <div className="rap-kpi-sub">{nb(r.poids_total_kg)} kg au total</div></div>
          </div>

          <div className="rap-carte">
            <h3>💡 Points clés</h3>
            <ul className="rap-points">
              {rapport.points_cles.map((p, i) => <li key={i}>{p}</li>)}
            </ul>
          </div>

          <div className="rap-grille">
            <div className="rap-carte">
              <h3>CA par mois</h3>
              <div className="rap-mois">
                {rapport.ca_par_mois.map(m => (
                  <div className="rap-mois-col" key={m.mois} title={`${m.nom} : ${mur(m.ca)} (${m.commandes} commande(s))`}>
                    <div className="rap-mois-barre" style={{ height: `${(m.ca / maxMois) * 100}%` }} />
                    <div className="rap-mois-nom">{m.nom.slice(0, 3)}</div>
                  </div>
                ))}
              </div>
            </div>

            <div className="rap-carte">
              <h3>Unités vendues par grammage</h3>
              <table className="rap-table">
                <thead><tr><th>Grammage</th><th>Unités</th><th>Part</th><th>Poids</th></tr></thead>
                <tbody>
                  {rapport.grammages.map(g => (
                    <tr key={g.grammage}>
                      <td>{g.grammage ? `${g.grammage} g` : 'Non précisé'}</td>
                      <td><b>{nb(g.unites)}</b></td>
                      <td>{g.part_unites} %</td>
                      <td>{nb(g.poids_kg)} kg</td>
                    </tr>
                  ))}
                  {rapport.grammages.length === 0 && <tr><td colSpan="4">Aucune donnée</td></tr>}
                </tbody>
              </table>
            </div>
          </div>

          <div className="rap-grille">
            <div className="rap-carte">
              <h3>🏆 Produits les plus vendus</h3>
              <table className="rap-table">
                <thead><tr><th>#</th><th>Produit</th><th>Unités</th></tr></thead>
                <tbody>
                  {rapport.produits.slice(0, 10).map((p, i) => (
                    <tr key={p.produit}>
                      <td>{i + 1}</td>
                      <td>{p.produit}
                        <div className="rap-barre"><div style={{ width: `${(p.unites / maxProd) * 100}%` }} /></div>
                      </td>
                      <td><b>{nb(p.unites)}</b></td>
                    </tr>
                  ))}
                  {rapport.produits.length === 0 && <tr><td colSpan="3">Aucune donnée</td></tr>}
                </tbody>
              </table>
              {rapport.produits.length > 10 && <p className="rap-note">Liste complète dans le fichier Excel.</p>}
            </div>

            <div className="rap-carte">
              <h3>Clients</h3>
              <table className="rap-table">
                <thead><tr><th>Client</th><th>CA</th><th>Part</th></tr></thead>
                <tbody>
                  {rapport.clients.slice(0, 8).map(c => (
                    <tr key={c.client}><td>{c.client}<div className="rap-note">{c.commandes} commande(s)</div></td>
                      <td>{mur(c.ca)}</td><td>{c.part_ca} %</td></tr>
                  ))}
                  {rapport.clients.length === 0 && <tr><td colSpan="3">Aucune donnée</td></tr>}
                </tbody>
              </table>
            </div>
          </div>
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