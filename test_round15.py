"""Round-15 tests: vocals tab (upload, play, download, edit flow)."""
import os, sys, json, tempfile, io

_tmp = tempfile.mkdtemp(prefix="r15_")
os.environ["FLP_DATA_DIR"] = _tmp
os.environ["SECRET_KEY"] = "test-secret-key-round15"
os.environ["RESEND_API_KEY"] = ""
os.environ["OPENAI_API_KEY"] = ""
os.environ["OWNER_USERNAME"] = "ownertest"
os.environ["OWNER_PASSWORD"] = "ownerpw123"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import main, flp_store, config, moderation
from flps_data import flps_data, get_flp_by_id

app = main.app
app.config["TESTING"] = True
client = app.test_client()

passed, failed = [], []
def check(name, cond, detail=""):
    (passed if cond else failed).append(name if cond else f"{name}: {detail}")

flp_id = flps_data[0]["id"]
_VOC_URL = f"/drive/media/vocals/{flp_id}/deadbeefdeadbeefdeadbeefdeadbeef.mp3"
_VOC_DIR = os.path.join(flp_store.DATA_DIR, "vocals", flp_id)

# --- 1. vocals persist through overrides ---
flp_store.save_override(flp_id, {
    "vocals_url": _VOC_URL, "vocals_filename": "Vocals.wav", "has_vocals": True,
})
ovs = flp_store.get_overrides()
check("get_overrides returns vocals_url", ovs.get(flp_id, {}).get("vocals_url") == _VOC_URL, str(ovs.get(flp_id)))
check("get_overrides returns vocals_filename", ovs.get(flp_id, {}).get("vocals_filename") == "Vocals.wav", "")
flp = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
check("flp dict exposes vocals_url", flp.get("vocals_url") == _VOC_URL, str(flp.get("vocals_url")))
check("flp dict exposes has_vocals", flp.get("has_vocals") is True, "")

# --- 2. _apply_request handles vocals kind ---
ov, _ = main._apply_request({"flp_id": flp_id, "kind": "vocals", "value": _VOC_URL,
                             "filename": "My Vocals.mp3", "user_uid": None, "points": 0})
check("_apply_request sets vocals_url", ov.get("vocals_url") == _VOC_URL, str(ov))
check("_apply_request sets has_vocals", ov.get("has_vocals") is True, "")
check("_apply_request sets vocals_filename", ov.get("vocals_filename") == "My Vocals.mp3", str(ov))

# --- 3. Vocals upload endpoint ---
flp_store.save_override(flp_id, {"vocals_url": None, "vocals_filename": None, "has_vocals": False, "verified": False})
client.post("/api/drive/account/login", json={"username": "ownertest", "password": "ownerpw123"})
data = {"flp_id": flp_id, "audio": (io.BytesIO(b"vocalbytes"), "My Vocal Stem.wav")}
rv = client.post("/api/drive/vocals/upload", data=data, content_type="multipart/form-data")
j = rv.get_json()
check("vocals upload returns ok", rv.status_code == 200 and j.get("ok") is True, str(j))
check("vocals upload returns filename", j.get("filename") == "My_Vocal_Stem.wav", str(j.get("filename")))
check("vocals upload returns /drive/media/vocals/ url", "/drive/media/vocals/" in (j.get("url") or ""), str(j.get("url")))

# --- 4. Vocals media route: inline + ?download=1 ---
os.makedirs(_VOC_DIR, exist_ok=True)
with open(os.path.join(_VOC_DIR, "deadbeefdeadbeefdeadbeefdeadbeef.mp3"), "wb") as f:
    f.write(b"ID3vocals")
flp_store.save_override(flp_id, {"vocals_url": _VOC_URL, "vocals_filename": "Vocals.wav", "has_vocals": True})
rv_inline = client.get(_VOC_URL)
check("vocals inline 200", rv_inline.status_code == 200, str(rv_inline.status_code))
check("vocals inline not attachment", "attachment" not in (rv_inline.headers.get("Content-Disposition") or ""), "")
rv_dl = client.get(_VOC_URL + "?download=1")
cd = rv_dl.headers.get("Content-Disposition") or ""
check("vocals ?download=1 200", rv_dl.status_code == 200, str(rv_dl.status_code))
check("vocals ?download=1 attachment", "attachment" in cd, cd)
check("vocals ?download=1 has filename", "deadbeefdeadbeefdeadbeefdeadbeef.mp3" in cd, cd)

# --- 5. Batch edit (owner) applies vocals ---
flp_store.save_override(flp_id, {"vocals_url": None, "vocals_filename": None, "has_vocals": False, "verified": False})
rv = client.post("/api/drive/edit", json={"flp_id": flp_id, "edits": {
    "vocals": _VOC_URL, "vocals_filename": "Owner Vocals.mp3",
}})
check("batch edit (owner) vocals ok", rv.status_code == 200 and "vocals" in (rv.get_json().get("applied") or []), str(rv.get_json()))
flp_after = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
check("batch edit (owner) stored vocals_filename", flp_after.get("vocals_filename") == "Owner Vocals.mp3", str(flp_after.get("vocals_filename")))

# --- 6. Batch edit (non-owner) queues vocals, survives approval ---
client.post("/api/drive/account/logout")
reg = flp_store.register_user("contrib15", "pw123456")[0]
flp_store.award_points(reg["uid"], 50)
client.post("/api/drive/account/login", json={"username": "contrib15", "password": "pw123456"})
_VOC_URL2 = f"/drive/media/vocals/{flp_id}/cafef00dcafef00dcafef00dcafef00d.mp3"
flp_store.save_override(flp_id, {"vocals_url": None, "vocals_filename": None, "has_vocals": False, "verified": False})
rv = client.post("/api/drive/edit", json={"flp_id": flp_id, "edits": {
    "vocals": _VOC_URL2, "vocals_filename": "Contributor Vocals.mp3",
}})
check("batch edit (non-owner) queues vocals", rv.status_code == 200 and "vocals" in (rv.get_json().get("queued") or []), str(rv.get_json()))
pending = flp_store.list_requests(status="pending", flp_id=flp_id)
voc_req = next((r for r in pending if r.get("kind") == "vocals"), None)
check("queued vocals stores extra", voc_req and voc_req.get("extra") == "Contributor Vocals.mp3", str(voc_req and voc_req.get("extra")))
client.post("/api/drive/account/logout")
client.post("/api/drive/account/login", json={"username": "ownertest", "password": "ownerpw123"})
adv = os.environ.get("DRIVE_ADMIN_KEY") or "test-admin-key"
rv = client.post("/api/drive/admin/decide", json={"request_id": voc_req["id"], "decision": "approve", "key": adv})
check("owner approve vocals ok", rv.status_code == 200, str(rv.status_code))
flp_final = get_flp_by_id(flps_data, flp_id, flp_store.get_overrides(), flp_store.get_drive_file_ids())
check("approved vocals applied filename", flp_final.get("vocals_filename") == "Contributor Vocals.mp3", str(flp_final.get("vocals_filename")))

# --- 7. Moderation accepts vocals internal URL ---
ok, why = moderation.check_request_value("vocals", _VOC_URL, flp_id=flp_id)
check("moderation accepts vocals internal URL", ok and why is None, str(why))

# --- 8. Template has vocals UI ---
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "drive_detail.html")).read()
check("template: vocals tab", 'data-tab="vocals"' in src and 'data-panel="vocals"' in src)
check("template: vocals player", 'data-src="{{ vf.url }}"' in src and 'vocal-stem' in src)
check("template: vocals edit field", 'id="ed-vocals"' in src)
check("template: vocals upload endpoint", "/api/drive/vocals/upload" in src)

print(f"\n=== RESULTS: {len(passed)} passed, {len(failed)} failed ===")
for f in failed:
    print("  FAIL: " + f)
sys.exit(1 if failed else 0)
