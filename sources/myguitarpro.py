#!/usr/bin/env python3
"""
Source : bibliothèque personnelle Guitar Pro.
Expose la même interface que songsterr.py pour être utilisée
de manière interchangeable par l'orchestrateur dans app.py.

Dépendances : pymongo, boto3 (injectées depuis app.py via init())
"""

import contextlib
import re
import urllib.request
import urllib.parse
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration – remplie à l'initialisation par app.py
# ---------------------------------------------------------------------------
_mongo_collection = None
_s3_client        = None
_bucket_name      = None

SOURCE_ID    = "mygppro"         # identifiant unique de la source
SOURCE_LABEL = "Ma bibliothèque" # libellé affiché dans l'interface


def _extract_b2_region(endpoint_url: str) -> str | None:
    """Extrait la région Backblaze B2 depuis une URL S3 (ex: s3.eu-central-003.backblazeb2.com)."""
    hostname = (urllib.parse.urlparse(endpoint_url).hostname or "").lower()
    match = re.match(r"^(?:.+\.)?s3\.([a-z0-9-]+)\.backblazeb2\.com$", hostname)
    return match.group(1) if match else None


def create_b2_client(
    endpoint_url: str,
    key_id: str,
    application_key: str,
    region_name: str | None = None,
):
    """
    Crée un client boto3 S3 configuré pour Backblaze B2.
    Gère la signature SigV4 et la compatibilité des checksums boto3 >= 1.36.
    """
    import boto3
    from botocore.config import Config

    resolved_region = region_name or _extract_b2_region(endpoint_url)
    config_kwargs = {
        "signature_version": "s3v4",
        "connect_timeout": 10,
        "read_timeout": 30,
    }
    try:
        config = Config(
            **config_kwargs,
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
    except TypeError:
        config = Config(**config_kwargs)

    client_kwargs = {
        "endpoint_url": endpoint_url,
        "aws_access_key_id": key_id,
        "aws_secret_access_key": application_key,
        "config": config,
    }
    if resolved_region:
        client_kwargs["region_name"] = resolved_region

    client = boto3.client("s3", **client_kwargs)

    # Backblaze B2 coupe parfois la connexion TLS sur l'en-tête Expect: 100-continue lors des uploads
    def _strip_expect_header(request, **kwargs):
        request.headers.pop("Expect", None)

    client.meta.events.register("before-send.s3.PutObject", _strip_expect_header)
    client.meta.events.register("before-send.s3.UploadPart", _strip_expect_header)

    return client


def init(mongo_collection, s3_client, bucket_name: str):
    """
    Initialise la source avec les clients déjà instanciés dans app.py.
    À appeler une seule fois au démarrage.
    """
    global _mongo_collection, _s3_client, _bucket_name
    _mongo_collection = mongo_collection
    _s3_client        = s3_client
    _bucket_name      = bucket_name


def is_available() -> bool:
    """Retourne True si la source est correctement configurée."""
    return all([_mongo_collection is not None,
                _s3_client        is not None,
                _bucket_name])


def make_fuzzy_regex(term: str) -> str:
    """
    Construit une expression régulière tolérante aux accents,
    aux différents types d'apostrophes (droite ' ou courbe ’),
    et aux séparateurs (espaces, tirets, underscores).
    """
    char_map = {
        "a": "[aàâäáãåAÀÂÄÁÃÅ]",
        "à": "[aàâäáãåAÀÂÄÁÃÅ]",
        "â": "[aàâäáãåAÀÂÄÁÃÅ]",
        "ä": "[aàâäáãåAÀÂÄÁÃÅ]",
        "e": "[eéèêëEÉÈÊË]",
        "é": "[eéèêëEÉÈÊË]",
        "è": "[eéèêëEÉÈÊË]",
        "ê": "[eéèêëEÉÈÊË]",
        "ë": "[eéèêëEÉÈÊË]",
        "i": "[iîïíIÎÏÍ]",
        "î": "[iîïíIÎÏÍ]",
        "ï": "[iîïíIÎÏÍ]",
        "o": "[oôöóõOÔÖÓÕ]",
        "ô": "[oôöóõOÔÖÓÕ]",
        "ö": "[oôöóõOÔÖÓÕ]",
        "u": "[uùûüúUÙÛÜÚ]",
        "ù": "[uùûüúUÙÛÜÚ]",
        "û": "[uùûüúUÙÛÜÚ]",
        "ü": "[uùûüúUÙÛÜÚ]",
        "c": "[cçCÇ]",
        "ç": "[cçCÇ]",
        "n": "[nñNÑ]",
        "'": "['’`]",
        "’": "['’`]",
        "`": "['’`]",
    }
    pattern_parts = []
    for ch in term:
        lower = ch.lower()
        if lower in char_map:
            pattern_parts.append(char_map[lower])
        elif ch in (" ", "_", "-"):
            pattern_parts.append(r"[\s_\-]+")
        else:
            pattern_parts.append(re.escape(ch))
    return "".join(pattern_parts)


def _find_song_doc(song_id: str):
    """
    Recherche un document par storage_path ou filename,
    en testant aussi la version URL-décodée pour supporter
    les caractères spéciaux, apostrophes et accents.
    """
    if _mongo_collection is None:
        return None

    # 1. Test direct storage_path
    doc = _mongo_collection.find_one({"storage_path": song_id})
    if doc:
        return doc

    # 2. Test direct filename
    doc = _mongo_collection.find_one({"filename": song_id})
    if doc:
        return doc

    # 3. Test version URL-décodée
    decoded = urllib.parse.unquote(song_id)
    if decoded != song_id:
        doc = _mongo_collection.find_one({"storage_path": decoded})
        if doc:
            return doc
        doc = _mongo_collection.find_one({"filename": decoded})
        if doc:
            return doc

    return None


# ---------------------------------------------------------------------------
# Interface commune (mirror de songsterr.py)
# ---------------------------------------------------------------------------

def search_songs(query: str) -> list[dict]:
    """
    Recherche des morceaux dans la collection MongoDB.
    Gère les accents, apostrophes et caractères spéciaux.
    """
    if not is_available():
        return []

    terms = query.strip().split()
    if not terms:
        return []

    # Chaque terme doit être présent dans artist, title OU filename (insensible à la casse et aux accents)
    conditions = []
    for term in terms:
        regex_pattern = make_fuzzy_regex(term)
        pattern = re.compile(regex_pattern, re.IGNORECASE)
        conditions.append({
            "$or": [
                {"metadata.artist": {"$regex": pattern}},
                {"metadata.title":  {"$regex": pattern}},
                {"filename":        {"$regex": pattern}},
                {"storage_path":    {"$regex": pattern}},
            ]
        })

    mongo_filter = {"$and": conditions} if len(conditions) > 1 else conditions[0]

    cursor = _mongo_collection.find(
        mongo_filter,
        {"storage_path": 1, "filename": 1, "metadata": 1}
    ).limit(40)

    results = []
    for doc in cursor:
        meta = doc.get("metadata", {})
        ext = Path(doc.get("filename") or doc["storage_path"]).suffix.lower()
        results.append({
            "songId": doc["storage_path"],   # sert d'identifiant unique
            "artist": meta.get("artist", ""),
            "title":  meta.get("title",  ""),
            "album":  meta.get("album",  ""),
            "ext":    ext,
            "source": SOURCE_ID,
            "tracks": meta.get("tracks", []) if meta else [],
        })

    return results


def get_song_gp_source(song_id: str) -> dict:
    """
    Récupère l'URL présignée Backblaze B2 (S3) du fichier Guitar Pro correspondant
    au storage_path ou filename (song_id).
    """
    if not is_available():
        raise RuntimeError("La source Ma bibliothèque n'est pas disponible (MongoDB/Backblaze B2 non configuré).")

    doc = _find_song_doc(song_id)
    if not doc:
        raise ValueError(f"Partition introuvable en base pour l'identifiant : {song_id!r}")

    storage_path = doc.get("storage_path") or song_id
    meta = doc.get("metadata", {})

    # Génération d'une URL présignée temporaire (5 minutes)
    signed_url = _s3_client.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": _bucket_name, "Key": storage_path},
        ExpiresIn=300,
    )
    if not signed_url:
        raise RuntimeError(f"Impossible de générer l'URL présignée pour : {storage_path!r}")

    ext = Path(doc.get("filename") or storage_path).suffix.lower() or ".gp"

    return {
        "song_id":    storage_path,
        "artist":     meta.get("artist", ""),
        "title":      meta.get("title",  ""),
        "ext":        ext,
        "source_url": signed_url,
        "source":     SOURCE_ID,
        "tracks":     meta.get("tracks", []),
    }


def download_gp_file(source_url: str, output_path: Path) -> Path:
    """
    Télécharge le fichier Guitar Pro depuis l'URL présignée Backblaze B2
    et le sauvegarde sur disque.
    """
    req = urllib.request.Request(source_url, headers={"User-Agent": "GetMyPartition/1.0"})
    with urllib.request.urlopen(req, timeout=30) as response:
        content = response.read()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "wb") as f:
        f.write(content)

    return output_path


def _read_object_bytes(key: str) -> bytes:
    """Lit les octets d'un objet Backblaze B2 (S3) en fermant proprement le flux."""
    response = _s3_client.get_object(Bucket=_bucket_name, Key=key)
    with contextlib.closing(response["Body"]) as body:
        return body.read()


def get_file_bytes(song_id: str) -> tuple[bytes, str]:
    """
    Télécharge et retourne les octets du fichier Guitar Pro depuis Backblaze B2 ainsi que son nom de fichier.
    """
    if not is_available():
        raise RuntimeError("La source Ma bibliothèque n'est pas disponible (MongoDB/Backblaze B2 non configuré).")

    doc = _find_song_doc(song_id)
    storage_path = doc.get("storage_path") if doc else song_id

    # Récupération du meilleur nom de fichier avec vrais accents et apostrophes
    if doc and doc.get("filename"):
        filename = doc["filename"]
    else:
        filename = Path(storage_path).name
        if doc:
            meta = doc.get("metadata", {})
            artist = clean_filename(meta.get("artist", ""))
            title = clean_filename(meta.get("title", ""))
            ext = Path(storage_path).suffix or ".gp"
            if artist and title:
                filename = f"{artist}_{title}{ext}"

    # Récupération directe depuis Backblaze B2 Storage (API S3)
    try:
        content = _read_object_bytes(storage_path)
        return content, filename
    except Exception:
        # Fallback 1 : essayer unquoted storage_path
        unquoted = urllib.parse.unquote(storage_path)
        if unquoted != storage_path:
            try:
                content = _read_object_bytes(unquoted)
                return content, filename
            except Exception:
                pass

        # Fallback 2 : via URL présignée si le download direct échoue
        signed_info = get_song_gp_source(storage_path)
        req = urllib.request.Request(signed_info["source_url"], headers={"User-Agent": "GetMyPartition/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            content = resp.read()
        return content, filename


def clean_filename(s: str) -> str:
    """
    Nettoie une chaîne pour en faire un nom de fichier valide,
    en préservant les accents, apostrophes et caractères valides.
    """
    if not s:
        return ""
    # Supprime uniquement les caractères interdits sur les systèmes de fichiers et contrôles HTTP
    cleaned = re.sub(r'[\r\n\t\x00-\x1f\\/*?:"<>|]', "", str(s)).strip()
    cleaned = re.sub(r'\s+', '_', cleaned)
    cleaned = re.sub(r'_+', '_', cleaned)
    return cleaned