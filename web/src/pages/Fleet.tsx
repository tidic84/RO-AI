// Machines & comptes : le serveur et les PC reliés par roai-node, et les comptes Claude connectés sur chacun.
// Aucun identifiant n'est saisi ici : chaque compte se connecte avec le client officiel, sur sa machine.
import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api/client';
import type { FleetAccount, FleetNode } from '../api/types';
import { Banner, Button, Empty, Led, LoadError, Panel, Skeleton, Tag } from '../components/ui/primitives';
import { CopyButton } from '../components/ui/domain';
import { ConfirmDialog, Modal } from '../components/ui/Modal';
import { Field, Switch } from '../components/ui/forms';
import { Countdown, Rel } from '../components/ui/Time';
import { IconPlus, IconRefresh, IconTrash } from '../components/ui/icons';
import { useResource } from '../hooks/useResource';
import { useDocumentTitle } from '../hooks/useNow';
import { useEventListener } from '../store/LiveProvider';
import { useToast } from '../store/toast';
import { AUTH_STATE_LABEL, windowLabel } from '../lib/labels';
import './Fleet.css';

const PLATFORM: Record<string, string> = { win32: 'Windows', linux: 'Linux', darwin: 'macOS' };

function nodeCommands(token: string) {
  const server = window.location.origin;
  return {
    setup: `python roai_node.py setup --server ${server} --token ${token} --root C:\\Users\\VOUS\\dev`,
    run: 'python roai_node.py run',
  };
}

function TokenBox({ token, onClose }: { token: string; onClose: () => void }) {
  const c = nodeCommands(token);
  return (
    <Modal title="Clé de la machine" onClose={onClose} wide footer={<Button variant="primary" onClick={onClose}>J’ai copié la clé</Button>}>
      <div className="fleet-howto">
        <Banner tone="warn" title="Affichée une seule fois">Conservez-la : elle permet à cette machine de recevoir des exécutions. En cas de perte, générez-en une nouvelle (l’ancienne sera refusée).</Banner>
        <div className="code"><pre className="code__text">{token}</pre><CopyButton text={token} /></div>
        <ol className="howto__steps">
          <li>Copiez <code>node/roai_node.py</code> (dépôt RO·AI) sur le PC. Python 3.9+ et Claude Code (installateur natif) suffisent.</li>
          <li>Enregistrez le serveur, la clé et les dossiers où Claude pourra travailler (<code>--root</code>, répétable) :</li>
        </ol>
        <div className="code"><span className="code__prompt" aria-hidden="true">&gt;</span><pre className="code__text">{c.setup}</pre><CopyButton text={c.setup} /></div>
        <p className="faint">Certificat interne (Caddy <code>tls internal</code>) : ajoutez <code>--ca chemin\vers\root.crt</code>. Le PC doit joindre le serveur (LAN ou VPN).</p>
        <ol className="howto__steps" start={3}>
          <li>Connectez le ou les comptes Claude de ce PC : <code>python roai_node.py login</code> (compte habituel) ou <code>python roai_node.py login &lt;compte&gt;</code>.</li>
          <li>Lancez la boucle (à mettre au démarrage de la session) :</li>
        </ol>
        <div className="code"><span className="code__prompt" aria-hidden="true">&gt;</span><pre className="code__text">{c.run}</pre><CopyButton text={c.run} /></div>
      </div>
    </Modal>
  );
}

function AccountForm({ nodes, initial, onClose, onSaved }: { nodes: FleetNode[]; initial?: FleetAccount; onClose: () => void; onSaved: () => void }) {
  const toast = useToast();
  const [nodeId, setNodeId] = useState(initial?.node_id ?? nodes[0]?.id ?? '');
  const [slug, setSlug] = useState(initial?.slug ?? '');
  const [label, setLabel] = useState(initial?.label ?? '');
  const [priority, setPriority] = useState(initial?.priority ?? 100);
  const [par, setPar] = useState(initial?.max_parallel ?? 2);
  const [enabled, setEnabled] = useState(initial?.enabled ?? true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const slugOk = /^[a-z0-9][a-z0-9-]{0,30}$/.test(slug);
  const save = async () => {
    setBusy(true); setErr(null);
    try {
      if (initial) await api.updateAccount(initial.id, { label, priority, max_parallel: par, enabled });
      else await api.createAccount({ node_id: nodeId, slug, label, priority, max_parallel: par, enabled });
      toast.push('ok', initial ? 'Compte mis à jour.' : 'Compte ajouté : connectez-le avec la commande indiquée.');
      onSaved(); onClose();
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); } finally { setBusy(false); }
  };
  return (
    <Modal title={initial ? `Compte « ${initial.label} »` : 'Ajouter un compte Claude'} onClose={onClose} busy={busy} footer={<>
      <Button onClick={onClose} disabled={busy}>Annuler</Button>
      <Button variant="primary" onClick={() => void save()} busy={busy} disabled={!label.trim() || (!initial && !slugOk)}>{initial ? 'Enregistrer' : 'Ajouter'}</Button>
    </>}>
      <div className="fleet-form">
        {err && <Banner tone="err">{err}</Banner>}
        {!initial && (
          <Field label="Machine" hint="Le compte se connecte sur cette machine ; il n’exécute que sur elle.">
            <select className="select" value={nodeId} onChange={(e) => setNodeId(e.target.value)}>{nodes.map((n) => <option key={n.id} value={n.id}>{n.name}</option>)}</select>
          </Field>
        )}
        {!initial && (
          <Field label="Identifiant" required hint="Minuscules, chiffres et tirets. Dossier de configuration propre à ce compte (CLAUDE_CONFIG_DIR)." error={slug && !slugOk ? 'identifiant invalide' : undefined}>
            <input className="input input--mono" value={slug} onChange={(e) => setSlug(e.target.value.toLowerCase())} placeholder="perso2" />
          </Field>
        )}
        <Field label="Nom affiché" required><input className="input" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="Claude Max — perso" /></Field>
        <div className="fleet-form__row">
          <Field label="Priorité" hint="Plus petit = choisi en premier."><input className="input input--mono" type="number" min={0} max={1000} value={priority} onChange={(e) => setPriority(Number(e.target.value))} /></Field>
          <Field label="Exécutions simultanées"><input className="input input--mono" type="number" min={1} max={8} value={par} onChange={(e) => setPar(Number(e.target.value))} /></Field>
        </div>
        <Switch checked={enabled} onChange={setEnabled}>Compte utilisable</Switch>
      </div>
    </Modal>
  );
}

function AccountRow({ a, onEdit, onChanged }: { a: FleetAccount; onEdit: () => void; onChanged: () => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const [del, setDel] = useState(false);
  const act = async (k: string, fn: () => Promise<unknown>, ok: string) => {
    setBusy(k);
    try { await fn(); toast.push('ok', ok); onChanged(); } catch (e) { toast.push('err', e instanceof Error ? e.message : String(e)); } finally { setBusy(null); }
  };
  const tone = !a.enabled ? 'neutral' : a.auth_state === 'logged_out' ? 'err' : a.limited ? 'warn' : a.auth_state === 'logged_in' ? 'ok' : 'info';
  return (
    <tr className={a.enabled ? undefined : 'is-off'}>
      <td>
        <div className="acc__name">{a.label}</div>
        <div className="mono faint acc__slug">{a.slug}{a.plan ? ` · ${a.plan}` : ''}</div>
      </td>
      <td>
        <Tag tone={tone}>{!a.enabled ? 'Désactivé' : a.limited ? 'Limite atteinte' : AUTH_STATE_LABEL[a.auth_state]}</Tag>
        {a.limited && a.limited_until && <div className="faint acc__sub">{a.limit_window ? `${windowLabel(a.limit_window)} · ` : ''}reprise dans <Countdown iso={a.limited_until} /></div>}
        {a.checked_at && <div className="faint acc__sub">vérifié <Rel iso={a.checked_at} /></div>}
      </td>
      <td className="col-num">{a.priority}</td>
      <td className="col-num">{a.running} / {a.max_parallel}</td>
      <td className="faint">{a.last_used_at ? <Rel iso={a.last_used_at} /> : '—'}</td>
      <td>
        <div className="code code--sm"><pre className="code__text">{a.login_command}</pre><CopyButton text={a.login_command} label="" /></div>
      </td>
      <td className="col-act acc__actions">
        <Button size="sm" onClick={() => void act('r', () => api.refreshAccount(a.id), 'Vérification demandée.')} busy={busy === 'r'} title="Revérifier la connexion"><IconRefresh /></Button>
        {a.limited && <Button size="sm" onClick={() => void act('l', () => api.clearAccountLimit(a.id), 'Limite levée : le compte est de nouveau proposé.')} busy={busy === 'l'}>Lever la limite</Button>}
        <Button size="sm" onClick={onEdit}>Modifier</Button>
        {a.id !== 'acc_default' && <Button size="sm" variant="ghost" onClick={() => setDel(true)} aria-label="Supprimer"><IconTrash /></Button>}
        {del && <ConfirmDialog title="Supprimer ce compte ?" confirmLabel="Supprimer" danger busy={busy === 'd'} onCancel={() => setDel(false)}
          onConfirm={() => void act('d', () => api.deleteAccount(a.id), 'Compte retiré de RO·AI.').then(() => setDel(false))}>
          RO·AI ne l’utilisera plus. La connexion Claude reste sur la machine (dossier du compte) : supprimez-la là-bas si besoin.
        </ConfirmDialog>}
      </td>
    </tr>
  );
}

function NodeCard({ n, accounts, onChanged, onToken, onEditAccount }: { n: FleetNode; accounts: FleetAccount[]; onChanged: () => void; onToken: (t: string) => void; onEditAccount: (a: FleetAccount) => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const [del, setDel] = useState(false);
  const [fullAsk, setFullAsk] = useState(false);
  const setFull = async (v: boolean) => {
    setBusy('f');
    try { await api.updateNode(n.id, n.name, n.enabled, v); toast.push(v ? 'info' : 'ok', v ? `Accès complet activé sur « ${n.name} ».` : `Accès complet désactivé sur « ${n.name} ».`); onChanged(); }
    catch (e) { toast.push('err', e instanceof Error ? e.message : String(e)); } finally { setBusy(null); setFullAsk(false); }
  };
  const byId = useMemo(() => new Map(accounts.map((a) => [a.id, a])), [accounts]);
  const rotate = async () => {
    setBusy('t');
    try { onToken((await api.rotateNodeToken(n.id)).token); } catch (e) { toast.push('err', e instanceof Error ? e.message : String(e)); } finally { setBusy(null); }
  };
  const remove = async () => {
    setBusy('d');
    try { await api.deleteNode(n.id); toast.push('ok', `Machine « ${n.name} » supprimée.`); onChanged(); } catch (e) { toast.push('err', e instanceof Error ? e.message : String(e)); } finally { setBusy(null); setDel(false); }
  };
  const ready = accounts.filter((a) => a.enabled && !a.limited && a.auth_state !== 'logged_out').length;
  return (
    <Panel id={`node-${n.id}`} title={<span className="node__title"><Led tone={n.online ? (n.running.length ? 'amber' : 'ok') : 'off'} busy={n.running.length > 0} label={n.online ? 'En ligne' : 'Hors ligne'} /> {n.name}</span>}
      meta={<>
        <Tag tone={n.kind === 'local' ? 'info' : 'neutral'}>{n.kind === 'local' ? 'Serveur RO·AI' : 'PC relié'}</Tag>
        {n.kind === 'remote' && <Button size="sm" onClick={() => void rotate()} busy={busy === 't'}>Nouvelle clé</Button>}
        {n.kind === 'remote' && <Button size="sm" variant="ghost" onClick={() => setDel(true)} aria-label="Supprimer la machine"><IconTrash /></Button>}
      </>}>
      <dl className="kv node__kv">
        <dt>État</dt><dd>{n.online ? <>En ligne{n.kind === 'remote' && n.last_seen ? <span className="faint"> · vu <Rel iso={n.last_seen} /></span> : null}</> : <span className="warn-text">Hors ligne{n.last_seen ? <> · vu <Rel iso={n.last_seen} /></> : ' · jamais connecté'}</span>}</dd>
        {n.kind === 'remote' && <><dt>Système</dt><dd>{n.hostname ?? '—'} · {PLATFORM[n.platform ?? ''] ?? n.platform ?? '?'}{n.claude_version ? ` · Claude Code ${n.claude_version}` : ''}{n.client_version ? <span className="faint"> · roai-node {n.client_version}</span> : null}</dd></>}
        <dt>Accès</dt>
        <dd>
          <Switch danger checked={n.full_access} disabled={busy === 'f'} onChange={(v) => { if (v) setFullAsk(true); else void setFull(false); }}>
            {n.full_access ? <span className="warn-text">Accès complet : mode libre, sans sandbox ni approbation</span> : 'Réglages de chaque agent (outils, sandbox, approbations)'}
          </Switch>
          {n.full_access && n.kind === 'remote' && n.online && n.info.full_access_ok === false && <div className="err-text" style={{ fontSize: 12 }}>Ce PC n’a pas accepté l’accès complet : <code>python roai_node.py setup --full-access</code></div>}
        </dd>
        {n.kind === 'remote' && !n.full_access && <><dt>Isolation</dt><dd>{n.sandbox ? 'Sandbox Claude Code' : <span className="warn-text">Sans sandbox : seuls les outils autorisés de l’agent protègent ce PC</span>}</dd></>}
        {n.kind === 'remote' && n.info.roots && <><dt>Dossiers autorisés</dt><dd className="mono">{n.info.roots.length ? n.info.roots.join(' · ') : <span className="warn-text">aucun</span>}</dd></>}
        <dt>Activité</dt>
        <dd>
          {n.running.length === 0 ? <span className="faint">Aucune exécution en cours</span> : (
            <ul className="node__runs">
              {n.running.map((r) => (
                <li key={r.id}><Link to={`/runs/${r.id}`}>{r.agent_name ?? r.agent_id}</Link> <span className="faint">· {r.account_id ? byId.get(r.account_id)?.label ?? r.account_id : 'compte par défaut'} · depuis <Rel iso={r.started_at} /></span></li>
              ))}
            </ul>
          )}
          {n.queued > 0 && <div className="faint">{n.queued} en file</div>}
        </dd>
        <dt>Comptes prêts</dt><dd>{ready} / {accounts.length}</dd>
      </dl>
      {accounts.length > 0 ? (
        <div className="tbl-scroll">
          <table className="tbl acc__table">
            <thead><tr><th>Compte</th><th>État</th><th>Priorité</th><th>En cours</th><th>Dernier usage</th><th>Connexion (sur la machine)</th><th /></tr></thead>
            <tbody>{accounts.map((a) => <AccountRow key={a.id} a={a} onEdit={() => onEditAccount(a)} onChanged={onChanged} />)}</tbody>
          </table>
        </div>
      ) : <Empty title="Aucun compte" glyph={false}>Ajoutez un compte Claude pour que cette machine puisse travailler.</Empty>}
      {fullAsk && <ConfirmDialog title={`Accès complet sur « ${n.name} » ?`} confirmLabel="Activer l’accès complet" danger busy={busy === 'f'} onCancel={() => setFullAsk(false)} onConfirm={() => void setFull(true)}>
        Toutes les exécutions sur cette machine partiront en mode libre (<code>--dangerously-skip-permissions</code>) : aucune sandbox, aucune liste d’outils, aucune approbation, quel que soit l’agent.
        Claude pourra lire, modifier, supprimer et exécuter tout ce que l’utilisateur de la machine peut faire.{n.kind === 'local' ? ' Sur le serveur, les restrictions systemd (fichiers de RO·AI masqués, NoNewPrivileges) sont levées ; seuls les plafonds mémoire et durée restent.' : ' Le PC doit aussi l’accepter : python roai_node.py setup --full-access.'}
      </ConfirmDialog>}
      {del && <ConfirmDialog title={`Supprimer « ${n.name} » ?`} confirmLabel="Supprimer" danger busy={busy === 'd'} onCancel={() => setDel(false)} onConfirm={() => void remove()}>
        Sa clé est révoquée, ses comptes et projets sont retirés de RO·AI. Rien n’est effacé sur le PC.
      </ConfirmDialog>}
    </Panel>
  );
}

export default function FleetPage() {
  useDocumentTitle('Machines & comptes');
  const toast = useToast();
  const res = useResource(() => api.fleet(), []);
  const [token, setToken] = useState<string | null>(null);
  const [newNode, setNewNode] = useState<string | null>(null);
  const [nodeBusy, setNodeBusy] = useState(false);
  const [accForm, setAccForm] = useState<{ initial?: FleetAccount } | null>(null);
  useEventListener((e) => { if (e.type.startsWith('fleet.') || e.type === 'run.started' || e.type === 'run.succeeded' || e.type === 'run.failed' || e.type === 'run.cancelled') res.reload(); });
  useEffect(() => { const t = setInterval(res.reload, 15000); return () => clearInterval(t); }, [res.reload]);

  const addNode = async () => {
    if (!newNode?.trim()) return;
    setNodeBusy(true);
    try { const r = await api.createNode(newNode.trim()); setNewNode(null); setToken(r.token); res.reload(); } catch (e) { toast.push('err', e instanceof Error ? e.message : String(e)); } finally { setNodeBusy(false); }
  };
  const f = res.data;
  const limited = f?.accounts.filter((a) => a.enabled && a.limited) ?? [];
  return (
    <div className="page">
      <div className="page__head">
        <div className="page__titles">
          <div className="micro page__crumb">Système</div>
          <h1 className="page__title">Machines & comptes</h1>
          <p className="page__sub">Où tourne Claude, avec quel compte. Quand un compte atteint sa limite, RO·AI passe la main au compte suivant de la même machine (par priorité) et reprend la session.</p>
        </div>
        <div className="page__actions">
          <Button onClick={() => setAccForm({})} disabled={!f}><IconPlus />Compte Claude</Button>
          <Button variant="primary" onClick={() => setNewNode('')}><IconPlus />Relier un PC</Button>
        </div>
      </div>
      {limited.length > 0 && <div style={{ marginBottom: 16 }}><Banner tone="warn" title="Compte(s) en limite">{limited.map((a) => `${a.label} (${a.node_name})`).join(', ')} : écarté(s) jusqu’à la réinitialisation, les autres comptes prennent le relais.</Banner></div>}
      {res.error && !f ? <LoadError message={res.error} onRetry={res.reload} /> : !f ? <Panel><Skeleton rows={6} /></Panel> : (
        <div className="fleet">
          {f.nodes.map((n) => <NodeCard key={n.id} n={n} accounts={f.accounts.filter((a) => a.node_id === n.id)} onChanged={res.reload} onToken={setToken} onEditAccount={(a) => setAccForm({ initial: a })} />)}
        </div>
      )}
      {newNode !== null && (
        <Modal title="Relier un PC" onClose={() => setNewNode(null)} busy={nodeBusy} footer={<>
          <Button onClick={() => setNewNode(null)} disabled={nodeBusy}>Annuler</Button>
          <Button variant="primary" onClick={() => void addNode()} busy={nodeBusy} disabled={!newNode.trim()}>Créer la clé</Button>
        </>}>
          <Field label="Nom de la machine" required hint="Ex. « PC fixe », « Portable ». Un compte « default » (le Claude Code déjà connecté sur ce PC) est créé d’office.">
            <input className="input" value={newNode} onChange={(e) => setNewNode(e.target.value)} data-autofocus onKeyDown={(e) => { if (e.key === 'Enter') void addNode(); }} />
          </Field>
        </Modal>
      )}
      {token && <TokenBox token={token} onClose={() => setToken(null)} />}
      {accForm && f && <AccountForm nodes={f.nodes} initial={accForm.initial} onClose={() => setAccForm(null)} onSaved={res.reload} />}
    </div>
  );
}
