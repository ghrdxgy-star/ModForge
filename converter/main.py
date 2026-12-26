import io, os, tempfile, zipfile, json
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse, Response
import UnityPy
import trimesh

app = FastAPI()

@app.get("/api/health")
def health():
    return {"ok": True, "engine": "UnityPy"}

@app.post("/convert")
async def convert(request: Request):
    raw = await request.body()
    if len(raw) > 80 * 1024 * 1024:
        raise HTTPException(413, "Bundle too large")
    if not raw:
        raise HTTPException(400, "Empty bundle")
    try:
        env = UnityPy.load(raw)
        with tempfile.TemporaryDirectory() as td:
            export_root = os.path.join(td, "export")
            os.makedirs(export_root, exist_ok=True)
            count = 0
            for obj in env.objects:
                if obj.type.name in ("MeshRenderer", "SkinnedMeshRenderer"):
                    try:
                        obj.read().export(export_root)
                        count += 1
                    except Exception:
                        pass
            # Also export standalone meshes when renderer export did not produce files.
            if not any(f.lower().endswith(".obj") for root, _, files in os.walk(export_root) for f in files):
                for obj in env.objects:
                    if obj.type.name == "Mesh":
                        try:
                            mesh = obj.read()
                            name = "".join(c for c in (getattr(mesh, "m_Name", "") or "mesh") if c.isalnum() or c in "-_")[:80] or "mesh"
                            with open(os.path.join(export_root, name + ".obj"), "w", newline="") as out:
                                out.write(mesh.export())
                        except Exception:
                            pass
            models = []
            for root, _, files in os.walk(export_root):
                for filename in files:
                    if not filename.lower().endswith(".obj"):
                        continue
                    obj_path = os.path.join(root, filename)
                    try:
                        scene = trimesh.load(obj_path, force="scene", process=False)
                        if scene is None or len(scene.geometry) == 0:
                            continue
                        glb = scene.export(file_type="glb")
                        if isinstance(glb, str):
                            glb = glb.encode()
                        models.append((filename[:-4] or "Unity model", glb))
                    except Exception:
                        continue
                    if len(models) >= 8:
                        break
                if len(models) >= 8:
                    break
            if not models:
                raise HTTPException(422, "Unity-bundle ble lest, men fant ingen mesh som kunne konverteres.")
            # Return a ZIP containing GLB files, allowing Node to cache and serve them.
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as z:
                for i, (name, glb) in enumerate(models):
                    safe = "".join(c for c in name if c.isalnum() or c in "-_ .")[:80] or "Unity model"
                    z.writestr(f"{i}_{safe}.glb", glb)
            return Response(output.getvalue(), media_type="application/zip")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "Kunne ikke lese Unity AssetBundle: " + str(exc)[:240])
