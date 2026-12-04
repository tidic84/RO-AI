// Comptes Claude d'un agent : lesquels il peut utiliser (par machine) et lequel il préfère.
// Un relais vers un autre compte n'est jamais automatique : il est proposé, puis accepté ou refusé par le propriétaire,
// et seuls les comptes cochés ici peuvent être proposés.
import { api } from '../../api/client';
import { Led, LoadError, Skeleton } from '../../components/ui/primitives';
import { Field, Switch } from '../../components/ui/forms';
import { useResource } from '../../hooks/useResource';

export function AccountsEditor({ allowed, preferred, onAllowed, onPreferred }: {
  allowed: string[] | null; preferred: string; onAllowed: (v: string[] | null) => void; onPreferred: (v: string) => void;
}) {
  const fleet = useResource(() => api.fleet(), []);
  if (fleet.error && !fleet.data) return <LoadError message={fleet.error} onRetry={fleet.reload} />;
  if (!fleet.data) return <Skeleton rows={3} />;
  const { nodes, accounts } = fleet.data;
  const all = allowed === null;
  const isOn = (id: string) => all || allowed.includes(id);
  const toggle = (id: string, on: boolean) => {
    const cur = allowed ?? accounts.map((a) => a.id);
    const next = on ? [...new Set([...cur, id])] : cur.filter((x) => x !== id);
    onAllowed(next);
    if (!on && preferred === id) onPreferred('');
  };
  const choices = accounts.filter((a) => isOn(a.id));
  return (
    <div className="form-grid">
      <div className="field span-2">
        <span className="field__label">Comptes utilisables</span>
        <Switch checked={all} onChange={(v) => onAllowed(v ? null : accounts.map((a) => a.id))}>Tous les comptes, y compris ceux ajoutés plus tard</Switch>
        <div className="field__hint">Décochez pour réserver vos comptes : l’agent n’utilisera que ceux cochés, et seuls eux pourront lui être proposés en relais quand un compte atteint sa limite (le relais attend toujours votre accord).</div>
      </div>
      <div className="field span-2 acc-pick">
        {nodes.map((n) => {
          const list = accounts.filter((a) => a.node_id === n.id);
          if (!list.length) return null;
          return (
            <fieldset key={n.id} className="acc-pick__node">
              <legend><Led tone={n.online ? 'ok' : 'off'} /> {n.name}</legend>
              {list.map((a) => (
                <label key={a.id} className="acc-pick__row">
                  <input type="checkbox" checked={isOn(a.id)} disabled={all} onChange={(e) => toggle(a.id, e.target.checked)} />
                  <span>{a.label}</span>
                  <span className="faint mono">{a.slug}</span>
                  {!a.enabled && <span className="faint">(désactivé)</span>}
                </label>
              ))}
            </fieldset>
          );
        })}
        {!all && allowed.length === 0 && <div className="field__err" role="alert">Aucun compte coché : l’agent ne pourra pas s’exécuter.</div>}
      </div>
      <Field label="Compte préféré" hint="Utilisé en premier quand la machine de l’exécution l’a ; sinon choix automatique parmi les comptes cochés, par priorité.">
        <select className="select" value={choices.some((a) => a.id === preferred) ? preferred : ''} onChange={(e) => onPreferred(e.target.value)}>
          <option value="">Automatique (priorité)</option>
          {choices.map((a) => <option key={a.id} value={a.id}>{a.node_name} · {a.label}</option>)}
        </select>
      </Field>
    </div>
  );
}
