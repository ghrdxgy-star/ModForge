import asyncio
import gc
import io
import logging
import os
import tempfile
import zipfile

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
import UnityPy
import trimesh

app = FastAPI()
TOKEN = os.environ.get("CONVERTER_TOKEN", "")
logger = logging.getLogger("modforge.converter")
conversion_lock = asyncio.Semaphore(1)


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


def safe_renderer_export(renderer, export_dir, suffix):
    """Export a renderer even when UnityPy encounters missing optional material data."""
    from UnityPy.export.MeshRendererExporter import get_mesh
    from UnityPy.export.MeshExporter import export_mesh_obj

    mesh = get_mesh(renderer)
    if mesh is None:
        return None

    os.makedirs(export_dir, exist_ok=True)
    mesh_name = getattr(mesh, "m_Name", None) or f"mesh_{suffix}"
    safe_name = "".join(ch for ch in str(mesh_name) if ch.isalnum() or ch in "-_")[:80] or f"mesh_{suffix}"
    base = f"{safe_name}_{suffix}"
    material_ptrs = getattr(renderer, "m_Materials", None) or []
    material_names = []
    material_blocks = []

    for index in range(len(getattr(mesh, "m_SubMeshes", []) or [])):
        if index >= len(material_ptrs) or not material_ptrs[index]:
            material_names.append(None)
            continue
        try:
            material = material_ptrs[index].deref_parse_as_object()
            if material is None:
                material_names.append(None)
                continue
            mat_name = getattr(material, "m_Name", None) or f"material_{index}"
            mat_name = "".join(ch for ch in str(mat_name) if ch.isalnum() or ch in "-_")[:80] or f"material_{index}"
            material_names.append(mat_name)

            saved = getattr(material, "m_SavedProperties", None)
            tex_envs = getattr(saved, "m_TexEnvs", None) or []
            colors = getattr(saved, "m_Colors", None) or []
            color_map = { (key if isinstance(key, str) else getattr(key, "name", str(key))): value for key, value in colors }
            color = color_map.get("_Color", (0.8, 0.8, 0.8, 1.0))
            if not isinstance(color, (tuple, list)):
                color = (getattr(color, "R", 0.8), getattr(color, "G", 0.8), getattr(color, "B", 0.8), getattr(color, "A", 1.0))
            block = [
                f"newmtl {mat_name}",
                f"Kd {float(color[0]):.4f} {float(color[1]):.4f} {float(color[2]):.4f}",
                "Ka 0.2000 0.2000 0.2000",
                "Ks 0.1000 0.1000 0.1000",
                "Ns 20.0000",
                "d 1.0000",
            ]
            for key, tex_env in tex_envs:
                key_name = key if isinstance(key, str) else getattr(key, "name", str(key))
                texture_ptr = getattr(tex_env, "m_Texture", None)
                if not texture_ptr:
                    continue
                try:
                    texture = texture_ptr.deref_parse_as_object()
                    if texture is None:
                        continue
                    image = texture.image
                    texture_name = getattr(texture, "m_Name", None) or key_name or f"texture_{index}"
                    texture_name = "".join(ch for ch in str(texture_name) if ch.isalnum() or ch in "-_")[:70] or f"texture_{index}"
                    texture_file = f"{base}_{index}_{texture_name}.png"
                    image.save(os.path.join(export_dir, texture_file))
                    if key_name in ("_MainTex", "_BaseMap"):
                        block.append(f"map_Kd {texture_file}")
                except Exception as exc:
                    logger.warning("Texture export skipped for material %s: %s", mat_name, exc)
            material_blocks.append("\n".join(block))
        except Exception as exc:
            logger.warning("Material export skipped at slot %d: %s", index, exc)
            material_names.append(None)

    obj_text = export_mesh_obj(mesh, material_names if any(material_names) else None)
    if not obj_text:
        return None
    obj_path = os.path.join(export_dir, base + ".obj")
    with open(obj_path, "w", encoding="utf8", newline="") as handle:
        handle.write(obj_text.replace(f"{mesh_name}.mtl", base + ".mtl"))
    if material_blocks:
        with open(os.path.join(export_dir, base + ".mtl"), "w", encoding="utf8", newline="") as handle:
            handle.write("\n\n".join(material_blocks))
    return obj_path


def export_glb(scene):
    data = scene.export(file_type="glb")
    data = data.encode() if isinstance(data, str) else data
    # Validate the generated file before it can replace the working fallback.
    check = trimesh.load(io.BytesIO(data), file_type="glb", force="scene", process=False)
    if check is None or not check.geometry:
        raise ValueError("GLB validation found no geometry")
    return data


def convert_raw(raw):
    try:
        # The request body is a ZIP containing multiple Unity bundles.
        # Load each bundle into one shared UnityPy Environment instead of asking
        # UnityPy to infer a ZIP container: this preserves cross-bundle references
        # and avoids silently ending up with an empty Environment.
        env = UnityPy.Environment()
        loaded_bundle_names = []
        bundle_errors = []
        with zipfile.ZipFile(io.BytesIO(raw), "r") as bundle_archive:
            bundle_entries = [
                item for item in bundle_archive.infolist()
                if not item.is_dir()
                and item.filename.lower().endswith((".bundle", ".assets", ".assetbundle"))
                and "monoscripts" not in item.filename.lower().split("/")[-1]
            ]
            for item in bundle_entries[:8]:
                try:
                    bundle_data = bundle_archive.read(item)
                    env.load_file(io.BytesIO(bundle_data), name=item.filename)
                    loaded_bundle_names.append(item.filename)
                    logger.info("Loaded Unity bundle %s (%d bytes)", item.filename, len(bundle_data))
                except Exception as exc:
                    bundle_errors.append(f"{item.filename}: {str(exc)[:120]}")
                    logger.exception("Could not load Unity bundle %s", item.filename)
        logger.info(
            "Unity bundle package: %d candidate(s), %d loaded, %d Unity file(s), %d object(s)",
            len(bundle_entries), len(loaded_bundle_names), len(env.files), len(env.objects)
        )
        with tempfile.TemporaryDirectory() as td:
            root = os.path.join(td, "export")
            os.makedirs(root, exist_ok=True)

            # UnityPy's built-in renderer exporter is alpha and can fail when
            # optional material arrays or texture pointers are missing. Export
            # mesh/material/texture data defensively instead.
            renderer_exports = 0
            for index, obj in enumerate(env.objects):
                if obj.type.name in ("MeshRenderer", "SkinnedMeshRenderer") and renderer_exports < 48:
                    try:
                        renderer = obj.read()
                        exported = safe_renderer_export(renderer, root, f"{index}_{obj.path_id}")
                        if exported:
                            renderer_exports += 1
                    except Exception as exc:
                        logger.warning("Safe renderer export skipped (%s): %s", obj.type.name, exc)

            obj_paths = []
            for folder, _, files in os.walk(root):
                obj_paths.extend(
                    os.path.join(folder, name)
                    for name in files
                    if name.lower().endswith(".obj")
                )

            # Always inspect standalone Mesh objects too. Some mods have
            # incomplete renderer pointers even though the Mesh data is present.
            known_mesh_names = {os.path.basename(p).lower() for p in obj_paths}
            for index, obj in enumerate(env.objects):
                if len(obj_paths) >= 48:
                    break
                if obj.type.name != "Mesh":
                    continue
                try:
                    mesh = obj.read()
                    mesh_name = getattr(mesh, "m_Name", None) or getattr(mesh, "name", None) or f"mesh_{index}"
                    name = "".join(c for c in str(mesh_name) if c.isalnum() or c in "-_")[:80] or f"mesh_{index}"
                    filename = name + ".obj"
                    if filename.lower() in known_mesh_names:
                        continue
                    dest = os.path.join(root, filename)
                    with open(dest, "w", newline="") as out:
                        out.write(mesh.export())
                    obj_paths.append(dest)
                    known_mesh_names.add(filename.lower())
                except Exception as exc:
                    logger.warning("Standalone Mesh export skipped: %s", exc)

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
                    del scene
                    gc.collect()
                except Exception as exc:
                    logger.warning("Textured conversion failed for %s; trying legacy path: %s", path, exc)
                    try:
                        scene = trimesh.load(path, force="scene", process=False)
                        if scene is None or not scene.geometry:
                            continue
                        data = export_glb(scene)
                        models.append((os.path.basename(path)[:-4] or "Unity model", data))
                        logger.info("Legacy conversion succeeded for %s (%d bytes)", path, len(data))
                        del scene
                        gc.collect()
                    except Exception as fallback_exc:
                        logger.warning("Legacy conversion also failed for %s: %s", path, fallback_exc)


            if not models:
                type_counts = {}
                for obj in env.objects:
                    type_name = obj.type.name
                    type_counts[type_name] = type_counts.get(type_name, 0) + 1
                logger.error(
                    "No exportable meshes. Unity object types: %s; loaded=%s; bundle_errors=%s",
                    type_counts, loaded_bundle_names, bundle_errors
                )
                raise HTTPException(
                    422,
                    "Unity-bundle ble lest, men fant ingen mesh som kunne konverteres. Objekt-typer: " +
                    ", ".join(f"{k}:{v}" for k, v in sorted(type_counts.items())[:16])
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


@app.post("/convert")
async def convert(request: Request):
    if not TOKEN or request.headers.get("x-converter-token") != TOKEN:
        raise HTTPException(401, "Unauthorized")
    raw = await request.body()
    if len(raw) > 80 * 1024 * 1024:
        raise HTTPException(413, "Bundle too large")
    if not raw:
        raise HTTPException(400, "Empty bundle")
    async with conversion_lock:
        return await run_in_threadpool(convert_raw, raw)
