self.addEventListener('install', () => self.skipWaiting())

// The time of the newest notification already shown: one the person has swiped away must not come back with the next push.
const LAST_SHOWN = '/app/last-shown'
const lastShown = () =>
  caches
    .open('portal-notes')
    .then((cache) => cache.match(LAST_SHOWN))
    .then((found) => (found ? found.text() : '0'))
    .then(Number)
    .catch(() => 0)
const keepShown = (at) =>
  caches
    .open('portal-notes')
    .then((cache) => cache.put(LAST_SHOWN, new Response(String(at))))
    .catch(() => undefined)

self.addEventListener('push', (event) => {
  const fallback = { title: 'Claude', body: 'Something needs your attention', url: '/', tag: 'portal' }
  event.waitUntil(
    fetch('/api/prefs/notifications/latest', { credentials: 'include' })
      .then((response) => (response.ok ? response.json() : null))
      .catch(() => null)
      .then(async (data) => {
        const notes = data && data.recent && data.recent.length ? data.recent : [(data && data.message) || fallback]
        const last = await lastShown()
        const fresh = notes.filter((note) => !note.at || note.at > last)
        const list = fresh.length ? fresh : [notes[notes.length - 1]]
        await keepShown(Math.max(last, ...notes.map((note) => note.at || 0)))
        await Promise.all(
          list.map((note) =>
            self.registration.showNotification(note.title, { body: note.body, tag: note.tag, renotify: fresh.length > 0, icon: '/app/icon-192.png', data: { url: note.url } }),
          ),
        )
      }),
  )
})

self.addEventListener('notificationclick', (event) => {
  event.notification.close()
  const url = (event.notification.data && event.notification.data.url) || '/'
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windows) => {
      const open = windows.find((client) => new URL(client.url).pathname === '/')
      if (!open) return self.clients.openWindow(url)
      open.postMessage({ type: 'portal-open', url })
      return open.focus()
    }),
  )
})

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url)
  if (event.request.method !== 'POST' || url.pathname !== '/app/share-target') return
  event.respondWith(
    event.request
      .formData()
      .then(async (form) => {
        const cache = await caches.open('portal-share')
        const files = form.getAll('files').filter((item) => typeof item !== 'string')
        const words = [form.get('title'), form.get('text')].filter(Boolean).join('\n')
        if (words) files.push(new File([words], 'shared-text.txt', { type: 'text/plain' }))
        await Promise.all(
          files.slice(0, 10).map((file, index) =>
            cache.put(`/app/shared/${Date.now()}-${index}`, new Response(file, { headers: { 'content-type': file.type, 'x-name': encodeURIComponent(file.name) } })),
          ),
        )
      })
      .catch(() => undefined)
      .then(() => Response.redirect('/#share', 303)),
  )
})
