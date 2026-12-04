// Pièces & projets : chaque pièce regroupe des projets ; un projet = un dossier sur une machine (serveur ou PC relié).
// Depuis un projet, on ouvre une conversation avec Claude, sur sa machine, avec un compte choisi ou automatique.
import { useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { api } from '../api/client';
import type { Fleet, Project, ProjectInput, Room, RoomColor, Run } from '../api/types';
import { Banner, Button, Empty, Led, LoadError, Panel, Skeleton, Tag } from '../components/ui/primitives';
import { ConfirmDialog, Modal } from '../components/ui/Modal';
import { Field } from '../components/ui/forms';
import { Rel } from '../components/ui/Time';
import { IconEdit, IconPlay, IconPlus, IconTrash } from '../components/ui/icons';
import { useResource } from '../hooks/useResource';
import { useDocumentTitle } from '../hooks/useNow';
import { useEventListener, useLive } from '../store/LiveProvider';
import { useToast } from '../store/toast';
import { RUN_STATUS_LABEL, TRIGGER_LABEL } from '../lib/labels';
import './Rooms.css';

const COLORS: { value: RoomColor; label: string }[] = [
  { value: 'blue', label: 'Bleu' }, { value: 'green', label: 'Vert' }, { value: 'amber', label: 'Ambre' },
  { value: 'red', label: 'Rouge' }, { value: 'violet', label: 'Violet' }, { value: 'slate', label: 'Ardoise' },
];

function RoomForm({ initial, onClose, onSaved }: { initial?: Room; onClose: () => void; onSaved: () => void }) {
  const toast = useToast();
  const [name, setName] = useState(initial?.name ?? '');
  const [color, setColor] = useState<RoomColor>(initial?.color ?? 'blue');
  const [busy, setBusy] = useState(false);
  const save = async () => {
    setBusy(true);
    try {
      if (initial) await api.updateRoom(initial.id, name.trim(), color, initial.position);
      else await api.createRoom(name.trim(), color);
      onSaved(); onClose();
    } catch (e) { toast.push('err', e instanceof Error ? e.message : String(e)); } finally { setBusy(false); }
  };
  return (
    <Modal title={initial ? 'Modifier la pièce' : 'Nouvelle pièce'} onClose={onClose} busy={busy} footer={<>
      <Button onClick={onClose} disabled={busy}>Annuler</Button>
      <Button variant="primary" onClick={() => void save()} busy={busy} disabled={!name.trim()}>{initial ? 'Enregistrer' : 'Créer'}</Button>
    </>}>
      <div className="rooms-form">
        <Field label="Nom" required hint="Ex. « Perso », « Client X », « Lab »."><input className="input" value={name} onChange={(e) => setName(e.target.value)} data-autofocus /></Field>
        <Field label="Couleur">
          <select className="select" value={color} onChange={(e) => setColor(e.target.value as RoomColor)}>{COLORS.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}</select>
        </Field>
      </div>
    </Modal>
  );
}

function ProjectForm({ rooms, fleet, roomId, initial, onClose, onSaved }: { rooms: Room[]; fleet: Fleet; roomId: string; initial?: Project; onClose: () => void; onSaved: () => void }) {
  const toast = useToast();
  const agents = useLive((s) => s.agents) ?? [];
  const [f, setF] = useState<ProjectInput>(initial
    ? { room_id: initial.room_id, name: initial.name, description: initial.description, node_id: initial.node_id, path: initial.path, agent_id: initial.agent_id, account_id: initial.account_id }
    : { room_id: roomId, name: '', description: '', node_id: fleet.nodes[0]?.id ?? 'node_local', path: '', agent_id: null, account_id: null });
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const set = (p: Partial<ProjectInput>) => setF((x) => ({ ...x, ...p }));
  const node = fleet.nodes.find((n) => n.id === f.node_id);
  const remote = node?.kind === 'remote';
  const accounts = fleet.accounts.filter((a) => a.node_id === f.node_id);
  const usable = agents.filter((a) => a.enabled && (!remote || a.provider === 'claude'));
  const save = async () => {
    setBusy(true); setErr(null);
    try {
      if (initial) await api.updateProject(initial.id, f); else await api.createProject(f);
      toast.push('ok', initial ? 'Projet mis à jour.' : 'Projet créé.');
      onSaved(); onClose();
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); } finally { setBusy(false); }
  };
  return (
    <Modal title={initial ? `Projet « ${initial.name} »` : 'Nouveau projet'} onClose={onClose} busy={busy} wide footer={<>
      <Button onClick={onClose} disabled={busy}>Annuler</Button>
      <Button variant="primary" onClick={() => void save()} busy={busy} disabled={!f.name.trim() || !f.path.trim()}>{initial ? 'Enregistrer' : 'Créer'}</Button>
    </>}>
      <div className="rooms-form">
        {err && <Banner tone="err">{err}</Banner>}
        <div className="rooms-form__row">
          <Field label="Nom" required><input className="input" value={f.name} onChange={(e) => set({ name: e.target.value })} data-autofocus /></Field>
          <Field label="Pièce">
            <select className="select" value={f.room_id} onChange={(e) => set({ room_id: e.target.value })}>{rooms.map((r) => <option key={r.id} value={r.id}>{r.name}</option>)}</select>
          </Field>
        </div>
        <Field label="Description"><input className="input" value={f.description ?? ''} onChange={(e) => set({ description: e.target.value })} /></Field>
        <div className="rooms-form__row">
          <Field label="Machine" hint="Claude travaillera sur cette machine, dans le dossier ci-dessous.">
            <select className="select" value={f.node_id} onChange={(e) => set({ node_id: e.target.value, account_id: null })}>
              {fleet.nodes.map((n) => <option key={n.id} value={n.id}>{n.name}{n.online ? '' : ' (hors ligne)'}</option>)}
            </select>
          </Field>
          <Field label="Dossier du projet" required hint={remote ? 'Chemin sur le PC ; il doit être sous un dossier autorisé (« --root ») de roai-node.' : 'Chemin absolu sur le serveur ; il doit exister.'}>
            <input className="input input--mono" value={f.path} onChange={(e) => set({ path: e.target.value })} placeholder={remote ? 'C:\\Users\\moi\\dev\\site' : '/srv/ai/workspace/site'} />
          </Field>
        </div>
        <div className="rooms-form__row">
          <Field label="Agent par défaut" hint="Sans choix : « Assistant projets » (lecture et édition de fichiers, pas de shell), créé au premier usage.">
            <select className="select" value={f.agent_id ?? ''} onChange={(e) => set({ agent_id: e.target.value || null })}>
              <option value="">Assistant projets (automatique)</option>
              {usable.map((a) => <option key={a.id} value={a.id}>{a.name} · {a.provider}</option>)}
            </select>
          </Field>
          <Field label="Compte Claude" hint="Automatique : par priorité, avec relais si un compte atteint sa limite.">
            <select className="select" value={f.account_id ?? ''} onChange={(e) => set({ account_id: e.target.value || null })}>
              <option value="">Automatique</option>
              {accounts.map((a) => <option key={a.id} value={a.id}>{a.label}</option>)}
            </select>
          </Field>
        </div>
      </div>
    </Modal>
  );
}

function ConversationDialog({ project, fleet, onClose }: { project: Project; fleet: Fleet; onClose: () => void }) {
  const nav = useNavigate();
  const agents = useLive((s) => s.agents) ?? [];
  const remote = fleet.nodes.find((n) => n.id === project.node_id)?.kind === 'remote';
  const [prompt, setPrompt] = useState('');
  const [agentId, setAgentId] = useState(project.agent_id ?? '');
  const [accountId, setAccountId] = useState(project.account_id ?? '');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const accounts = fleet.accounts.filter((a) => a.node_id === project.node_id && a.enabled);
  const start = async () => {
    setBusy(true); setErr(null);
    try {
      const run = await api.startProjectConversation(project.id, prompt.trim(), agentId || null, accountId || null);
      nav(`/agents/${run.agent_id}/chat?c=${encodeURIComponent(run.id)}`);
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); setBusy(false); }
  };
  return (
    <Modal title={`Nouvelle conversation · ${project.name}`} onClose={onClose} busy={busy} wide footer={<>
      <Button onClick={onClose} disabled={busy}>Annuler</Button>
      <Button variant="primary" onClick={() => void start()} busy={busy} disabled={!prompt.trim()}><IconPlay />Lancer</Button>
    </>}>
      <div className="rooms-form">
        {err && <Banner tone="err">{err}</Banner>}
        {!project.node_online && <Banner tone="warn">« {project.node_name} » est hors ligne : la demande attendra que roai-node se reconnecte.</Banner>}
        <p className="faint mono rooms-path">{project.node_name} · {project.path}</p>
        <Field label="Votre message" required>
          <textarea className="textarea" rows={5} value={prompt} onChange={(e) => setPrompt(e.target.value)} data-autofocus
            onKeyDown={(e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && prompt.trim()) void start(); }} placeholder="Ex. : explique l’architecture du projet, puis propose un plan pour…" />
        </Field>
        <div className="rooms-form__row">
          <Field label="Agent">
            <select className="select" value={agentId} onChange={(e) => setAgentId(e.target.value)}>
              <option value="">{project.agent_name ? `${project.agent_name} (projet)` : 'Assistant projets (automatique)'}</option>
              {agents.filter((a) => a.enabled && a.id !== project.agent_id && (!remote || a.provider === 'claude')).map((a) => <option key={a.id} value={a.id}>{a.name} · {a.provider}</option>)}
            </select>
          </Field>
          <Field label="Compte Claude">
            <select className="select" value={accountId} onChange={(e) => setAccountId(e.target.value)}>
              <option value="">Automatique (priorité + relais)</option>
              {accounts.map((a) => <option key={a.id} value={a.id}>{a.label}{a.limited ? ' — en limite' : a.auth_state === 'logged_out' ? ' — déconnecté' : ''}</option>)}
            </select>
          </Field>
        </div>
        <p className="faint" style={{ fontSize: 12 }}>Ctrl+Entrée pour lancer. La conversation s’ouvre dans la page Chat de l’agent ; les réponses suivantes restent sur la même machine et le même projet.</p>
      </div>
    </Modal>
  );
}

function ProjectHistory({ project }: { project: Project }) {
  const res = useResource(() => api.projectRuns(project.id), [project.id]);
  if (res.error) return <LoadError message={res.error} onRetry={res.reload} />;
  if (!res.data) return <Skeleton rows={3} />;
  // une ligne par conversation (le premier échange), la plus récente d'abord
  const firsts: Run[] = [];
  const seen = new Set<string>();
  for (const r of [...res.data].reverse()) {
    const k = r.conversation_id ?? r.id;
    if (!seen.has(k)) { seen.add(k); firsts.push(r); }
  }
  firsts.reverse();
  if (firsts.length === 0) return <p className="faint" style={{ fontSize: 12 }}>Aucune conversation pour l’instant.</p>;
  return (
    <ul className="proj__hist">
      {firsts.slice(0, 8).map((r) => (
        <li key={r.id}>
          <Link to={`/agents/${r.agent_id}/chat?c=${encodeURIComponent(r.conversation_id ?? r.id)}`} className="untrusted">{r.prompt.slice(0, 90)}</Link>
          <span className="faint"> · {r.agent_name} · {RUN_STATUS_LABEL[r.status]}{r.trigger !== 'manual' ? ` · ${TRIGGER_LABEL[r.trigger] ?? r.trigger}` : ''} · <Rel iso={r.created_at} /></span>
        </li>
      ))}
    </ul>
  );
}

function ProjectCard({ p, onTalk, onEdit, onDelete }: { p: Project; onTalk: () => void; onEdit: () => void; onDelete: () => void }) {
  const [open, setOpen] = useState(false);
  return (
    <article className="proj">
      <header className="proj__head">
        <h3 className="proj__name">{p.name}</h3>
        {p.active_runs > 0 && <Tag tone="amber">{p.active_runs} en cours</Tag>}
      </header>
      {p.description && <p className="proj__desc">{p.description}</p>}
      <div className="proj__meta">
        <span className="proj__node"><Led tone={p.node_online ? 'ok' : 'off'} label={p.node_online ? 'En ligne' : 'Hors ligne'} /> {p.node_name}</span>
        <span className="mono faint proj__path" title={p.path}>{p.path}</span>
        <span className="faint">{p.agent_name ?? 'Assistant projets'}{p.last_activity ? <> · actif <Rel iso={p.last_activity} /></> : null}</span>
      </div>
      <div className="proj__actions">
        <Button variant="primary" size="sm" onClick={onTalk}><IconPlay />Nouvelle conversation</Button>
        <Button size="sm" onClick={() => setOpen((o) => !o)} aria-expanded={open}>{open ? 'Masquer' : 'Historique'}</Button>
        <Button size="sm" variant="ghost" onClick={onEdit} aria-label="Modifier le projet"><IconEdit /></Button>
        <Button size="sm" variant="ghost" onClick={onDelete} aria-label="Supprimer le projet"><IconTrash /></Button>
      </div>
      {open && <ProjectHistory project={p} />}
    </article>
  );
}

export default function RoomsPage() {
  useDocumentTitle('Pièces & projets');
  const toast = useToast();
  const rooms = useResource(() => api.rooms(), []);
  const fleet = useResource(() => api.fleet(), []);
  const [roomForm, setRoomForm] = useState<{ initial?: Room } | null>(null);
  const [projForm, setProjForm] = useState<{ roomId: string; initial?: Project } | null>(null);
  const [talk, setTalk] = useState<Project | null>(null);
  const [confirm, setConfirm] = useState<{ kind: 'room' | 'project'; id: string; name: string } | null>(null);
  const [busy, setBusy] = useState(false);
  useEventListener((e) => {
    if (e.type.startsWith('fleet.')) { rooms.reload(); fleet.reload(); }
    else if (e.type === 'run.queued' || e.type === 'run.succeeded' || e.type === 'run.failed' || e.type === 'run.cancelled') rooms.reload();
  });
  useEffect(() => { const t = setInterval(() => { fleet.reload(); rooms.reload(); }, 20000); return () => clearInterval(t); }, [fleet.reload, rooms.reload]);

  const remove = async () => {
    if (!confirm) return;
    setBusy(true);
    try {
      if (confirm.kind === 'room') await api.deleteRoom(confirm.id); else await api.deleteProject(confirm.id);
      toast.push('ok', `« ${confirm.name} » supprimé.`);
      rooms.reload();
    } catch (e) { toast.push('err', e instanceof Error ? e.message : String(e)); } finally { setBusy(false); setConfirm(null); }
  };
  const data = rooms.data;
  return (
    <div className="page">
      <div className="page__head">
        <div className="page__titles">
          <div className="micro page__crumb">Opérations</div>
          <h1 className="page__title">Pièces & projets</h1>
          <p className="page__sub">Rangez vos projets par pièce. Chaque projet vit sur une machine (le serveur ou un PC relié) : une conversation y lance Claude dans le dossier du projet.</p>
        </div>
        <div className="page__actions"><Button variant="primary" onClick={() => setRoomForm({})}><IconPlus />Nouvelle pièce</Button></div>
      </div>
      {rooms.error && !data ? <LoadError message={rooms.error} onRetry={rooms.reload} /> : !data || !fleet.data ? <Panel><Skeleton rows={6} /></Panel>
        : data.length === 0 ? (
          <div className="panel"><Empty title="Aucune pièce" actions={<Button variant="primary" onClick={() => setRoomForm({})}><IconPlus />Créer une pièce</Button>}>
            Une pièce regroupe des projets (ex. « Perso », « Travail »). Reliez d’abord vos PC dans <Link to="/fleet">Machines & comptes</Link> pour y placer des projets.
          </Empty></div>
        ) : (
          <div className="rooms">
            {data.map((r) => (
              <section key={r.id} className={`room room--${r.color}`} aria-labelledby={`room-${r.id}`}>
                <header className="room__head">
                  <h2 className="room__name" id={`room-${r.id}`}>{r.name}</h2>
                  <span className="faint">{r.projects.length} projet{r.projects.length > 1 ? 's' : ''}</span>
                  <div className="room__actions">
                    <Button size="sm" onClick={() => setProjForm({ roomId: r.id })}><IconPlus />Projet</Button>
                    <Button size="sm" variant="ghost" onClick={() => setRoomForm({ initial: r })} aria-label="Modifier la pièce"><IconEdit /></Button>
                    <Button size="sm" variant="ghost" onClick={() => setConfirm({ kind: 'room', id: r.id, name: r.name })} aria-label="Supprimer la pièce"><IconTrash /></Button>
                  </div>
                </header>
                {r.projects.length === 0 ? <p className="faint room__empty">Pièce vide : ajoutez un projet.</p> : (
                  <div className="room__grid">
                    {r.projects.map((p) => (
                      <ProjectCard key={p.id} p={p} onTalk={() => setTalk(p)} onEdit={() => setProjForm({ roomId: r.id, initial: p })}
                        onDelete={() => setConfirm({ kind: 'project', id: p.id, name: p.name })} />
                    ))}
                  </div>
                )}
              </section>
            ))}
          </div>
        )}
      {roomForm && <RoomForm initial={roomForm.initial} onClose={() => setRoomForm(null)} onSaved={rooms.reload} />}
      {projForm && data && fleet.data && <ProjectForm rooms={data} fleet={fleet.data} roomId={projForm.roomId} initial={projForm.initial} onClose={() => setProjForm(null)} onSaved={rooms.reload} />}
      {talk && fleet.data && <ConversationDialog project={talk} fleet={fleet.data} onClose={() => setTalk(null)} />}
      {confirm && <ConfirmDialog title={`Supprimer « ${confirm.name} » ?`} confirmLabel="Supprimer" danger busy={busy} onCancel={() => setConfirm(null)} onConfirm={() => void remove()}>
        {confirm.kind === 'room' ? 'La pièce et tous ses projets sont retirés de RO·AI (les dossiers sur les machines ne sont pas touchés).' : 'Le projet est retiré de RO·AI ; son dossier et son historique d’exécutions restent.'}
      </ConfirmDialog>}
    </div>
  );
}
