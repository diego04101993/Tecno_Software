// One process, three private Unix sockets. Never receives an application body or forwards a request.
import http from 'node:http';
import {randomUUID, createHash} from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {performance} from 'node:perf_hooks';

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const hash = /^[a-f0-9]{64}$/;
const answer = (res, status, data) => {
    if (res.destroyed || res.writableEnded) return;
    const body = data ? JSON.stringify(data) : '';
    res.writeHead(status, {'Content-Length': Buffer.byteLength(body), 'Cache-Control': 'no-store'});
    res.end(body);
};

export async function startFence({root, leaseMs=30000, freezeMs=5000, max=4096}) {
    const incarnation = randomUUID();
    let phase = 'closed', seal = null, owner = null, drain = null, timer = null;
    const issued = new Map(), waiting = new Map(), consumed = new Map(), servers = [];
    let firstInstallBlue = false;
    function state() {
        const status = {incarnation, phase, seal, issued:issued.size, waiting:waiting.size};
        if (firstInstallBlue) status.first_install_blue = true;
        return status;
    }
    function failClosed() {
        phase = 'blocked';
        for (const res of waiting.values()) answer(res, 503);
        waiting.clear();
        clearTimeout(timer);
        if (drain) answer(drain, 503, state());
        drain = null;
    }
    function checkDrained() {
        if (phase !== 'draining' || issued.size) return;
        phase = 'frozen';
        clearTimeout(timer);
        answer(drain, 200, state());
        drain = null;
    }
    function grant(id, res) {
        if (res.destroyed) return;
        issued.set(id, performance.now() + leaseMs);
        answer(res, 204);
    }
    function issue(id, res) {
        if (issued.has(id) || waiting.has(id) || consumed.has(id)) return answer(res, 409);
        if (issued.size + waiting.size >= max) return answer(res, 503);
        if (phase === 'open') return grant(id, res);
        if (!['frozen','draining'].includes(phase)) return answer(res, 503);
        waiting.set(id, res);
        res.on('close', () => waiting.delete(id));
    }
    function admit(id, res) {
        const expires = issued.get(id);
        if (!expires || expires <= performance.now() || !['open','draining'].includes(phase))
            return answer(res, 409);
        issued.delete(id);
        consumed.set(id, performance.now()+leaseMs);
        answer(res, 204);
        checkDrained();
    }
    async function control(req, res) {
        if (req.method !== 'POST') return answer(res, 405);
        let value = '';
        for await (const part of req) {
            if (value.length + part.length > 512) return answer(res, 400);
            value += part.toString('ascii');
        }
        let data;
        try { data = JSON.parse(value); } catch { return answer(res, 400); }
        if (!data || Array.isArray(data) || typeof data !== 'object') return answer(res, 400);
        if (req.url === '/status') return answer(res, 200, state());
        if (typeof data.seal !== 'string' || !hash.test(data.seal)) return answer(res, 409);
        if ((req.url === '/initialize' || req.url === '/initialize-blue') && phase === 'closed') {
            // Custody is on a private independent RO filesystem. No implicit bootstrap.
            const file = '/var/lib/bgv2-generation-interlock/custody.json';
            const st = await fs.lstat(file);
            if (!st.isFile() || st.uid !== 0 || (st.mode & 0o777) !== 0o600 || st.nlink !== 1)
                return answer(res, 409);
            const receipt = JSON.parse(await fs.readFile(file, 'utf8'));
            // Python writes canonical keys in sorted order. The digest covers those exact contents.
            const actual = createHash('sha256').update(JSON.stringify(receipt.state)).digest('hex');
            const permit = receipt.state;
            if (receipt.sha256 !== actual || permit.version !== 1 || phase !== 'closed')
                return answer(res, 409);
            if (req.url === '/initialize-blue') {
                const grant = permit.first_blue_boot;
                if (permit.mode !== 'HOLD' || permit.capture_closed !== false || permit.inventory !== null
                    || permit.parent !== null || !grant || grant.incarnation !== incarnation
                    || data.incarnation !== incarnation || grant.seal !== data.seal
                    || !Number.isSafeInteger(data.generation) || data.generation < 0
                    || grant.generation !== data.generation || !hash.test(data.plan_sha256)
                    || grant.plan_sha256 !== data.plan_sha256) return answer(res, 409);
                firstInstallBlue = true;
            } else if (permit.mode !== 'ARMED' || permit.writer !== 'split'
                       || permit.seal !== data.seal || permit.incarnation !== incarnation) return answer(res, 409);
            seal = data.seal; phase = 'open';
            return answer(res, 200, state());
        }
        if (typeof data.owner !== 'string' || !uuid.test(data.owner)) return answer(res, 409);
        if (firstInstallBlue) return answer(res, 409);
        if (req.url === '/freeze' && phase === 'open' && data.seal === seal) {
            phase = 'draining'; owner = data.owner; drain = res;
            // Ambiguous writer loss never opens dispatch.
            res.on('close', () => { if (drain === res) failClosed(); });
            timer = setTimeout(failClosed, freezeMs);
            return checkDrained();
        }
        if (req.url === '/commit' && phase === 'frozen' && owner === data.owner) {
            seal = data.seal; owner = null; phase = 'open';
            for (const [id, pending] of waiting) grant(id, pending);
            waiting.clear();
            return answer(res, 200, state());
        }
        return answer(res, 409);
    }
    const cleanup = setInterval(() => {
        const now = performance.now();
        for (const [id, expiry] of consumed) if (expiry <= now) consumed.delete(id);
        for (const [id, expiry] of issued) {
            if (expiry > now) continue;
            issued.delete(id);
            // Without an authority admission this lease cannot cross a reload.
            if (phase === 'draining') failClosed();
        }
    }, Math.min(1000,leaseMs));
    cleanup.unref();

    async function close() {
        failClosed();
        clearInterval(cleanup);
        await Promise.all(servers.map(s => new Promise(resolve => {
            s.close(resolve); s.closeAllConnections();
        })));
    }
    try {
        for (const role of ['issue','admit','control']) {
            const dir = path.join(root,role), st = await fs.lstat(dir);
            if (!st.isDirectory() || (st.mode & 0o077) || st.uid !== process.getuid())
                throw new Error('Private socket directory required: '+role);
            const server = http.createServer((req, res) => {
                if (role === 'control') {
                    control(req, res).catch(() => { failClosed(); answer(res, 503); });
                    return;
                }
                const id = req.url.slice(1);
                if (req.method !== 'GET' || !uuid.test(id) ||
                    req.headers['transfer-encoding'] || Number(req.headers['content-length'] || 0) !== 0)
                    return answer(res, 400);
                if (role === 'issue') issue(id, res); else admit(id, res);
            });
            const socket = path.join(dir,'sock');
            // listen fails if a prior owner still has the path; never unlink another daemon.
            await new Promise((resolve,reject) => {
                server.once('error',reject); server.listen(socket,resolve);
            });
            servers.push(server);
            await fs.chmod(socket,0o600);
        }
    } catch (err) { await close(); throw err; }
    return {close};
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    process.umask(0o077);
    await startFence({root:'/run/edge-dispatch'});
}
