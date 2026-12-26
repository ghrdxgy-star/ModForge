import io, os, tempfile, zipfile
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import Response
import UnityPy
import trimesh

app = FastAPI()
TOKEN = os.environ.get("CONVERTER_TOKEN", "")

@app.get("/api/health")
def health():
    return {"ok": True, "engine": "UnityPy"}

@app.post("/convert")
async def convert(request: Request):
    if not TOKEN or request.headers.get("x-converter-token") != TOKEN:
        raise HTTPException(401, "Unauthorized")
    raw = await request.body()
    if len(raw) > 80 * 1024 * 1024:
        raise HTTPException(413, "Bundle too large")
    if not raw:
        raise HTTPException(400, "Empty bundle")
    try:
        env = UnityPy.load(raw)
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "export")
            os.makedirs(root, exist_ok=True)
            for obj in env.objects:
                if obj.type.name in ("MeshRenderer", "SkinnedMeshRenderer"):
                    try: obj.read().export(root)
                    except Exception: pass
            obj_paths = []
            for folder, _, files in os.walk(root):
                obj_paths.extend(os.path.join(folder, f) for f in files if f.lower().endswith(".obj"))
            if not obj_paths:
                for obj in env.objects:
                    if obj.type.name == "Mesh":
                        try:
                            mesh = obj.read()
                            name = "".join(c for c in (getattr(mesh, "m_Name", "") or "mesh") if c.isalnum() or c in "-_")[:80] or "mesh"
                            dest = os.path.join(root, name + ".obj")
                            with open(dest, "w", newline="") as out: out.write(mesh.export())
                            obj_paths.append(dest)
                        except Exception: pass
            models = []
            for path in obj_paths:
                try:
                    scene = trimesh.load(path, force="scene", process=False)
                    if scene is None or not scene.geometry: continue
                    data = scene.export(file_type="glb")
                    if isinstance(data, str): data = data.encode()
                    models.append((os.path.basename(path)[:-4] or "Unity model", data))
                except Exception: pass
                if len(models) >= 8: break
            if not models:
                raise HTTPException(422, "Unity-bundle ble lest, men fant ingen mesh som kunne konverteres.")
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for i, (name, data) in enumerate(models):
                    safe = "".join(c for c in name if c.isalnum() or c in "-_ .")[:80] or "Unity model"
                    z.writestr(f"{i}_{safe}.glb", data)
            return Response(out.getvalue(), media_type="application/zip")
    except HTTPException: raise
    except Exception as exc:
        raise HTTPException(422, "Kunne ikke lese Unity AssetBundle: " + str(exc)[:240])
