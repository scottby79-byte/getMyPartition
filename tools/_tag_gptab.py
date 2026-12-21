import contextlib
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path
import guitarpro
import tempfile
from pymongo import MongoClient
from dotenv import load_dotenv

# Résolution de la racine du projet (un niveau au-dessus du dossier tools/)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from sources.myguitarpro import create_b2_client

load_dotenv(_PROJECT_ROOT / ".env")
if not os.getenv("MONGO_URI") and (_PROJECT_ROOT / "production.env").exists():
    load_dotenv(_PROJECT_ROOT / "production.env")

# --- CONFIGURATION ---
S3_URL          = os.getenv("S3_URL")
S3_KEY_ID       = os.getenv("S3_KEY_ID")
S3_KEY          = os.getenv("S3_KEY")
S3_REGION       = os.getenv("S3_REGION")
BUCKET_NAME     = os.getenv("S3_BUCKET")
MONGO_URI       = os.getenv("MONGO_URI")
DB_NAME         = os.getenv("MONGO_DBNAME", "GetMyPartition")
COLLECTION_NAME = os.getenv("MONGO_COLLECTION_GPTAB_NAME", "GuitarProTab")

# Initialisation des clients
if not all([S3_URL, S3_KEY_ID, S3_KEY, BUCKET_NAME]):
    raise RuntimeError(
        "Variables S3 manquantes : S3_URL, S3_KEY_ID, S3_KEY, S3_BUCKET"
    )
b2_client = create_b2_client(
    endpoint_url=S3_URL,
    key_id=S3_KEY_ID,
    application_key=S3_KEY,
    region_name=S3_REGION,
)
mongo_client = MongoClient(MONGO_URI)
db = mongo_client[DB_NAME]
collection = db[COLLECTION_NAME]

def safe_parse_guitarpro(file_path: str):
    """Tente de parser la tablature avec plusieurs encodages pour gérer les accents."""
    for enc in ('cp1252', 'utf-8', 'latin-1'):
        try:
            return guitarpro.parse(str(file_path), encoding=enc)
        except Exception:
            continue
    return None

def _read_object_bytes(key: str) -> bytes:
    """Lit les octets d'un objet Backblaze B2 (S3) en fermant proprement le flux."""
    response = b2_client.get_object(Bucket=BUCKET_NAME, Key=key)
    with contextlib.closing(response["Body"]) as body:
        return body.read()

def download_file_bytes(storage_path: str) -> bytes:
    """Télécharge les octets d'un fichier avec gestion des chemins encodés et fallback URL présignée."""
    # 1. Tentative directe
    try:
        return _read_object_bytes(storage_path)
    except Exception:
        pass

    # 2. Tentative avec unquote
    unquoted = urllib.parse.unquote(storage_path)
    if unquoted != storage_path:
        try:
            return _read_object_bytes(unquoted)
        except Exception:
            pass

    # 3. Fallback via URL présignée
    signed_url = b2_client.generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": BUCKET_NAME, "Key": storage_path},
        ExpiresIn=120,
    )
    if signed_url:
        req = urllib.request.Request(signed_url, headers={"User-Agent": "GetMyPartition/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()

    raise RuntimeError(f"Fichier introuvable sur Backblaze B2 pour {storage_path}")

def migrate_tracks():
    documents = collection.find({})
    count = 0
    
    for doc in documents:
        doc_id = doc["_id"]
        storage_path = doc.get("storage_path")
        
        if not storage_path:
            print(f"Skipping doc {doc_id}: pas de storage_path")
            continue
            
        print(f"Traitement de : {storage_path}...")
        
        try:
            # 1. Télécharger le fichier binaire depuis le bucket privé Backblaze B2
            res = download_file_bytes(storage_path)
            
            if not res:
                print(f"  -> Fichier vide sur Backblaze B2 pour {storage_path}")
                continue
                
            # 2. Utiliser un fichier temporaire pour que guitarpro puisse le parser proprement
            ext = Path(storage_path).suffix or ".gp"
            with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
                tmp.write(res)
                tmp_path = tmp.name
                
            try:
                # 3. Parser la tablature avec la lib python guitarpro (multi-encodage)
                song = safe_parse_guitarpro(tmp_path)
                if not song:
                    print(f"  -> Impossible de parser la partition {storage_path}")
                    continue
                
                # Extraire les pistes sous forme de liste de dictionnaires
                tracks_list = []
                for index, track in enumerate(getattr(song, 'tracks', [])):
                    raw_name = getattr(track, 'name', '')
                    if isinstance(raw_name, bytes):
                        for enc in ('utf-8', 'cp1252', 'latin-1'):
                            try:
                                track_name = raw_name.decode(enc)
                                break
                            except UnicodeDecodeError:
                                continue
                        else:
                            track_name = raw_name.decode('latin-1', errors='replace')
                    else:
                        track_name = str(raw_name)

                    tracks_list.append({
                        "index": index,
                        "name": track_name.strip() if track_name else f"Piste {index + 1}"
                    })
                
                # 4. Mettre à jour le document MongoDB avec le nouveau tableau tracks
                collection.update_one(
                    {"_id": doc_id},
                    {"$set": {"metadata.tracks": tracks_list}}
                )
                
                count += 1
                print(f"  -> Succès : {len(tracks_list)} piste(s) ajoutée(s).")
                
            finally:
                # Nettoyage du fichier temporaire
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                    
        except Exception as e:
            print(f"  -> Erreur sur {storage_path} : {e}")
            
    print(f"\nMigration terminée ! {count} documents mis à jour avec succès.")

if __name__ == "__main__":
    migrate_tracks()