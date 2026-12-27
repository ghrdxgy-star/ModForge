const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

const PORT = process.env.PORT || 10000;
const API_KEY = process.env.MODIO_API_KEY;
const API_BASE = process.env.MODIO_API_URL || "";
const ROOT = __dirname;
const cache = new Map();
const AdmZip = require("adm-zip");
const previewCache = new Map();
const PREVIEW_MAX_BYTES = 80 * 1024 * 1024;
const CONVERTER_URL = process.env.UNITY_CONVERTER_URL || "";
const CONVERTER_TOKEN = process.env.UNITY_CONVERTER_TOKEN || "";
const TTL = 45_000;

function send(res, status, data, headers = {}) {
  res.writeHead(status, { "Content-Type": "application/json; charset=utf-8", ...headers });
  res.end(JSON.stringify(data));
}
function safeText(v, max = 120) {
  return String(v || "").trim().slice(0, max);
}
async function modio(url) {
  if (!API_KEY) throw new Error("MODIO_API_KEY mangler i Render Environment.");
  if (!API_BASE) throw new Error("MODIO_API_URL mangler. Kopier API path fra mod.io/me/access og legg den inn i Render.");
  const base = API_BASE.endsWith("/") ? API_BASE : API_BASE + "/";
  const u = new URL(url.replace(/^\/+/, ""), base);
  u.searchParams.set("api_key", API_KEY);
  const key = u.toString();
  const cached = cache.get(key);
  if (cached && Date.now() - cached.at < TTL) return cached.data;
  const response = await fetch(key, { headers: { Accept: "application/json" } });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const e = new Error(data.error?.message || data.message || "mod.io svarte med feil " + response.status);
    e.status = response.status;
    throw e;
  }
  cache.set(key, { at: Date.now(), data });
  return data;
}
function cleanGame(g) {
  return {
    id: g.id, name: g.name, summary: g.summary || "",
    logo: g.logo?.thumb_320x180 || g.logo?.thumb_640x360 || g.logo?.original || null,
    mod_count: g.stats?.mods || 0, date_updated: g.date_updated,
    maturity: g.maturity_options ?? 0
  };
}
function cleanMod(m) {
  return {
    id: m.id, name: m.name, summary: m.summary || "",
    description: m.description || "", logo: m.logo?.thumb_320x180 || m.logo?.thumb_640x360 || m.logo?.original || null,
    downloads: m.stats?.downloads_total || 0, filesize: Number(m.modfile?.filesize || 0), date_updated: m.date_updated,
    maturity: m.maturity_option ?? 0,
    tags: Array.isArray(m.tags) ? m.tags.map(t => typeof t === "string" ? t : (t.name || t.tag || "")).filter(Boolean) : [],
    profile_url: m.profile_url || null,
    modfile: m.modfile || null
  };
}
async function route(req, res) {
  const parsed = new URL(req.url, "http://localhost");
  const pathname = parsed.pathname;

  if (pathname !== "/api/health" && !process.env.SITE_PASSWORD) {
    res.writeHead(503, { "Content-Type": "text/plain; charset=utf-8" });
    return res.end("ModForge er ikke konfigurert ennå. Legg inn SITE_PASSWORD i Render Environment.");
  }
  if (pathname !== "/api/health") {
    const auth = req.headers.authorization || "";
    const expected = "Basic " + Buffer.from("modforge:" + process.env.SITE_PASSWORD).toString("base64");
    if (auth !== expected) {
      res.writeHead(401, { "WWW-Authenticate": 'Basic realm="ModForge"' });
      return res.end("Passord kreves");
    }
  }

  if (pathname === "/api/health") return send(res, 200, { ok: true, configured: Boolean(API_KEY) });
  if (pathname.startsWith("/api/")) {
    try {
      if (pathname === "/api/games") {
        const params = new URLSearchParams({
          _limit: String(Math.min(100, Math.max(1, Number(parsed.searchParams.get("limit")) || 50))),
          _offset: String(Math.max(0, Number(parsed.searchParams.get("offset")) || 0)),
          _sort: (["popular", "name", "date_updated"].includes(parsed.searchParams.get("sort")) ? parsed.searchParams.get("sort") : "popular")
        });
        const search = safeText(parsed.searchParams.get("search"), 100);
        if (search) params.set("_q", search);
        const data = await modio("/games?" + params.toString());
        let rawGames = data.data || [];
        if (!search && params.get("_sort") === "popular" && Number(parsed.searchParams.get("offset") || 0) === 0) {
          const featured = await modio("/games?name_id=bonelab&_limit=1");
          const bonelab = (featured.data || []).filter(g => Number(g.maturity_options ?? 0) !== 8);
          rawGames = [...bonelab, ...rawGames.filter(g => !bonelab.some(b => b.id === g.id))];
        }
        const games = rawGames.filter(g => Number(g.maturity_options ?? 0) !== 2).map(cleanGame);
        return send(res, 200, { data: games, result_total: data.result_total || games.length });
      }
      const modsMatch = pathname.match(/^\/api\/games\/(\d+)\/mods$/);
      if (modsMatch) {
        const params = new URLSearchParams({
          _limit: String(Math.min(100, Math.max(1, Number(parsed.searchParams.get("limit")) || 30))),
          _offset: String(Math.max(0, Number(parsed.searchParams.get("offset")) || 0)),
          _sort: parsed.searchParams.get("sort") === "updated" ? "date_updated" : parsed.searchParams.get("sort") === "name" ? "name" : "popular"
        });
        const search = safeText(parsed.searchParams.get("search"), 100);
        // Search mod names by substring. _q can behave inconsistently for short/partial terms on mod listings.
        if (search) params.set("name-lk", "*" + search.replace(/[\\*]/g, "") + "*");
        const data = await modio("/games/" + modsMatch[1] + "/mods?" + params.toString());
        const mods = (data.data || []).filter(m => Number(m.maturity_option ?? 0) === 0).map(cleanMod);
        return send(res, 200, { data: mods, result_total: data.result_total || mods.length });
      }
      const modMatch = pathname.match(/^\/api\/games\/(\d+)\/mods\/(\d+)$/);
      if (modMatch) {
        const data = await modio("/games/" + modMatch[1] + "/mods/" + modMatch[2]);
        if (Number(data.maturity_option ?? 0) !== 0) return send(res, 404, { error: "Denne modden er ikke tilgjengelig." });
        return send(res, 200, cleanMod(data));
      }
      const filesMatch = pathname.match(/^\/api\/games\/(\d+)\/mods\/(\d+)\/files$/);
      if (filesMatch) {
        const data = await modio("/games/" + filesMatch[1] + "/mods/" + filesMatch[2] + "/files");
        const files = (data.data || []).map(f => ({
          id: f.id, filename: f.filename, filesize: f.filesize,
          version: f.version, date_added: f.date_added,
          binary_url: f.download?.binary_url || null
        }));
        return send(res, 200, { data: files });
      }
      const previewFileMatch = pathname.match(/^\/api\/games\/(\d+)\/mods\/(\d+)\/preview\/(\d+)$/);
      if (previewFileMatch) {
        const key = previewFileMatch[1] + ":" + previewFileMatch[2];
        const models = previewCache.get(key);
        const index = Number(previewFileMatch[3]);
        if (!models || !models[index]) return send(res, 404, { error: "Forhåndsvisningen er utløpt. Åpne modden på nytt." });
        res.writeHead(200, { "Content-Type": "model/gltf-binary", "Content-Length": models[index].buffer.length, "Cache-Control": "private, max-age=300" });
        return res.end(models[index].buffer);
      }
      const previewMatch = pathname.match(/^\/api\/games\/(\d+)\/mods\/(\d+)\/preview$/);
      if (previewMatch) {
        const key = previewMatch[1] + ":" + previewMatch[2];
        const cachedModels = previewCache.get(key);
        if (cachedModels) return send(res, 200, { data: cachedModels.map((m, i) => ({ name: m.name, url: "/api/games/" + previewMatch[1] + "/mods/" + previewMatch[2] + "/preview/" + i })) });
        const filesData = await modio("/games/" + previewMatch[1] + "/mods/" + previewMatch[2] + "/files");
        let archive = null;
        for (const file of (filesData.data || [])) {
          const url = file.download?.binary_url;
          if (!url) continue;
          const response = await fetch(url);
          if (!response.ok) continue;
          const declaredSize = Number(response.headers.get("content-length") || file.filesize || 0);
          if (declaredSize > PREVIEW_MAX_BYTES) continue;
          const bytes = Buffer.from(await response.arrayBuffer());
          if (bytes.length > PREVIEW_MAX_BYTES) continue;
          archive = bytes;
          break;
        }
        if (!archive) return send(res, 404, { error: "Fant ingen tilgjengelig modfil som er liten nok til å forhåndsvise." });
        let zip;
        try { zip = new AdmZip(archive); } catch { return send(res, 415, { error: "Modfilen er ikke et ZIP-arkiv som ModForge kan undersøke." }); }
        const models = zip.getEntries().filter(entry => !entry.isDirectory && /\.glb$/i.test(entry.entryName) && !entry.entryName.split("/").some(part => part === "..")).slice(0, 8).map(entry => ({ name: entry.entryName.split("/").pop(), buffer: entry.getData() })).filter(model => model.buffer && model.buffer.length > 0);
        const entries = zip.getEntries().filter(entry => !entry.isDirectory && !entry.entryName.split("/").some(part => part === ".."));
        const extensions = [...new Set(entries.map(entry => path.extname(entry.entryName).toLowerCase()).filter(Boolean))];
        let conversionError = "";
        if (!models.length && CONVERTER_URL && CONVERTER_TOKEN) {
          // BONELAB mods can split renderer, mesh and material data across bundles.
          // Send related bundles together so UnityPy can resolve cross-bundle references.
          const bundles = entries.filter(entry => {
            const name = entry.entryName.toLowerCase();
            return [".bundle", ".assets", ".assetbundle"].some(ext => name.endsWith(ext)) &&
              !name.split("/").pop().includes("monoscripts");
          }).slice(0, 8);
          try {
            const bundleZip = new AdmZip();
            let totalBytes = 0;
            for (const bundle of bundles) {
              const bytes = bundle.getData();
              if (!bytes.length) continue;
              totalBytes += bytes.length;
              if (totalBytes > PREVIEW_MAX_BYTES) throw new Error("Unity-bundlepakken er større enn 80 MB.");
              bundleZip.addFile(bundle.entryName, bytes);
            }
            if (bundles.length && totalBytes > 0) {
              const converted = await fetch((CONVERTER_URL.endsWith("/") ? CONVERTER_URL.slice(0, -1) : CONVERTER_URL) + "/convert", {
                method: "POST",
                headers: { "Content-Type": "application/octet-stream", "X-Converter-Token": CONVERTER_TOKEN },
                body: bundleZip.toBuffer(),
                signal: AbortSignal.timeout(120000)
              });
              if (!converted.ok) {
                const detail = await converted.text().catch(() => "");
                conversionError = detail.slice(0, 240) || "Unity-konverteringen feilet.";
              } else {
                const convertedZip = new AdmZip(Buffer.from(await converted.arrayBuffer()));
                const convertedModels = convertedZip.getEntries()
                  .filter(entry => !entry.isDirectory && entry.entryName.toLowerCase().endsWith(".glb") && !entry.entryName.split("/").some(part => part === ".."))
                  .slice(0, 8)
                  .map(entry => ({ name: entry.entryName.split("/").pop(), buffer: entry.getData() }))
                  .filter(model => model.buffer && model.buffer.length > 0);
                models.push(...convertedModels);
              }
            }
          } catch (err) {
            conversionError = String(err.message || err).slice(0, 240);
          }
        }
        if (!models.length) {
          return send(res, 200, {
            data: [],
            archiveInfo: {
              fileCount: entries.length,
              extensions,
              files: entries.slice(0, 40).map(entry => entry.entryName),
              message: extensions.some(ext => [".bundle", ".assets", ".assetbundle"].includes(ext))
                ? (conversionError ? "Fant Unity AssetBundles, men konverteringen feilet: " + conversionError : "Fant Unity AssetBundles, men ingen modell kunne eksporteres fra disse filene.")
                : "Fant ingen GLB-modellfiler i arkivet. Modden kan inneholde spillspesifikke filer eller modeller i et annet format."
            }
          });
        }
        previewCache.set(key, models);
        return send(res, 200, { data: models.map((m, i) => ({ name: m.name, url: "/api/games/" + previewMatch[1] + "/mods/" + previewMatch[2] + "/preview/" + i })) });
      }
      const downloadMatch = pathname.match(/^\/api\/games\/(\d+)\/mods\/(\d+)\/download$/);
      if (downloadMatch) {
        const data = await modio("/games/" + downloadMatch[1] + "/mods/" + downloadMatch[2] + "/files");
        const file = (data.data || []).find(f => f.download?.binary_url);
        if (!file) return send(res, 404, { error: "Ingen nedlastbar fil er publisert for denne modden." });
        res.writeHead(302, { Location: file.download.binary_url, "Cache-Control": "no-store" });
        return res.end();
      }
      return send(res, 404, { error: "Ukjent API-rute." });
    } catch (error) {
      return send(res, error.status || 500, { error: error.message || "Ukjent feil fra mod.io." });
    }
  }

  const requested = pathname === "/" ? "index.html" : decodeURIComponent(pathname).replace(/^\/+/, "");
  const filePath = path.resolve(ROOT, requested);
  if (!filePath.startsWith(ROOT + path.sep) && filePath !== path.join(ROOT, "index.html")) {
    res.writeHead(403); return res.end("Forbidden");
  }
  fs.readFile(filePath, (err, body) => {
    if (err) { res.writeHead(404); return res.end("Not found"); }
    const ext = path.extname(filePath);
    const types = { ".html":"text/html; charset=utf-8", ".css":"text/css; charset=utf-8", ".js":"text/javascript; charset=utf-8", ".svg":"image/svg+xml", ".png":"image/png", ".jpg":"image/jpeg", ".webp":"image/webp" };
    res.writeHead(200, { "Content-Type": types[ext] || "application/octet-stream" });
    res.end(body);
  });
}
http.createServer((req, res) => route(req, res)).listen(PORT, "0.0.0.0", () => {
  console.log("ModForge running on port " + PORT);
});
