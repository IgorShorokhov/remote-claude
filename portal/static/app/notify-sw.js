self.addEventListener('install', () => self.skipWaiting())

self.addEventListener('push', (event) => {
  const fallback = { title: 'Claude', body: 'Something needs your attention', url: '/', tag: 'portal' }
  event.waitUntil(
    fetch('/api/prefs/notifications/latest', { credentials: 'include' })
      .then((response) => (response.ok ? response.json() : null))
      .catch(() => null)
      .then((data) => {
        const note = (data && data.message) || fallback
        return self.registration.showNotification(note.title, { body: note.body, tag: note.tag, renotify: true, icon: '/app/icon-192.png', data: { url: note.url } })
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
