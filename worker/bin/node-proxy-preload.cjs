'use strict'
// Preloaded into every Node process in the worker's sandbox (NODE_OPTIONS=--require, set by
// toolenv.py only when a proxy is set), so that the global fetch() goes through the sandbox's
// proxy on Node versions whose fetch ignores HTTP(S)_PROXY.
//
// Why: the sandbox's only way out is its HTTP proxy. Node's built-in fetch (undici) reads the proxy
// variables only with NODE_USE_ENV_PROXY=1, and only from Node 24 and 22.21; repos that pin Node 20
// (example-wallet: 20.19) fail every fetch(). The install scripts of askar-nodejs, anoncreds-nodejs
// and indy-vdr-nodejs (their *-shared/installBinary.js) download prebuilt libraries from GitHub
// releases with fetch(), so those installs, and every suite that loads them, failed.
//
// What: on such Node versions, fetch() is wrapped. A GET or HEAD without a body to a URL the proxy
// applies to (not in NO_PROXY) is made with node:http/https through the proxy (CONNECT for https),
// following redirects, and returned as a standard Response with the whole body buffered. Anything
// else (other methods, bodies, NO_PROXY hosts, no proxy set, Node with working env-proxy support)
// goes to the original fetch unchanged. Nothing else in the process is touched, and any error in
// setting up leaves fetch as it was. No third-party code: Node 20 does not expose undici's proxy
// agents, and this avoids vendoring undici.
;(function install() {
  try {
    const env = process.env
    const proxy = env.HTTPS_PROXY || env.https_proxy || env.HTTP_PROXY || env.http_proxy
    if (!proxy || typeof globalThis.fetch !== 'function' || globalThis.fetch.__wkProxied) return
    const [major, minor] = process.versions.node.split('.').map(Number)
    const native = major >= 24 || (major === 22 && minor >= 21)
    if (native && env.NODE_USE_ENV_PROXY === '1') return
    const http = require('http')
    const https = require('https')
    const tls = require('tls')
    const net = require('net')
    const original = globalThis.fetch

    function proxyFor(u) {
      if (u.protocol === 'https:') return env.HTTPS_PROXY || env.https_proxy || env.HTTP_PROXY || env.http_proxy
      if (u.protocol === 'http:') return env.HTTP_PROXY || env.http_proxy
      return undefined
    }

    function bypass(u) {
      const list = (env.NO_PROXY || env.no_proxy || '').split(/[,\s]+/).filter(Boolean)
      const host = u.hostname.replace(/^\[|\]$/g, '').toLowerCase()
      const port = u.port || (u.protocol === 'https:' ? '443' : '80')
      for (let e of list) {
        e = e.toLowerCase()
        if (e === '*') return true
        let ep = ''
        const m = /^(.*):(\d+)$/.exec(e)
        if (m && !e.includes(']') && e.split(':').length === 2) { e = m[1]; ep = m[2] }
        e = e.replace(/^\[|\]$/g, '').replace(/^\*?\./, '.')
        if (ep && ep !== port) continue
        if (host === e.replace(/^\./, '') || (e.startsWith('.') && host.endsWith(e))) return true
      }
      return false
    }

    function once(u, method, headers, signal) {
      return new Promise((resolve, reject) => {
        const p = new URL(proxyFor(u))
        const pport = Number(p.port) || (p.protocol === 'https:' ? 443 : 80)
        const auth = p.username ? { 'proxy-authorization': 'Basic ' +
          Buffer.from(decodeURIComponent(p.username) + ':' + decodeURIComponent(p.password)).toString('base64') } : {}
        const done = (err, res) => (err ? reject(err) : resolve(res))
        let req
        const onAbort = () => { if (req) req.destroy(); reject(signal.reason || new Error('aborted')) }
        if (signal) {
          if (signal.aborted) return onAbort()
          signal.addEventListener('abort', onAbort, { once: true })
        }
        const send = (opts, mod) => {
          req = mod.request(opts, (res) => {
            const chunks = []
            res.on('data', (c) => chunks.push(c))
            res.on('end', () => done(null, { status: res.statusCode, message: res.statusMessage,
              headers: res.rawHeaders, body: Buffer.concat(chunks) }))
            res.on('error', done)
          })
          req.on('error', done)
          req.end()
        }
        if (u.protocol === 'http:') {
          send({ host: p.hostname, port: pport, method, path: u.href, headers: { ...headers, ...auth, host: u.host } }, http)
          return
        }
        const port = Number(u.port) || 443
        const target = (u.hostname.includes(':') ? `[${u.hostname}]` : u.hostname) + ':' + port
        const c = (p.protocol === 'https:' ? https : http).request({ host: p.hostname, port: pport, method: 'CONNECT',
          path: target, headers: { host: target, ...auth } })
        req = c
        c.on('connect', (res, socket) => {
          if (res.statusCode !== 200) { socket.destroy(); return done(new Error(`proxy CONNECT ${target}: ${res.statusCode}`)) }
          const servername = u.hostname.replace(/^\[|\]$/g, '')
          send({ host: u.hostname, port, method, path: u.pathname + u.search, headers: { ...headers, host: u.host },
            createConnection: () => tls.connect({ socket, servername: net.isIP(servername) ? undefined : servername }) },
          https)
        })
        c.on('error', done)
        c.end()
      })
    }

    async function proxied(url, method, init) {
      const headers = {}
      new Headers(init.headers || {}).forEach((v, k) => { headers[k] = v })
      const mode = init.redirect || 'follow'
      let u = new URL(url)
      for (let hop = 0; hop <= 20; hop++) {
        const r = await once(u, method, headers, init.signal)
        const loc = r.headers.findIndex((h, i) => i % 2 === 0 && h.toLowerCase() === 'location')
        if ([301, 302, 303, 307, 308].includes(r.status) && loc >= 0 && mode !== 'manual') {
          if (mode === 'error') throw new TypeError('fetch failed: redirect')
          u = new URL(r.headers[loc + 1], u)
          if (r.status === 303) method = method === 'HEAD' ? 'HEAD' : 'GET'
          if (!proxyFor(u) || bypass(u)) return original(u.href, { ...init, method })
          continue
        }
        const h = new Headers()
        for (let i = 0; i < r.headers.length; i += 2) h.append(r.headers[i], r.headers[i + 1])
        const empty = method === 'HEAD' || [101, 204, 205, 304].includes(r.status)
        const res = new Response(empty ? null : r.body, { status: r.status, statusText: r.message || '', headers: h })
        Object.defineProperty(res, 'url', { value: u.href })
        Object.defineProperty(res, 'redirected', { value: hop > 0 })
        return res
      }
      throw new TypeError('fetch failed: too many redirects')
    }

    const wrapped = function fetch(input, init) {
      try {
        init = init || {}
        const isReq = typeof Request === 'function' && input instanceof Request
        const url = isReq ? input.url : String(input instanceof URL ? input.href : input)
        const method = String(init.method || (isReq ? input.method : 'GET')).toUpperCase()
        const u = new URL(url)
        const hasBody = init.body != null || (isReq && input.body != null)
        if (!isReq && !hasBody && (method === 'GET' || method === 'HEAD') && proxyFor(u) && !bypass(u)) {
          return proxied(u.href, method, init).catch((e) => {
            throw Object.assign(new TypeError('fetch failed'), { cause: e })
          })
        }
      } catch (e) { /* not ours to handle: fall through */ }
      return original.apply(this, arguments)
    }
    Object.defineProperty(wrapped, '__wkProxied', { value: true })
    globalThis.fetch = wrapped
  } catch (e) { /* never break a process over this */ }
})()
