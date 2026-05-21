import { defineConfig, loadEnv } from 'vite';
import { resolve } from 'path';
import { readFileSync, statSync, writeFileSync, existsSync } from 'fs';
import { spawnSync } from 'child_process';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');
  const amapKey = env.AMAP_API_KEY || '';

  if (!amapKey) {
    console.warn('[vite] AMAP_API_KEY is empty — frontend will fail to load Amap JS API.');
  }

  // ---- middleware factories (shared between dev + preview) ----
  // These two endpoints are NOT static assets, so they have to be served by
  // a Vite middleware in BOTH dev (`vite`) and preview (`vite preview`).
  // Without a `configurePreviewServer` registration, `npm run preview` would
  // 404 on `/data/latest.json` and the frontend would show 数据加载失败.

  function attachDataDir(middlewares) {
    const dataDir = resolve(__dirname, 'data');
    middlewares.use('/data', (req, res, next) => {
      try {
        const urlPath = decodeURIComponent((req.url || '/').split('?')[0]);
        if (urlPath.includes('..')) {
          res.statusCode = 400;
          res.end('bad path');
          return;
        }
        const filePath = resolve(dataDir, '.' + urlPath);
        const st = statSync(filePath);
        if (!st.isFile()) {
          next();
          return;
        }
        res.setHeader('Content-Type', filePath.endsWith('.json') ? 'application/json; charset=utf-8' : 'text/plain; charset=utf-8');
        res.setHeader('Cache-Control', 'no-store');
        res.end(readFileSync(filePath));
      } catch {
        next();
      }
    });
  }

  // POST /api/snapshot — update a single row in
  // data/snapshots/<district>.json, then re-run the merge pipeline so
  // /data/latest.json reflects the change. Body:
  //   { district, name, planned, registered, notFull }
  // Response:
  //   { ok: true, row: <updated row>, mergeLog: "..." }
  function attachSnapshotApi(middlewares) {
    const snapshotsDir = resolve(__dirname, 'data', 'snapshots');
    middlewares.use('/api/snapshot', (req, res, next) => {
      if (req.method !== 'POST') { next(); return; }
      let body = '';
      req.on('data', (c) => { body += c; if (body.length > 1e5) req.destroy(); });
      req.on('end', () => {
        const send = (status, payload) => {
          res.statusCode = status;
          res.setHeader('Content-Type', 'application/json; charset=utf-8');
          res.setHeader('Cache-Control', 'no-store');
          res.end(JSON.stringify(payload));
        };
        let payload;
        try { payload = JSON.parse(body || '{}'); }
        catch (e) { return send(400, { ok: false, error: `invalid json: ${e.message}` }); }

        const district = (payload.district || '').trim();
        const name = (payload.name || '').trim();
        const planned = Number(payload.planned);
        const registered = Number(payload.registered);
        const notFull = !!payload.notFull;

        if (!district || !name) return send(400, { ok: false, error: 'district and name required' });
        if (!Number.isInteger(planned) || planned < 0) return send(400, { ok: false, error: 'planned must be a non-negative integer' });
        if (!Number.isInteger(registered) || registered < 0) return send(400, { ok: false, error: 'registered must be a non-negative integer' });
        if (district.includes('/') || district.includes('..')) return send(400, { ok: false, error: 'bad district' });

        const snapPath = resolve(snapshotsDir, `${district}.json`);
        let blob;
        if (existsSync(snapPath)) {
          try { blob = JSON.parse(readFileSync(snapPath, 'utf8')); }
          catch (e) { return send(500, { ok: false, error: `snapshot parse error: ${e.message}` }); }
        } else {
          blob = { district, rows: [] };
        }
        if (!Array.isArray(blob.rows)) blob.rows = [];

        const ratePct = registered > 0 && !notFull
          ? `${Math.min(100, (planned / registered) * 100).toFixed(2)}%`
          : '100.00%';

        const nowIso = new Date().toISOString();
        const idx = blob.rows.findIndex((r) => (r.name || '').trim() === name);
        const updatedRow = {
          name,
          type: '公办',
          planned,
          registered: notFull ? planned : registered,
          notFull,
          rateText: ratePct,
          lastUpdated: nowIso,
        };
        if (idx >= 0) {
          blob.rows[idx] = { ...blob.rows[idx], ...updatedRow };
        } else {
          blob.rows.push(updatedRow);
        }

        try { writeFileSync(snapPath, JSON.stringify(blob, null, 2) + '\n', 'utf8'); }
        catch (e) { return send(500, { ok: false, error: `write failed: ${e.message}` }); }

        const py = process.env.MERGE_PYTHON || 'python3';
        const merge = spawnSync(py, ['pipeline/merge_snapshot.py'], {
          cwd: __dirname,
          encoding: 'utf8',
          timeout: 30_000,
        });
        const mergeLog = `${merge.stdout || ''}${merge.stderr || ''}`.trim();
        // merge exits 3 when geocodes are missing for some schools —
        // that's not a failure for our edit (pre-existing condition).
        if (merge.status !== 0 && merge.status !== 3) {
          return send(500, { ok: false, error: `merge_snapshot.py exit=${merge.status}`, mergeLog });
        }
        send(200, { ok: true, row: idx >= 0 ? blob.rows[idx] : updatedRow, mergeLog });
      });
    });
  }

  return {
    root: resolve(__dirname, 'web'),
    publicDir: false,
    define: {
      __AMAP_KEY__: JSON.stringify(amapKey),
    },
    server: {
      host: '127.0.0.1',
      port: 5173,
      strictPort: true,
    },
    preview: {
      host: '127.0.0.1',
      port: 4173,
      strictPort: true,
    },
    plugins: [
      {
        name: 'serve-data-dir',
        configureServer(server) { attachDataDir(server.middlewares); },
        configurePreviewServer(server) { attachDataDir(server.middlewares); },
      },
      {
        name: 'snapshot-edit-api',
        configureServer(server) { attachSnapshotApi(server.middlewares); },
        configurePreviewServer(server) { attachSnapshotApi(server.middlewares); },
      },
    ],
    build: {
      outDir: resolve(__dirname, 'dist'),
      emptyOutDir: true,
    },
  };
});
