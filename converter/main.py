import io
import logging
import os
import tempfile
import zipfile

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import Response
import UnityPy
import trimesh

app = FastAPI()
TOKEN = os.environ.get("CONVERTER_TOKEN", "")
logger = logging.getLogger("modforge.converter")


@app.get("/api/health")
def health():
    return {"ok": True, "engine": "UnityPy", "texture_pipeline": "safe-fallback"}


def scene_has_texture(scene):
    """Return True only when at least one loaded geometry has an actual image."""
    for geometry in scene.geometry.values():
        visual = getattr(geometry, "visual", None)
        material = getattr(visual, "material", None)
        if material is None:
            continue
        if getattr(material, "image", None) is not None:
            return True
        if getattr(material, "baseColorTexture", None) is not None:
            return True
    return False


def export_glb(scene):
    data = scene.export(file_type="glb")
    data = data.encode() if isinstance(data, str) else data
    # Validate the generated file before it can replace the working fallback.
    check = trimesh.load(io.BytesIO(data), file_type="glb", force="scene", process=False)
    if check is None or not check.geometry:
        raise ValueError("GLB validation found no geometry")
    return data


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

            # UnityPy's renderer exporter writes OBJ, MTL and referenced images
            # together. Keep this proven export step unchanged.
            for obj in env.objects:
                if obj.type.name in ("MeshRenderer", "SkinnedMeshRenderer"):
                    try:
                        obj.read().export(root)
                    except Exception as exc:
                        logger.warning("Renderer export skipped (%s): %s", obj.type.name, exc)

            obj_paths = []
            for folder, _, files in os.walk(root):
                obj_paths.extend(
                    os.path.join(folder, name)
                    for name in files
                    if name.lower().endswith(".obj")
                )

            # Preserve the previous mesh-only fallback for bundles without renderers.
            if not obj_paths:
                for obj in env.objects:
                    if obj.type.name == "Mesh":
                        try:
                            mesh = obj.read()
                            name = "".join(
                                c for c in (getattr(mesh, "m_Name", "") or "mesh")
                                if c.isalnum() or c in "-_"
                            )[:80] or "mesh"
                            dest = os.path.join(root, name + ".obj")
                            with open(dest, "w", newline="") as out:
                                out.write(mesh.export())
                            obj_paths.append(dest)
                        except Exception as exc:
                            logger.warning("Mesh fallback skipped: %s", exc)

            models = []
            for path in obj_paths:
                try:
                    # New path: explicitly resolve the MTL and PNG files beside
                    # each OBJ, so the exported GLB can embed its diffuse maps.
                    resolver = trimesh.resolvers.FilePathResolver(path)
                    scene = trimesh.load(
                        path,
                        force="scene",
                        process=False,
                        resolver=resolver,
                    )
                    if scene is None or not scene.geometry:
                        continue

                    textured = scene_has_texture(scene)
                    data = export_glb(scene)

                    # Safety net: if textured export fails or produces no usable
                    # image material, reload through the exact old code path.
                    if not textured or not data:
                        logger.info("No resolved image texture for %s; using legacy GLB export", path)
                        scene = trimesh.load(path, force="scene", process=False)
                        if scene is None or not scene.geometry:
                            continue
                        data = export_glb(scene)

                    models.append((os.path.basename(path)[:-4] or "Unity model", data))
                    logger.info(
                        "Converted %s (%d geometries, textured=%s, %d bytes)",
                        path, len(scene.geometry), textured, len(data)
                    )
                except Exception as exc:
                    logger.warning("Textured conversion failed for %s; trying legacy path: %s", path, exc)
                    try:
                        scene = trimesh.load(path, force="scene", process=False)
                        if scene is None or not scene.geometry:
                            continue
                        data = export_glb(scene)
                        models.append((os.path.basename(path)[:-4] or "Unity model", data))
                        logger.info("Legacy conversion succeeded for %s (%d bytes)", path, len(data))
                    except Exception as fallback_exc:
                        logger.warning("Legacy conversion also failed for %s: %s", path, fallback_exc)

                if len(models) >= 8:
                    break

            if not models:
                raise HTTPException(
                    422,
                    "Unity-bundle ble lest, men fant ingen mesh som kunne konverteres."
                )

            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
                for i, (name, data) in enumerate(models):
                    safe = "".join(
                        c for c in name if c.isalnum() or c in "-_ ."
                    )[:80] or "Unity model"
                    archive.writestr(f"{i}_{safe}.glb", data)

            return Response(out.getvalue(), media_type="application/zip")

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Unity bundle conversion failed")
        raise HTTPException(422, "Kunne ikke lese Unity AssetBundle: " + str(exc)[:240])
