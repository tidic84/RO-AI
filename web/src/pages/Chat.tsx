import { useState, type KeyboardEvent } from 'react';
import { api } from '../api/client';
import { useResource } from '../hooks/useResource';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { Banner, Button, Empty, Led, LoadError, Skeleton } from '../components/ui/primitives';
import { AgentBadges } from '../components/ui/domain';
import { Rel } from '../components/ui/Time';
import { ChatThread } from '../components/chat/ChatThread';
import { useDocumentTitle } from '../hooks/useNow';
import { useAgentChat } from '../hooks/useAgentChat';
import { canSubmitText, contextHint, retryTarget, runTokens } from '../lib/chat';
import { formatTokens } from '../lib/format';
import { isRunActive } from '../lib/labels';
import './Chat.css';

export default function ChatPage() {
  const { id = '' } = useParams();
  const [params, setParams] = useSearchParams();
  const [draft, setDraft] = useState('');
  const key = params.get('c');
  const ch = useAgentChat(id, key, (k) => setParams(k ? { c: k } : {}, { replace: true }));
  const { agent, agentErr, liveAgent, list, listErr, convs, selected, thread, last } = ch;
  useDocumentTitle(agent ? `Parler avec ${agent.name}` : 'Conversation');

  // compte Claude de la prochaine réponse : choix possible quand la machine de la conversation en a plusieurs
  const fleet = useResource(() => api.fleet(), []);
  const [accountId, setAccountId] = useState('');
  const convNode = ch.last?.node_id ?? 'node_local';
  const allowedIds = (liveAgent ?? agent)?.config?.allowed_accounts;
  const nodeAccounts = (fleet.data?.accounts ?? []).filter((a) => a.node_id === convNode && a.enabled && (!allowedIds || allowedIds.includes(a.id)));
  // relais proposé (un compte a atteint sa limite) : il attend l'accord du propriétaire et le choix du compte
  const handoff = ch.last && ch.last.trigger === 'handoff' && ch.last.status === 'awaiting_approval' ? ch.last : null;
  const failedRun = handoff ? thread.find((r) => r.id === handoff.handoff_from) : undefined;
  const relayChoices = nodeAccounts.filter((a) => a.id !== failedRun?.account_id && !a.limited && a.auth_state !== 'logged_out');
  const [relayAcc, setRelayAcc] = useState('');
  const [relayBusy, setRelayBusy] = useState(false);
  const relayPick = relayChoices.some((a) => a.id === relayAcc) ? relayAcc : relayChoices[0]?.id ?? '';
  const acceptRelay = async () => {
    if (!handoff) return;
    setRelayBusy(true);
    try { await api.approveRun(handoff.id, relayPick || null); ch.loadList(); }
    catch (e) { window.alert(e instanceof Error ? e.message : String(e)); }
    finally { setRelayBusy(false); }
  };
  const chosen = nodeAccounts.some((a) => a.id === accountId) ? accountId : '';
  const submit = async () => { if (await ch.submit(draft, chosen || null)) setDraft(''); };

  if (agentErr) return <div className="page">{agentErr.status === 404 ? <div className="panel"><Empty title="Agent introuvable" actions={<Link to="/agents" className="btn">Retour aux agents</Link>}>Cet agent n’existe pas ou a été supprimé.</Empty></div> : <LoadError message={agentErr.msg} onRetry={ch.loadAgent} />}</div>;
  const tokens = thread.reduce((s, r) => s + runTokens(r), 0);
  const hint = contextHint(thread.length);

  return (
    <div className="page">
      <div className="page__head">
        <div className="page__titles">
          <div className="micro page__crumb"><Link to="/agents">Agents</Link> / {agent ? <Link to={`/agents/${agent.id}`}>{agent.name}</Link> : '…'} / conversation</div>
          <h1 className="page__title">{agent ? `Parler avec ${agent.name}` : 'Conversation'}{(liveAgent ?? agent) && <AgentBadges config={(liveAgent ?? agent)!.config} />}</h1>
          <p className="page__sub">L’agent garde le contexte d’un message à l’autre grâce à la reprise de session du client officiel.</p>
        </div>
      </div>

      <div className="chat">
        <aside className="chat__list" aria-label="Conversations">
          <div className="chat__listhead"><Button variant="primary" onClick={ch.newConversation} className="chat__new">Nouvelle conversation</Button></div>
          {list === null && !listErr ? <Skeleton rows={4} />
            : listErr && !list ? <div style={{ padding: 12 }}><LoadError message={listErr} onRetry={ch.loadList} /></div>
            : convs.length === 0 ? <p className="chat__none">Aucune conversation pour l’instant. Écrivez un premier message pour commencer.</p>
            : (
              <ul>
                {convs.map((c) => (
                  <li key={c.id}>
                    <Link to={`?c=${encodeURIComponent(c.id)}`} replace className={`convitem${selected?.id === c.id ? ' is-active' : ''}`} aria-current={selected?.id === c.id ? 'true' : undefined}>
                      <span className="convitem__title untrusted">{c.title}</span>
                      <span className="convitem__meta">
                        {isRunActive(c.last.status) && <Led tone={c.last.status === 'running' ? 'amber' : 'warn'} busy={c.last.status === 'running'} label="En cours" />}
                        <Rel iso={c.updatedAt} /> · {c.exchanges} échange{c.exchanges > 1 ? 's' : ''}
                      </span>
                    </Link>
                  </li>
                ))}
              </ul>
            )}
        </aside>

        <section className="chat__main" aria-label="Fil de la conversation">
          <header className="chat__bar">
            {thread.length > 0 ? <span className="num">{thread.length} échange{thread.length > 1 ? 's' : ''} · {formatTokens(tokens)} tokens cumulés</span> : <span className="faint">Nouvelle conversation</span>}
            {last?.node_name && <span className="faint" title="Machine et compte Claude de la dernière réponse"> · {last.node_name}{last.account_label ? ` · ${last.account_label}` : ''}</span>}
            {selected && last && <Link to={`/runs/${last.id}`} className="chat__rundetail">Détail de l’exécution</Link>}
          </header>
          {hint && <div className="chat__hint"><Banner tone="warn">{hint}</Banner></div>}
          {handoff && (
            <div className="chat__hint">
              <Banner tone="warn" title="Relais de compte proposé" actions={<div className="relay__actions">
                <select className="select" aria-label="Compte pour continuer" value={relayPick} onChange={(e) => setRelayAcc(e.target.value)}>
                  {relayChoices.length === 0 && <option value="">Automatique</option>}
                  {relayChoices.map((a) => <option key={a.id} value={a.id}>{a.label}</option>)}
                </select>
                <Button size="sm" variant="primary" onClick={() => void acceptRelay()} busy={relayBusy}>Accepter le relais</Button>
                <Button size="sm" onClick={() => void ch.reject(handoff.id)} disabled={relayBusy}>Refuser</Button>
              </div>}>
                {failedRun?.account_label ? <>Le compte « {failedRun.account_label} » </> : <>Le compte </>}a atteint sa limite{failedRun?.node_name ? ` sur ${failedRun.node_name}` : ''}. Continuer la conversation avec un autre compte autorisé pour cet agent ? La session reprend là où elle s’est arrêtée.
              </Banner>
            </div>
          )}
          <ChatThread thread={thread} loading={ch.threadLoading && thread.length === 0} agent={agent} live={ch.live} busy={ch.busy} onApprove={(rid) => void ch.approve(rid)} onReject={(rid) => void ch.reject(rid)}
            onCancel={(rid) => void ch.cancel(rid)} onRetry={(r) => void ch.send(r.prompt, retryTarget(r))} retryDisabled={!ch.enabled || ch.paused || ch.sending} />
          <div className="composer">
            {ch.sendErr && <Banner tone="err">{ch.sendErr}</Banner>}
            {ch.last && nodeAccounts.length > 1 && (
              <div className="composer__account">
                <label htmlFor="chat-account" className="faint">Compte Claude pour la réponse</label>
                <select id="chat-account" className="select" value={chosen} onChange={(e) => setAccountId(e.target.value)}>
                  <option value="">{ch.last.account_label ? `Même compte (${ch.last.account_label})` : 'Automatique'}</option>
                  {nodeAccounts.map((a) => <option key={a.id} value={a.id}>{a.label}{a.limited ? ' — en limite' : a.auth_state === 'logged_out' ? ' — déconnecté' : ''}</option>)}
                </select>
              </div>
            )}
            <div className="composer__row">
              <textarea className="textarea composer__input" rows={2} value={draft} aria-label="Votre message" placeholder="Écrivez à l’agent… (Entrée pour envoyer, Maj+Entrée pour un saut de ligne)" onChange={(e) => setDraft(e.target.value)}
                onKeyDown={(e: KeyboardEvent<HTMLTextAreaElement>) => { if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); void submit(); } }} />
              <Button variant="primary" onClick={() => void submit()} disabled={!ch.comp.canSend || !canSubmitText(draft)} busy={ch.sending}>Envoyer</Button>
            </div>
            {ch.comp.reason && !ch.sending && <p className="composer__reason" role="status">{ch.comp.reason}</p>}
          </div>
        </section>
      </div>
    </div>
  );
}
