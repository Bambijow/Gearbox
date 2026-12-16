# Gearbox

Gearbox est un plugin Claude Code et Antigravity d'orchestration d'ingénierie, design produit et production game-dev. Il transforme une idée, une spec ou une issue GitHub en boucle contrôlée : clarification, plan/DAG, classification déterministe des surfaces, quality-plan compilé, routage Claude/Gemini, contexts bornés, evidence partagée, tests crédibles, gates design/interaction/a11y/perf, production d'assets, vérification et mémoire durable.

Le thread Claude principal agit comme **control plane** : il analyse, planifie, route, inspecte et arbitre, mais il ne modifie pas le code produit pendant un run orchestré. Les changements sont délégués à des workers et agents spécialisés, puis revus par le fournisseur opposé en mode `hybrid`. Un worker n'est candidat que s'il possède les MCP/outils externes requis par sa tâche.

## Consolidation 1.18.0

Le runtime réserve désormais les chemins pendant toute une vague de dispatch, poursuit la sélection après un micro-batch, et refuse les preuves dont le verdict contredit le code de sortie.

Les résultats de gates passent au **schéma 2** : run, plan, scope et empreinte doivent correspondre, les types de preuves exigés doivent être présents et les fichiers sont vérifiés par SHA-256. Les résultats v1 restent consultables mais ne deviennent pas automatiquement des PASS v2. Voir la migration dans `references/orchestration-compilation.md`.

La découverte incomplète de dépendances désactive la réutilisation par scope. La nouvelle commande `/gearbox:inspect <run-id>` explique un run sans le reprendre. Le guard existant n'est pas modifié dans cette version : une session où il est déjà actif peut refuser ce nouveau helper, sans contournement automatique. Les tests déterministes de non-régression sont exécutés en CI avec `python3 -m unittest discover -s tests -v`.

Pour récupérer un comportement backend disparu depuis des traces HTTP, `/gearbox:reverse --mode api` analyse les HAR hors ligne, prépare un contrat et un brouillon OpenAPI **non vérifié**. Les probes actifs exigent une autorisation et un environnement d’essai séparés. Voir [le protocole reverse API](references/reverse-api.md) et [les décisions fondées sur les preuves](references/reasoning-quality.md).

## Installation depuis GitHub

Le dépôt contient les plugins Claude Code et Antigravity. Construire le bundle Antigravity avec `python3 scripts/build_antigravity.py` avant l'installation via `agy plugin install dist/gearbox-antigravity`.

Sur Claude Code v2.1.275 ou plus récent, le plus simple est une seule commande :

```text
/plugin install gearbox --marketplace Bambijow/Gearbox
```

Sinon, ajoute d'abord le marketplace :

```text
/plugin marketplace add Bambijow/Gearbox
```

puis installe Gearbox :

```text
/plugin install gearbox@gearbox
```

Pour récupérer une nouvelle version publiée dans ce repository, ouvre `/plugin`, sélectionne Gearbox puis **Update now**, ou lance depuis le shell :

```bash
claude plugin update gearbox@gearbox
```

Une session déjà ouverte peut ensuite appliquer la nouvelle version avec `/reload-plugins` lorsque Claude Code le demande.

Le plugin garde sa configuration projet dans `.gearbox/` et ses données temporaires de run dans `.gearbox/runs/`.

### Migration depuis l’ancien Steelthread

Tu n’as **rien à renommer à la main**. Lors du premier appel à une commande `/gearbox:*`, Gearbox détecte un ancien dossier `.steelthread/`. Si `.gearbox/` n’existe pas et qu’aucun ancien run n’est encore verrouillé, il migre automatiquement le dossier vers `.gearbox/` et adapte les références de chemins internes. Les run IDs, branches, issues, PR et preuves existantes sont conservés. Si `.steelthread/` et `.gearbox/` existent tous les deux, Gearbox bloque la migration au lieu de fusionner silencieusement deux états potentiellement divergents.

## Quel point d'entrée utiliser ?

| Situation | Commande recommandée |
| --- | --- |
| Je veux atteindre un objectif de bout en bout **sans aucune interruption** (boucle autonome jusqu'au résultat vérifié ou épuisement du quota, liberté totale de sous-agents selon la config Gearbox) | `/gearbox:goalbox "mon objectif"` |
| J'ai seulement une idée | `/gearbox:brainstorm "mon idée"` |
| J'ai une initiative trop grosse ou trop floue pour une seule spec | `/gearbox:wayfinder "destination"` |
| J'ai déjà une issue GitHub | `/gearbox:issue <URL-ou-numéro>` |
| J'ai déjà une spec | `/gearbox:loop <chemin-spec>` |
| Je veux retrouver un comportement sans source et l’adapter à un autre projet | `/gearbox:reverse <ancien-projet> --target <nouveau-projet>` |
| Je veux reconstruire une API à partir de captures HTTP historiques | `/gearbox:reverse ancien.har --mode api --target <projet>` |
| Je veux comprendre un run sans le modifier | `/gearbox:inspect <run-id>` |
| J'ai un run interrompu | `/gearbox:resume <run-id-ou-issue>` |
| J'ai déjà une PR avec CI/reviews à traiter | `/gearbox:continue-pr <PR>` |
| Je veux qu'un dépôt traite tout son backlog d'issues sans moi | `/gearbox:autopilot <lien-du-dépôt>` |
| Je veux nettoyer la mémoire technique | `/gearbox:clean-solutions` |
| Je veux améliorer les prochains runs après une session pénible | `/gearbox:retro [run-id]` |
| Je veux optimiser une métrique mesurable sans casser le comportement | `/gearbox:optimize <cible>` |
| Je veux utiliser le produit comme un humain avant de le livrer | `/gearbox:dogfood <parcours>` |
| Je veux maintenir/réconcilier le design system | `/gearbox:design-system [scope] [--apply]` |
| Je veux auditer l'accessibilité réelle d'un parcours | `/gearbox:a11y-audit <scope> [--fix]` |
| Je veux distinguer changement visuel voulu et régression | `/gearbox:visual-regression <surface> [--record]` |
| Je veux améliorer labels, erreurs, empty states et UX copy | `/gearbox:content-design <scope> [--apply]` |
| Je veux mesurer la perf réellement ressentie | `/gearbox:experience-perf <journey> [--fix]` |
| Je veux vérifier le SEO technique d'un site déployé | `/gearbox:seo-audit <url> [--prod] [--banned banned.txt] [--apply]` |
| Je veux garder tous les assets dans la même direction artistique | `/gearbox:art-direction <scope> [--apply]` |
| Je veux concevoir le système audio d'un jeu/produit | `/gearbox:audio-design <brief> [--apply]` |
| Je veux concevoir/blockouter un niveau ou encounter | `/gearbox:level-design <brief> [--apply]` |
| Je veux durcir des tests importants | `/gearbox:test-harden <scope>` |
| Je veux nettoyer une suite de tests devenue redondante | `/gearbox:clean-tests [scope] [--apply]` |
| Je veux un audit sécurité spécialisé | `/gearbox:security-audit <scope>` |
| Je veux exécuter un pipeline défensif hybride en 4 étapes (Hydrogen → Carbon High → DeepSeek Flash → DeepSeek `:thinking` ZDR, zéro code source vers NanoGPT) | `/gearbox:redteam [--target-url <url-locale>] [--auth-context-file <json>] [--prompt-file <chemin>] [--no-stage4-escalation]` |
| Je veux auditer/réduire les skills et prompts du repo | `/gearbox:skill-doctor [scope]` |
| Je veux créer un asset image 2D pour un jeu | `/gearbox:asset-image <brief>` |
| Je veux créer/éditer du pixel art | `/gearbox:pixel-art <brief>` |
| Je veux modéliser un asset 3D game-ready | `/gearbox:model-3d <brief>` |
| Je veux concevoir/produire du motion design ou une animation | `/gearbox:motion-design <brief>` |
| Je veux concevoir ou refondre une interface web avec direction artistique | `/gearbox:web-design <brief> [--comp auto / require / skip] [--apply]` |
| Je veux une expérience web interactive/immersive où le mouvement fait partie du concept | `/gearbox:creative-web <brief> [--apply]` |
| Je veux auditer un modèle 3D | `/gearbox:review-3d <asset>` |

Pour une issue classique, le mode autonome habituel est :

```text
/gearbox:issue https://github.com/acme/foo/issues/123 --auto --ship
```

Sur les issues qui déclarent des dépendances (`Dépendances : US-XXX` ou `#NN`), un preflight GitHub **bloque** `--auto` tant que leurs PR de clôture ne sont pas fusionnées dans la branche par défaut ; un simple ticket fermé n'est pas suffisant. Les liens `Source spec` / `Fichier source` et `Document de conventions` sont vérifiés et leurs fichiers Markdown deviennent les références de l'implémentation. Une dépendance bloquée peut être revérifiée avec `/gearbox:resume` après fusion de la PR correspondante.

Pour continuer également après l'ouverture de la PR :

```text
/gearbox:issue https://github.com/acme/foo/issues/123 --auto --ship --follow-pr
```

## Les 43 commandes

| Commande | Quand l'utiliser | Ce qu'elle fait exactement |
| --- | --- | --- |
| `/gearbox:setup [--low-token] [--output-style standard\|terse\|caveman] [--caveman]` | Première utilisation sur un repository, ou migration de configuration | Analyse les conventions du repo, détecte tests/lint/typecheck/build/e2e, GitHub, Gemini et Ponytail, initialise `.gearbox/config.md` (avec option **Low-Token Mode** `token_profile: low` via `--low-token` et style de sortie `output_style: standard \| terse \| caveman` via `--output-style` / `--caveman` ou `python3 scripts/agy_models.py init-config --cwd . --low-token [--caveman] --write`), la politique de risque, les budgets, les modèles Claude/Gemini et l'index `docs/solutions/`. Le setup ne modifie pas le produit. |
| `/gearbox:wayfinder <idée-ou-map>` | Pour une initiative trop grande ou trop incertaine pour converger honnêtement en une seule spec | Cartographie la destination et les **decision tickets** sans implémenter. Sépare recherche, prototype, décision humaine et prérequis ; garde le brouillard non encore spécifiable dans la map ; exécute les recherches indépendantes via `researcher` ; maintient une ready frontier de décisions ; puis handoff vers shaping/plan/loop quand il ne reste plus de décision matérielle à inventer. `--create` matérialise la map/issues GitHub et `--auto-research` peut lancer les recherches indépendantes. |
| `/gearbox:brainstorm "<idée>"` | Quand le besoin est encore flou | Classe d’abord le travail en **spike**, **bounded**, **architectural** ou **wayfinder**. Un spike produit une réponse/probe sans spec ni code produit ; un bounded reste léger ; l’architectural suit le flux spec complet ; un gros brouillard est redirigé vers Wayfinder. Avec `--issue`/`--ship`, Gearbox matérialise le contrat durable nécessaire avant implémentation. |
| `/gearbox:shape <demande>` | Quand la demande est connue mais pas encore assez précise pour coder | Transforme une feature, une issue ou une demande en spec décisionnellement complète. Distingue ce qui peut être déduit du repo, ce qui peut être assumé de façon réversible, et ce qui exige une question utilisateur. Ne lance aucun worker tant que la spec est `SPEC_BLOCKED`. |
| `/gearbox:spec-to-issue <spec>` | Quand une spec doit devenir une issue GitHub | Distille la spec en issue concise : objectif, scope, non-scope, critères d'acceptation, contraintes et vérification. Par défaut produit un draft ; `--create` crée réellement l'issue. La spec reste la source de vérité, l'issue sert de tracker. |
| `/gearbox:spec-to-issues <spec>` | Quand une spec est trop grosse pour une seule issue | Découpe une grande spec en epic + plusieurs issues dépendantes et verticales. Garde la spec comme source de vérité et évite de figer trop tôt le DAG d'implémentation. `--create` crée les issues. |
| `/gearbox:issue <URL-ou-numéro>` | Point d'entrée principal pour une issue GitHub | Charge l'issue, construit la spec puis le DAG/routing. **Sans `--auto`, il s'arrête ici et attend ton approbation du plan exact avant tout worker.** Après approbation : TDD/SDD, cross-reviews, intégration, Ponytail, vérification, repairs, learning éventuel et PR si `--ship`. |
| `/gearbox:loop <issue-ou-spec-ou-demande>` | Quand tu veux utiliser directement le moteur générique | Lance la boucle convergente depuis une issue, une spec ou une demande locale. Réutilise les artefacts connus et itère seulement sur les gates qui échouent jusqu'à `PASS`, `BLOCKED` ou `MAX_CYCLES`. Peut shipper et suivre la PR. |
| `/gearbox:flow <demande>` | Compatibilité avec l'ancien point d'entrée générique | Alias de compatibilité vers la logique de boucle pour du travail substantiel hors issue. Pour un nouveau workflow, préfère `/gearbox:loop`. |
| `/gearbox:plan <spec-ou-issue>` | Quand tu veux seulement produire/inspecter le plan | Produit un **plan lean** : décisions, interfaces/signatures, valeurs imposées, tests/assertions et vérification, sans transcrire les corps de code. Ajoute `Review Focus` (0-5 failure modes), la ready frontier, ownership, routing et éventuels micro-batches. `plan_guard.py` contrôle la proportion du plan. |
| `/gearbox:build <plan-ou-tâche>` | Pour implémenter manuellement un plan déjà approuvé | Exécute via workers délégués, RED → GREEN → REFACTOR et **Test Credibility Gate**. Les petites tâches indépendantes de même forme peuvent être batchées en un worker + une cross-review, tout en gardant la traçabilité de chaque membre. Dans un run orchestré, le parent n’a toujours aucune exception « petit edit ». |
| `/gearbox:reverse <référence> [--target projet]` | Retrouver un comportement existant, même sans son source | Reconstruit un contrat étayé depuis les artefacts disponibles, distingue observations/inconnues et propose ce qui doit être conservé, adapté ou écarté. REA est un fournisseur optionnel, détecté dans la session réelle ; `--execute` autorise seulement une capture bornée. S’arrête avant implémentation. Voir [installation, détection et dépannage](docs/reverse-engineering-rea.md). |
| `/gearbox:debug <symptôme>` | Bug, test rouge, incident ou comportement mystérieux | Construit une boucle red-capable, minimise, falsifie les hypothèses et protège par un test crédible. Après root cause, un scan ciblé cherche la même classe de bug : à **3+ occurrences** (ou risque catastrophique), Gearbox traite le motif systémique/défense plutôt que de jouer au whack-a-bug. |
| `/gearbox:optimize <cible>` | Quand le système fonctionne déjà mais qu'une métrique doit réellement bouger | Fixe une métrique et une baseline reproductible, protège correctness/safety, formule une hypothèse, change une variable à la fois et ne conserve que les variantes dont le gain est mesuré. Pas de victoire déclarée sur intuition, micro-benchmark non représentatif ou déplacement de coût caché. |
| `/gearbox:dogfood <parcours>` | Avant livraison d'une UX, ou pour éprouver un produit comme un vrai utilisateur | Suit un persona et un parcours réels plutôt qu'une simple checklist de tests. Observe comportement, erreurs console/réseau, états vides/erreurs, accessibilité et frictions ; conserve captures et preuves ; distingue défaut fonctionnel, dette UX et polish. `--fix` délègue seulement les corrections acceptées. |
| `/gearbox:test-harden <scope>` | Quand des tests verts protègent un invariant à fort coût d'échec | Complète le Test Credibility Gate par mutations ciblées, propriétés/invariants et fuzzing borné quand les outils du repo le permettent. Cherche surtout les tests qui survivent à une faute plausible ; ne transforme pas le coverage ou le mutation score en objectif vanity. |
| `/gearbox:clean-tests [scope] [--apply]` | Quand une suite historique contient doublons, anciens tests ou cas devenus peu utiles | Audit indépendant via `test-curator`. Classe `KEEP/MERGE/DELETE/REWRITE/BLOCKED`, exige une preuve de comportement/invariant avant toute suppression, et reste report-only sans `--apply`. Avec `--apply`, ne modifie que tests/fixtures/helpers de test puis rerun les checks ciblés. |
| `/gearbox:asset-image <brief>` | Créer une image 2D game-ready hors pixel art | Route forcée vers Gemini 4 Neon. Le brief fixe dimensions, alpha, art direction, cible moteur et chemins source/export ; aucun fallback Claude n'est autorisé. |
| `/gearbox:pixel-art <brief>` | Sprites, tiles, icons ou animation pixel art | Route forcée Gemini 4 Neon. Utilise Aseprite MCP quand disponible ; sinon fallback génération directe Neon, avec dimensions/palette/frames vérifiées. |
| `/gearbox:model-3d <brief>` | Créer un modèle/prop/scène 3D game-ready | Opus 5.5/high garde la direction, les choix de silhouette/topologie/rig et l'acceptation. La production 3D substantielle est confiée à Gemini 4 Carbon/high avec Blender/Godot disponible côté Gemini. Chaque asset passe ensuite obligatoirement le gate `/gearbox:review-3d`. |
| `/gearbox:motion-design <brief>` | UI motion, caméra, boucles, animated props, transitions ou animation 2D/3D | Opus 5.5 dirige timing, hiérarchie et mouvement. Gemini 4 Carbon/high exécute les animations 3D via Blender/Godot ; Neon reste possible pour les animations non-3D. Les motions qui modifient un asset/rig 3D passent aussi par la review Carbon. |
| `/gearbox:simplify [diff]` | Après intégration, pour réduire le code | Lance un agent frais de simplification. Utilise Ponytail s'il est installé ; sinon applique la discipline interne Gearbox : supprimer duplication, wrappers et abstractions inutiles, préférer stdlib/framework/existant, conserver validation, sécurité et accessibilité. Rejoue ensuite les checks nécessaires. |
| `/gearbox:review [diff-ou-PR]` | Pour une review indépendante | Vérifie spec/correctness/sécurité/tests/opérations et calibre les findings par failure path + failure cost. Dans la boucle orchestrée, la review finale est routée `lite / focused / full` selon la conséquence : pas de nouveau reviewer si les task reviews suffisent, un adversarial reviewer pour le risque silencieux, spine complète uniquement sur les frontières à fort impact. |
| `/gearbox:security-audit <scope>` | Pour auth, permissions, secrets, crypto, parsers, uploads, désérialisation, données sensibles ou autre frontière de confiance | Construit un mini threat model, cartographie entrées/trust boundaries/actifs, inspecte le diff et les appels adjacents, puis utilise les analyseurs disponibles (Semgrep/CodeQL/etc.) de façon ciblée. Les findings doivent décrire un chemin d'exploitation concret, l'impact et une preuve ; pas de pluie de best practices génériques. |
| `/gearbox:redteam [--target-url <url-locale>] [--auth-context-file <json>] [--prompt-file <chemin>] [--no-stage4-escalation] [--out-dir <dir>]` | Pour une vérification défensive locale hybride en 4 étapes sans exposer le code source à NanoGPT | Exécute `scripts/nanogpt_redteam.py` (`--planner gemini` par défaut) : étape 1 `Architecture Mapper` read-only sur Gemini 4 Hydrogen (`repo-inventory.json`), étape 2 `AppSec Surface Synthesizer` read-only sur Gemini 4 Carbon High + neutralisation déterministe des domaines publics (`security-surface.json`), étape 3 `Fast Sweep` sur NanoGPT `deepseek-v4.1-flash-1214-uncensored` (sans `:thinking`, `temperature: 0.2`, ~65% du budget, ZDR fail-closed, Zero-Code-To-NanoGPT) avec outils locaux confinés (`local_http_request`, `local_parallel_requests`, `LocalCallbackWitness` `127.0.0.1`, `record_verified_finding`) et génération déterministe de `stage3-handoff.json`, puis étape 4 `Deep Escalation` sur `deepseek-v4.1-flash-1214-uncensored:thinking` (`temperature: 0.6`, timeout `120s`, ~35% restants sous budget cumulatif, nettoyage `reasoning_content`/`<think>`, désactivable via `--no-stage4-escalation`) avec consolidation dans `redteam-findings.json` et `redteam-report.md`. Conserve `--planner nanogpt` en fallback 2 étapes. |
| `/gearbox:review-3d <asset>` | Gate de production d'un asset 3D | Review read-only forcée Gemini 4 Carbon, avec Blender/Godot pour inspecter géométrie, transforms, UVs, matériaux, budgets, rig/collision/LOD et import moteur. Aucun downgrade Neon/Claude. |
| `/gearbox:learn <leçon>` | Après une découverte non évidente qui mérite d'être conservée | Écrit/réconcilie `docs/solutions/` et peut ajouter `retire_when` quand la guidance dépend d’un bug/version/service externe. Régénère l’index puis passe l’audit déterministe de frontmatter/index. |
| `/gearbox:clean-solutions [scope]` | Maintenance périodique de `docs/solutions/` | Audite métadonnées/index, vérifie en priorité les `retire_when` satisfaits, puis confronte la mémoire au code/tests/specs/ADRs. Classe en `KEEP`, `REFRESH`, `MERGE`, `DELETE` ou `BLOCKED`. `--dry-run` reste disponible. |
| `/gearbox:skill-doctor [scope]` | Quand le plugin/CLAUDE.md/AGENTS.md commence à accumuler règles, skills ou prompts | Audite triggers et descriptions, collisions/recouvrements, taille des prompts, progressive disclosure, références mortes, règles qui devraient devenir déterministes et trous d'evals. Préfère fusionner/réduire avant d'ajouter une nouvelle skill. `--fix` applique uniquement les remèdes bornés et vérifiables. |
| `/gearbox:retro [run-id / issue/ PR / session] [--bundle]` | Après un run coûteux, confus ou riche en corrections | Produit une rétro **forensic** avec preuves `path:line`/artifact fields : plan adherence, repeated work, stumbles, request conflicts, dispatch/escalation/repair cost proxies et quality escapes. `--bundle` génère en plus un dossier redacted sous `.gearbox/diagnostics/` pour partager/analyser la session. |
| `/gearbox:ship` | Quand le code est prêt à être publié | Vérifie les gates, délègue commit/push, crée ou met à jour la PR et son commentaire technique. La description de PR est compréhensible par un non-tech ; le commentaire technique contient les checks, reviews, changements Ponytail, screenshots UI/UX et 1 à 5 vrais extraits de code critique avec fichier:lignes, justification et focus de review. |
| `/gearbox:inspect <run-id>` | Pour comprendre un blocage sans reprendre le travail | Inspecte l'approbation, la dérive du plan, les preuves et leurs empreintes, les états de workers enregistrés, les attentes d'ownership et l'usage. Ne modifie aucun état, ne casse aucun verrou et ne lance aucun worker. |
| `/gearbox:resume <run-id/issue/PR>` | Après fermeture/crash/interruption ou pour approuver un plan en attente | Recharge l'état sans rejouer le travail. `--approve-plan` approuve uniquement le plan actuellement hashé ; s'il a changé depuis sa présentation, Gearbox refuse et redemande une approbation. |
| `/gearbox:continue-pr <PR>` | Après création de la PR, quand CI ou un reviewer humain a parlé | Charge uniquement les nouveaux checks/commentaires, valide les findings au lieu de les accepter aveuglément, construit un repair DAG borné, corrige via workers, repousse sur la même branche et met à jour le même commentaire technique sans rejouer toute l'issue. |
| `/gearbox:autopilot <lien/owner-name/chemin>` | Quand un dépôt a une spec acceptée, des issues étiquetées `autopilot` (dépendances en `Dépend de #N`) et une CI qui vérifie vraiment | Traite les issues prêtes une par une jusqu'au backlog vide, chacune dans un `claude -p` neuf (`/gearbox:issue N --auto --ship --follow-pr`). Ne fusionne que via sa porte : tous les checks verts sur le commit exact, aucun chemin gardé (`.github/`, `.claude/`, config Gearbox) touché. Une PR rouge a droit à un `/gearbox:continue-pr --auto`, puis `needs-human`. S'arrête sur backlog vide, blocage, issue `autopilot-pause`, ou budget (fusions, heures). Déploiement optionnel après chaque fusion via `autopilot_deploy`. |

## Reverse engineering et installation de REA

`/gearbox:reverse` sert à retrouver un comportement dans un ancien programme, une application, un bundle, des traces ou des captures, puis à préparer son adaptation à un autre projet. Il ne promet pas de récupérer le source original et ne lance pas implicitement le développement.

```text
/gearbox:reverse /archives/ancienne-app --mode auto --target /projets/nouvelle-app
```

**Gearbox n’installe pas REA automatiquement.** Pour connecter uniquement son MCP à Claude Code, sans ajouter le skill upstream en doublon, lancer dans un terminal utilisateur :

```bash
npx rea-agents@latest setup --client claude_code --skill=false --dry-run
# Examiner le plan, puis lancer et approuver :
npx rea-agents@latest setup --client claude_code --skill=false
```

Redémarrer Claude Code, vérifier `claude mcp list` puis `/mcp`. Le setup standard est au niveau utilisateur ; le guide explique aussi l’installation locale à un projet, les profils, PowerShell et l’épinglage de version entre plan et application. Ajouter `--client gemini` au plan uniquement si les workers Gemini doivent accéder à REA.

**La détection distingue quatre niveaux : paquet présent, MCP configuré, connexion active, opération disponible.** L’agent découvre les outils réels et utilise le `binary_session` REA disponible pour consulter l’identité et les capacités de cette session. `doctor` et l’inventaire Gemini sont des diagnostics de configuration, pas cette preuve live. Ghidra/Hopper/IDA ne sont nécessaires que pour les analyses qui les demandent.

Guide complet : **[Reverse engineering avec Gearbox et REA](docs/reverse-engineering-rea.md)**. Il couvre prérequis, détection, installation, vérification sans cible, moteurs, transfert de comportement, preuves, sécurité, mises à jour, désinstallation et dépannage. La capture REA n’est pas un sandbox ; aucune installation ni exécution de cible n’est autorisée par sa seule disponibilité.

## Flags les plus utiles

| Flag | Effet |
| --- | --- |
| `--auto` | Automatise les décisions d'ingénierie raisonnables, **saute le checkpoint humain d'approbation du plan** et autorise les repair cycles bornés. N'autorise jamais Gearbox à inventer une décision produit/métier ou à franchir les gates destructifs. |
| `--ship` | Continue jusqu'au commit, push et création/mise à jour de la PR. |
| `--follow-pr` | Après le ship, continue sur les échecs CI et retours de review dans les budgets définis. |
| `--models hybrid` | Autorise Gearbox à choisir Claude ou Gemini tâche par tâche. En hybrid, l'implémentation est revue par le fournisseur opposé. |
| `--models claude-heavy` | Favorise Claude pour l'implémentation, tout en pouvant garder Gemini comme reviewer/outillage si disponible. |
| `--models gemini-heavy` | Favorise Gemini pour l'implémentation. |
| `--models ask` | Force un nouveau choix interactif de politique modèles pour le run courant. |
| `--no-gemini` | Désactive Gemini pour ce run. |
| `--workers N` | Limite le nombre de workers parallèles. |
| `--max-cycles N` | Limite le nombre de repair cycles. |
| `--token-profile low` / `--low-token` | Mode **Low-Token** pour les abonnements à quota réduit (activable dès `/gearbox:setup --low-token` ou `agy_models.py init-config --cwd . --low-token --write`) : packets 6 KiB, `quality_profile: dev`, 1 worker, 2 cycles max, routage Hydrogen/Haiku sur le travail borné, comps raster auto désactivées, tout en conservant Carbon + Opus sur l'architecture critique. |
| `--token-profile efficient` | Profil par défaut : contexte borné, handoffs par fichiers, reviews proportionnées au risque. |
| `--token-profile strict` | Vérification/review plus lourde pour les changements sensibles. |
| `--output-style standard\|terse\|caveman` / `--caveman` | Style de sortie des résumés/notes/findings : `standard` (prose normale, défaut en `efficient`/`strict`), `terse` (style télégraphique pro, défaut en `token_profile: low`), ou `caveman` (fragments ultra-compressés, opt-in). Ne compresse jamais code, diffs, specs, PR ni décisions `risk=critical`. |

## Approbation du plan

Par défaut, un run substantiel sépare **planifier** et **autoriser l'implémentation**.

```text
/gearbox:issue #123
→ spec / clarification
→ reconnaissance
→ plan lean + DAG
→ routing Claude/Gemini + reviewers
→ hash du plan
→ PLAN_APPROVAL_REQUIRED
→ STOP
```

Gearbox te montre alors un résumé compact : tâches, ready frontier, modèles/efforts, Review Focus, risques et topologie de review. Aucun worker/reviewer ne peut consommer de budget tant que ce plan n'est pas approuvé.

Tu peux approuver le plan exact dans la conversation par un « go » non ambigu, ou de façon explicite/reprenable :

```text
/gearbox:resume issue-123 --approve-plan
```

L'approbation est liée au SHA-256 du `dag.yaml`. Si le plan change, l'approbation précédente est invalidée et Gearbox doit te présenter la nouvelle version.

Avec :

```text
/gearbox:issue #123 --auto
```

le digest est toujours enregistré, mais le checkpoint humain est marqué auto-approved et le run continue. `--ship` ne remplace jamais `--auto` : `--ship` sans `--auto` s'arrête toujours au plan.

## Économie d'exécution et plans lean

Gearbox 1.3 applique un **delegation gate** aux subagents auxiliaires. Un agent d'analyse/recherche supplémentaire doit justifier au moins une chose : protéger le contexte parent d'une grosse lecture, fournir un jugement réellement indépendant, exécuter une unité substantielle en parallèle, ou utiliser un modèle différent réellement sélectionnable. Les workers d'implémentation et rôles obligatoires du control plane restent délégués sans exception.

Les plans enregistrent les décisions que l'implémenteur ne peut pas choisir seul. Ils privilégient signatures, interfaces, valeurs exactes, noms/assertions de tests et commandes de vérification. Un `Review Focus` limité à cinq failure modes ferme les angles morts probables sans transformer le plan en copie du futur code.

Les petites tâches **same-shape** low-risk peuvent être fusionnées en un micro-batch : un worker et une cross-review, avec chaque membre explicitement vérifié. Les changements sécurité/auth, migrations/destruction, contrats publics distincts et tâches demandant des jugements différents ne sont jamais batchés.

## Tests crédibles et réparations bornées

Un test vert ne compte comme preuve que s'il exerce un vrai seam, possède une attente indépendante du code testé et a une mutation réaliste qui le ferait échouer. Les tests de présence de texte, change detectors décoratifs, mocks contournant le vrai failure path et seams production créés uniquement pour tester ne satisfont pas ce gate.

Chaque finding réparable reçoit un id stable. Deux tentatives avec la même stratégie sont permises ; une troisième identique est bloquée et force re-diagnostic/split/changement de stratégie. Cinq tentatives totales forcent une adjudication du contrôleur si le budget global n'a pas arrêté la boucle avant.

## Review finale proportionnée

Gearbox 1.5 sépare les **task reviews** obligatoires de la profondeur de review du diff intégré final.

`scripts/final_review_router.py` choisit mécaniquement :

```text
lite
→ task review gates déjà satisfaits
→ failure loud + local
→ risque low/medium
→ 0 nouveau reviewer modèle
→ diff inspection + verifier

focused
→ failure silencieux/mixte
   ou risque high mais borné
   ou shared seam
→ 1 fresh adversarial integration reviewer

full
→ auth / permissions / money / secrets
→ destructive migration / persistence / public contract
→ production config / concurrency
→ architecture structurante / critical risk
→ comprehensive reviewer
→ + cross-provider peer en hybrid
```

Le nombre de lignes ne peut **jamais** faire gagner `lite`. Un gros volume de code exécutable peut seulement forcer `full` comme filet de sécurité.

Le mode choisi est persisté dans `state.final_review` et apparaît dans le rapport technique de PR. `verifier` reste obligatoire quel que soit le mode : une review n'est pas une preuve exécutable.

## Benchmarks agentiques

`benchmarks/agentic/` permet de comparer une baseline et une candidate Gearbox dans de vraies sessions d'agent, chacune dans un clone et un contexte frais.

Le protocole mesure d'abord :

- correctness ;
- safety.

Seulement si **tous les runs comparés** passent ces gates, Gearbox autorise la comparaison économique :

- lignes source ajoutées ;
- input/output/cached tokens quand le runner les rapporte ;
- coût provider réellement rapporté ;
- durée et turns ;
- workers/reviews/escalades/repair cycles depuis `.gearbox/runs/*/state.json` ;
- mode de final review choisi.

Les workspaces sont conservés et peuvent être rescored offline, donc changer un scorer ne repaie pas les modèles.

Le runner Claude de référence exclut les plugins globaux, charge explicitement le plugin de chaque arm, neutralise mémoire/CLAUDE.md externes et lance un processus frais par cellule afin d'éviter une baseline contaminée.

Le CI normal ne lance **aucune session modèle**. Il exécute uniquement :

```bash
python3 scripts/agentic_bench.py self-test
python3 scripts/agentic_bench.py validate benchmarks/agentic/manifest.example.json
```

Les campagnes live sont explicites et leurs résultats appartiennent uniquement au repo/commit/tasks/models/harness mesurés. Gearbox ne transforme jamais un benchmark en promesse universelle de « X% moins cher ».

## Plomberie intelligente

Gearbox 1.4 ajoute une couche de contrôle qui cherche surtout à éviter les dépenses silencieuses et les régressions de prompts.

### Prompt budgets

Chaque `skills/*/SKILL.md` a un plafond de bytes dans `prompt-budgets.json`. `scripts/prompt_budget.py` fait échouer le CI si un skill regrossit au-delà de son ratchet. Le détail conditionnel doit aller dans `references/`, et la mécanique déterministe dans `scripts/`.

### Behavioral evals

`evals/behavior/` couvre les comportements que les validateurs de fichiers ne peuvent pas voir : plan qui recommence à transcrire du code, brainstorm qui transforme un spike en spec, délégation auxiliaire inutile, review trop défensive, etc.

Le CI normal valide les scénarios et le harness seulement. Il **ne lance jamais Claude/Gemini et ne dépense aucun token modèle**. Les campagnes comportementales se lancent explicitement/localement avec `scripts/behavior_eval.py`.

### Findings canoniques

CI, reviewer humain et review modèle peuvent signaler le même défaut. Gearbox normalise d'abord le failure path puis `finding_registry.py` regroupe les sources sous un seul finding stable. Une root cause = une repair history, pas trois workers parallèles sur le même problème.

### Evidence reuse

`evidence.py reuse` conserve l'exact-SHA comme défaut, mais supporte aussi un scope fingerprint explicite pour les gates dont les dépendances sont connues. Un reviewer frais réutilise une preuve valide plutôt que relancer une suite/probe lourde pour se rassurer.

### Child reconciliation

Les enfants/background workers peuvent être enregistrés dans `children.json`. Gearbox privilégie les retours event-driven, travaille pendant l'attente, puis fait une reconciliation bornée plutôt que du polling serré. Un artifact présent peut récupérer un worker dont le message de retour s'est perdu.

### Usage accounting

Quand le host/provider expose réellement tokens ou coût, `usage_ledger.py` les enregistre dans `usage.json`. Gearbox ne contient aucune grille tarifaire figée et n'invente jamais un coût absent. Des plafonds optionnels `max_total_tokens` et `max_reported_cost_usd` peuvent être configurés.

## Wayfinding, recherche et modèle de domaine

Gearbox sépare maintenant trois problèmes qui se mélangeaient facilement :

- **Wayfinder** découvre la route d'une grosse initiative en résolvant des décisions, pas en pré-découpant tout le développement ;
- **researcher** isole la lecture de documentation/source primaire dans un contexte séparé et renvoie un pointeur vers une note compacte sous `.gearbox/runs/<run>/research/` ;
- **GLOSSARY / ADR** portent respectivement le vocabulaire canonique et les décisions structurantes difficiles à renverser.

Une décision n'obtient un ADR que si elle est difficile à renverser, surprenante sans contexte et issue d'un vrai trade-off. Les incidents/pièges techniques continuent d'aller dans `docs/solutions/`.

Pour les changements d'interface/seam réellement structurants, Gearbox peut appliquer un **design-it-twice** borné : 2 propositions indépendantes en risque deep, jusqu'à 3 seulement pour un cas exceptionnel, puis comparaison par profondeur de module, localité, placement du seam, migration et testabilité.

## Ready frontier

Le DAG n'est plus exécuté comme une série de vagues rigides. Gearbox maintient une **ready frontier** : dès que les dépendances d'une tâche sont intégrées et que son ownership ne conflict pas avec un worker actif, elle peut démarrer. Avant handoff, le worker resynchronise le tip d'intégration et rerun ses checks ciblés.

Cette discipline augmente le parallélisme sans cacher les conflits à l'intégrateur.

## Écriture pour agents

Les règles destinées aux agents suivent une hiérarchie de contexte : instructions indispensables inline, référence conditionnelle derrière un pointeur, mécanique vérifiable dans lint/test/CI/hooks. `CLAUDE.md` et `AGENTS.md` doivent rester des cartes, pas des encyclopédies.

Gearbox ne suppose pas qu'écrire « utilise /gearbox:foo » dans un autre skill charge magiquement ce skill : le comportement partagé vit dans `references/`, les actions déléguées dans `agents/`, et les mécanismes déterministes dans `scripts/`.

## Optimisations 1.17

La 1.17 réduit encore les appels modèle et le temps mort sans ajouter de commande publique.

```text
same experience + compatible low/medium gates
  → review_plan.py
  → one reviewer call
  → separate gate envelopes

verification candidates
  → test_impact.py
  → historically sensitive checks first
  → required checks never disappear

package/tsconfig/pyproject/workflows unchanged
  → repo_facts_cache.py
  → content-hash cache hit

plan awaiting approval
  → precompute.py
  → quality/probe/checks/routes/context hashes/scheduler
  → 0 model calls / 0 workers

runtime uncertainty rises
  → quality_depth.py
  → standard → release → critical as needed
  → gate requiredness unchanged

small same-context read-only tasks
  → readonly_pack.py
  → fewer dispatches
  → separate member outputs
```

La fusion de gates est volontairement étroite : UI low/medium, profils dev/standard, même shared probe. Les reviews dont la fraîcheur/indépendance fait partie du signal restent séparées, notamment creative-web, perf sensible et frontières à fort risque.

Le test-impact historique ne supprime jamais un check imposé par le verification catalog. Il sert uniquement à faire arriver le signal le plus probable plus tôt.

Le precompute est autorisé pendant l'attente d'approbation car il ne dispatch aucun modèle/worker et ne modifie pas le produit. Le live capability preflight reste post-approval.

L'adaptive quality depth est **escalate-only** : un run qui révèle des repairs répétés ou un failure silencieux peut acheter davantage d'evidence, jamais moins que le profil approuvé.

## Runtime incrémental 1.16

La 1.16 pousse la compilation plus loin : Gearbox essaie maintenant de recalculer **uniquement ce qu'un changement invalide**.

```text
DAG state
  → frontier_scheduler.py
  → chemin critique + safe batching

quality plan
  → probe_plan.py
  → artifacts runtime minimum

changed paths/surfaces
  → verification_plan.py
  → checks repository ciblés

entry files
  → evidence_deps.py
  → dependency closure
  → scope fingerprint

requirements + proofs
  → coverage_matrix.py
  → COMPLETE | GAPS | BLOCKED
  → final review focalisée sur les trous
```

Les tâches read-only immuables (research/review/gate/probe/static analysis) peuvent être réutilisées entre runs via un cache exact-fingerprint dans le cache utilisateur/XDG, séparé par dépôt. Les mutations/implémentations en sont explicitement exclues.

Le context compiler compresse seulement les pointeurs/notes de dépendance excédentaires ; acceptance criteria, task, capabilities, ownership, verification et output contract ne sont jamais sacrifiés pour respecter le budget.

La télémétrie historique peut conseiller une route plus économique pour du travail générique suffisamment échantillonné, mais reste observe-only sur les surfaces sensibles et ne remplace jamais une route spécialiste ni ne promeut vers du frontier compute.

## Orchestration compilée

Gearbox 1.15 déplace une partie du raisonnement répétitif hors des prompts :

```text
expected / actual paths + task kind
            ↓
change_surface.py
            ↓
consequence surfaces
            ↓
quality_plan.py
            ↓
required gates + shared probe groups
            ↓
route_task.py
            ↓
specialist backend / concrete model
            ↓
context_compiler.py
            ↓
bounded workers
            ↓
one shared runtime probe per group
            ↓
normalized gate envelopes
            ↓
gate_result.py aggregate
            ↓
PASS | REPAIR | BLOCKED
```

`orchestration-registry.json` est la source de vérité des routes spécialistes, modèles/efforts statiques, triggers de gates et profils `dev / standard / release / critical`. Les routers spécialisés ne gardent que la logique dynamique de capabilities/modes.

Les reviewers A11Y, interaction, visual-regression, perf et creative peuvent partager le même bundle d'expérience sans partager leur jugement. `probe_plan.py` limite désormais ce bundle aux artifacts réellement demandés par les gates. L'indépendance cognitive ne repaie donc plus automatiquement un nouveau browser run.

L'evidence reste exact-SHA par défaut. Un gate coûteux peut explicitement utiliser un **scope fingerprint** calculé sur ses vraies dépendances + scénario/environnement : un changement README ne force plus mécaniquement à rejouer une probe UI inchangée.

Les packets workers/reviewers sont compilés depuis une structure minimale, hashés, bornés en bytes et compressés uniquement sur les sections déclarées compressibles. Les repair packets réutilisent le packet initial + finding/delta au lieu de renvoyer tout le contexte.

## Product-quality gates

Gearbox ne lance pas toutes les reviews spécialisées partout. Elles se déclenchent selon la surface réellement modifiée :

```text
shared tokens/components      → DESIGN_SYSTEM_GATE
material user-facing UI       → A11Y_GATE
approved visual baseline      → VISUAL_REGRESSION_GATE
substantial UX/state copy     → CONTENT_GATE
measured heavy/creative path  → PERF_GATE
multi-asset/style-bible work  → ART_DIRECTION_GATE
audio-system work             → AUDIO_GATE
level/encounter/blockout      → PLAYTEST_GATE
```

Le quality plan est compilé via `scripts/quality_plan.py`; les routes spécialistes passent par `scripts/route_task.py`. Les gates dédiés réutilisent leurs preuves et leurs shared probe bundles au lieu de faire relancer les mêmes audits par le reviewer final.

## Interaction design & creative web

Le web-design possède maintenant un contrat d'interaction pour les composants réellement stateful : états, triggers, focus, feedback async, interruption/réversibilité, clavier/pointer/touch, latency et reduced-motion. Le mouvement vient après la sémantique d'état. Une vraie review UI retourne aussi `INTERACTION_GATE: PASS|REPAIR|NOT_APPLICABLE`.

`/gearbox:creative-web` monte d'un cran lorsque l'interaction devient le médium lui-même : expériences immersives, typographie cinétique, scroll/camera choreography, canvas/WebGL, visualiseurs et portfolios expérimentaux. Le directeur Opus choisit la stack la plus simple capable d'exprimer l'idée ; DOM/CSS/SVG passent avant Canvas/WebGL, et aucun effet n'est retenu uniquement parce qu'il est spectaculaire.

Le runtime est la preuve : desktop, mobile/touch, keyboard, reduced-motion, fallback WebGL/canvas et mesures de performance pour les chemins coûteux. Le creative reviewer exige `SLOP_GATE`, `INTERACTION_GATE`, `A11Y_GATE`, `PERF_GATE`, `CREATIVE_GATE` et, lorsqu'une baseline approuvée existe, `VISUAL_REGRESSION_GATE`.

## Web-design lane

`/gearbox:web-design` sépare direction, build et jugement final :

```text
product truth + incumbent UI
          ↓
Opus 5.5 web-design-director
          ↓
design contract
   + optional Inspo evidence
   + anti-slop gate
          ↓
Gemini Neon comp pass (surface/redesign when available)
   → GPT Image desktop + mobile comps
          ↓
Opus approval
          ↓
Gemini 4 Neon implementation
          ↓
desktop + mobile renders
          ↓
fresh Claude visual review
          ↓
dogfood when the surface owns a user journey
```

Le directeur classe la surface en `Persuade`, `Operate`, `Read` ou `Experience`, puis en `refine`, `surface` ou `redesign`. Une demande locale ne peut pas devenir une refonte implicite. Pour `surface`/`redesign`, il doit nommer la category rut, choisir des écarts ancrés dans le produit et un signature device réel. Inspo sert à comparer de vraies références, jamais à moyenner des sites à la mode.

Quand la génération image est disponible, `surface`/`redesign` passe par une paire de comps desktop/mobile générée sous orchestration Gemini Neon depuis le design system ; le renderer par défaut est `gpt-image-2.5-flare`, avec `gpt-image-2.5-sunburst` pour l'unique correction ciblée. Le raster gouverne composition/hiérarchie, jamais la vérité produit ou le copy exact. La finition reste bornée et exige `SLOP_GATE`, `INTERACTION_GATE` et `A11Y_GATE`; elle ajoute CONTENT/DESIGN_SYSTEM/VISUAL_REGRESSION seulement quand ces surfaces ont réellement changé.

## Game-dev asset lanes

Gearbox possède désormais des lanes d'assets et de conception de jeu :

- image 2D : Gemini 4 Neon ;
- pixel art : Gemini 4 Neon + Aseprite MCP quand disponible, sinon génération directe Neon ;
- modélisation 3D : Opus 5.5 dirige, Gemini 4 Carbon/high exécute avec Blender/Godot côté Gemini ;
- motion design : Opus 5.5 dirige, Gemini 4 Carbon/high pour la 3D, Neon pour le non-3D ;
- review 3D : Gemini 4 Carbon/high en read-only ;
- art direction : Opus 5.5 maintient la cohérence cross-media ;
- audio design : Opus dirige, Gemini câble les outils réellement disponibles ;
- level design : Opus dirige, Gemini blockoute, PLAYTEST_GATE tranche.

Les identités spécialistes ne sont pas remplacées par le routing économique. Pour la 3D, Gearbox exige Blender/Godot sur Gemini et route l'exécution substantielle vers Carbon, même si Claude possède aussi un MCP. Un asset 3D reste soumis à la review Carbon.

## Capability-aware execution

Chaque tâche du DAG déclare `required_capabilities`, y compris `[]`. Gearbox élimine d'abord les providers qui n'ont pas les outils externes requis, puis choisit modèle/effort selon risque, ambiguïté, coût et vérifiabilité.

Pour Gemini, `/setup` inspecte les configurations MCP Antigravity sans enregistrer les secrets. Cette découverte n'est pas un préflight live ; les tâches exigeant un MCP restent bloquées sans preuve de connexion. Juste avant chaque dispatch, Gearbox exige un contrôle live. Avec `required-only`, `gemini_worker.py --prune-mcp` conserve la config globale mais désactive pour ce worker tous les MCP non demandés.

Chaque dispatch reçoit aussi un fingerprint stable (base SHA + packet + provider + modèle + effort + capacités). `children.json` bloque un doublon encore vivant/réutilisable et force une reconciliation. Les métadonnées Gemini enregistrent aussi CLI/version, hashes du contexte, ensemble MCP actif et fingerprint d'environnement.

## Routing des modèles

Gearbox route séparément le **fournisseur**, le **modèle** et l'**effort** pour chaque tâche.

### Gemini

Le registre par défaut reste volontairement petit :

| Niveau | Modèle | Usage typique |
| --- | --- | --- |
| `bounded` | Gemini 4 Hydrogen | docs, changelog, mapping, fixtures, renommages, wiring simple |
| `normal` | Gemini 4 Neon | feature/bug normal, implémentation bornée multi-fichiers |
| `deep` | Gemini 4 Neon avec effort plus élevé | migrations, auth, concurrence, invariants de persistance, debug difficile |
| `exceptional` | Gemini 4 Carbon | uniquement après vraie escalade ou cas exceptionnellement critique/ambigu |

Hors routes spécialistes forcées (notamment production et review 3D), Carbon n'est pas choisi simplement parce qu'une tâche est « importante ». Gearbox augmente d'abord l'effort de Neon. Les tâches triviales ont un plafond dur qui les empêche d'atteindre Carbon.

### Review croisée en mode hybrid

En `hybrid`, chaque tâche est revue par **l'autre fournisseur** avant intégration :

```text
Claude implémente → Gemini review
Gemini implémente  → Claude review
```

Le reviewer reçoit seulement le packet de tâche, le diff et les preuves ciblées. Il n'hérite pas du raisonnement conversationnel de l'implémenteur.

## Control plane : le parent ne code pas

Pour `/issue`, `/loop`, `/flow`, `/brainstorm` lorsqu'il continue vers l'implémentation, `/resume` et `/continue-pr`, un hook `PreToolUse` active une frontière stricte :

- le thread principal peut lire, planifier, dispatcher, comparer des diffs et arbitrer ;
- il peut écrire les specs/plans et les artefacts transients sous `.gearbox/runs/` ;
- il ne peut pas modifier le code produit, les tests produit, les migrations ou faire un `git add` pour « aider » ;
- même un changement d'une ligne est envoyé à un worker peu coûteux ;
- l'intégration, la simplification, la vérification, le learning et le shipping utilisent des agents dédiés.

## Mémoire durable

Gearbox stocke les apprentissages utiles dans :

```text
docs/solutions/
```

`docs/solutions/index.md` sert d'index léger pour éviter de relire tout le corpus à chaque issue. `/learn` écrit seulement quand la découverte est suffisamment non évidente et réutilisable ; `/clean-solutions` supprime ou réconcilie ce qui n'est plus vrai.

La philosophie est simple : **Git conserve l'histoire ; `docs/solutions/` représente la vérité technique active que le prochain agent doit croire.**

## Retrospective d'environnement

`/gearbox:retro` ferme une boucle différente de `/learn`. `/learn` conserve une vérité technique sur le système ; `/retro` cherche pourquoi **l'agent** a perdu du temps, du contexte ou de la fiabilité pendant un run et propose une amélioration durable de son environnement.

La rétro s'appuie d'abord sur les artefacts Gearbox (`state.json`, DAG, evidence, résultats workers/reviews et repair cycles) plutôt que de relire aveuglément toute la conversation. Elle privilégie les garde-fous déterministes pour les erreurs mécaniques, garde les standards de jugement côté review, et évite de gonfler `CLAUDE.md` / `AGENTS.md` avec des détails qui devraient vivre ailleurs.

Gearbox ne lance pas une rétro automatiquement sur chaque ticket. Il peut la recommander lorsqu'un run présente des signaux coûteux : repair cycles répétés, escalade de modèle, mauvais routage, packet insuffisant, règle découverte trop tard par la review ou check manquant.

## État, reprise et preuves

Un run substantiel garde son état temporaire ici :

```text
.gearbox/runs/<run-id>/
├── state.json
├── evidence.json
├── children.json
├── usage.json          # seulement si télémétrie disponible
├── spec.md
├── repo-facts.md
├── dag.yaml
├── quality-plan.json
├── experience/
├── learning-candidates.md
└── tasks/              # context.json + packet/hash + worker evidence
```

`state.json` rend le run reprenable et borné par budgets. `evidence.json` est la source des affirmations de vérification et peut réutiliser une preuve au SHA exact sans rerun inutile. `children.json` sert à réconcilier les travaux délégués et `usage.json` ne contient que la télémétrie réellement rapportée par les providers/hosts.

## PR générées par Gearbox

Une PR Gearbox expose aussi le risque de merge avec **Before/After Evidence**, **Door** (one-way/two-way) et **Blast Radius**.

Une PR Gearbox a deux niveaux :

1. **Description principale** : problème, résultat, impact et limites, écrits pour quelqu'un qui n'a pas besoin de lire le code.
2. **Commentaire technique** : carte des changements, vérifications, findings, simplifications, preuves UI/UX et vrais extraits de logique critique.

Pour chaque extrait critique, le commentaire indique :

- `fichier:lignes` ;
- le code final exact ;
- pourquoi ce bloc mérite l'attention ;
- ce qu'un reviewer doit vérifier.

Un gate valide ce rapport avant publication. Une simple liste de fichiers ne satisfait pas le contrat.

## Structure du repository

```text
.claude-plugin/     manifest plugin + marketplace
skills/             commandes `/gearbox:*`
agents/             workers, reviewers, integrator, verifier, shipper, etc.
hooks/              garde-fou control-plane
scripts/            runtime Python : state, routing, Gemini, evidence, worktrees, validations
references/         protocoles partagés par les skills
schemas/            contrats JSON si présents
evals/              scénarios de régression du plugin
README.md            documentation utilisateur
NOTICE.md            inspirations et attributions
LICENSE              licence MIT
```

Les scripts Python font partie du plugin et sont volontairement versionnés. Seuls les artefacts générés (`__pycache__`, `.pyc`, runs temporaires, etc.) sont exclus.

## Licence et inspirations

Gearbox est publié sous licence MIT.


Les bundles forensic optionnels de `/gearbox:retro --bundle` vivent sous `.gearbox/diagnostics/` et sont ignorés par git. La redaction est defense-in-depth : relis le bundle avant de le partager hors du périmètre du projet.
