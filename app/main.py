
from fastapi import FastAPI, HTTPException, Response, Depends, Header
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from app.securite import require_read, require_admin
from app.netbox_client import create_vm, update_vm_status, delete_vm
import requests
import os


app = FastAPI(
    title="AdminAPI",
    description="API d'administration des conteneurs Docker et de synchronisation NetBox.",
    version="1.0.0"
)

# Nombre total de remédiations réellement effectuées
remediations_total = 0


# Modèle pour la création d'un conteneur
class ContainerCreate(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$")
    image: str = Field(pattern=r"^(nginx:alpine|redis:alpine|httpd:alpine)$")


# Modèle pour les alertes webhook
class Alerte(BaseModel):
    alert: str = Field(pattern=r"^container_down$")
    container: str = Field(pattern=r"^[a-z][a-z0-9-]{1,30}$")


# GET /health
@app.get(
    "/health",
    summary="Vérifie que l'API est opérationnelle"
)
def health():
    return {"status": "ok"}


# GET /metrics
@app.get(
    "/metrics",
    response_class=PlainTextResponse,
    summary="Expose les métriques Prometheus de l'API"
)
def get_metrics():
    docker_api_url = os.getenv("DOCKER_API_URL")

    if not docker_api_url:
        raise HTTPException(
            status_code=502,
            detail="DOCKER_API_URL non configurée"
        )

    try:
        # Récupération des conteneurs Docker
        response = requests.get(
            f"{docker_api_url}/containers/json?all=true",
            timeout=10
        )
        response.raise_for_status()

        conteneurs = response.json()

        # Comptage des conteneurs réellement gérés
        running = 0
        exited = 0

        for conteneur in conteneurs:
            labels = conteneur.get("Labels") or {}

            if labels.get("adminapi.managed") == "true":
                state = conteneur.get("State")

                if state == "running":
                    running += 1
                elif state == "exited":
                    exited += 1

        # Construction du format Prometheus
        contenu = (
            "# HELP adminapi_containers Nombre de conteneurs gérés\n"
            "# TYPE adminapi_containers gauge\n"
            f'adminapi_containers{{state="running"}} {running}\n'
            f'adminapi_containers{{state="exited"}} {exited}\n'
            "# HELP adminapi_remediations_total Nombre total de remédiations\n"
            "# TYPE adminapi_remediations_total counter\n"
            f"adminapi_remediations_total {remediations_total}\n"
        )

        return PlainTextResponse(content=contenu)

    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="Impossible de récupérer les métriques Docker"
        ) from exc


# POST /webhooks/alerts
@app.post(
    "/webhooks/alerts",
    status_code=202,
    summary="Traite une alerte et redémarre un conteneur arrêté",
    responses={
        401: {"description": "Secret webhook absent ou invalide"},
        404: {"description": "Conteneur introuvable ou non géré"},
        422: {"description": "Format de l'alerte invalide"},
        502: {"description": "Erreur de communication avec Docker ou NetBox"}
    }
)
def webhook_alert(
    data: Alerte,
    x_webhook_secret: str = Header(None, alias="X-Webhook-Secret"),
):
    global remediations_total

    secret = os.getenv("WEBHOOK_SECRET")

    # Vérification du secret webhook
    if not secret or x_webhook_secret != secret:
        raise HTTPException(
            status_code=401,
            detail="Secret webhook invalide"
        )

    docker_api_url = os.getenv("DOCKER_API_URL")

    if not docker_api_url:
        raise HTTPException(
            status_code=502,
            detail="DOCKER_API_URL non configurée"
        )

    try:
        # Recherche des conteneurs Docker
        response = requests.get(
            f"{docker_api_url}/containers/json?all=true",
            timeout=10
        )
        response.raise_for_status()

        container_id = None

        # Recherche du conteneur géré par l'API
        for container in response.json():
            names = [name.lstrip("/") for name in container.get("Names", [])]
            labels = container.get("Labels") or {}

            if (
                data.container in names
                and labels.get("adminapi.managed") == "true"
            ):
                container_id = container["Id"]
                break

        if not container_id:
            raise HTTPException(
                status_code=404,
                detail="Conteneur introuvable ou non géré par l'API"
            )

        # Vérification de l'état réel du conteneur
        response = requests.get(
            f"{docker_api_url}/containers/{container_id}/json",
            timeout=10
        )
        response.raise_for_status()

        container = response.json()

        # Redémarrage uniquement si le conteneur est arrêté
        if not container.get("State", {}).get("Running"):
            response = requests.post(
                f"{docker_api_url}/containers/{container_id}/start",
                timeout=10
            )

            if response.status_code not in (204, 304):
                response.raise_for_status()

            # Incrémentation après un redémarrage réellement déclenché
            if response.status_code == 204:
                remediations_total += 1

        # Mise à jour du statut dans NetBox
        update_vm_status(data.container, "active")

    except HTTPException:
        raise

    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="Erreur de communication avec Docker ou NetBox"
        ) from exc

    return {
        "status": "remediated",
        "container": data.container
    }


# GET /containers
@app.get(
    "/containers",
    summary="Liste les conteneurs gérés par l'API",
    responses={
        401: {"description": "Authentification requise ou token invalide"}
    }
)
def get_containers(role=Depends(require_read)):
    docker_api_url = os.getenv("DOCKER_API_URL")
    url = f"{docker_api_url}/containers/json?all=true"

    try:
        response = requests.get(url, timeout=10)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="Impossible de communiquer avec Docker"
        ) from exc

    conteneurs = response.json()
    resultats = []

    for conteneur in conteneurs:
        labels = conteneur.get("Labels") or {}

        if labels.get("adminapi.managed") == "true":
            resultats.append({
                "id": conteneur.get("Id"),
                "name": conteneur.get("Names", ["/"])[0].lstrip("/"),
                "image": conteneur.get("Image"),
                "state": conteneur.get("State"),
            })

    return resultats


# GET /containers/{id}
@app.get(
    "/containers/{id}",
    summary="Récupère les informations d'un conteneur géré",
    responses={
        401: {"description": "Authentification requise ou token invalide"},
        404: {"description": "Conteneur introuvable ou non géré"}
    }
)
def get_container(id: str, role=Depends(require_read)):
    for conteneur in get_containers():
        if conteneur["id"] == id:
            return conteneur

    raise HTTPException(status_code=404, detail="Conteneur introuvable")


# POST /containers
@app.post(
    "/containers",
    status_code=201,
    summary="Crée et démarre un nouveau conteneur",
    responses={
        401: {"description": "Authentification requise ou token invalide"},
        403: {"description": "Droits administrateur requis"},
        409: {"description": "Nom de conteneur déjà utilisé"},
        422: {"description": "Données de création invalides"},
        502: {"description": "Erreur de communication avec Docker ou NetBox"}
    }
)
def create_container(data: ContainerCreate, role=Depends(require_admin)):
    docker_api_url = os.getenv("DOCKER_API_URL")

    # Création du conteneur
    url = f"{docker_api_url}/containers/create"

    corps = {
        "Image": data.image,
        "Labels": {
            "adminapi.managed": "true"
        }
    }

    try:
        response = requests.post(
            url,
            params={"name": data.name},
            json=corps,
            timeout=10
        )

        # Le nom est déjà utilisé
        if response.status_code == 409:
            raise HTTPException(status_code=409, detail="Nom déjà utilisé")

        response.raise_for_status()

        container_id = response.json()["Id"]

        # Démarrage du conteneur
        start_url = f"{docker_api_url}/containers/{container_id}/start"
        start_response = requests.post(start_url, timeout=10)
        start_response.raise_for_status()

        # Relecture de l'état réel du conteneur
        container_url = f"{docker_api_url}/containers/{container_id}/json"
        container_response = requests.get(container_url, timeout=10)
        container_response.raise_for_status()

        container = container_response.json()

        # Création de la VM dans NetBox
        create_vm(data.name)

    except HTTPException:
        raise

    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="Impossible de communiquer avec Docker ou NetBox"
        ) from exc

    return {
        "id": container.get("Id"),
        "name": container.get("Name", "").lstrip("/"),
        "image": data.image,
        "state": container.get("State", {}).get("Status"),
    }


# POST /containers/{id}/stop
@app.post(
    "/containers/{id}/stop",
    summary="Arrête un conteneur et synchronise son statut NetBox",
    responses={
        401: {"description": "Authentification requise ou token invalide"},
        403: {"description": "Droits administrateur requis"},
        404: {"description": "Conteneur introuvable ou non géré"},
        409: {"description": "Conteneur déjà arrêté"},
        502: {"description": "Erreur de communication avec Docker ou NetBox"}
    }
)
def stop_container(id: str, role=Depends(require_admin)):
    try:
        container_info = get_container(id)

        if container_info["state"] == "exited":
            raise HTTPException(
                status_code=409,
                detail="Conteneur déjà arrêté"
            )

        docker_api_url = os.getenv("DOCKER_API_URL")
        if not docker_api_url:
            raise HTTPException(
                status_code=500,
                detail="DOCKER_API_URL non configurée"
            )

        # Arrêt du conteneur Docker
        stop_url = f"{docker_api_url}/containers/{id}/stop"
        response = requests.post(
            stop_url,
            params={"t": 2},
            timeout=30
        )

        if response.status_code == 304:
            raise HTTPException(status_code=409, detail="Conteneur déjà arrêté")

        if response.status_code == 404:
            raise HTTPException(
                status_code=404,
                detail="Conteneur introuvable ou non géré"
            )

        if response.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=f"Erreur de l'API Docker ({response.status_code})"
            )

        # Relecture de l'état réel
        inspect_url = f"{docker_api_url}/containers/{id}/json"
        inspect_response = requests.get(inspect_url, timeout=10)
        inspect_response.raise_for_status()

        container = inspect_response.json()
        nom = container.get("Name", "").lstrip("/")

        # Synchronisation NetBox : VM offline
        update_vm_status(nom, "offline")

    except HTTPException:
        raise

    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="Impossible de communiquer avec Docker ou NetBox"
        ) from exc

    return {
        "id": container.get("Id"),
        "name": nom,
        "image": container.get("Config", {}).get("Image"),
        "state": container.get("State", {}).get("Status"),
    }


# POST /containers/{id}/start
@app.post(
    "/containers/{id}/start",
    summary="Démarre un conteneur et synchronise son statut NetBox",
    responses={
        401: {"description": "Authentification requise ou token invalide"},
        403: {"description": "Droits administrateur requis"},
        404: {"description": "Conteneur introuvable ou non géré"},
        409: {"description": "Conteneur déjà démarré"},
        502: {"description": "Erreur de communication avec Docker ou NetBox"}
    }
)
def start_container(id: str, role=Depends(require_admin)):
    try:
        container_info = get_container(id)

        if container_info["state"] == "running":
            raise HTTPException(
                status_code=409,
                detail="Conteneur déjà démarré"
            )

        docker_api_url = os.getenv("DOCKER_API_URL")
        if not docker_api_url:
            raise HTTPException(
                status_code=500,
                detail="DOCKER_API_URL non configurée"
            )

        # Démarrage du conteneur Docker
        start_url = f"{docker_api_url}/containers/{id}/start"
        response = requests.post(start_url, timeout=30)

        if response.status_code == 304:
            raise HTTPException(status_code=409, detail="Conteneur déjà démarré")

        if response.status_code == 404:
            raise HTTPException(
                status_code=404,
                detail="Conteneur introuvable ou non géré"
            )

        if response.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=f"Erreur de l'API Docker ({response.status_code})"
            )

        # Relecture de l'état réel
        inspect_url = f"{docker_api_url}/containers/{id}/json"
        inspect_response = requests.get(inspect_url, timeout=10)
        inspect_response.raise_for_status()

        container = inspect_response.json()
        nom = container.get("Name", "").lstrip("/")

        # Synchronisation NetBox : VM active
        update_vm_status(nom, "active")

    except HTTPException:
        raise

    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="Impossible de communiquer avec Docker ou NetBox"
        ) from exc

    return {
        "id": container.get("Id"),
        "name": nom,
        "image": container.get("Config", {}).get("Image"),
        "state": container.get("State", {}).get("Status"),
    }


# DELETE /containers/{id}
@app.delete(
    "/containers/{id}",
    status_code=204,
    response_class=Response,
    summary="Supprime un conteneur et sa machine virtuelle NetBox",
    responses={
        401: {"description": "Authentification requise ou token invalide"},
        403: {"description": "Droits administrateur requis"},
        404: {"description": "Conteneur introuvable ou non géré"},
        502: {"description": "Erreur de communication avec Docker ou NetBox"}
    }
)
def delete_container(id: str, role=Depends(require_admin)):
    try:
        # Vérifier le conteneur et récupérer son nom
        container_info = get_container(id)
        nom = container_info["name"]

        docker_api_url = os.getenv("DOCKER_API_URL")
        if not docker_api_url:
            raise HTTPException(
                status_code=500,
                detail="DOCKER_API_URL non configurée"
            )

        url = f"{docker_api_url}/containers/{id}"

        # Suppression du conteneur Docker
        response = requests.delete(
            url,
            params={"force": "true"},
            timeout=30
        )

        if response.status_code == 404:
            raise HTTPException(
                status_code=404,
                detail="Conteneur introuvable ou non géré"
            )

        if response.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=f"Erreur de l'API Docker ({response.status_code})"
            )

        # Suppression de la VM dans NetBox
        delete_vm(nom)

    except HTTPException:
        raise

    except requests.RequestException as exc:
        raise HTTPException(
            status_code=502,
            detail="Impossible de communiquer avec Docker ou NetBox"
        ) from exc

    return Response(status_code=204)
