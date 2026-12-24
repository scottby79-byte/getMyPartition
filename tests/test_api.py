"""
Tests unitaires pour l'application GetMyPartition.

Tous les appels aux services externes (Songsterr, MongoDB Atlas, Backblaze B2 Storage,
requêtes réseau sortantes urllib) sont bouchonnés (mockés) pour garantir des tests :
  - Déterministes (aucun besoin de réseau ni de clés API)
  - Ultra-rapides (< 1 seconde)
  - Isolés (aucun impact sur les données réelles)

Exécution :
  python3 -m unittest discover -s tests
  # ou si pytest est installé :
  pytest tests/
"""

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Assurer que la racine du projet est dans le sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app


class BaseTestCase(unittest.TestCase):
    """Classe de base configurant le client de test Flask et un dossier temporaire."""

    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()

        # Dossier de téléchargement temporaire isolé pour les tests
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_partitions_dir = app.PARTITIONS_DIR
        app.PARTITIONS_DIR = Path(self.temp_dir.name)

    def tearDown(self):
        app.PARTITIONS_DIR = self.original_partitions_dir
        self.temp_dir.cleanup()


class TestStaticRoutes(BaseTestCase):
    """Vérification des routes statiques et PWA."""

    def test_index_route(self):
        """GET / doit renvoyer l'interface index.html."""
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"GetMyPartition", response.data)

    def test_service_worker_headers(self):
        """GET /sw.js doit retourner du JavaScript avec les en-têtes PWA spécifiques."""
        response = self.client.get("/sw.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/javascript", response.headers.get("Content-Type", ""))
        self.assertEqual(response.headers.get("Service-Worker-Allowed"), "/")

    def test_manifest_headers(self):
        """GET /manifest.json doit retourner le JSON avec le MIME officiel PWA."""
        response = self.client.get("/manifest.json")
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/manifest+json", response.headers.get("Content-Type", ""))
        data = response.get_json()
        self.assertIsNotNone(data)
        self.assertIn("icons", data)

    def test_healthcheck(self):
        """GET /api/healthcheck doit renvoyer 200 OK pour le monitoring."""
        response = self.client.get("/api/healthcheck")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data.get("status"), "OK")


class TestRecentSearchesAPI(BaseTestCase):
    """Tests pour l'endpoint /api/recent-searches avec bouchon MongoDB."""

    def test_recent_searches_with_mock_db(self):
        """Vérifie la restitution des recherches avec bouchon MongoDB."""
        fake_searches = [
            {"artist": "Nirvana", "title": "Smells Like Teen Spirit", "display": "Nirvana - Smells Like Teen Spirit"},
            {"artist": "The Offspring", "title": "The Kids Aren't Alright", "display": "The Offspring - The Kids Aren't Alright"},
        ]

        mock_cursor = MagicMock()
        mock_cursor.sort.return_value = mock_cursor
        mock_cursor.limit.return_value = fake_searches
        mock_cursor.__iter__.return_value = iter(fake_searches)

        mock_collection = MagicMock()
        mock_collection.find.return_value = mock_cursor

        with patch.object(app, "mongo_search_collection", mock_collection):
            response = self.client.get("/api/recent-searches")
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertTrue(data.get("success"))
            self.assertEqual(len(data.get("searches")), 2)
            self.assertEqual(data["searches"][0]["artist"], "Nirvana")

    def test_recent_searches_when_no_db(self):
        """Si MongoDB n'est pas initialisé, doit renvoyer une liste vide sans planter."""
        with patch.object(app, "mongo_search_collection", None):
            response = self.client.get("/api/recent-searches")
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertTrue(data.get("success"))
            self.assertEqual(data.get("searches"), [])


class TestSearchAPI(BaseTestCase):
    """Tests de recherche multi-sources (/api/search)."""

    def test_search_missing_parameters(self):
        """Une recherche vide sans terme doit renvoyer 400 Bad Request."""
        response = self.client.get("/api/search")
        self.assertEqual(response.status_code, 400)
        data = response.get_json()
        self.assertFalse(data.get("success"))

    @patch("sources.gprotab.search_songs")
    @patch("sources.songsterr.search_songs")
    @patch("sources.myguitarpro.search_songs")
    def test_search_nominal(self, mock_mygppro_search, mock_songsterr_search, mock_gprotab_search):
        """Recherche nominale avec bouchons sur toutes les sources externes."""
        mock_songsterr_search.return_value = [
            {"songId": 123, "artist": "Metallica", "title": "Enter Sandman"}
        ]
        mock_mygppro_search.return_value = [
            {"songId": "track_456.gp5", "artist": "Metallica", "title": "Master of Puppets"}
        ]
        mock_gprotab_search.return_value = [
            {"songId": "/en/tabs/metallica/one", "artist": "Metallica", "title": "One"}
        ]

        response = self.client.get("/api/search?q=metallica")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data.get("query"), "metallica")
        self.assertEqual(len(data.get("groups")), 3)

        # Vérifier que les résultats de chaque source sont bien présents
        group_sources = {g["source_id"]: g["results"] for g in data["groups"]}
        self.assertEqual(len(group_sources["songsterr"]), 1)
        self.assertEqual(group_sources["songsterr"][0]["title"], "Enter Sandman")
        self.assertEqual(len(group_sources["mygppro"]), 1)
        self.assertEqual(group_sources["mygppro"][0]["title"], "Master of Puppets")
        self.assertEqual(len(group_sources["gprotab"]), 1)
        self.assertEqual(group_sources["gprotab"][0]["title"], "One")

    @patch("sources.gprotab.search_songs")
    @patch("sources.songsterr.search_songs")
    @patch("sources.myguitarpro.search_songs")
    def test_search_partial_failure_resilience(self, mock_mygppro_search, mock_songsterr_search, mock_gprotab_search):
        """Si une source lève une erreur, les autres sources continuent et l'API ne plante pas."""
        mock_songsterr_search.side_effect = RuntimeError("Songsterr API Down")
        mock_mygppro_search.return_value = [
            {"songId": "local_track.gp5", "artist": "Queen", "title": "Bohemian Rhapsody"}
        ]
        mock_gprotab_search.return_value = [
            {"songId": "/en/tabs/queen/radio-ga-ga", "artist": "Queen", "title": "Radio Ga Ga"}
        ]

        response = self.client.get("/api/search?q=queen")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))

        group_map = {g["source_id"]: g for g in data["groups"]}
        self.assertIsNotNone(group_map["songsterr"]["error"])
        self.assertEqual(len(group_map["songsterr"]["results"]), 0)
        self.assertIsNone(group_map["mygppro"]["error"])
        self.assertEqual(len(group_map["mygppro"]["results"]), 1)
        self.assertIsNone(group_map["gprotab"]["error"])
        self.assertEqual(len(group_map["gprotab"]["results"]), 1)


class TestSongAndCheckAPI(BaseTestCase):
    """Tests des endpoints /api/song et /api/check."""

    def test_song_missing_id(self):
        """ID manquant -> 400."""
        response = self.client.get("/api/song")
        self.assertEqual(response.status_code, 400)

    def test_song_unknown_source(self):
        """Source inconnue -> 400."""
        response = self.client.get("/api/song?id=123&source=source_inconnue")
        self.assertEqual(response.status_code, 400)

    @patch("sources.songsterr.get_song_gp_source")
    def test_song_details_nominal(self, mock_get_source):
        """Récupération réussie des détails d'un morceau Songsterr bouchonné."""
        mock_get_source.return_value = {
            "song_id": 325,
            "artist": "The Offspring",
            "title": "The Kids Aren't Alright",
            "source_url": "https://gp.songsterr.com/export.920770880.gp",
            "tracks": [{"index": 0, "name": "Guitar"}]
        }

        response = self.client.get("/api/song?id=325&source=songsterr")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data["details"]["artist"], "The Offspring")

    @patch("sources.songsterr.get_song_gp_source")
    def test_check_available(self, mock_get_source):
        """Vérification de disponibilité avec succès."""
        mock_get_source.return_value = {
            "source_url": "https://gp.songsterr.com/sample.gp"
        }
        response = self.client.get("/api/check?id=123&source=songsterr")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("available"))

    @patch("sources.songsterr.get_song_gp_source")
    def test_check_unavailable(self, mock_get_source):
        """Vérification de disponibilité quand aucune tablature binaire n'existe."""
        mock_get_source.side_effect = ValueError("Aucune tablature binaire")
        response = self.client.get("/api/check?id=123&source=songsterr")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertFalse(data.get("available"))

    @patch("sources.gprotab.get_song_gp_source")
    def test_song_details_gprotab_nominal(self, mock_get_source):
        """Récupération réussie des détails d'un morceau GProTab bouchonné."""
        mock_get_source.return_value = {
            "song_id": "/en/tabs/nirvana/about-a-girl",
            "artist": "Nirvana",
            "title": "About a girl",
            "source_url": "https://gprotab.net/en/tabs/nirvana/about-a-girl?download",
            "ext": ".gp3",
            "tracks": [{"index": 0, "name": "Guitare"}, {"index": 1, "name": "Basse"}]
        }

        response = self.client.get("/api/song?id=/en/tabs/nirvana/about-a-girl&source=gprotab")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data["details"]["artist"], "Nirvana")
        self.assertEqual(data["details"]["ext"], ".gp3")
        self.assertEqual(len(data["details"]["tracks"]), 2)


class TestDownloadAndSecurityAPI(BaseTestCase):
    """Tests des endpoints de téléchargement et validations de sécurité (SSRF, Path Traversal)."""

    @patch("sources.songsterr.get_song_gp_source")
    @patch("sources.songsterr.download_gp_file")
    def test_download_post_nominal(self, mock_download, mock_get_source):
        """POST /api/download télécharge le fichier via la source bouchonnée."""
        mock_get_source.return_value = {
            "artist": "Green Day",
            "title": "Basket Case",
            "source_url": "https://gp.songsterr.com/basket_case.gp5",
        }

        # Simuler la création du fichier par download_gp_file
        def fake_download(url, path):
            Path(path).write_bytes(b"FICHIER_GP_TEST")
            return Path(path)
        mock_download.side_effect = fake_download

        response = self.client.post("/api/download", json={"id": "456", "source": "songsterr"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))
        self.assertIn("Basket_Case", data.get("filename"))

    @patch("sources.songsterr.get_song_gp_source")
    def test_download_ssrf_blocked_on_unauthorized_host(self, mock_get_source):
        """Une URL non autorisée (tentative SSRF vers IP privée ou serveur tiers) doit être bloquée avec 403."""
        mock_get_source.return_value = {
            "artist": "Hacker",
            "title": "Exploit",
            "source_url": "http://127.0.0.1:8080/admin/secrets",
        }

        response = self.client.post("/api/download", json={"id": "999", "source": "songsterr"})
        self.assertEqual(response.status_code, 403)
        data = response.get_json()
        self.assertFalse(data.get("success"))
        self.assertIn("non autorisée", data.get("error"))

    @patch("sources.myguitarpro.get_song_gp_source")
    @patch("sources.myguitarpro.download_gp_file")
    def test_download_b2_authorized(self, mock_download, mock_get_source):
        """Les URL présignées Backblaze B2 (*.backblazeb2.com) doivent être autorisées par la validation SSRF."""
        mock_get_source.return_value = {
            "artist": "Queen",
            "title": "Radio Ga Ga",
            "source_url": "https://s3.eu-central-003.backblazeb2.com/my-bucket/song.gp4?X-Amz-Signature=fake",
        }

        def fake_download(url, path):
            Path(path).write_bytes(b"CONTENU_BACKBLAZE")
            return Path(path)
        mock_download.side_effect = fake_download

        response = self.client.post("/api/download", json={"id": "song.gp4", "source": "mygppro"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))

    def test_local_files_nominal(self):
        """GET /api/local-files liste bien les fichiers .gp* présents dans PARTITIONS_DIR."""
        (app.PARTITIONS_DIR / "test1.gp5").write_bytes(b"data1")
        (app.PARTITIONS_DIR / "test2.gp").write_bytes(b"data2")
        (app.PARTITIONS_DIR / "ignore_me.txt").write_bytes(b"texte")

        response = self.client.get("/api/local-files")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))
        file_names = [f["name"] for f in data.get("files")]
        self.assertIn("test1.gp5", file_names)
        self.assertIn("test2.gp", file_names)
        self.assertNotIn("ignore_me.txt", file_names)

    def test_local_download_nominal(self):
        """GET /api/local-download télécharge un fichier existant dans PARTITIONS_DIR."""
        test_file = app.PARTITIONS_DIR / "solo.gp4"
        test_file.write_bytes(b"BINAIRE_SOLO")

        response = self.client.get("/api/local-download?file=solo.gp4")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"BINAIRE_SOLO")

    def test_local_download_path_traversal_blocked(self):
        """Tentative de path traversal (/api/local-download?file=../../etc/passwd) doit être bloquée avec 404."""
        response = self.client.get("/api/local-download?file=../../etc/passwd")
        self.assertEqual(response.status_code, 404)

    def test_tab_file_local_path_traversal_blocked(self):
        """Tentative de path traversal sur /api/tab-file (source=local) doit retourner 404."""
        response = self.client.get("/api/tab-file?source=local&file=../../../../etc/shadow")
        self.assertEqual(response.status_code, 404)

    @patch("sources.myguitarpro.get_file_bytes")
    def test_tab_file_mygppro_nominal(self, mock_get_bytes):
        """GET /api/tab-file pour mygppro sert le binaire issu de Backblaze B2 (boto3)."""
        mock_get_bytes.return_value = (b"OCTETS_GUITARPRO", "mon_morceau.gp5")

        response = self.client.get("/api/tab-file?source=mygppro&id=mon_morceau.gp5")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"OCTETS_GUITARPRO")
        self.assertEqual(response.headers.get("Content-Type"), "application/octet-stream")

    @patch("sources.songsterr.get_song_gp_source")
    @patch("urllib.request.urlopen")
    def test_tab_file_songsterr_nominal(self, mock_urlopen, mock_get_source):
        """GET /api/tab-file pour songsterr sert le binaire téléchargé depuis gp.songsterr.com."""
        mock_get_source.return_value = {
            "artist": "ACDC",
            "title": "Back In Black",
            "source_url": "https://gp.songsterr.com/export.12345.gp",
        }

        # Bouchonner urllib.request.urlopen
        mock_response = MagicMock()
        mock_response.read.return_value = b"BINARY_ACDC_TAB"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        response = self.client.get("/api/tab-file?source=songsterr&id=789")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"BINARY_ACDC_TAB")

    @patch("sources.songsterr.get_song_gp_source")
    def test_tab_file_songsterr_ssrf_blocked(self, mock_get_source):
        """GET /api/tab-file avec une URL non autorisée doit être bloqué avec 403."""
        mock_get_source.return_value = {
            "artist": "Bad",
            "title": "Actor",
            "source_url": "http://169.254.169.254/latest/meta-data/",
        }

        response = self.client.get("/api/tab-file?source=songsterr&id=789")
        self.assertEqual(response.status_code, 403)

    @patch("sources.songsterr.get_song_gp_source")
    @patch("sources.songsterr.get_file_bytes")
    def test_tab_file_songsterr_reconstructed(self, mock_get_bytes, mock_get_source):
        """GET /api/tab-file sert le binaire reconstruit depuis songsterr."""
        mock_get_source.return_value = {
            "artist": "Queen",
            "title": "Bohemian Rhapsody",
            "source_url": "https://www.songsterr.com/api/meta/270",
            "ext": ".gp5",
            "reconstruct": True,
        }
        mock_get_bytes.return_value = (b"RECONSTRUCTED_GP5_BYTES", "Queen_Bohemian_Rhapsody.gp5")

        response = self.client.get("/api/tab-file?source=songsterr&id=270")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"RECONSTRUCTED_GP5_BYTES")
        self.assertEqual(response.headers.get("Content-Type"), "application/octet-stream")

    @patch("sources.songsterr.get_song_gp_source")
    @patch("sources.songsterr.get_file_bytes")
    def test_download_songsterr_reconstructed(self, mock_get_bytes, mock_get_source):
        """POST /api/download sauvegarde le binaire reconstruit depuis songsterr."""
        mock_get_source.return_value = {
            "artist": "Queen",
            "title": "Bohemian Rhapsody",
            "source_url": "https://www.songsterr.com/api/meta/270",
            "ext": ".gp5",
            "reconstruct": True,
        }
        mock_get_bytes.return_value = (b"RECONSTRUCTED_GP5_BYTES", "Queen_Bohemian_Rhapsody.gp5")

        response = self.client.post("/api/download", json={"id": 270, "source": "songsterr"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))
        self.assertIn("Queen_Bohemian_Rhapsody.gp5", data.get("filename"))
        # Nettoyage
        target = Path(data.get("path"))
        if target.exists():
            target.unlink()

    @patch("sources.gprotab.get_song_gp_source")
    @patch("sources.gprotab.download_gp_file")
    def test_download_gprotab_nominal(self, mock_download, mock_get_source):
        """POST /api/download avec la source gprotab télécharge et sauvegarde la partition."""
        mock_get_source.return_value = {
            "artist": "Nirvana",
            "title": "About a girl",
            "source_url": "https://gprotab.net/en/tabs/nirvana/about-a-girl?download",
            "ext": ".gp3",
        }

        def fake_download(url, path):
            Path(path).write_bytes(b"GPROTAB_BIN_DATA")
            return Path(path)
        mock_download.side_effect = fake_download

        response = self.client.post("/api/download", json={"id": "/en/tabs/nirvana/about-a-girl", "source": "gprotab"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))
        self.assertIn("Nirvana_About_a_girl.gp3", data.get("filename"))

    @patch("sources.gprotab.get_song_gp_source")
    @patch("urllib.request.urlopen")
    def test_tab_file_gprotab_nominal(self, mock_urlopen, mock_get_source):
        """GET /api/tab-file pour gprotab sert le binaire téléchargé depuis gprotab.net."""
        mock_get_source.return_value = {
            "artist": "Nirvana",
            "title": "About a girl",
            "source_url": "https://gprotab.net/en/tabs/nirvana/about-a-girl?download",
            "ext": ".gp3",
        }

        mock_response = MagicMock()
        mock_response.read.return_value = b"GPROTAB_BIN_STREAM"
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        response = self.client.get("/api/tab-file?source=gprotab&id=/en/tabs/nirvana/about-a-girl")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"GPROTAB_BIN_STREAM")
        self.assertEqual(response.headers.get("Content-Type"), "application/octet-stream")


class TestSongsterrErrorHandling(BaseTestCase):
    """Tests de gestion des blocages/erreurs HTTP sur le connecteur Songsterr."""

    @patch("urllib.request.urlopen")
    def test_search_songs_surfaces_challenge_required(self, mock_urlopen):
        """HTTP 429 challenge_required ne doit pas être avalé silencieusement par search_songs."""
        import urllib.error
        from sources import songsterr

        err = urllib.error.HTTPError(
            url="https://www.songsterr.com/api/songs?pattern=metallica",
            code=429,
            msg="Too Many Requests",
            hdrs={"X-Gate": "challenge"},
            fp=io.BytesIO(b'{"error":"challenge_required","challenge_url":"/__gate/challenge?return=/"}'),
        )
        mock_urlopen.side_effect = err

        with self.assertRaises(RuntimeError) as ctx:
            songsterr.search_songs("metallica")

        self.assertIn("challenge_required", str(ctx.exception))

    @patch("urllib.request.urlopen")
    def test_get_song_gp_source_surfaces_x_gate_header(self, mock_urlopen):
        """Un blocage X-Gate: challenge sur /api/meta doit lever une RuntimeError explicite."""
        import urllib.error
        from sources import songsterr

        err = urllib.error.HTTPError(
            url="https://www.songsterr.com/api/meta/999999",
            code=429,
            msg="Too Many Requests",
            hdrs={"X-Gate": "challenge"},
            fp=io.BytesIO(b""),
        )
        mock_urlopen.side_effect = err

        with self.assertRaises(RuntimeError) as ctx:
            songsterr.get_song_gp_source(999999)

        self.assertIn("anti-bot", str(ctx.exception))


class TestMyGuitarProBackblaze(unittest.TestCase):
    """Tests unitaires du connecteur myguitarpro avec bouchon S3 Backblaze B2."""

    def setUp(self):
        from sources import myguitarpro
        self.myguitarpro = myguitarpro
        self._orig_mongo = myguitarpro._mongo_collection
        self._orig_s3 = myguitarpro._s3_client
        self._orig_bucket = myguitarpro._bucket_name

        self.mock_mongo = MagicMock()
        self.mock_s3 = MagicMock()
        myguitarpro.init(self.mock_mongo, self.mock_s3, "test-b2-bucket")

    def tearDown(self):
        self.myguitarpro.init(self._orig_mongo, self._orig_s3, self._orig_bucket)

    def test_extract_b2_region(self):
        """Extrait correctement la région depuis les endpoints path-style et virtual-hosted."""
        self.assertEqual(
            self.myguitarpro._extract_b2_region("https://s3.eu-central-003.backblazeb2.com"),
            "eu-central-003",
        )
        self.assertEqual(
            self.myguitarpro._extract_b2_region("https://bucket.s3.us-west-004.backblazeb2.com"),
            "us-west-004",
        )
        self.assertIsNone(self.myguitarpro._extract_b2_region("https://custom.storage.example"))

    def test_get_song_gp_source_presigned_url(self):
        """Génère une URL présignée Backblaze B2 via generate_presigned_url."""
        self.mock_mongo.find_one.return_value = {
            "storage_path": "queen_bohemian.gp5",
            "metadata": {"artist": "Queen", "title": "Bohemian Rhapsody", "tracks": []},
        }
        self.mock_s3.generate_presigned_url.return_value = (
            "https://s3.eu-central-003.backblazeb2.com/test-b2-bucket/queen_bohemian.gp5?X-Amz-Signature=abc"
        )

        details = self.myguitarpro.get_song_gp_source("queen_bohemian.gp5")
        self.assertEqual(details["song_id"], "queen_bohemian.gp5")
        self.assertIn("backblazeb2.com", details["source_url"])
        self.mock_s3.generate_presigned_url.assert_called_once_with(
            ClientMethod="get_object",
            Params={"Bucket": "test-b2-bucket", "Key": "queen_bohemian.gp5"},
            ExpiresIn=300,
        )

    def test_get_file_bytes_direct_and_close(self):
        """Lit les octets via get_object et ferme proprement le flux Body."""
        self.mock_mongo.find_one.return_value = {
            "storage_path": "song.gp5",
            "filename": "Mon Morceau.gp5",
        }
        mock_body = MagicMock()
        mock_body.read.return_value = b"GP5_BYTES"
        self.mock_s3.get_object.return_value = {"Body": mock_body}

        content, filename = self.myguitarpro.get_file_bytes("song.gp5")
        self.assertEqual(content, b"GP5_BYTES")
        self.assertEqual(filename, "Mon Morceau.gp5")
        mock_body.close.assert_called_once()

    def test_get_file_bytes_fallback_unquoted(self):
        """En cas d'échec direct, retente avec la clé URL-décodée."""
        self.mock_mongo.find_one.return_value = {
            "storage_path": "AC%20DC.gp4",
            "filename": "AC DC.gp4",
        }
        mock_body = MagicMock()
        mock_body.read.return_value = b"GP4_BYTES"
        self.mock_s3.get_object.side_effect = [RuntimeError("NotFound"), {"Body": mock_body}]

        content, filename = self.myguitarpro.get_file_bytes("AC%20DC.gp4")
        self.assertEqual(content, b"GP4_BYTES")
        self.assertEqual(filename, "AC DC.gp4")
        self.assertEqual(self.mock_s3.get_object.call_count, 2)

    @patch("urllib.request.urlopen")
    def test_get_file_bytes_fallback_presigned(self, mock_urlopen):
        """En cas d'échec de get_object, bascule sur l'URL présignée."""
        self.mock_mongo.find_one.return_value = {
            "storage_path": "fallback.gp3",
            "filename": "fallback.gp3",
        }
        self.mock_s3.get_object.side_effect = RuntimeError("Forbidden")
        self.mock_s3.generate_presigned_url.return_value = (
            "https://s3.eu-central-003.backblazeb2.com/test-b2-bucket/fallback.gp3?sig=1"
        )
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"PRESIGNED_BYTES"
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        content, filename = self.myguitarpro.get_file_bytes("fallback.gp3")
        self.assertEqual(content, b"PRESIGNED_BYTES")
        self.assertEqual(filename, "fallback.gp3")

    def test_ssrf_allows_b2_virtual_hosted_and_custom_endpoint(self):
        """Autorise les sous-domaines *.backblazeb2.com et le host défini dans S3_URL."""
        self.assertTrue(
            app._validate_ssrf_url("https://my-bucket.s3.us-west-004.backblazeb2.com/track.gp5")
        )
        self.assertFalse(
            app._validate_ssrf_url("https://example.supabase.co/storage/v1/object/sign/a/b.gp5")
        )
        with patch.object(app, "S3_URL", "https://cdn-b2.mon-domaine.fr"):
            self.assertTrue(app._validate_ssrf_url("https://cdn-b2.mon-domaine.fr/bucket/track.gp5"))


class TestAllExtensionsSupport(BaseTestCase):
    """Vérifie la prise en charge de toutes les extensions (.gp, .gp3, .gp4, .gp5, .gpx, .gtp, .ptb)."""

    ALL_EXTENSIONS = [".gp", ".gp3", ".gp4", ".gp5", ".gpx", ".gtp", ".ptb"]

    def test_local_files_lists_all_supported_extensions(self):
        """GET /api/local-files doit lister toutes les extensions supportées y compris .gtp et .ptb."""
        for idx, ext in enumerate(self.ALL_EXTENSIONS):
            (app.PARTITIONS_DIR / f"track_{idx}{ext}").write_bytes(b"DATA")
        (app.PARTITIONS_DIR / "notes.txt").write_bytes(b"IGNORE")

        response = self.client.get("/api/local-files")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data.get("success"))

        names = {f["name"]: f["ext"] for f in data.get("files", [])}
        for idx, ext in enumerate(self.ALL_EXTENSIONS):
            expected_name = f"track_{idx}{ext}"
            self.assertIn(expected_name, names)
            self.assertEqual(names[expected_name], ext)
        self.assertNotIn("notes.txt", names)

    def test_local_download_all_extensions(self):
        """GET /api/local-download sert correctement les fichiers .gtp et .ptb."""
        for ext in (".gtp", ".ptb", ".gpx"):
            fname = f"morceau{ext}"
            payload = f"DATA_{ext}".encode("utf-8")
            (app.PARTITIONS_DIR / fname).write_bytes(payload)

            response = self.client.get(f"/api/local-download?file={fname}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, payload)
            self.assertIn(fname, response.headers.get("Content-Disposition", ""))

    @patch("sources.myguitarpro.get_song_gp_source")
    @patch("sources.myguitarpro.download_gp_file")
    def test_download_preserves_all_extensions(self, mock_download, mock_get_source):
        """POST /api/download préserve chacune des 7 extensions demandées."""
        def fake_download(url, path):
            Path(path).write_bytes(b"TAB_BYTES")
            return Path(path)
        mock_download.side_effect = fake_download

        for ext in self.ALL_EXTENSIONS:
            mock_get_source.return_value = {
                "artist": "Test Artist",
                "title": "Test Song",
                "ext": ext,
                "source_url": f"https://s3.eu-central-003.backblazeb2.com/bucket/song{ext}?sig=1",
            }
            response = self.client.post("/api/download", json={"id": f"song{ext}", "source": "mygppro"})
            self.assertEqual(response.status_code, 200)
            data = response.get_json()
            self.assertTrue(data.get("success"))
            self.assertTrue(data.get("filename", "").endswith(ext), f"Expected {ext} in {data}")
            self.assertEqual(data.get("ext"), ext)

    def test_tab_file_alphatab_compatibility_headers(self):
        """GET /api/tab-file positionne X-Tab-Ext et X-AlphaTab-Supported selon le format réel."""
        samples = [
            ("song.gp", b"PK\x03\x04GP7DATA", ".gp", "1"),
            ("song.gp3", b"\x18FICHIER GUITAR PRO v3.00", ".gp3", "1"),
            ("song.gp4", b"\x18FICHIER GUITAR PRO v4.06", ".gp4", "1"),
            ("song.gp5", b"\x18FICHIER GUITAR PRO v5.10", ".gp5", "1"),
            ("song.gpx", b"BCFZGPXDATA", ".gpx", "1"),
            ("legacy.gtp", b"\x19FICHIER GUITARE PRO v1.04", ".gtp", "0"),
            ("legacy2.gtp", b"\x18FICHIER GUITAR PRO v2.20", ".gtp", "0"),
            ("gp3_as_gtp.gtp", b"\x18FICHIER GUITAR PRO v3.00", ".gtp", "1"),
            ("powertab.ptb", b"ptab\x03\x00POWERTABDATA", ".ptb", "0"),
        ]
        for fname, content, expected_ext, expected_supported in samples:
            (app.PARTITIONS_DIR / fname).write_bytes(content)
            resp = self.client.get(f"/api/tab-file?source=local&file={fname}")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("X-Tab-Ext"), expected_ext)
            self.assertEqual(resp.headers.get("X-AlphaTab-Supported"), expected_supported)
            self.assertEqual(resp.data, content)

            dl_resp = self.client.get(f"/api/tab-file?source=local&file={fname}&download=1")
            self.assertEqual(dl_resp.status_code, 200)
            self.assertIn("attachment", dl_resp.headers.get("Content-Disposition", ""))
            self.assertIn(fname, dl_resp.headers.get("Content-Disposition", ""))

    @patch("sources.gprotab._fetch_html")
    @patch("urllib.request.urlopen")
    def test_gprotab_normalizes_powertab_and_gtp_extensions(self, mock_urlopen, mock_fetch_html):
        """gprotab.get_song_gp_source normalise correctement Power Tab (.ptb) et .gtp."""
        from sources import gprotab

        gprotab._cache.clear()
        mock_fetch_html.return_value = """
        <table>
            <tr><td>Band</td><td>Metallica</td></tr>
            <tr><td>Song</td><td>Orion</td></tr>
            <tr><td>Tab file type</td><td>Power Tab</td></tr>
        </table>
        <a href="/en/tabs/metallica/orion?download">Download</a>
        """
        mock_urlopen.side_effect = RuntimeError("Skip binary fetch")

        details = gprotab.get_song_gp_source("/en/tabs/metallica/orion")
        self.assertEqual(details["ext"], ".ptb")

    def test_myguitarpro_search_and_details_include_ext(self):
        """myguitarpro expose ext dans search_songs et get_song_gp_source."""
        from sources import myguitarpro

        orig_mongo = myguitarpro._mongo_collection
        orig_s3 = myguitarpro._s3_client
        orig_bucket = myguitarpro._bucket_name
        try:
            mock_mongo = MagicMock()
            mock_s3 = MagicMock()
            mock_s3.generate_presigned_url.return_value = "https://s3.eu-central-003.backblazeb2.com/b/orion.ptb"
            myguitarpro.init(mock_mongo, mock_s3, "b")

            mock_cursor = MagicMock()
            mock_cursor.limit.return_value = [
                {
                    "storage_path": "orion.ptb",
                    "filename": "Metallica - Orion.ptb",
                    "metadata": {"artist": "Metallica", "title": "Orion", "tracks": []},
                }
            ]
            mock_mongo.find.return_value = mock_cursor
            mock_mongo.find_one.return_value = {
                "storage_path": "orion.ptb",
                "filename": "Metallica - Orion.ptb",
                "metadata": {"artist": "Metallica", "title": "Orion", "tracks": []},
            }

            hits = myguitarpro.search_songs("Orion")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["ext"], ".ptb")

            details = myguitarpro.get_song_gp_source("orion.ptb")
            self.assertEqual(details["ext"], ".ptb")
        finally:
            myguitarpro.init(orig_mongo, orig_s3, orig_bucket)


if __name__ == "__main__":
    unittest.main()
