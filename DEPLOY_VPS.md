# Déploiement Excel Assistant sur le VPS Hypeer (Kortix coexistant)

Ce document décrit le déploiement de production de **Excel Assistant** sur le
VPS qui héberge déjà **Kortix**. Aucune reformatage du serveur n’est nécessaire.

## Contexte du serveur

- OS : Ubuntu 24.04.4 LTS, x86_64, 29 GiB de RAM.
- Docker 29.4.1, Docker Compose v5.1.3.
- IP publique : `82.70.85.147`.
- Kortix tourne en compose project `kortix` (`/root/.kortix/docker-compose.yml`)
  et expose des ports hauts (`13737`, `13738`, `13740`, `13741`, …). **Ne pas
  toucher.**
- Aucun proxy système (nginx/caddy/traefik) n’est installé. iptables autorise
  les ports `22`, `80`, `443`.

Excel Assistant est isolé dans son propre projet compose et ne réquisitionne
ni les ports de Kortix ni les ports publics 80/443. Le conteneur `excel-web`
n’écoute que sur `127.0.0.1:18080`.

## Architecture cible

```
Internet ─► Cloudflare DNS (excel.hypeer.cloud A 82.70.85.147)
        ─► Caddy (host, ports 80/443) ─► 127.0.0.1:18080 (excel-web nginx)
                                       ├─► / (SPA Vite/React)
                                       └─► /api ─► excel-app (FastAPI + MCP)
```

Kortix continue de répondre sur `kortix.hypeer.cloud` via son propre flux,
inchangé.

## 1. DNS Cloudflare

Dans le tableau de bord Cloudflare du domaine `hypeer.cloud` :

1. **DNS → Records → Add record**.
2. Type : `A`, Name : `excel`, IPv4 : `82.70.85.147`, TTL : `Auto`.
3. Proxy status : nuage orange autorisé (Cloudflare devant Caddy) ou nuage
   gris (DNS only). Le mode orange exige `SSL/TLS → Overview → Full (strict)`
   après l’émission du certificat Let’s Encrypt par Caddy.
4. Vérifier la propagation :
   ```bash
   dig +short excel.hypeer.cloud
   ```
   doit retourner `82.70.85.147` (ou une IP Cloudflare en mode orange).

## 2. Préparer Google Cloud Vertex AI

1. Créer/sélectionner un projet GCP (ex. `excel-assistant-prod`) avec la
   **facturation activée** (Vertex AI exige un compte de facturation).
2. **APIs & Services → Enable APIs** : activer **Vertex AI API**
   (`aiplatform.googleapis.com`).
3. **IAM & Admin → Service Accounts → Create service account** :
   - Nom : `excel-assistant-vertex`.
   - Rôle : **Vertex AI User** (`roles/aiplatform.user`). Ce rôle suffit pour
     `gemini-2.5-flash` et `gemini-2.5-pro`.
4. Générer une clé : **Manage keys → Add key → JSON**. Télécharger le fichier
   et le **garder hors de Git**.
5. Vérifier que la région cible (`us-central1` par défaut) propose les modèles
   souhaités. Pour `gemini-2.5-pro`, `us-central1` ou `global` sont en général
   disponibles ; ajuster `GOOGLE_CLOUD_LOCATION` au besoin.

## 3. Déposer le code et les secrets sur le VPS

Connexion SSH au VPS (`ssh root@82.70.85.147`) puis :

```bash
mkdir -p /opt/excel-assistant/secrets
cd /opt/excel-assistant
git clone https://github.com/wzer23/sv-excel-agent.git .

# Modèle d’environnement
cp .env.example .env
nano .env   # éditer GOOGLE_CLOUD_PROJECT, FRONTEND_ORIGIN, etc.
```

Téléverser le JSON du service account (depuis votre poste de travail) :

```bash
# Sur le poste local
scp ./google-vertex-service-account.json \
    root@82.70.85.147:/opt/excel-assistant/secrets/google-vertex-service-account.json
```

Sécuriser les permissions :

```bash
chmod 600 /opt/excel-assistant/secrets/google-vertex-service-account.json
chown root:root /opt/excel-assistant/secrets/google-vertex-service-account.json
```

Le fichier `.env.example` correspond aux variables suivantes :

| Variable | Valeur prod recommandée |
| --- | --- |
| `EXCEL_ASSISTANT_MODEL` | `google-vertex:gemini-2.5-flash` (ou `…:gemini-2.5-pro`) |
| `GOOGLE_APPLICATION_CREDENTIALS` | `/run/secrets/google_vertex_service_account.json` |
| `GOOGLE_CLOUD_PROJECT` | (laisser vide pour utiliser `project_id` du JSON) |
| `GOOGLE_CLOUD_LOCATION` | `us-central1` |
| `FRONTEND_ORIGIN` | `https://excel.hypeer.cloud` |
| `EXCEL_ASSISTANT_DATA_DIR` | `/data` |
| `MAX_UPLOAD_MB` | `25` |
| `CLEANUP_MAX_AGE_SECONDS` | `3600` |

> Le chemin `/run/secrets/google_vertex_service_account.json` est le point de
> montage **dans le conteneur**. Le `docker-compose.yml` le rattache en
> read-only depuis `./secrets/google-vertex-service-account.json` sur l’hôte.

## 4. Démarrer la stack Excel

Toujours dans `/opt/excel-assistant` :

```bash
docker compose up -d --build
docker compose ps
```

Tester la stack en local sur le VPS :

```bash
curl -i http://127.0.0.1:18080/api/health
# attendu : {"status":"ok"}
```

À ce stade :

- `excel-app` (FastAPI + MCP) tourne sur le réseau privé `excel-assistant-net`,
  pas exposé sur l’hôte.
- `excel-web` (nginx) écoute uniquement sur `127.0.0.1:18080`. Pas de conflit
  avec Kortix.

## 5. Exposer publiquement avec Caddy

Aucun proxy n’existe sur le VPS, donc on installe Caddy. Si l’utilisateur en
ajoute un autre plus tard, ces étapes restent compatibles tant que le proxy
tape sur `127.0.0.1:18080`.

```bash
# Installation officielle Caddy (paquet Debian/Ubuntu)
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy
```

Avant de toucher à `/etc/caddy/Caddyfile`, vérifier qu’aucun service ne tient
déjà 80/443 :

```bash
sudo ss -tlnp '( sport = :80 or sport = :443 )'
```

Si la sortie est vide, Caddy peut prendre les ports en sécurité. Sinon,
**ne pas démarrer Caddy** : utiliser le proxy existant et y ajouter une
règle équivalente vers `127.0.0.1:18080`.

Configuration minimale (voir aussi `Caddyfile.example`) :

```bash
sudo tee /etc/caddy/Caddyfile > /dev/null <<'EOF'
excel.hypeer.cloud {
    encode zstd gzip
    request_body { max_size 25MB }
    reverse_proxy 127.0.0.1:18080 {
        transport http {
            dial_timeout 10s
            response_header_timeout 180s
            read_timeout 180s
            write_timeout 180s
        }
    }
}
EOF

sudo systemctl enable --now caddy
sudo systemctl reload caddy
```

Caddy va automatiquement obtenir un certificat Let’s Encrypt pour
`excel.hypeer.cloud`. Vérifier publiquement :

```bash
curl -I https://excel.hypeer.cloud/api/health
```

> ⚠️ **Ne pas ajouter** de bloc `kortix.hypeer.cloud` à Caddy si Kortix est
> déjà accessible autrement. Le bloc d’exemple dans `Caddyfile.example` est
> commenté précisément pour éviter d’interférer avec Kortix.

## 6. Vérifications post-déploiement

```bash
# Conteneurs Excel sains
docker compose -f /opt/excel-assistant/docker-compose.yml ps

# Conteneurs Kortix toujours up (rappel)
docker ps --filter name=kortix

# Healthcheck app -> nginx -> Caddy -> Cloudflare
curl -fsS https://excel.hypeer.cloud/api/health
```

Tester un appel `/api/chat` depuis l’interface web sur
`https://excel.hypeer.cloud/` (charger un fichier Excel, envoyer un message).
Le premier appel à Vertex AI peut prendre quelques secondes (initialisation
du token OAuth depuis le service account).

## 7. Mises à jour

```bash
cd /opt/excel-assistant
git pull --ff-only
docker compose up -d --build
docker compose ps
```

## 8. Rollback Excel uniquement (Kortix non impacté)

```bash
cd /opt/excel-assistant
docker compose down
```

Pour purger aussi les données runtime (uploads/outputs) :

```bash
docker compose down -v
```

Pour revenir à un commit antérieur :

```bash
cd /opt/excel-assistant
git fetch --tags
git checkout <commit-or-tag>
docker compose up -d --build
```

## 9. Dépannage

| Symptôme | Diagnostic / Action |
| --- | --- |
| `curl http://127.0.0.1:18080/api/health` échoue | `docker compose logs excel-web excel-app --tail=200` |
| `excel-app` redémarre en boucle | Service account JSON manquant ou mauvais chemin → vérifier `ls -l /opt/excel-assistant/secrets/` puis `docker compose logs excel-app` |
| `ValueError: Vertex AI requires either GOOGLE_APPLICATION_CREDENTIALS …` | Le fichier JSON n’est pas monté dans le conteneur ; vérifier le bloc `volumes` du compose et redéployer (`docker compose up -d --force-recreate excel-app`) |
| `403 PERMISSION_DENIED` lors d’un appel Vertex | Le service account n’a pas le rôle **Vertex AI User**, ou la facturation GCP n’est pas activée |
| `404` sur le modèle Gemini | Modèle non disponible dans `GOOGLE_CLOUD_LOCATION` ; essayer `us-central1` ou changer la région |
| Caddy ne démarre pas (port 80 occupé) | `sudo ss -tlnp '( sport = :80 or sport = :443 )'` puis déléguer le routage au proxy existant |
| `413 Request Entity Too Large` | Augmenter `MAX_UPLOAD_MB`, `client_max_body_size` (nginx) **et** `request_body max_size` (Caddy) en parallèle |

Logs utiles :

```bash
docker compose -f /opt/excel-assistant/docker-compose.yml logs -f excel-app
docker compose -f /opt/excel-assistant/docker-compose.yml logs -f excel-web
sudo journalctl -u caddy -f
```

## 10. Sécurité

- Le JSON du service account doit rester en `chmod 600` et hors de Git
  (`secrets/*.json` est listé dans `.gitignore`).
- Si `FRONTEND_ORIGIN` est défini, le backend renvoie un en-tête CORS strict ;
  ne pas remettre `*` en production.
- Le port `18080` est lié à `127.0.0.1` ; il ne sera jamais joignable depuis
  Internet sans passer par Caddy.
- Les fichiers Excel téléversés sont supprimés à la fin de chaque requête, et
  les sorties de plus de `CLEANUP_MAX_AGE_SECONDS` sont balayées en arrière-plan.
