// Qasid admin: send the session's CSRF token with every HTMX request.
// Loaded as a file because the Content-Security-Policy forbids inline scripts.
(function () {
  "use strict";
  var meta = document.querySelector('meta[name="csrf-token"]');
  if (meta && meta.content) {
    document.body.setAttribute("hx-headers", JSON.stringify({ "X-CSRF-Token": meta.content }));
  }
})();
