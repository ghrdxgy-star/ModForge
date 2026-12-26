import io, os, re, tempfile, zipfile
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import Response
import UnityPy
import trimesh

app = FastAPI()
TOKEN = os.environ.get("CONVERTER_TOKEN", "")

def safe_name(value, fallback="asset"):
    value = re.sub(r"[^A-Za-z0-9_. -]", "_", str(value or fallback))
    return value[:100] or fallback

@app.get("/api/health")
def health():
    return {"ok": True, "engine": "UnityPy", "textures": True}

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

            # Renderer export writes OBJ + MTL + referenced PNG textures together.
            for obj in env.objects:
                if obj.type.name in ("MeshRenderer", "SkinnedMeshRenderer"):
                    try:
                        obj.read().export(root)
                    except Exception:
                        pass

            # Also extract textures explicitly. Some Unity bundles keep textures
            # separate from the renderer or the renderer exporter may skip them.
            texture_count = 0
            for obj in env.objects:
                try:
                    if obj.type.name == "Texture2D":
                        tex = obj.read()
                        image = tex.image
                        if image is not None:
                            image.save(os.path.join(root, safe_name(tex.m_Name, "texture") + ".png"))
                            texture_count += 1
                    elif obj.type.name == "Texture2DArray":
                        tex = obj.read()
                        for i, image in enumerate(tex.images):
                            image.save(os.path.join(root, safe_name(tex.m_Name, "texture") + f"_{i}.png"))
                            texture_count += 1
                except Exception:
                    pass

            obj_paths = []
            for folder, _, files in os.walk(root):
                obj_paths.extend(os.path.join(folder, name) for name in files if name.lower().endswith(".obj"))

            # Standalone meshes are a fallback for bundles without renderer objects.
            if not obj_paths:
                for obj in env.objects:
                    if obj.type.name == "Mesh":
                        try:
                            mesh = obj.read()
                            name = safe_name(getattr(mesh, "m_Name", "mesh"), "mesh")
                            dest = os.path.join(root, name + ".obj")
                            with open(dest, "w", newline="", encoding="utf-8") as out:
                                out.write(mesh.export())
                            obj_paths.append(dest)
                        except Exception:
                            pass

            models = []
            for path in obj_paths:
                try:
                    # Explicit resolver ensures relative MTL and PNG/JPG references
                    # are found even when the model sits in a nested GameObject folder.
                    resolver = trimesh.resolvers.FilePathResolver(os.path.dirname(path))
                    scene = trimesh.load(path, force="scene", process=False, resolver=resolver)
                    if scene is None or not scene.geometry:
                        continue

                    # Keep textured visuals/materials on geometries before GLB export.
                    data = scene.export(file_type="glb")
                    if isinstance(data, str):
                        data = data.encode()
                    if data:
                        models.append((os.path.basename(path)[:-4] or "Unity model", data))
                except Exception:
                    pass
                if len(models) >= 8:
                    break

            if not models:
                raise HTTPException(422, "Unity-bundle ble lest, men fant ingen mesh som kunne konverteres.")

            output = io.BytesIO()
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
                for i, (name, data) in enumerate(models):
                    archive.writestr(f"{i}_{safe_name(name, 'Unity model')}.glb", data)
            return Response(output.getvalue(), media_type="application/zip")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "Kunne ikke lese Unity AssetBundle: " + str(exc)[:240])
