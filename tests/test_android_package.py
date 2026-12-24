"""
tests/test_android_package.py
-----------------------------
The Android (Trusted Web Activity) package must be FamilyCareCam, not the old
TogetherMindsAI app: same package ID, host, name and version in every file, and
the site's assetlinks.json must name the new package and must NOT carry the old
app's signing fingerprints.
"""
import json
import os
import re
import sys

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ["TESTING"] = "1"
os.environ.setdefault("SECRET_KEY", "test-secret-android")
os.environ.setdefault("CORS_ALLOWED_ORIGINS", "http://localhost:5001")
os.environ.setdefault("FIELD_ENCRYPTION_KEY", Fernet.generate_key().decode())

from TogetherMindsAI import app

ROOT = os.path.dirname(os.path.dirname(__file__))
PKG = "com.onlinegbc.familycarecam"
HOST = "familycarecam.onlinegbc.com"
UPLOAD_FINGERPRINT = (
    "87:F0:7F:B0:F9:F2:9C:33:31:ED:F5:ED:57:37:48:79:76:E5:BB:69:C7:01:34:89:59:50:4F:1F:EF:CB:7E:21")
PLAY_FINGERPRINTS = (
    "0A:D9:84:B1:71:C4:A1:39:D9:88:84:D0:49:AE:E8:5D:03:A9:7F:4B:A3:F9:AE:B9:E5:76:66:82:28:FA:08:2C",
    "19:79:02:69:FB:F1:1B:FD:F9:02:AC:73:AB:D2:B2:FF:59:7D:83:07:91:AA:89:8A:E4:5F:D1:4E:31:82:9E:70",
    "25:47:8D:31:B5:6D:BB:0F:0A:E7:44:FC:BF:08:95:7B:69:07:B1:17:91:33:30:97:A0:3E:D9:53:A4:3A:5F:0B")
EXPECTED_FINGERPRINTS = (UPLOAD_FINGERPRINT,) + PLAY_FINGERPRINTS
OLD = ("togethermindsai", "tm.onlinegbc.com", "TMAI", "TogetherMinds")


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
        return f.read()


def test_gradle_uses_new_package_host_name_and_version():
    g = _read("app", "build.gradle")
    assert f"applicationId: '{PKG}'" in g
    assert f'applicationId "{PKG}"' in g
    assert f'namespace "{PKG}"' in g
    assert f"hostName: '{HOST}'" in g
    assert "name: 'FamilyCareCam'" in g
    assert "versionCode 1" in g and 'versionName "1"' in g
    for old in OLD:
        assert old not in g


def test_manifest_strings_and_web_manifest_have_no_old_name():
    for parts in (("app", "src", "main", "AndroidManifest.xml"),
                  ("app", "src", "main", "res", "values", "strings.xml"),
                  ("app", "src", "main", "res", "raw", "web_app_manifest.json")):
        text = _read(*parts)
        for old in OLD:
            assert old not in text, (parts, old)
    assert f'package="{PKG}"' in _read("app", "src", "main", "AndroidManifest.xml")
    assert HOST in _read("app", "src", "main", "res", "values", "strings.xml")


def test_java_sources_live_in_the_new_package_folder():
    base = os.path.join(ROOT, "app", "src", "main", "java", "com", "onlinegbc")
    assert not os.path.isdir(os.path.join(base, "togethermindsai"))
    folder = os.path.join(base, "familycarecam")
    files = [f for f in os.listdir(folder) if f.endswith(".java")]
    assert files
    for f in files:
        with open(os.path.join(folder, f), encoding="utf-8") as fh:
            assert re.search(rf"^package {re.escape(PKG)};", fh.read(), re.M), f


def test_twa_manifest_matches_gradle():
    t = json.loads(_read("twa-manifest.json"))
    assert t["packageId"] == PKG
    assert t["host"] == HOST
    assert t["name"] == "FamilyCareCam" and t["launcherName"] == "FamilyCareCam"
    assert t["signingKey"]["alias"] == "familycarecam"
    assert t["signingKey"]["path"].endswith("familycarecam.keystore")
    assert "android.keystore" not in t["signingKey"]["path"]
    assert t["appVersionCode"] == 1 and t["appVersionName"] == "1"
    for key in ("iconUrl", "maskableIconUrl", "webManifestUrl", "fullScopeUrl"):
        assert t[key].startswith(f"https://{HOST}/"), key


def test_assetlinks_names_new_package_and_no_old_fingerprints(client):
    r = client.get("/.well-known/assetlinks.json")
    assert r.status_code == 200
    data = json.loads(r.data)
    target = data[0]["target"]
    assert target["package_name"] == PKG
    assert "togethermindsai" not in r.data.decode()
    fps = target["sha256_cert_fingerprints"]
    assert fps == list(EXPECTED_FINGERPRINTS)
    # Each must be a full SHA-256: 32 hex byte pairs. A short one never verifies.
    for fp in fps:
        assert re.fullmatch(r"([0-9A-F]{2}:){31}[0-9A-F]{2}", fp), fp
    assert len(set(fps)) == len(fps)


def test_min_sdk_is_24_or_higher_and_both_files_agree():
    """Play's automatic protection rejects a bundle whose minSdk is below 24."""
    g = re.search(r"^\s*minSdkVersion\s+(\d+)", _read("app", "build.gradle"), re.M)
    t = json.loads(_read("twa-manifest.json"))["minSdkVersion"]
    assert g and int(g.group(1)) >= 24
    assert t == int(g.group(1))


def test_no_stale_static_assetlinks_file():
    """The live assetlinks.json comes from the route in TogetherMindsAI.py. A static
    copy would only mislead; the old one named the TogetherMindsAI package and keys."""
    assert not os.path.exists(
        os.path.join(ROOT, "static", ".well-known", "assetlinks.json"))
