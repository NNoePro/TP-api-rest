
## Installation et lancement

Cloner le projet :

```bash
git clone https://github.com/NNoePro/TP-api-rest.git
cd TP-api-rest
```

Créer l'environnement Python :

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Configurer les variables d'environnement :

```bash
cp .env.example .env
```

Compléter les secrets et le token NetBox dans `.env`.

Démarrer les services :

```bash
docker compose up -d --build
```

## Documentation

- API : http://127.0.0.1:8000
- Documentation Swagger : http://127.0.0.1:8000/docs
- Métriques : http://127.0.0.1:8000/metrics

## Tests

Lancer le vérificateur :

```bash
python verifier.py
```

## Arrêt des services

```bash
docker compose down
```