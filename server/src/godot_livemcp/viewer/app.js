(function () {
  "use strict";

  var GAV1_HEADER_SIZE = 32;
  var params = new URLSearchParams(window.location.search);
  var token = params.get("token") || "";

  if (params.has("token")) {
    window.history.replaceState(null, "", window.location.pathname);
  }

  var statusEl = document.getElementById("status");
  var canvas = document.getElementById("viewport");
  var ctx = canvas.getContext("2d");
  var renderPending = false;
  var latestBuffer = null;

  function setStatus(text) {
    if (statusEl) {
      statusEl.textContent = text;
    }
  }

  function extractJpegSlice(buffer) {
    if (buffer.byteLength <= GAV1_HEADER_SIZE) {
      return null;
    }
    var view = new DataView(buffer);
    if (
      view.getUint8(0) !== 0x47 ||
      view.getUint8(1) !== 0x41 ||
      view.getUint8(2) !== 0x56 ||
      view.getUint8(3) !== 0x31
    ) {
      return null;
    }
    var metaLen = view.getUint32(28, true);
    var jpegOffset = GAV1_HEADER_SIZE + metaLen;
    if (jpegOffset >= buffer.byteLength) {
      return null;
    }
    return new Uint8Array(buffer, jpegOffset);
  }

  function renderNextFrame() {
    if (renderPending || !latestBuffer) {
      return;
    }
    var buffer = latestBuffer;
    latestBuffer = null;
    var jpeg = extractJpegSlice(buffer);
    if (!jpeg) {
      return;
    }
    renderPending = true;
    var blob = new Blob([jpeg], { type: "image/jpeg" });
    createImageBitmap(blob)
      .then(function (bitmap) {
        if (canvas.width !== bitmap.width || canvas.height !== bitmap.height) {
          canvas.width = bitmap.width;
          canvas.height = bitmap.height;
        }
        ctx.drawImage(bitmap, 0, 0);
        bitmap.close();
      })
      .catch(function () {
        setStatus("Frame decode error");
      })
      .finally(function () {
        renderPending = false;
        if (latestBuffer) {
          renderNextFrame();
        }
      });
  }

  function connect() {
    var proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    var wsUrl = proto + "//" + window.location.host + "/ws/viewer";
    var ws = new WebSocket(wsUrl);
    ws.binaryType = "arraybuffer";

    ws.addEventListener("open", function () {
      ws.send(JSON.stringify({ type: "auth", token: token }));
    });

    ws.addEventListener("message", function (event) {
      if (event.data instanceof ArrayBuffer) {
        latestBuffer = event.data;
        renderNextFrame();
        return;
      }
      if (typeof event.data === "string") {
        try {
          var msg = JSON.parse(event.data);
          if (msg.type === "auth_ok") {
            setStatus(msg.connected ? "Connected" : "Waiting for Godot");
          } else if (
            msg.type === "event" &&
            msg.event &&
            msg.event.method === "event.connection_status" &&
            msg.event.params
          ) {
            setStatus("Status: " + String(msg.event.params.status || "unknown"));
          }
        } catch (_err) {
          return;
        }
      }
    });

    ws.addEventListener("close", function (event) {
      if (event.code === 4001) {
        setStatus("Unauthorized: reopen viewer from MCP");
        return;
      }
      setStatus("Disconnected");
    });

    ws.addEventListener("error", function () {
      setStatus("Connection error");
    });
  }

  if (!token) {
    setStatus("Missing viewer token");
    return;
  }

  connect();
})();
