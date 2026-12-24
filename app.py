#!/usr/bin/env python3
"""
Application Web & API REST pour l'extraction de partitions Guitar Pro et PowerTab
(.gp / .gp3 / .gp4 / .gp5 / .gpx / .gtp / .ptb).
Compatible WSGI (Gunicorn en production, Flask dev server en local).

Architecture multi-sources :
  Les sources de partitions sont des modules indépendants dans le package `sources/`
  qui exposent tous la même interface :
    - search_songs(query: str) -> list[dict]
    - get_song_gp_source(song_id) -> dict
    - download_gp_file(source_url, output_path) -> Path
    - SOURCE_ID   : str  (identifiant technique unique)
    - SOURCE_LABEL: str  (libellé affiché dans l'interface)

  Pour ajouter une nouvelle source :
    1. Créer un module dans `sources/` respectant l'interface ci-dessus.
    2. L'importer ici et l'ajouter dans la liste SOURCES (dans l'ordre d'affichage souhaité).
"""

import os
import sys
import time
import threading
import io
import urllib.request
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

from flask import Flask, request, jsonify, send_file, send_from_directory
from pymongo import MongoClient
from dotenv import load_dotenv

from sources import songsterr, myguitarpro, gprotab

# ---------------------------------------------------------------------------
# Domaines autorisés pour les téléchargements de partitions (SSRF allowlist)
# ---------------------------------------------------------------------------
_ALLOWED_GP_HOSTS = {
    "www.songsterr.com",
    "songsterr.com",
    "gprotab.net",
    "www.gprotab.net",
}

SUPPORTED_TAB_EXTENSIONS = (".gp", ".gp3", ".gp4", ".gp5", ".gpx", ".gtp", ".ptb")
LOCAL_TAB_EXTENSIONS = set(SUPPORTED_TAB_EXTENSIONS) | {".mid", ".midi"}
_GP_COMPATIBLE_MAGIC = (
    b"FICHIER GUITAR PRO v3",
    b"FICHIER GUITAR PRO v4",
    b"FICHIER GUITAR PRO L4",
    b"FICHIER GUITAR PRO v5",
    b"BCFZ",
    b"BCFS",
    b"PK\x03\x04",
)
_GP_LEGACY_MAGIC = (
    b"FICHIER GUITARE PRO v1",
    b"FICHIER GUITAR PRO v1",
    b"FICHIER GUITAR PRO v2",
)


load_dotenv()
if not os.getenv("MONGO_URI") and Path("production.env").exists():
    load_dotenv("production.env")

# ---------------------------------------------------------------------------
# Répertoires
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
PARTITIONS_DIR = BASE_DIR / "download"
PARTITIONS_DIR.mkdir(exist_ok=True)

app = Flask(__name__, static_folder=str(BASE_DIR), static_url_path="")

# ---------------------------------------------------------------------------
# Initialisation des services cloud
# ---------------------------------------------------------------------------

# Initialisation sécurisée avec valeur par défaut si non renseigné
KEEP_ALIVE_CHECK = int(os.getenv("KEEP_ALIVE_CHECK", "600"))
S3_URL           = os.getenv("S3_URL")
S3_KEY_ID        = os.getenv("S3_KEY_ID")
S3_KEY           = os.getenv("S3_KEY")
S3_REGION        = os.getenv("S3_REGION")
BUCKET_NAME      = os.getenv("S3_BUCKET")
MONGO_URI        = os.getenv("MONGO_URI")
MONGO_DBNAME     = os.getenv("MONGO_DBNAME", "GetMyPartition")
MONGO_COLLECTION_GPTAB_NAME = os.getenv("MONGO_COLLECTION_GPTAB_NAME", "GuitarProTab")
MONGO_COLLECTION_SEARCH = os.getenv("MONGO_COLLECTION_SEARCH_NAME", "LastSearch")

b2_client = None
try:
    if S3_URL and S3_KEY_ID and S3_KEY:
        b2_client = myguitarpro.create_b2_client(
            endpoint_url=S3_URL,
            key_id=S3_KEY_ID,
            application_key=S3_KEY,
            region_name=S3_REGION,
        )
except Exception as e:
    print(f"❌ Erreur lors de l'initialisation du client Backblaze B2 : {e}")
    b2_client = None

mongo_client            = None
mongo_db                = None
mongo_collection        = None
mongo_search_collection = None
try:
    if MONGO_URI:
        mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
        mongo_db = mongo_client[MONGO_DBNAME]
        mongo_collection = mongo_db[MONGO_COLLECTION_GPTAB_NAME]
        mongo_search_collection = mongo_db[MONGO_COLLECTION_SEARCH]
except Exception as e:
    print(f"❌ Erreur lors de l'initialisation du client MongoDB : {e}")
    mongo_client            = None
    mongo_db                = None
    mongo_collection        = None
    mongo_search_collection = None

# Injection des dépendances dans la source myguitarpro
myguitarpro.init(
    mongo_collection=mongo_collection,
    s3_client=b2_client,
    bucket_name=BUCKET_NAME,
)

# ---------------------------------------------------------------------------
# Registre des sources — ordre = ordre d'affichage dans l'interface
# Pour ajouter une source, l'insérer ici à la position souhaitée.
# ---------------------------------------------------------------------------
SOURCES: list = [
    songsterr,   # 1. Songsterr (source externe)
    myguitarpro, # 2. Bibliothèque personnelle (MongoDB + Backblaze B2)
    gprotab,     # 3. GProTab (catalogue communautaire)
]


# ---------------------------------------------------------------------------
# Keep-alive : ping MongoDB & Backblaze B2 toutes les N secondes (KEEP_ALIVE_CHECK)
# ---------------------------------------------------------------------------
def background_keep_alive():
    """
    Tâche de fond qui ping MongoDB et Backblaze B2 périodiquement
    avec un mécanisme de timeout pour éviter tout blocage.
    """
    while True:
        time.sleep(KEEP_ALIVE_CHECK)
        print("🔄 [Keep-Alive] Ping interne vers MongoDB et Backblaze B2...")

        if mongo_db is not None:
            try:
                mongo_db.command("ping")
                print("   -> MongoDB Atlas : OK")
            except Exception as e:
                print(f"   -> MongoDB Atlas Erreur (Timeout/Connexion) : {e}")

        if b2_client is not None and BUCKET_NAME:
            try:
                res = b2_client.list_objects_v2(Bucket=BUCKET_NAME, MaxKeys=1)
                key_count = res.get("KeyCount", len(res.get("Contents", []))) if isinstance(res, dict) else "OK"
                print(f"   -> Backblaze B2 Storage : OK (éléments: {key_count})")
            except Exception as e:
                print(f"   -> Backblaze B2 Storage Erreur (Exception levée) : {e}")


keep_alive_thread = threading.Thread(target=background_keep_alive, daemon=True)
keep_alive_thread.start()


# ---------------------------------------------------------------------------
# Routes statiques
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    """Sert l'interface web."""
    return send_from_directory(str(BASE_DIR), "index.html")


@app.route("/sw.js")
def service_worker():
    """Sert le Service Worker avec les en-têtes PWA appropriés."""
    response = send_from_directory(str(BASE_DIR), "sw.js")
    response.headers["Content-Type"] = "application/javascript"
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.route("/manifest.json")
def web_manifest():
    """Sert le manifeste PWA avec le Content-Type officiel."""
    response = send_from_directory(str(BASE_DIR), "manifest.json")
    response.headers["Content-Type"] = "application/manifest+json"
    response.headers["Cache-Control"] = "no-cache"
    return response


# ---------------------------------------------------------------------------
# Helpers internes
# ---------------------------------------------------------------------------

def _safe_resolve_in_dir(directory: Path, name: str) -> Path | None:
    """
    Résout un nom de fichier de manière sécurisée en s'assurant que le chemin
    résolu est strictement contenu dans `directory` (protection path traversal).
    Teste d'abord le nom brut, puis sa version URL-décodée.
    Retourne le chemin résolu ou None si introuvable / hors répertoire autorisé.
    """
    for candidate in [name, urllib.parse.unquote(name)]:
        resolved = (directory / os.path.basename(candidate)).resolve()
        try:
            resolved.relative_to(directory.resolve())
        except ValueError:
            continue  # Chemin hors du répertoire autorisé → refus
        if resolved.is_file():
            return resolved
    return None


def _validate_ssrf_url(url: str) -> bool:
    """
    Vérifie que l'URL cible appartient à un domaine autorisé (allowlist SSRF).
    Bloque les accès à localhost, IP privées et domaines non autorisés.
    Autorise :
      - Songsterr (*.songsterr.com, gp.songsterr.com)
      - Backblaze B2 Storage (*.backblazeb2.com ou host S3_URL)
    """
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        # Bloquer localhost et adresses IP privées / loopback
        if host in ("localhost", "127.0.0.1", "::1") or host.startswith("192.168.") \
                or host.startswith("10.") or host.startswith("172."):
            return False
        # Autoriser songsterr.com et tous ses sous-domaines (*.songsterr.com, gp.songsterr.com...)
        if host == "songsterr.com" or host.endswith(".songsterr.com"):
            return True
        # Autoriser gprotab.net et tous ses sous-domaines (*.gprotab.net)
        if host == "gprotab.net" or host.endswith(".gprotab.net"):
            return True
        # Autoriser Backblaze B2 Storage (bibliothèque personnelle)
        if host.endswith(".backblazeb2.com"):
            return True
        if S3_URL:
            s3_host = (urllib.parse.urlparse(S3_URL).hostname or "").lower()
            if s3_host and host == s3_host:
                return True
        return host in _ALLOWED_GP_HOSTS
    except Exception:
        return False


def _get_source(source_id: str):
    """Retourne le module source correspondant à l'identifiant, ou None."""
    for src in SOURCES:
        if src.SOURCE_ID == source_id:
            return src
    return None


def _parse_id(song_id: str, source_id: str):
    """
    Songsterr attend un entier ; les autres sources travaillent avec des chaînes.
    """
    if source_id == songsterr.SOURCE_ID and song_id.isdigit():
        return int(song_id)
    return song_id


def _resolve_tab_extension(details: dict, source_url: str, song_id: str) -> str:
    """Résout l'extension normalisée d'une partition parmi les formats supportés."""
    raw_ext = (details.get("ext") or "").strip().lower()
    if raw_ext:
        if not raw_ext.startswith("."):
            raw_ext = f".{raw_ext}"
        if raw_ext in SUPPORTED_TAB_EXTENSIONS:
            return raw_ext

    url_path = urllib.parse.urlparse(source_url).path
    path_ext = Path(url_path).suffix.lower()
    if path_ext in SUPPORTED_TAB_EXTENSIONS:
        return path_ext

    lower_url = source_url.lower()
    for candidate in (".gp5", ".gp4", ".gp3", ".gpx", ".gtp", ".ptb", ".gp"):
        if candidate in lower_url:
            return candidate

    song_ext = Path(str(song_id)).suffix.lower()
    if song_ext in SUPPORTED_TAB_EXTENSIONS:
        return song_ext

    return raw_ext or path_ext or ".gp"


def _build_tab_filename(source, details: dict, ext: str) -> str:
    """Construit un nom de fichier propre à partir des métadonnées et de l'extension."""
    artist_clean = source.clean_filename(details.get("artist", ""))
    title_clean = source.clean_filename(details.get("title", ""))
    if artist_clean and title_clean:
        base_name = f"{artist_clean}_{title_clean}"
    else:
        base_name = artist_clean or title_clean or "partition"
    return f"{base_name}{ext}"


def _is_alphatab_compatible(content: bytes, ext: str) -> bool:
    """Indique si le contenu/format est compatible avec le lecteur web alphaTab."""
    norm_ext = (ext or "").lower()
    head = content[:64] if content else b""

    if any(sig in head for sig in _GP_COMPATIBLE_MAGIC):
        return True
    if head.startswith(b"ptab") or norm_ext == ".ptb":
        return False
    if any(sig in head for sig in _GP_LEGACY_MAGIC):
        return False
    if norm_ext in (".mid", ".midi"):
        return False
    return True


def record_search(artist: str, title: str, search_term: str):
    """
    Enregistre la recherche effectuée dans la collection LastSearch de MongoDB.
    Met à jour la date et incrémente le compteur sans créer de doublon.
    """
    if mongo_search_collection is None:
        return
    try:
        clean_artist = (artist or "").strip()
        clean_title  = (title or "").strip()
        clean_term   = (search_term or "").strip()

        if not clean_term:
            return

        # Libellé lisible pour les tags de suggestion
        display_label = f"{clean_artist} - {clean_title}" if clean_artist and clean_title else (clean_artist or clean_title or clean_term)

        # Clé unique pour dédupliquer proprement
        if clean_artist and clean_title:
            search_key = f"{clean_artist.lower()}__{clean_title.lower()}"
        else:
            search_key = clean_term.lower()

        mongo_search_collection.update_one(
            {"search_key": search_key},
            {
                "$set": {
                    "search_key": search_key,
                    "artist": clean_artist,
                    "title": clean_title,
                    "query": clean_term,
                    "display": display_label,
                    "updated_at": datetime.now(timezone.utc),
                },
                "$inc": {"count": 1}
            },
            upsert=True
        )
    except Exception as e:
        print(f"⚠️ [Mongo LastSearch] Erreur d'enregistrement : {e}")


# ---------------------------------------------------------------------------
# Routes API
# ---------------------------------------------------------------------------

@app.route("/api/healthcheck", methods=["GET"])
def api_healthcheck():
    """
    Retourne une 200 OK pour cron-job.org / Uptime Kuma.
    """
    return jsonify({"success": True, "status": "OK"})


@app.route("/api/recent-searches", methods=["GET"])
def api_recent_searches():
    """
    Retourne les 20 dernières recherches enregistrées dans MongoDB,
    triées de la plus récente à la plus ancienne.
    """
    if mongo_search_collection is None:
        return jsonify({"success": True, "searches": []})

    try:
        cursor = mongo_search_collection.find(
            {},
            {"_id": 0, "artist": 1, "title": 1, "query": 1, "display": 1}
        ).sort("updated_at", -1).limit(20)

        searches = list(cursor)
        return jsonify({"success": True, "searches": searches})
    except Exception as e:
        return jsonify({"success": False, "error": f"Erreur lors de la récupération des recherches : {e}"}), 500


@app.route("/api/search", methods=["GET"])
def api_search():
    """
    Recherche des morceaux sur toutes les sources actives en parallèle.
    Les résultats sont regroupés par source, dans l'ordre du registre SOURCES.
    Chaque groupe porte un label et un identifiant de source.
    """
    query  = request.args.get("q", "").strip()
    artist = request.args.get("artist", "").strip()
    title  = request.args.get("title", "").strip()

    search_term = query or f"{artist} {title}".strip()
    if not search_term:
        return jsonify({"success": False, "error": "Veuillez fournir un nom d'artiste ou un titre"}), 400

    # Enregistrement asynchrone de la recherche pour ne pas impacter la réactivité
    threading.Thread(target=record_search, args=(artist, title, search_term), daemon=True).start()

    # Interrogation parallèle de toutes les sources
    results_by_source: dict[str, list] = {}
    errors_by_source:  dict[str, str]  = {}

    def _search_source(source):
        try:
            hits = source.search_songs(search_term)
            # Garantit que chaque résultat porte l'identifiant de sa source
            for hit in hits:
                hit.setdefault("source", source.SOURCE_ID)
            return source.SOURCE_ID, hits, None
        except Exception as e:
            return source.SOURCE_ID, [], str(e)

    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        futures = {pool.submit(_search_source, src): src for src in SOURCES}
        for future in as_completed(futures):
            source_id, hits, error = future.result()
            results_by_source[source_id] = hits
            if error:
                errors_by_source[source_id] = error

    # Reconstruction dans l'ordre du registre
    ordered_groups = [
        {
            "source_id":    src.SOURCE_ID,
            "source_label": src.SOURCE_LABEL,
            "results":      results_by_source.get(src.SOURCE_ID, []),
            "error":        errors_by_source.get(src.SOURCE_ID),
        }
        for src in SOURCES
    ]

    return jsonify({
        "success": True,
        "query":   search_term,
        "groups":  ordered_groups,
    })


@app.route("/api/song", methods=["GET"])
def api_song():
    """Récupère les détails d'un morceau depuis la source indiquée."""
    song_id   = request.args.get("id", "").strip()
    source_id = request.args.get("source", songsterr.SOURCE_ID).strip()

    if not song_id:
        return jsonify({"success": False, "error": "ID de morceau manquant"}), 400

    source = _get_source(source_id)
    if source is None:
        return jsonify({"success": False, "error": f"Source inconnue : {source_id!r}"}), 400

    parsed_id = _parse_id(song_id, source_id)

    try:
        details = source.get_song_gp_source(parsed_id)
        return jsonify({"success": True, "details": details})
    except Exception as e:
        return jsonify({"success": False, "error": f"Erreur de récupération : {str(e)}"}), 500


@app.route("/api/check", methods=["GET"])
def api_check():
    """Vérifie si une partition Guitar Pro est disponible pour un morceau."""
    song_id   = request.args.get("id", "").strip()
    source_id = request.args.get("source", songsterr.SOURCE_ID).strip()

    if not song_id:
        return jsonify({"success": False, "error": "ID de morceau manquant"}), 400

    source    = _get_source(source_id)
    parsed_id = _parse_id(song_id, source_id)

    try:
        details = source.get_song_gp_source(parsed_id)
        return jsonify({
            "success":    True,
            "available":  True,
            "song_id":    song_id,
            "source_url": details.get("source_url"),
        })
    except Exception as e:
        return jsonify({
            "success":   True,
            "available": False,
            "song_id":   song_id,
            "error":     str(e),
        })


@app.route("/api/download", methods=["GET", "POST"])
def api_download():
    """
    Télécharge le fichier GP depuis la source indiquée,
    le sauvegarde dans PARTITIONS_DIR et le renvoie au navigateur.
    """
    if request.method == "POST":
        data      = request.get_json(silent=True) or {}
        song_id   = str(data.get("id",     "")).strip()
        source_id = str(data.get("source", songsterr.SOURCE_ID)).strip()
    else:
        song_id   = request.args.get("id",     "").strip()
        source_id = request.args.get("source", songsterr.SOURCE_ID).strip()

    if not song_id:
        return jsonify({"success": False, "error": "ID de morceau manquant"}), 400

    source    = _get_source(source_id)
    if source is None:
        return jsonify({"success": False, "error": f"Source inconnue : {source_id!r}"}), 400

    parsed_id = _parse_id(song_id, source_id)

    try:
        details    = source.get_song_gp_source(parsed_id)
        source_url = details["source_url"]

        ext         = _resolve_tab_extension(details, source_url, song_id)
        filename    = _build_tab_filename(source, details, ext)
        target_path = PARTITIONS_DIR / filename

        # Validation SSRF avant tout téléchargement
        if not _validate_ssrf_url(source_url):
            return jsonify({"success": False, "error": "URL source non autorisée"}), 403

        if hasattr(source, "get_file_bytes") and details.get("reconstruct"):
            content, gen_filename = source.get_file_bytes(parsed_id)
            if gen_filename:
                filename = gen_filename
                ext = Path(filename).suffix.lower() or ext
                target_path = PARTITIONS_DIR / filename
            target_path.write_bytes(content)
        else:
            source.download_gp_file(source_url, target_path)

        if request.args.get("direct") == "1":
            return send_file(
                str(target_path),
                as_attachment=True,
                download_name=filename,
                mimetype="application/octet-stream",
            )

        return jsonify({
            "success":  True,
            "filename": filename,
            "ext":      ext,
            "path":     str(target_path),
            "details":  details,
        })
    except Exception as e:
        return jsonify({"success": False, "error": f"Erreur de téléchargement : {str(e)}"}), 500


@app.route("/api/local-files", methods=["GET"])
def api_local_files():
    """Liste les fichiers de partitions présents dans le dossier de téléchargement."""
    try:
        files = [
            {
                "name":     f.name,
                "ext":      f.suffix.lower(),
                "size":     f.stat().st_size,
                "modified": f.stat().st_mtime,
            }
            for f in PARTITIONS_DIR.glob("*.*")
            if f.suffix.lower() in LOCAL_TAB_EXTENSIONS
        ]
        files.sort(key=lambda x: x["modified"], reverse=True)
        return jsonify({"success": True, "files": files})
    except Exception as e:
        return jsonify({"success": False, "error": f"Erreur lors du scan : {str(e)}"}), 500


@app.route("/api/local-download", methods=["GET"])
def api_local_download():
    """Télécharge un fichier déjà présent dans le dossier de téléchargement."""
    filename  = request.args.get("file", "").strip()
    if not filename:
        return jsonify({"success": False, "error": "Nom de fichier manquant"}), 400

    target = _safe_resolve_in_dir(PARTITIONS_DIR, filename)
    if target is None:
        return jsonify({"success": False, "error": "Fichier introuvable"}), 404

    return send_file(
        str(target),
        as_attachment=True,
        download_name=target.name,
        mimetype="application/octet-stream",
    )


@app.route("/api/tab-file", methods=["GET"])
def api_tab_file():
    """
    Sert le contenu binaire d'une partition Guitar Pro (pour le lecteur alphaTab ou le téléchargement),
    évitant tout problème de restriction CORS ou d'accès à un bucket privé Backblaze B2.
    """
    is_download = request.args.get("download") == "1"
    source_id = request.args.get("source", "").strip()

    # Source locale (fichier dans le dossier download/)
    if source_id == "local":
        filename = request.args.get("file", "").strip()
        if not filename:
            return jsonify({"success": False, "error": "Nom de fichier manquant"}), 400
        target = _safe_resolve_in_dir(PARTITIONS_DIR, filename)
        if target is None:
            return jsonify({"success": False, "error": "Fichier local introuvable"}), 404
        ext = target.suffix.lower()
        content = target.read_bytes()
        resp = send_file(
            io.BytesIO(content),
            mimetype="application/octet-stream",
            as_attachment=is_download,
            download_name=target.name,
        )
        resp.headers["X-Tab-Ext"] = ext
        resp.headers["X-AlphaTab-Supported"] = "1" if _is_alphatab_compatible(content, ext) else "0"
        return resp

    song_id = request.args.get("id", "").strip()
    if not song_id:
        return jsonify({"success": False, "error": "ID de partition manquant"}), 400

    source = _get_source(source_id)
    if source is None:
        return jsonify({"success": False, "error": f"Source inconnue : {source_id!r}"}), 400

    parsed_id = _parse_id(song_id, source_id)

    try:
        if source_id == myguitarpro.SOURCE_ID:
            content, filename = myguitarpro.get_file_bytes(parsed_id)
        else:
            # Source externe (ex: Songsterr, GProTab)
            details = source.get_song_gp_source(parsed_id)
            source_url = details["source_url"]

            # Si la source prend en charge la reconstruction directe en mémoire
            if hasattr(source, "get_file_bytes") and details.get("reconstruct"):
                content, gen_filename = source.get_file_bytes(parsed_id)
                if gen_filename:
                    filename = gen_filename
                else:
                    ext = _resolve_tab_extension(details, source_url, song_id)
                    filename = _build_tab_filename(source, details, ext)
            else:
                ext = _resolve_tab_extension(details, source_url, song_id)
                filename = _build_tab_filename(source, details, ext)

                req_headers = {"User-Agent": getattr(source, "USER_AGENT", "GetMyPartition/1.0")}
                if hasattr(source, "REFERER") and source.REFERER:
                    req_headers["Referer"] = source.REFERER

                req = urllib.request.Request(
                    source_url,
                    headers=req_headers
                )
                if not _validate_ssrf_url(source_url):
                    return jsonify({"success": False, "error": "URL source non autorisée"}), 403
                with urllib.request.urlopen(req, timeout=20) as resp:
                    content = resp.read()

        ext = Path(filename).suffix.lower()
        resp = send_file(
            io.BytesIO(content),
            mimetype="application/octet-stream",
            as_attachment=is_download,
            download_name=filename,
        )
        resp.headers["X-Tab-Ext"] = ext
        resp.headers["X-AlphaTab-Supported"] = "1" if _is_alphatab_compatible(content, ext) else "0"
        return resp
    except Exception as e:
        return jsonify({"success": False, "error": f"Impossible de charger la partition : {str(e)}"}), 500


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", 8080))
    print(f"🎸 Serveur Flask démarré sur : http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
