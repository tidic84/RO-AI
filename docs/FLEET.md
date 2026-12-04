# Flotte : plusieurs PC, plusieurs comptes Claude, pièces et projets

RO·AI pilote Claude Code sur **plusieurs machines** (le serveur RO·AI et vos PC) avec **plusieurs comptes Claude**, et range
le travail en **pièces** contenant des **projets**. Quand un compte atteint sa limite d'usage, la tâche **passe au compte
suivant** de la même machine, en reprenant la session.

```
                         ┌─────────────── serveur RO·AI ───────────────┐
 navigateur ──HTTPS──►   │ web ──► noyau : file, choix du compte,       │
                         │          relais, pièces/projets               │
                         │   └─► claude (compte A, B…)  ← machine « Serveur »
                         └──────────────▲──────────────▲────────────────┘
                     HTTPS sortant      │              │   (attente longue, aucun port ouvert sur les PC)
                         ┌──────────────┴───┐   ┌──────┴───────────┐
                         │ PC fixe          │   │ PC portable      │
                         │ roai_node.py     │   │ roai_node.py     │
                         │ claude (comptes) │   │ claude (comptes) │
                         └──────────────────┘   └──────────────────┘
```

## Notions

| Notion | Ce que c'est |
|---|---|
| **Machine** | Le serveur (`Serveur`, toujours présent) ou un PC relié par `node/roai_node.py`. Page *Machines & comptes* : en ligne / hors ligne, exécutions en cours (agent, compte), dossiers autorisés. |
| **Compte Claude** | Un abonnement connecté **sur une machine**, dans son propre dossier de configuration (`CLAUDE_CONFIG_DIR`). Le compte `default` est le `~/.claude` habituel. Priorité (plus petit = choisi d'abord) et nombre d'exécutions simultanées. |
| **Pièce** | Un regroupement de projets (« Perso », « Travail »…). |
| **Projet** | Un dossier sur une machine, avec un agent et un compte par défaut (facultatifs). « Nouvelle conversation » lance Claude dans ce dossier, sur cette machine. |

## Choix du compte et passage de relais

**Comptes autorisés par agent.** Fiche de l'agent → « Comptes Claude » : « Tous les comptes » ou une liste cochée, machine
par machine, plus un compte préféré. Un agent n'utilise jamais un compte non coché ; un compte choisi ailleurs (projet,
conversation, réponse, relais) doit lui être autorisé (sinon refus explicite, ou choix automatique pour le compte par
défaut d'un projet).

1. Une exécution part sur la machine de son projet (le serveur sinon).
2. **Compte demandé** (réponse, conversation, projet, agent) : pris tel quel, même s'il est en limite — RO·AI ne change
   jamais de compte en silence. **« Automatique »** : le premier compte utilisable par priorité parmi ceux autorisés
   (un compte en limite jusqu'à sa réinitialisation, ou déconnecté, est écarté ; s'il n'en reste aucun, le premier est tenté :
   l'échec reste explicite).
3. **Relais proposé, jamais automatique.** Si une exécution échoue pour limite d'usage ou compte déconnecté et qu'un autre
   compte autorisé pour l'agent est disponible sur la même machine, RO·AI crée une exécution **« Relais de compte » en
   attente d'approbation** (événement `run.handoff` avec les comptes possibles). Dans le Chat, un bandeau propose de
   choisir le compte et d'**accepter** ou de **refuser** ; ailleurs (tableau de bord, Discord), l'approbation prend le
   compte automatique parmi ceux autorisés.
   - accepté : la session est reprise sous le nouveau compte (copiée si besoin, partagée si les dossiers de sessions sont
     liés) avec la consigne de continuer ; si elle ne peut pas suivre, la demande d'origine est relancée avec l'historique ;
   - au plus 3 relais successifs pour une même demande.
4. Dans le Chat, « Compte Claude pour la réponse » permet de changer de compte à chaque message (comptes autorisés de la
   machine de la conversation) ; par défaut, la réponse garde le compte précédent.
5. Une exécution réussie lève la limite mémorisée d'un compte ; « Lever la limite » le fait à la main.

## Comptes du serveur

```bash
roai-login claude            # compte « default » (~agent/.claude)
roai-login claude perso2     # compte « perso2 » (~agent/.roai-accounts/perso2)
roai-login status
```
Déclarez ensuite le compte dans *Machines & comptes* (même identifiant). Chaque exécution ne voit pas les dossiers des autres comptes (`InaccessiblePaths`).

## Relier un PC (Windows, Linux, macOS)

Prérequis : Python 3.9+, Claude Code (installateur natif conseillé sous Windows : `claude.exe`), et un accès réseau au
serveur RO·AI (même LAN ou VPN : Caddy n'accepte que le réseau d'administration).

1. *Machines & comptes* → **Relier un PC** → nom → la clé `roai_node_…` s'affiche **une seule fois**.
2. Sur le PC, copier `node/roai_node.py`, puis :
   ```powershell
   python roai_node.py setup --server https://ADRESSE_SERVEUR --token roai_node_... --root C:\Users\moi\dev
   python roai_node.py login              # compte « default » (déjà connecté si vous utilisez Claude Code)
   python roai_node.py login pro          # autre compte, dans ~/.roai-node/accounts/pro
   python roai_node.py status
   python roai_node.py run                # boucle ; à lancer au démarrage de la session
   ```
   Certificat interne de Caddy (`tls internal`) : `--ca chemin\vers\root.crt` (fichier `/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt` du serveur).
3. Déclarer les comptes supplémentaires dans l'interface (machine = ce PC, même identifiant que `login`).
4. Créer une pièce, puis un projet sur ce PC avec un dossier **sous une racine autorisée** (`--root`).

Démarrage automatique sous Windows (exemple) :
```powershell
schtasks /Create /TN "roai-node" /SC ONLOGON /TR "pythonw C:\outils\roai_node.py run"
```

### Sécurité des PC reliés
- Le PC **appelle** le serveur ; rien n'écoute sur le PC. La clé est propre à la machine, stockée par empreinte côté serveur,
  révocable (« Nouvelle clé »). `~/.roai-node/config.json` la contient : protégez ce fichier.
- Le serveur ne peut faire travailler Claude que **dans les dossiers `--root`** déclarés sur le PC ; hors de ces racines, le nœud refuse.
- Seul Claude Code est exécuté (le binaire est choisi par le PC, jamais par le serveur) ; seuls les projets déclarés partent sur un PC.
- **Windows n'a pas de sandbox Claude Code** : la protection repose sur la liste d'outils et le mode de permission de l'agent.
  L'agent par défaut des projets (« Assistant projets ») lit et édite les fichiers, sans shell. N'activez `Bash` ou le mode
  libre que pour des agents et des dossiers que vous maîtrisez.
- Aucun jeton d'abonnement ne transite : chaque compte se connecte avec `claude auth login`, sur sa machine.

## Accès complet (par machine)

Interrupteur **« Accès complet »** sur chaque machine (*Machines & comptes*, avec confirmation, tracé dans le journal).
Quand il est actif, **toute** exécution sur cette machine part en mode libre, quel que soit l'agent :
`--dangerously-skip-permissions`, aucune sandbox, aucune liste d'outils, aucune approbation.

- **Serveur** : le cgroup systemd reste (plafonds mémoire/processus/durée, arrêt fiable de tout l'arbre, arrêt d'urgence),
  mais `NoNewPrivileges`, `PrivateTmp` et les chemins masqués (base et config de RO·AI, autres comptes) sont levés.
  Claude agit avec les droits de l'utilisateur `agent` : pour aller au-delà (paquets, services), donnez-lui `sudo` vous-même.
  Plafonds réglables : `ROAI_RUN_MEM_MAX`, `ROAI_RUN_TASKS_MAX`, `max_runtime_s` de l'agent.
- **PC relié** : il faut AUSSI l'accord du PC (`python roai_node.py setup --full-access`, retrait : `--no-full-access`) ;
  sans lui, le PC refuse ces exécutions. Avec lui, le PC n'impose plus les dossiers `--root` (tout dossier existant).
- Claude Code refuse le mode libre en `root` : lancez `roai_node.py` avec votre utilisateur habituel.

## Conditions d'utilisation
Chaque compte doit être un abonnement à vous, utilisé conformément aux conditions d'Anthropic. Le relais sert à continuer
votre travail quand un de vos comptes atteint sa limite ; il ne crée ni ne partage de compte.

## API
| Méthode | Chemin | Rôle |
|---|---|---|
| GET | `/api/fleet` | machines + comptes |
| POST/PUT/DELETE | `/api/nodes`, `/api/nodes/{id}` ; POST `/api/nodes/{id}/token` | machines, nouvelle clé |
| GET/POST/PUT/DELETE | `/api/accounts`, `/api/accounts/{id}` ; POST `…/refresh`, `…/clear-limit` | comptes |
| GET/POST/PUT/DELETE | `/api/rooms`, `/api/rooms/{id}` | pièces (avec leurs projets) |
| POST/PUT/DELETE | `/api/projects`, `/api/projects/{id}` ; GET `…/runs` | projets |
| POST | `/api/projects/{id}/conversations` `{prompt, agent_id?, account_id?}` | nouvelle conversation |
| POST | `/node/hello`, `/node/poll`, `/node/runs/{id}/output`, `/node/runs/{id}/done` | protocole `roai-node` (clé de machine, sans session) |

Les exécutions portent `node_id`, `node_name`, `account_id`, `account_label`, `project_id`, `handoff_from` ; nouveaux événements
`run.handoff`, `run.waiting`, `fleet.*`.
