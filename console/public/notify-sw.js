// The console's notification service worker (Settings › Notifications, Web Push): shows each push
// the server sends as a notification, and opens the console when one is clicked.
self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = { title: event.data ? event.data.text() : "Sortyard" };
  }
  const title = typeof data.title === "string" ? data.title : "Sortyard";
  const body = typeof data.body === "string" ? data.body : "";
  // SY-DEC-042: the push's destination is `link` (a bind push carries its notify/<id> redemption route).
  const url = typeof data.link === "string" ? data.link : typeof data.url === "string" ? data.url : "./";
  event.waitUntil(self.registration.showNotification(title, { body, data: { url } }));
});
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow(event.notification.data?.url ?? "./"));
});
