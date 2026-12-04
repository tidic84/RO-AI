// Après un déploiement, un onglet resté ouvert réclame des morceaux JS (noms hachés) qui n'existent plus.
// On recharge la page une seule fois pour récupérer la nouvelle version ; la garde évite une boucle.
const KEY = 'roai-chunk-reload';

export const isStaleChunkError = (e: unknown): boolean =>
  /dynamically imported module|Importing a module script failed|error loading dynamically imported|Failed to fetch dynamically/i
    .test(e instanceof Error ? e.message : String(e ?? ''));

export function reloadOnceForStaleChunk(): boolean {
  const last = Number(sessionStorage.getItem(KEY) || 0);
  if (Date.now() - last < 30_000) return false;   // déjà rechargé il y a peu : on laisse l'erreur s'afficher
  sessionStorage.setItem(KEY, String(Date.now()));
  window.location.reload();
  return true;
}
