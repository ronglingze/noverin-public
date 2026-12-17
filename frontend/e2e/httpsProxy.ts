import { execFileSync } from 'node:child_process'
import { createHash, randomUUID, X509Certificate } from 'node:crypto'
import { once } from 'node:events'
import { readFileSync } from 'node:fs'
import http from 'node:http'
import https from 'node:https'
import net, { type Socket } from 'node:net'
import path from 'node:path'

export async function httpsProxy(root: string, upstreamPort: number) {
  const keyFile = path.join(root, 'proxy.key')
  const certFile = path.join(root, 'proxy.pem')
  execFileSync('openssl', [
    'req', '-new', '-x509', '-nodes', '-days', '1', '-newkey', 'rsa:2048',
    '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
    '-keyout', keyFile, '-out', certFile,
  ], { stdio: 'pipe' })
  const cert = readFileSync(certFile)
  const pin = createHash('sha256').update(
    new X509Certificate(cert).publicKey.export({ format: 'der', type: 'spki' }),
  ).digest('base64')
  const token = randomUUID()
  const cookie = `noverin-session=${token}`
  const authorized = (request: http.IncomingMessage) => request.headers.cookie?.split(';').some(value => value.trim() === cookie)
  let upgrades = 0
  const peers = new Set<Socket>()
  const server = https.createServer({ cert, key: readFileSync(keyFile) }, (request, response) => {
    if (request.url === `/test-login?code=${token}`) {
      response.writeHead(303, { 'Set-Cookie': `${cookie}; Path=/; Secure; HttpOnly; SameSite=Strict`, Location: '/' }).end()
      return
    }
    if (!authorized(request)) {
      response.writeHead(401).end()
      return
    }
    const outbound = http.request({
      hostname: '127.0.0.1', port: upstreamPort, method: request.method, path: request.url,
      headers: { ...request.headers, 'x-forwarded-proto': 'https' },
    }, upstream => {
      response.writeHead(upstream.statusCode || 502, upstream.headers)
      upstream.pipe(response)
    })
    outbound.on('error', () => response.writeHead(502).end())
    request.pipe(outbound)
  })
  server.on('upgrade', (request, socket, head) => {
    if (!authorized(request)) {
      socket.end('HTTP/1.1 401 Unauthorized\r\nConnection: close\r\n\r\n')
      return
    }
    upgrades += 1
    const upstream = net.connect(upstreamPort, '127.0.0.1', () => {
      const headers = Object.entries(request.headers).map(([key, value]) => `${key}: ${value}`)
      upstream.write([`${request.method} ${request.url} HTTP/1.1`, ...headers, 'X-Forwarded-Proto: https', '', ''].join('\r\n'))
      if (head.length) upstream.write(head)
      socket.pipe(upstream).pipe(socket)
    })
    upstream.on('error', () => socket.destroy())
    socket.on('error', () => upstream.destroy())
    socket.on('close', () => upstream.destroy())
  })
  server.on('connection', socket => {
    peers.add(socket)
    socket.on('close', () => peers.delete(socket))
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('Missing reverse proxy address')
  const origin = `https://127.0.0.1:${address.port}`
  return {
    origin, loginUrl: `${origin}/test-login?code=${token}`, pin, cert,
    upgrades: () => upgrades,
    close: () => { for (const peer of peers) peer.destroy(); server.close() },
  }
}
