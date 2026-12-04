import { Component, type ReactNode } from 'react';
import { Banner, Button } from '../ui/primitives';
import { isStaleChunkError, reloadOnceForStaleChunk } from '../../lib/staleChunk';

export class ErrorBoundary extends Component<{ children: ReactNode; resetKey?: string }, { error: Error | null; key?: string }> {
  state: { error: Error | null; key?: string } = { error: null };
  static getDerivedStateFromError(error: Error) { return { error }; }
  static getDerivedStateFromProps(props: { resetKey?: string }, state: { error: Error | null; key?: string }) {
    return props.resetKey !== state.key ? { error: null, key: props.resetKey } : null;
  }
  componentDidCatch(error: Error) {
    if (isStaleChunkError(error)) reloadOnceForStaleChunk();   // nouvelle version déployée : on recharge
  }
  render() {
    if (!this.state.error) return this.props.children;
    const stale = isStaleChunkError(this.state.error);
    return (
      <div className="page">
        <Banner tone="err" title="Erreur d’affichage" actions={stale
          ? <Button size="sm" onClick={() => window.location.reload()}>Recharger la page</Button>
          : <Button size="sm" onClick={() => this.setState({ error: null })}>Réessayer</Button>}>
          {stale ? 'Une nouvelle version de RO·AI a été installée : recharge la page pour la charger.'
            : <>Cette vue a rencontré une erreur inattendue : {this.state.error.message}</>}
        </Banner>
      </div>
    );
  }
}
