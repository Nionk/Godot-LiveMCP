(function () {
  "use strict";

  var GAV1_HEADER_SIZE = 32;
  var DRAG_SEND_INTERVAL = 60;
  var RECONNECT_MIN_DELAY = 500;
  var RECONNECT_MAX_DELAY = 3000;

  var ORBIT_PRESET_ANGLES = {
    front: { yaw_deg: 180, pitch_deg: 10 },
    side_right: { yaw_deg: 90, pitch_deg: 10 },
    side_left: { yaw_deg: -90, pitch_deg: 10 },
    back: { yaw_deg: 0, pitch_deg: 10 },
    top: { yaw_deg: 0, pitch_deg: 85 },
    three_quarter: { yaw_deg: 145, pitch_deg: 28 }
  };

  var ASPECT_LABELS = {
    landscape_sd: "Landscape",
    landscape_md: "Landscape",
    landscape_hd: "Landscape",
    portrait_md: "Portrait",
    portrait_hd: "Portrait",
    square: "Square"
  };

  var VIEW_SOURCE_LABELS = {
    main: "Main",
    detached_3d: "Detached 3D",
    detached_2d: "Detached 2D"
  };

  var LOG_LEVEL_LABELS = {
    all: "All levels",
    error: "Error",
    warning: "Warning",
    info: "Info"
  };

  var params = new URLSearchParams(window.location.search);
  var token = params.get("token") || "";
  if (params.has("token")) {
    window.history.replaceState(null, "", window.location.pathname);
  }

  var els = {
    statusBadge: document.getElementById("status-badge"),
    statusLabel: document.getElementById("status-label"),
    readoutResolution: document.getElementById("readout-resolution"),
    readoutMode: document.getElementById("readout-mode"),
    readoutFps: document.getElementById("readout-fps"),
    btnPause: document.getElementById("btn-pause"),
    pauseLabel: document.getElementById("pause-label"),
    btnSnapshot: document.getElementById("btn-snapshot"),
    btnRecord: document.getElementById("btn-record"),
    recordLabel: document.getElementById("record-label"),
    recordTimer: document.getElementById("record-timer"),
    btnInspector: document.getElementById("btn-inspector"),
    workspaceShell: document.getElementById("workspace-shell"),
    inspectorDrawer: document.getElementById("inspector-drawer"),
    canvas: document.getElementById("viewport-canvas"),
    stageEmpty: document.getElementById("stage-empty"),
    stageHeading: document.getElementById("stage-heading"),
    stageSubtitle: document.getElementById("stage-subtitle"),
    stageNotice: document.getElementById("stage-notice"),
    stageNoticeText: document.getElementById("stage-notice-text"),
    peekIndicator: document.getElementById("peek-indicator"),
    activeInputsHud: document.getElementById("active-inputs-hud"),
    activeInputsKeys: document.getElementById("active-inputs-keys"),
    viewerToast: document.getElementById("viewer-toast"),
    viewerToastIconOk: document.getElementById("viewer-toast-icon-ok"),
    viewerToastIconError: document.getElementById("viewer-toast-icon-error"),
    viewerToastText: document.getElementById("viewer-toast-text"),
    btnReturnAgent: document.getElementById("btn-return-agent"),
    orbitRow: document.getElementById("orbit-presets-row"),
    canvasDragHint: document.getElementById("canvas-drag-hint"),
    countActivity: document.getElementById("count-activity"),
    countLogs: document.getElementById("count-logs"),
    activityEmpty: document.getElementById("activity-empty"),
    activityList: document.getElementById("activity-list"),
    telemetryTickBadge: document.getElementById("telemetry-tick-badge"),
    metricFps: document.getElementById("metric-fps"),
    metricFrameMs: document.getElementById("metric-frame-ms"),
    metricPhysicsMs: document.getElementById("metric-physics-ms"),
    metricDrawCalls: document.getElementById("metric-draw-calls"),
    metricMemory: document.getElementById("metric-memory"),
    metricObjects: document.getElementById("metric-objects"),
    customTelemetryEmpty: document.getElementById("custom-telemetry-empty"),
    customTelemetryList: document.getElementById("custom-telemetry-list"),
    frameMetaList: document.getElementById("frame-meta-list"),
    logLevelTrigger: document.getElementById("log-level-trigger"),
    logLevelLabel: document.getElementById("log-level-label"),
    logLevelListbox: document.getElementById("log-level-listbox"),
    btnCopyLogs: document.getElementById("btn-copy-logs"),
    logsEmpty: document.getElementById("logs-empty"),
    logList: document.getElementById("log-list"),
    footerSession: document.getElementById("footer-session"),
    footerRenderer: document.getElementById("footer-renderer"),
    footerTick: document.getElementById("footer-tick"),
    footerFrames: document.getElementById("footer-frames")
  };

  var ctx = els.canvas ? els.canvas.getContext("2d") : null;
  var textDecoder = typeof TextDecoder !== "undefined" ? new TextDecoder("utf-8") : null;

  var state = {
    ws: null,
    wsOpen: false,
    authenticated: false,
    unauthorizedError: false,
    godotConnected: false,
    reconnecting: false,
    headless: false,
    windowMinimized: false,
    paused: false,
    peekActive: false,
    recording: false,
    recordingStartedAt: 0,
    recordingTimerId: null,
    pendingClipDownload: false,
    clipFps: 10,
    clipMaxSeconds: 10,
    viewSource: "main",
    aspectPreset: "landscape_md",
    streamFps: 30,
    orbitPreset: "three_quarter",
    orbit: { yaw_deg: 145, pitch_deg: 28, distance: 7.0 },
    cam2d: { x: 0, y: 0, zoom: 1.0 },
    activeActions: [],
    lastActiveActionsKey: "",
    lastViewControlsKey: "",
    lastMetaUiUpdateAt: 0,
    frameCount: 0,
    physicsTick: 0,
    lastFrameMeta: null,
    sessionName: "",
    rendererName: "",
    godotVersion: "",
    activityEntries: [],
    logEntries: [],
    logLevelFilter: "all",
    activeTab: "tab-activity",
    inspectorOpen: true,
    reconnectDelay: RECONNECT_MIN_DELAY,
    reconnectTimer: null,
    toastTimer: null,
    renderPending: false,
    latestBuffer: null,
    dragging: false,
    dragPointerId: null,
    dragLastX: 0,
    dragLastY: 0,
    lastDragSentAt: 0,
    dragFlushTimer: null,
    pendingPeekPatch: null,
    pendingPeekRollback: null
  };

  function sendWs(payload) {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  function showToast(message, isError) {
    if (!els.viewerToast || !els.viewerToastText) {
      return;
    }
    var errFlag = Boolean(isError);
    els.viewerToastText.textContent = message;
    els.viewerToast.dataset.tone = errFlag ? "error" : "ok";
    if (els.viewerToastIconOk) {
      if (errFlag) {
        els.viewerToastIconOk.setAttribute("hidden", "");
      } else {
        els.viewerToastIconOk.removeAttribute("hidden");
      }
    }
    if (els.viewerToastIconError) {
      if (errFlag) {
        els.viewerToastIconError.removeAttribute("hidden");
      } else {
        els.viewerToastIconError.setAttribute("hidden", "");
      }
    }
    els.viewerToast.hidden = false;
    if (state.toastTimer) {
      window.clearTimeout(state.toastTimer);
    }
    state.toastTimer = window.setTimeout(function () {
      els.viewerToast.hidden = true;
    }, 3200);
  }

  function showStageNotice(message) {
    if (!els.stageNotice || !els.stageNoticeText) {
      return;
    }
    if (!message) {
      els.stageNotice.hidden = true;
      els.stageNoticeText.textContent = "";
      return;
    }
    els.stageNoticeText.textContent = message;
    els.stageNotice.hidden = false;
  }

  function formatTimestamp(ms) {
    if (!ms) {
      return "--:--:--";
    }
    var d = new Date(ms);
    if (Number.isNaN(d.getTime())) {
      return "--:--:--";
    }
    return d.toTimeString().slice(0, 8);
  }

  function formatElapsed(elapsedMs) {
    var totalTenths = Math.max(0, Math.floor(elapsedMs / 100));
    var tenths = totalTenths % 10;
    var totalSecs = Math.floor(totalTenths / 10);
    var secs = totalSecs % 60;
    var mins = Math.floor(totalSecs / 60);
    var mm = mins < 10 ? "0" + mins : String(mins);
    var ss = secs < 10 ? "0" + secs : String(secs);
    return mm + ":" + ss + "." + tenths;
  }

  function inferAspectPreset(width, height, explicitPreset) {
    if (explicitPreset) {
      if (explicitPreset.indexOf("portrait") === 0) {
        return "portrait_md";
      }
      if (explicitPreset === "square") {
        return "square";
      }
      return "landscape_md";
    }
    if (!width || !height) {
      return state.aspectPreset;
    }
    if (width === height) {
      return "square";
    }
    return height > width ? "portrait_md" : "landscape_md";
  }

  function inferOrientation(width, height, preset) {
    if (preset && ASPECT_LABELS[preset]) {
      return ASPECT_LABELS[preset];
    }
    if (!width || !height) {
      return "";
    }
    if (width === height) {
      return "Square";
    }
    return height > width ? "Portrait" : "Landscape";
  }

  function updateStatusUi() {
    var badgeState = "connecting";
    var badgeText = "CONNECTING";

    if (state.unauthorizedError) {
      badgeState = "error";
      badgeText = "DISCONNECTED";
    } else if (state.reconnecting) {
      badgeState = "reconnecting";
      badgeText = "RECONNECTING";
    } else if (!state.wsOpen || !state.godotConnected) {
      badgeState = state.wsOpen ? "connecting" : "disconnected";
      badgeText = state.wsOpen ? "WAITING FOR GODOT" : "DISCONNECTED";
    } else if (state.headless) {
      badgeState = "headless";
      badgeText = "HEADLESS";
    } else if (state.paused) {
      badgeState = "paused";
      badgeText = "PAUSED BY YOU";
    } else if (state.windowMinimized) {
      badgeState = "minimized";
      badgeText = "WINDOW MINIMIZED";
    } else if (state.activeActions.length > 0) {
      badgeState = "driving";
      badgeText = "AGENT DRIVING";
    } else {
      badgeState = "live";
      badgeText = "LIVE";
    }

    if (els.statusBadge) {
      els.statusBadge.dataset.state = badgeState;
    }
    if (els.statusLabel) {
      els.statusLabel.textContent = badgeText;
    }

    if (els.btnPause && els.pauseLabel) {
      els.btnPause.setAttribute("aria-pressed", state.paused ? "true" : "false");
      if (state.paused) {
        els.btnPause.classList.remove("btn-danger");
        els.btnPause.classList.add("btn-primary");
        els.pauseLabel.textContent = "Resume Agent";
      } else {
        els.btnPause.classList.remove("btn-primary");
        els.btnPause.classList.add("btn-danger");
        els.pauseLabel.textContent = "Pause Agent";
      }
    }

    if (els.btnReturnAgent) {
      els.btnReturnAgent.hidden = !state.peekActive;
    }
    if (els.peekIndicator) {
      els.peekIndicator.hidden = !state.peekActive;
    }

    if (els.stageEmpty && els.canvas) {
      var hasFrame = els.canvas.dataset.hasFrame === "true";
      if (state.godotConnected && state.headless) {
        els.stageEmpty.hidden = false;
        els.stageHeading.textContent = "Headless session active";
        els.stageSubtitle.textContent = "Viewport rendering is unavailable in headless mode. Telemetry, scene tree, input, and logs remain live.";
        showStageNotice("HEADLESS_RENDERING_UNAVAILABLE: Launch without headless mode for live video.");
      } else if (!hasFrame) {
        els.stageEmpty.hidden = false;
        if (state.unauthorizedError) {
          els.stageHeading.textContent = "Session unauthorized";
          els.stageSubtitle.textContent = "Reopen this viewer from godot_open_viewer or the Godot Editor dock.";
          showStageNotice("Unauthorized session token. Reopen the viewer from MCP.");
        } else if (!token && !state.authenticated && !state.wsOpen) {
          els.stageHeading.textContent = "Connecting to viewer";
          els.stageSubtitle.textContent = "Authenticating with the local Live Web Viewer session.";
          showStageNotice("");
        } else if (state.godotConnected) {
          els.stageHeading.textContent = "Starting stream";
          els.stageSubtitle.textContent = "Waiting for the first encoded GAV1 viewport frame from Godot.";
          showStageNotice("");
        } else {
          els.stageHeading.textContent = "Awaiting live stream";
          els.stageSubtitle.textContent = "Connect a windowed Godot session to monitor live frames, inspect telemetry, and take control.";
          showStageNotice("");
        }
      } else {
        els.stageEmpty.hidden = true;
        if (!state.unauthorizedError) {
          showStageNotice("");
        }
      }
    }

    var sessionText = state.sessionName
      ? "Session: " + state.sessionName + (state.godotVersion ? " (Godot " + state.godotVersion + ")" : "")
      : (state.godotConnected ? "Session: connected" : "Session: waiting");
    if (els.footerSession) {
      els.footerSession.textContent = sessionText;
    }
    if (els.footerRenderer) {
      els.footerRenderer.textContent = "Renderer: " + (state.rendererName || "standby");
    }
  }

  function updateViewControlsUi() {
    var sourceBtns = document.querySelectorAll("[data-view-source]");
    for (var i = 0; i < sourceBtns.length; i++) {
      var btn = sourceBtns[i];
      var match = btn.getAttribute("data-view-source") === state.viewSource;
      btn.setAttribute("aria-checked", match ? "true" : "false");
      btn.setAttribute("tabindex", match ? "0" : "-1");
    }

    var aspectBtns = document.querySelectorAll("[data-aspect]");
    var anyAspectMatch = false;
    for (var j = 0; j < aspectBtns.length; j++) {
      var abtn = aspectBtns[j];
      var amatch = abtn.getAttribute("data-aspect") === state.aspectPreset;
      if (amatch) {
        anyAspectMatch = true;
      }
      abtn.setAttribute("aria-checked", amatch ? "true" : "false");
      abtn.setAttribute("tabindex", amatch ? "0" : "-1");
    }
    if (!anyAspectMatch && aspectBtns.length > 0) {
      aspectBtns[0].setAttribute("tabindex", "0");
    }

    var orbitBtns = document.querySelectorAll("[data-orbit-preset]");
    var anyOrbitMatch = false;
    for (var k = 0; k < orbitBtns.length; k++) {
      var obtn = orbitBtns[k];
      var omatch = obtn.getAttribute("data-orbit-preset") === state.orbitPreset;
      if (omatch) {
        anyOrbitMatch = true;
      }
      obtn.setAttribute("aria-checked", omatch ? "true" : "false");
      obtn.setAttribute("tabindex", omatch ? "0" : "-1");
    }
    if (!anyOrbitMatch && orbitBtns.length > 0) {
      orbitBtns[0].setAttribute("tabindex", "0");
    }

    var fpsBtns = document.querySelectorAll("[data-stream-fps]");
    var anyFpsMatch = false;
    for (var f = 0; f < fpsBtns.length; f++) {
      var fbtn = fpsBtns[f];
      var fmatch = Number(fbtn.getAttribute("data-stream-fps")) === state.streamFps;
      if (fmatch) {
        anyFpsMatch = true;
      }
      fbtn.setAttribute("aria-checked", fmatch ? "true" : "false");
      fbtn.setAttribute("tabindex", fmatch ? "0" : "-1");
    }
    if (!anyFpsMatch && fpsBtns.length > 0) {
      fpsBtns[0].setAttribute("tabindex", "0");
    }

    if (els.orbitRow) {
      els.orbitRow.hidden = state.viewSource !== "detached_3d";
    }
    if (els.canvas) {
      var interactive = state.viewSource === "detached_3d" || state.viewSource === "detached_2d";
      els.canvas.dataset.interactive = interactive ? "true" : "false";
    }
    if (els.canvasDragHint) {
      els.canvasDragHint.textContent = state.viewSource === "detached_2d"
        ? "Drag viewport to pan, scroll to zoom"
        : "Drag viewport to orbit, scroll to zoom";
    }
  }

  function updateReadoutFromMeta(width, height, meta) {
    if (els.readoutResolution) {
      var orient = inferOrientation(width, height, meta && meta.aspect_preset);
      els.readoutResolution.textContent = width + "x" + height + (orient ? " " + orient : "");
    }
    if (els.readoutMode) {
      var src = (meta && meta.view_source) || state.viewSource || "main";
      var label = VIEW_SOURCE_LABELS[src] || src;
      if (meta && meta.preset) {
        label += " (" + meta.preset + ")";
      }
      els.readoutMode.textContent = label;
    }
    if (els.readoutFps) {
      var fpsVal = meta && typeof meta.fps_actual === "number" ? meta.fps_actual : 0;
      els.readoutFps.textContent = fpsVal.toFixed(1) + " FPS";
    }
  }

  function updateActiveInputsHud(actions) {
    var nextActions = Array.isArray(actions) ? actions : [];
    var key = nextActions.join("\u0000");
    if (key === state.lastActiveActionsKey) {
      return false;
    }
    state.lastActiveActionsKey = key;
    state.activeActions = nextActions;
    if (!els.activeInputsHud || !els.activeInputsKeys) {
      return true;
    }
    if (state.activeActions.length === 0) {
      els.activeInputsHud.hidden = true;
      els.activeInputsKeys.textContent = "";
      return true;
    }
    els.activeInputsKeys.textContent = "";
    for (var i = 0; i < state.activeActions.length; i++) {
      var kbd = document.createElement("kbd");
      kbd.className = "keycap";
      kbd.textContent = String(state.activeActions[i]);
      els.activeInputsKeys.appendChild(kbd);
    }
    els.activeInputsHud.hidden = false;
    return true;
  }

  function renderFrameMeta(meta) {
    if (!els.frameMetaList || !meta) {
      return;
    }
    els.frameMetaList.textContent = "";
    var rows = [
      ["view_source", meta.view_source || "main"],
      ["camera_mode", meta.camera_mode || "game_camera"],
      ["preset", meta.preset || "none"],
      ["aspect_preset", meta.aspect_preset || "native"],
      ["time_scale", typeof meta.time_scale === "number" ? meta.time_scale.toFixed(2) : "1.00"],
      ["scene_paused", meta.paused ? "true" : "false"],
      ["peek_active", meta.peek_active ? "true" : "false"]
    ];
    for (var i = 0; i < rows.length; i++) {
      var row = document.createElement("div");
      row.className = "kv-row";
      var dt = document.createElement("dt");
      dt.className = "kv-key";
      dt.textContent = rows[i][0];
      var dd = document.createElement("dd");
      dd.className = "kv-val";
      dd.textContent = String(rows[i][1]);
      row.appendChild(dt);
      row.appendChild(dd);
      els.frameMetaList.appendChild(row);
    }
  }

  function renderActivityFeed() {
    if (!els.activityList || !els.activityEmpty || !els.countActivity) {
      return;
    }
    els.countActivity.textContent = String(state.activityEntries.length);
    if (state.activityEntries.length === 0) {
      els.activityEmpty.hidden = false;
      els.activityList.textContent = "";
      return;
    }
    els.activityEmpty.hidden = true;
    els.activityList.textContent = "";

    for (var i = state.activityEntries.length - 1; i >= 0; i--) {
      var item = state.activityEntries[i];
      var li = document.createElement("li");
      li.className = "feed-item";
      li.dataset.status = item.status || "ok";

      var top = document.createElement("div");
      top.className = "feed-row-top";

      var toolSpan = document.createElement("span");
      toolSpan.className = "feed-tool";
      toolSpan.textContent = item.tool || "tool";

      var metaGroup = document.createElement("div");
      metaGroup.className = "feed-meta-group";

      var durSpan = document.createElement("span");
      durSpan.className = "panel-meta mono-num";
      var durVal = typeof item.duration_ms === "number" ? item.duration_ms.toFixed(1) : "0.0";
      durSpan.textContent = durVal + " ms";

      var tag = document.createElement("span");
      tag.className = "status-tag";
      tag.dataset.tone = item.status || "ok";
      tag.textContent = item.status === "paused_by_user" ? "PAUSED" : String(item.status || "ok").toUpperCase();

      metaGroup.appendChild(durSpan);
      metaGroup.appendChild(tag);
      top.appendChild(toolSpan);
      top.appendChild(metaGroup);
      li.appendChild(top);

      if (item.args_summary) {
        var argsDiv = document.createElement("div");
        argsDiv.className = "feed-args";
        argsDiv.textContent = item.args_summary;
        li.appendChild(argsDiv);
      }

      var timeDiv = document.createElement("div");
      timeDiv.className = "log-source mono-num";
      timeDiv.textContent = formatTimestamp(item.timestamp_ms);
      li.appendChild(timeDiv);

      els.activityList.appendChild(li);
    }
  }

  function formatTelemetryValue(val) {
    if (val === null || val === undefined) {
      return "null";
    }
    if (typeof val === "number") {
      return Number.isInteger(val) ? String(val) : val.toFixed(2);
    }
    if (typeof val === "boolean" || typeof val === "string") {
      return String(val);
    }
    if (Array.isArray(val)) {
      return "[" + val.map(formatTelemetryValue).join(", ") + "]";
    }
    if (typeof val === "object") {
      var keys = Object.keys(val);
      if (keys.length <= 4 && keys.every(function (k) { return typeof val[k] === "number"; })) {
        return "(" + keys.map(function (k) { return k + ": " + formatTelemetryValue(val[k]); }).join(", ") + ")";
      }
      return JSON.stringify(val);
    }
    return String(val);
  }

  function renderTelemetry(snapshot) {
    if (!snapshot || typeof snapshot !== "object") {
      return;
    }
    if (typeof snapshot.physics_tick === "number") {
      state.physicsTick = snapshot.physics_tick;
      if (els.telemetryTickBadge) {
        els.telemetryTickBadge.textContent = "Tick " + snapshot.physics_tick;
      }
      if (els.footerTick) {
        els.footerTick.textContent = "Tick " + snapshot.physics_tick;
      }
    }

    var perf = snapshot.performance || {};
    if (els.metricFps && typeof perf.FPS === "number") {
      els.metricFps.textContent = perf.FPS.toFixed(1);
    }
    if (els.metricFrameMs && typeof perf.TIME_PROCESS === "number") {
      els.metricFrameMs.textContent = (perf.TIME_PROCESS * 1000).toFixed(2) + " ms";
    }
    if (els.metricPhysicsMs && typeof perf.TIME_PHYSICS_PROCESS === "number") {
      els.metricPhysicsMs.textContent = (perf.TIME_PHYSICS_PROCESS * 1000).toFixed(2) + " ms";
    }
    if (els.metricDrawCalls && typeof perf.RENDER_TOTAL_DRAW_CALLS_IN_FRAME === "number") {
      els.metricDrawCalls.textContent = String(Math.round(perf.RENDER_TOTAL_DRAW_CALLS_IN_FRAME));
    }
    if (els.metricMemory && typeof perf.MEMORY_STATIC === "number") {
      var mb = perf.MEMORY_STATIC / (1024 * 1024);
      els.metricMemory.textContent = mb.toFixed(1) + " MB";
    }
    if (els.metricObjects) {
      var obj3d = typeof perf.PHYSICS_3D_ACTIVE_OBJECTS === "number" ? perf.PHYSICS_3D_ACTIVE_OBJECTS : 0;
      var obj2d = typeof perf.PHYSICS_2D_ACTIVE_OBJECTS === "number" ? perf.PHYSICS_2D_ACTIVE_OBJECTS : 0;
      els.metricObjects.textContent = String(Math.round(obj3d + obj2d));
    }

    var providers = snapshot.custom_providers || {};
    var providerKeys = Object.keys(providers);
    if (els.customTelemetryEmpty && els.customTelemetryList) {
      if (providerKeys.length === 0) {
        els.customTelemetryEmpty.hidden = false;
        els.customTelemetryList.textContent = "";
      } else {
        els.customTelemetryEmpty.hidden = true;
        els.customTelemetryList.textContent = "";
        for (var i = 0; i < providerKeys.length; i++) {
          var pKey = providerKeys[i];
          var pVal = providers[pKey];
          var card = document.createElement("div");
          card.className = "provider-card";

          var nameEl = document.createElement("div");
          nameEl.className = "provider-name";
          nameEl.textContent = pKey;
          card.appendChild(nameEl);

          var dl = document.createElement("dl");
          dl.className = "kv-list";
          if (pVal && typeof pVal === "object" && !Array.isArray(pVal)) {
            var subKeys = Object.keys(pVal);
            for (var s = 0; s < subKeys.length; s++) {
              var sk = subKeys[s];
              var row = document.createElement("div");
              row.className = "kv-row";
              var dt = document.createElement("dt");
              dt.className = "kv-key";
              dt.textContent = sk;
              var dd = document.createElement("dd");
              dd.className = "kv-val";
              dd.textContent = formatTelemetryValue(pVal[sk]);
              row.appendChild(dt);
              row.appendChild(dd);
              dl.appendChild(row);
            }
          } else {
            var singleRow = document.createElement("div");
            singleRow.className = "kv-row";
            var sdt = document.createElement("dt");
            sdt.className = "kv-key";
            sdt.textContent = "value";
            var sdd = document.createElement("dd");
            sdd.className = "kv-val";
            sdd.textContent = formatTelemetryValue(pVal);
            singleRow.appendChild(sdt);
            singleRow.appendChild(sdd);
            dl.appendChild(singleRow);
          }
          card.appendChild(dl);
          els.customTelemetryList.appendChild(card);
        }
      }
    }
  }

  function getFilteredLogs() {
    if (state.logLevelFilter === "all") {
      return state.logEntries;
    }
    return state.logEntries.filter(function (entry) {
      return String(entry.level || "info").toLowerCase() === state.logLevelFilter;
    });
  }

  function renderLogs() {
    if (!els.logList || !els.logsEmpty || !els.countLogs) {
      return;
    }
    els.countLogs.textContent = String(state.logEntries.length);
    var filtered = getFilteredLogs();
    if (filtered.length === 0) {
      els.logsEmpty.hidden = false;
      els.logList.textContent = "";
      return;
    }
    els.logsEmpty.hidden = true;
    els.logList.textContent = "";

    for (var i = filtered.length - 1; i >= 0; i--) {
      var entry = filtered[i];
      var level = String(entry.level || "info").toLowerCase();
      var li = document.createElement("li");
      li.className = "log-item";
      li.dataset.level = level;

      var top = document.createElement("div");
      top.className = "log-row-top";

      var badge = document.createElement("span");
      badge.className = "status-tag";
      badge.dataset.tone = level === "error" ? "error" : (level === "warning" ? "warning" : "info");
      badge.textContent = level === "warning" ? "WARN" : level.toUpperCase();

      var ts = document.createElement("span");
      ts.className = "panel-meta mono-num";
      ts.textContent = formatTimestamp(entry.timestamp_ms);

      top.appendChild(badge);
      top.appendChild(ts);
      li.appendChild(top);

      var msg = document.createElement("div");
      msg.className = "log-message";
      msg.textContent = String(entry.message || "");
      li.appendChild(msg);

      if (entry.file) {
        var loc = document.createElement("div");
        loc.className = "log-source";
        loc.textContent = entry.file + (entry.line ? ":" + entry.line : "");
        li.appendChild(loc);
      }

      els.logList.appendChild(li);
    }
  }

  function appendLogEntry(entry) {
    if (!entry || typeof entry !== "object") {
      return;
    }
    var entryId = typeof entry.id === "number" ? entry.id : null;
    if (entryId !== null) {
      for (var i = 0; i < state.logEntries.length; i++) {
        if (state.logEntries[i].id === entryId && state.logEntries[i].message === entry.message) {
          return;
        }
      }
    }
    state.logEntries.push(entry);
    if (state.logEntries.length > 250) {
      state.logEntries.shift();
    }
  }

  function updateRecordingUi() {
    if (!els.btnRecord || !els.recordLabel || !els.recordTimer) {
      return;
    }
    els.btnRecord.setAttribute("aria-pressed", state.recording ? "true" : "false");
    if (state.recording) {
      els.btnRecord.classList.remove("btn-secondary");
      els.btnRecord.classList.add("btn-danger");
      els.recordLabel.textContent = "Stop Recording";
      els.recordTimer.hidden = false;
      if (!state.recordingTimerId) {
        state.recordingStartedAt = Date.now();
        els.recordTimer.textContent = "00:00.0";
        state.recordingTimerId = window.setInterval(function () {
          els.recordTimer.textContent = formatElapsed(Date.now() - state.recordingStartedAt);
        }, 100);
      }
    } else {
      els.btnRecord.classList.remove("btn-danger");
      els.btnRecord.classList.add("btn-secondary");
      els.recordLabel.textContent = "Record Clip";
      els.recordTimer.hidden = true;
      if (state.recordingTimerId) {
        window.clearInterval(state.recordingTimerId);
        state.recordingTimerId = null;
      }
    }
  }

  function triggerBlobDownload(blob, filename) {
    var url = URL.createObjectURL(blob);
    var link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    window.setTimeout(function () {
      URL.revokeObjectURL(url);
    }, 1000);
  }

  function downloadSnapshot() {
    if (!token && !state.authenticated) {
      showToast("Viewer authentication required for snapshot", true);
      return;
    }
    if (els.btnSnapshot) {
      els.btnSnapshot.setAttribute("aria-busy", "true");
    }
    var snapHeaders = {};
    if (token) {
      snapHeaders.Authorization = "Bearer " + token;
    }
    fetch("/api/snapshot", {
      method: "GET",
      credentials: "same-origin",
      headers: snapHeaders
    })
      .then(function (resp) {
        if (!resp.ok) {
          throw new Error("Snapshot request failed (" + resp.status + ")");
        }
        return resp.blob();
      })
      .then(function (blob) {
        triggerBlobDownload(blob, "godot-snapshot.jpg");
        showToast("Snapshot saved", false);
      })
      .catch(function (err) {
        showToast(err.message || "Snapshot failed", true);
      })
      .finally(function () {
        if (els.btnSnapshot) {
          els.btnSnapshot.removeAttribute("aria-busy");
        }
      });
  }

  function exportRecordedClip() {
    if (!token && !state.authenticated) {
      showToast("Viewer authentication required for clip export", true);
      return;
    }
    if (els.btnRecord) {
      els.btnRecord.setAttribute("aria-busy", "true");
    }
    var clipHeaders = { "Content-Type": "application/json" };
    if (token) {
      clipHeaders.Authorization = "Bearer " + token;
    }
    fetch("/api/clip", {
      method: "POST",
      credentials: "same-origin",
      headers: clipHeaders,
      body: JSON.stringify({
        format: "webp",
        fps: state.clipFps,
        use_recording: true
      })
    })
      .then(function (resp) {
        if (!resp.ok) {
          throw new Error("Clip export failed (" + resp.status + ")");
        }
        var frameCountHeader = resp.headers.get("X-Clip-Frames") || "";
        return resp.blob().then(function (blob) {
          return { blob: blob, frames: frameCountHeader };
        });
      })
      .then(function (res) {
        triggerBlobDownload(res.blob, "godot-clip.webp");
        var suffix = res.frames ? " (" + res.frames + " frames)" : "";
        showToast("Clip saved" + suffix, false);
      })
      .catch(function (err) {
        showToast(err.message || "Clip export failed", true);
      })
      .finally(function () {
        if (els.btnRecord) {
          els.btnRecord.removeAttribute("aria-busy");
        }
      });
  }

  function parseGav1(buffer) {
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
    var frameId = view.getUint32(4, true);
    var physicsTick = Number(view.getBigUint64(16, true));
    var width = view.getUint16(24, true);
    var height = view.getUint16(26, true);
    var metaLen = view.getUint32(28, true);
    var jpegOffset = GAV1_HEADER_SIZE + metaLen;
    if (jpegOffset >= buffer.byteLength) {
      return null;
    }
    var meta = {};
    if (metaLen > 0 && textDecoder) {
      try {
        var metaBytes = new Uint8Array(buffer, GAV1_HEADER_SIZE, metaLen);
        meta = JSON.parse(textDecoder.decode(metaBytes));
      } catch (_err) {
        meta = {};
      }
    }
    return {
      frameId: frameId,
      physicsTick: physicsTick,
      width: width,
      height: height,
      meta: meta,
      jpeg: new Uint8Array(buffer, jpegOffset)
    };
  }

  function renderNextFrame() {
    if (state.renderPending || !state.latestBuffer || !els.canvas || !ctx) {
      return;
    }
    var buffer = state.latestBuffer;
    state.latestBuffer = null;
    var parsed = parseGav1(buffer);
    if (!parsed) {
      return;
    }

    state.renderPending = true;
    var blob = new Blob([parsed.jpeg], { type: "image/jpeg" });
    createImageBitmap(blob)
      .then(function (bitmap) {
        if (els.canvas.width !== bitmap.width || els.canvas.height !== bitmap.height) {
          els.canvas.width = bitmap.width;
          els.canvas.height = bitmap.height;
        }
        ctx.drawImage(bitmap, 0, 0);
        bitmap.close();

        var prevMinimized = state.windowMinimized;
        state.frameCount += 1;
        state.physicsTick = parsed.physicsTick;
        state.lastFrameMeta = parsed.meta;
        state.windowMinimized = Boolean(parsed.meta && parsed.meta.window_minimized);
        var minimizedChanged = state.windowMinimized !== prevMinimized;
        if (parsed.meta && parsed.meta.view_source) {
          state.viewSource = parsed.meta.view_source;
        }
        state.aspectPreset = inferAspectPreset(
          parsed.width || els.canvas.width,
          parsed.height || els.canvas.height,
          parsed.meta ? parsed.meta.aspect_preset : null
        );
        if (parsed.meta && Object.prototype.hasOwnProperty.call(parsed.meta, "preset")) {
          state.orbitPreset = parsed.meta.preset || null;
        }

        var wasHasFrame = els.canvas.dataset.hasFrame === "true";
        els.canvas.dataset.hasFrame = "true";
        var actionsChanged = updateActiveInputsHud(parsed.meta && parsed.meta.active_actions);

        var controlsKey = state.viewSource + "|" + state.aspectPreset + "|" + String(state.orbitPreset) + "|" + String(state.streamFps);
        var controlsChanged = controlsKey !== state.lastViewControlsKey;
        if (controlsChanged) {
          state.lastViewControlsKey = controlsKey;
          updateViewControlsUi();
        }

        var nowMs = Date.now();
        if (!wasHasFrame || controlsChanged || actionsChanged || minimizedChanged || (nowMs - state.lastMetaUiUpdateAt) >= 200) {
          state.lastMetaUiUpdateAt = nowMs;
          if (els.footerFrames) {
            els.footerFrames.textContent = "Frames " + state.frameCount;
          }
          if (els.footerTick) {
            els.footerTick.textContent = "Tick " + state.physicsTick;
          }
          if (els.telemetryTickBadge) {
            els.telemetryTickBadge.textContent = "Tick " + state.physicsTick;
          }
          updateReadoutFromMeta(parsed.width || els.canvas.width, parsed.height || els.canvas.height, parsed.meta);
          renderFrameMeta(parsed.meta);
          updateStatusUi();
        }
      })
      .catch(function () {
        showToast("Frame decode error", true);
      })
      .finally(function () {
        state.renderPending = false;
        if (state.latestBuffer) {
          renderNextFrame();
        }
      });
  }

  function sendPeekConfig(config) {
    if (state.wsOpen) {
      if (!state.pendingPeekRollback) {
        state.pendingPeekRollback = {
          peekActive: state.peekActive,
          viewSource: state.viewSource,
          aspectPreset: state.aspectPreset,
          orbitPreset: state.orbitPreset,
          orbit: {
            yaw_deg: state.orbit.yaw_deg,
            pitch_deg: state.orbit.pitch_deg,
            distance: state.orbit.distance
          },
          cam2d: {
            x: state.cam2d.x,
            y: state.cam2d.y,
            zoom: state.cam2d.zoom
          }
        };
      }
      if (config.view_source) {
        state.viewSource = config.view_source;
      }
      if (config.aspect_preset) {
        state.aspectPreset = config.aspect_preset;
      }
      if (config.preset) {
        state.orbitPreset = config.preset;
      }
      updateViewControlsUi();
      sendWs({ type: "camera_peek", config: config });
      return;
    }

    state.peekActive = true;
    if (config.view_source) {
      state.viewSource = config.view_source;
    }
    if (config.aspect_preset) {
      state.aspectPreset = config.aspect_preset;
    }
    if (config.preset) {
      state.orbitPreset = config.preset;
    }
    updateViewControlsUi();
    updateStatusUi();
  }

  function scheduleThrottledPeek(config) {
    state.pendingPeekPatch = config;
    var now = Date.now();
    var elapsed = now - state.lastDragSentAt;
    if (elapsed >= DRAG_SEND_INTERVAL) {
      state.lastDragSentAt = now;
      var immediate = state.pendingPeekPatch;
      state.pendingPeekPatch = null;
      sendPeekConfig(immediate);
      return;
    }
    if (!state.dragFlushTimer) {
      state.dragFlushTimer = window.setTimeout(function () {
        state.dragFlushTimer = null;
        if (state.pendingPeekPatch) {
          state.lastDragSentAt = Date.now();
          var patch = state.pendingPeekPatch;
          state.pendingPeekPatch = null;
          sendPeekConfig(patch);
        }
      }, DRAG_SEND_INTERVAL - elapsed);
    }
  }

  function activateTab(tabId, moveFocus) {
    var tabs = document.querySelectorAll('[role="tab"]');
    for (var i = 0; i < tabs.length; i++) {
      var tab = tabs[i];
      var selected = tab.id === tabId;
      tab.setAttribute("aria-selected", selected ? "true" : "false");
      tab.setAttribute("tabindex", selected ? "0" : "-1");
      var panelId = tab.getAttribute("aria-controls");
      var panel = panelId ? document.getElementById(panelId) : null;
      if (panel) {
        panel.hidden = !selected;
      }
      if (selected && moveFocus) {
        tab.focus();
      }
    }
    state.activeTab = tabId;
    if (tabId === "tab-telemetry") {
      sendWs({ type: "request_telemetry" });
    } else if (tabId === "tab-logs") {
      sendWs({ type: "request_logs" });
    }
  }

  function bindRovingGroup(groupSelector, itemSelector, onActivate) {
    var group = document.querySelector(groupSelector);
    if (!group) {
      return;
    }
    group.addEventListener("keydown", function (event) {
      var items = Array.prototype.slice.call(group.querySelectorAll(itemSelector));
      if (items.length === 0) {
        return;
      }
      var currentIdx = items.indexOf(document.activeElement);
      if (currentIdx < 0) {
        return;
      }
      var nextIdx = currentIdx;
      if (event.key === "ArrowRight" || event.key === "ArrowDown") {
        nextIdx = (currentIdx + 1) % items.length;
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
        nextIdx = (currentIdx - 1 + items.length) % items.length;
      } else if (event.key === "Home") {
        nextIdx = 0;
      } else if (event.key === "End") {
        nextIdx = items.length - 1;
      } else {
        return;
      }
      event.preventDefault();
      var target = items[nextIdx];
      target.focus();
      onActivate(target);
    });
  }

  function setListboxOpen(open, focusOptionIdx) {
    if (!els.logLevelTrigger || !els.logLevelListbox) {
      return;
    }
    els.logLevelTrigger.setAttribute("aria-expanded", open ? "true" : "false");
    els.logLevelListbox.hidden = !open;
    if (open) {
      var opts = Array.prototype.slice.call(els.logLevelListbox.querySelectorAll('[role="option"]'));
      var idx = typeof focusOptionIdx === "number" ? focusOptionIdx : opts.findIndex(function (opt) {
        return opt.getAttribute("data-level") === state.logLevelFilter;
      });
      if (idx < 0) {
        idx = 0;
      }
      if (opts[idx]) {
        opts[idx].focus();
      }
    }
  }

  function selectLogLevel(level, returnFocus) {
    state.logLevelFilter = level;
    if (els.logLevelLabel) {
      els.logLevelLabel.textContent = LOG_LEVEL_LABELS[level] || level;
    }
    if (els.logLevelListbox) {
      var opts = els.logLevelListbox.querySelectorAll('[role="option"]');
      for (var i = 0; i < opts.length; i++) {
        var opt = opts[i];
        opt.setAttribute("aria-selected", opt.getAttribute("data-level") === level ? "true" : "false");
      }
    }
    setListboxOpen(false);
    if (returnFocus && els.logLevelTrigger) {
      els.logLevelTrigger.focus();
    }
    renderLogs();
  }

  function bindListboxEvents() {
    if (!els.logLevelTrigger || !els.logLevelListbox) {
      return;
    }
    els.logLevelTrigger.addEventListener("click", function () {
      var expanded = els.logLevelTrigger.getAttribute("aria-expanded") === "true";
      setListboxOpen(!expanded);
    });

    els.logLevelTrigger.addEventListener("keydown", function (event) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp" || event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        setListboxOpen(true);
      }
    });

    els.logLevelListbox.addEventListener("click", function (event) {
      var opt = event.target.closest('[role="option"]');
      if (opt) {
        selectLogLevel(opt.getAttribute("data-level") || "all", true);
      }
    });

    els.logLevelListbox.addEventListener("keydown", function (event) {
      var opts = Array.prototype.slice.call(els.logLevelListbox.querySelectorAll('[role="option"]'));
      var idx = opts.indexOf(document.activeElement);
      if (event.key === "Escape") {
        event.preventDefault();
        setListboxOpen(false);
        els.logLevelTrigger.focus();
        return;
      }
      if (event.key === "Tab") {
        setListboxOpen(false);
        return;
      }
      if (event.key === "ArrowDown" || event.key === "ArrowRight") {
        event.preventDefault();
        opts[(idx + 1) % opts.length].focus();
        return;
      }
      if (event.key === "ArrowUp" || event.key === "ArrowLeft") {
        event.preventDefault();
        opts[(idx - 1 + opts.length) % opts.length].focus();
        return;
      }
      if (event.key === "Home") {
        event.preventDefault();
        opts[0].focus();
        return;
      }
      if (event.key === "End") {
        event.preventDefault();
        opts[opts.length - 1].focus();
        return;
      }
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        if (idx >= 0 && opts[idx]) {
          selectLogLevel(opts[idx].getAttribute("data-level") || "all", true);
        }
        return;
      }
      if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
        var ch = event.key.toLowerCase();
        for (var i = 0; i < opts.length; i++) {
          var txt = (opts[i].textContent || "").trim().toLowerCase();
          if (txt.startsWith(ch)) {
            event.preventDefault();
            opts[i].focus();
            break;
          }
        }
      }
    });

    document.addEventListener("click", function (event) {
      if (
        els.logLevelTrigger.getAttribute("aria-expanded") === "true" &&
        !els.logLevelTrigger.contains(event.target) &&
        !els.logLevelListbox.contains(event.target)
      ) {
        setListboxOpen(false);
      }
    });
  }

  function bindUiEvents() {
    if (els.btnPause) {
      els.btnPause.addEventListener("click", function () {
        var nextPaused = !state.paused;
        if (state.wsOpen) {
          els.btnPause.setAttribute("aria-busy", "true");
          sendWs({ type: nextPaused ? "pause_agent" : "resume_agent" });
        } else {
          state.paused = nextPaused;
          updateStatusUi();
        }
      });
    }

    if (els.btnSnapshot) {
      els.btnSnapshot.addEventListener("click", downloadSnapshot);
    }

    if (els.btnRecord) {
      els.btnRecord.addEventListener("click", function () {
        if (!state.recording) {
          state.recording = true;
          state.pendingClipDownload = false;
          updateRecordingUi();
          sendWs({ type: "record_start" });
        } else {
          state.recording = false;
          state.pendingClipDownload = true;
          updateRecordingUi();
          if (!sendWs({ type: "record_stop" })) {
            state.pendingClipDownload = false;
            exportRecordedClip();
          }
        }
      });
    }

    if (els.btnInspector && els.inspectorDrawer && els.workspaceShell) {
      els.btnInspector.addEventListener("click", function () {
        state.inspectorOpen = !state.inspectorOpen;
        els.btnInspector.setAttribute("aria-expanded", state.inspectorOpen ? "true" : "false");
        els.inspectorDrawer.hidden = !state.inspectorOpen;
        els.workspaceShell.dataset.inspectorOpen = state.inspectorOpen ? "true" : "false";
      });
    }

    if (els.btnReturnAgent) {
      els.btnReturnAgent.addEventListener("click", function () {
        if (state.wsOpen) {
          els.btnReturnAgent.setAttribute("aria-busy", "true");
          sendWs({ type: "return_to_agent_view" });
        } else {
          state.peekActive = false;
          state.viewSource = "main";
          updateViewControlsUi();
          updateStatusUi();
        }
      });
    }

    var handleViewSourceClick = function (btn) {
      var src = btn.getAttribute("data-view-source");
      if (!src) {
        return;
      }
      if (src === "detached_3d") {
        var targetPreset = state.orbitPreset || "three_quarter";
        state.orbitPreset = targetPreset;
        var presetAngles = ORBIT_PRESET_ANGLES[targetPreset] || ORBIT_PRESET_ANGLES.three_quarter;
        state.orbit.yaw_deg = presetAngles.yaw_deg;
        state.orbit.pitch_deg = presetAngles.pitch_deg;
        sendPeekConfig({
          view_source: "detached_3d",
          camera_mode: "orbit_3d",
          preset: targetPreset,
          yaw_deg: state.orbit.yaw_deg,
          pitch_deg: state.orbit.pitch_deg,
          distance: state.orbit.distance
        });
      } else if (src === "detached_2d") {
        sendPeekConfig({
          view_source: "detached_2d",
          camera_mode: "free_2d",
          zoom: state.cam2d.zoom
        });
      } else {
        sendPeekConfig({ view_source: "main" });
      }
    };

    var handleAspectClick = function (btn) {
      var ap = btn.getAttribute("data-aspect");
      if (!ap) {
        return;
      }
      sendPeekConfig({ aspect_preset: ap });
    };

    var handleStreamFpsClick = function (btn) {
      var rawFps = Number(btn.getAttribute("data-stream-fps"));
      if (!Number.isFinite(rawFps) || rawFps < 1 || rawFps > 60) {
        return;
      }
      state.streamFps = Math.round(rawFps);
      state.lastViewControlsKey = "";
      updateViewControlsUi();
      sendWs({ type: "set_stream_fps", fps: state.streamFps });
    };

    var handleOrbitClick = function (btn) {
      var preset = btn.getAttribute("data-orbit-preset");
      if (!preset) {
        return;
      }
      var angles = ORBIT_PRESET_ANGLES[preset];
      if (angles) {
        state.orbit.yaw_deg = angles.yaw_deg;
        state.orbit.pitch_deg = angles.pitch_deg;
      }
      sendPeekConfig({
        view_source: "detached_3d",
        camera_mode: "orbit_3d",
        preset: preset,
        distance: state.orbit.distance
      });
    };

    document.querySelectorAll("[data-view-source]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        handleViewSourceClick(btn);
      });
    });

    document.querySelectorAll("[data-aspect]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        handleAspectClick(btn);
      });
    });

    document.querySelectorAll("[data-stream-fps]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        handleStreamFpsClick(btn);
      });
    });

    document.querySelectorAll("[data-orbit-preset]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        handleOrbitClick(btn);
      });
    });

    bindRovingGroup('[data-roving-group="view-source"]', '[role="radio"]', handleViewSourceClick);
    bindRovingGroup('[data-roving-group="aspect"]', '[role="radio"]', handleAspectClick);
    bindRovingGroup('[data-roving-group="stream-fps"]', '[role="radio"]', handleStreamFpsClick);
    bindRovingGroup('[data-roving-group="orbit"]', '[role="radio"]', handleOrbitClick);
    bindRovingGroup('[data-roving-group="inspector-tabs"]', '[role="tab"]', function (tab) {
      activateTab(tab.id, false);
    });

    document.querySelectorAll('[role="tab"]').forEach(function (tab) {
      tab.addEventListener("click", function () {
        activateTab(tab.id, false);
        if (document.activeElement && document.activeElement !== tab && document.activeElement.getAttribute("role") === "tab") {
          document.activeElement.blur();
        }
      });
    });

    if (els.btnCopyLogs) {
      els.btnCopyLogs.addEventListener("click", function () {
        var filtered = getFilteredLogs();
        var text = filtered.map(function (entry) {
          var lvl = String(entry.level || "info").toUpperCase();
          var loc = entry.file ? " [" + entry.file + ":" + (entry.line || 0) + "]" : "";
          return "[" + formatTimestamp(entry.timestamp_ms) + "] [" + lvl + "] " + (entry.message || "") + loc;
        }).join("\n");
        if (!text) {
          showToast("No log entries to copy", false);
          return;
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(function () {
            showToast("Copied " + filtered.length + " log entries", false);
          }).catch(function () {
            showToast("Clipboard permission unavailable", true);
          });
        } else {
          var area = document.createElement("textarea");
          area.value = text;
          document.body.appendChild(area);
          area.select();
          document.execCommand("copy");
          document.body.removeChild(area);
          showToast("Copied " + filtered.length + " log entries", false);
        }
      });
    }

    if (els.canvas) {
      els.canvas.addEventListener("pointerdown", function (event) {
        if (state.viewSource !== "detached_3d" && state.viewSource !== "detached_2d") {
          return;
        }
        state.dragging = true;
        state.dragPointerId = event.pointerId;
        state.dragLastX = event.clientX;
        state.dragLastY = event.clientY;
        els.canvas.dataset.dragging = "true";
        if (els.canvas.setPointerCapture) {
          els.canvas.setPointerCapture(event.pointerId);
        }
      });

      els.canvas.addEventListener("pointermove", function (event) {
        if (!state.dragging || event.pointerId !== state.dragPointerId) {
          return;
        }
        var dx = event.clientX - state.dragLastX;
        var dy = event.clientY - state.dragLastY;
        state.dragLastX = event.clientX;
        state.dragLastY = event.clientY;

        if (state.viewSource === "detached_3d") {
          state.orbit.yaw_deg = Number((state.orbit.yaw_deg - dx * 0.45).toFixed(2));
          state.orbit.pitch_deg = Number(Math.max(-85, Math.min(85, state.orbit.pitch_deg + dy * 0.35)).toFixed(2));
          state.orbitPreset = null;
          scheduleThrottledPeek({
            view_source: "detached_3d",
            camera_mode: "orbit_3d",
            yaw_deg: state.orbit.yaw_deg,
            pitch_deg: state.orbit.pitch_deg,
            distance: state.orbit.distance
          });
        } else if (state.viewSource === "detached_2d") {
          var invZoom = 1 / Math.max(0.2, state.cam2d.zoom);
          state.cam2d.x = Number((state.cam2d.x - dx * invZoom).toFixed(2));
          state.cam2d.y = Number((state.cam2d.y - dy * invZoom).toFixed(2));
          scheduleThrottledPeek({
            view_source: "detached_2d",
            camera_mode: "free_2d",
            position: [state.cam2d.x, state.cam2d.y],
            zoom: state.cam2d.zoom
          });
        }
      });

      var endDrag = function (event) {
        if (!state.dragging) {
          return;
        }
        state.dragging = false;
        els.canvas.dataset.dragging = "false";
        if (els.canvas.releasePointerCapture && state.dragPointerId !== null) {
          try {
            els.canvas.releasePointerCapture(event.pointerId);
          } catch (_err) {
            return;
          }
        }
        state.dragPointerId = null;
      };

      els.canvas.addEventListener("pointerup", endDrag);
      els.canvas.addEventListener("pointercancel", endDrag);

      els.canvas.addEventListener("wheel", function (event) {
        if (state.viewSource !== "detached_3d" && state.viewSource !== "detached_2d") {
          return;
        }
        event.preventDefault();
        var factor = event.deltaY > 0 ? 1.1 : 0.9;
        if (state.viewSource === "detached_3d") {
          state.orbit.distance = Number(Math.max(1.0, Math.min(80.0, state.orbit.distance * factor)).toFixed(2));
          scheduleThrottledPeek({
            view_source: "detached_3d",
            camera_mode: "orbit_3d",
            yaw_deg: state.orbit.yaw_deg,
            pitch_deg: state.orbit.pitch_deg,
            distance: state.orbit.distance
          });
        } else {
          var zFactor = event.deltaY > 0 ? 0.9 : 1.1;
          state.cam2d.zoom = Number(Math.max(0.2, Math.min(8.0, state.cam2d.zoom * zFactor)).toFixed(2));
          scheduleThrottledPeek({
            view_source: "detached_2d",
            camera_mode: "free_2d",
            zoom: state.cam2d.zoom
          });
        }
      }, { passive: false });
    }

    bindListboxEvents();
  }

  function handleServerEvent(ev) {
    if (!ev || typeof ev !== "object") {
      return;
    }
    var method = ev.method;
    var p = ev.params || {};

    if (method === "event.viewer_status") {
      state.pendingPeekRollback = null;
      if (els.btnPause) {
        els.btnPause.removeAttribute("aria-busy");
      }
      if (els.btnReturnAgent) {
        els.btnReturnAgent.removeAttribute("aria-busy");
      }
      if (typeof p.paused === "boolean") {
        state.paused = p.paused;
      }
      if (typeof p.peek_active === "boolean") {
        state.peekActive = p.peek_active;
      }
      if (typeof p.stream_fps === "number") {
        state.streamFps = p.stream_fps;
        state.lastViewControlsKey = "";
      }
      var eff = p.effective_config || p.peek_config;
      if (eff && typeof eff === "object") {
        if (eff.view_source) {
          state.viewSource = eff.view_source;
        }
        if (Object.prototype.hasOwnProperty.call(eff, "aspect_preset")) {
          state.aspectPreset = inferAspectPreset(eff.width || 0, eff.height || 0, eff.aspect_preset);
        }
        if (Object.prototype.hasOwnProperty.call(eff, "preset")) {
          state.orbitPreset = eff.preset || null;
        }
        if (typeof eff.yaw_deg === "number") {
          state.orbit.yaw_deg = eff.yaw_deg;
        }
        if (typeof eff.pitch_deg === "number") {
          state.orbit.pitch_deg = eff.pitch_deg;
        }
        if (typeof eff.distance === "number") {
          state.orbit.distance = eff.distance;
        }
      }
      updateViewControlsUi();
      updateStatusUi();
    } else if (method === "event.connection_status") {
      var st = String(p.status || "");
      state.reconnecting = st === "reconnecting";
      state.godotConnected = st === "connected";
      if (st === "disconnected") {
        state.headless = false;
        state.windowMinimized = false;
        state.pendingPeekRollback = null;
      }
      updateStatusUi();
      if (state.godotConnected) {
        sendWs({ type: "request_telemetry" });
        sendWs({ type: "request_logs" });
      }
    } else if (method === "event.session_info") {
      state.godotConnected = Boolean(p.connected);
      state.peekActive = false;
      state.pendingPeekRollback = null;
      if (!state.godotConnected) {
        state.headless = false;
        state.windowMinimized = false;
        state.sessionName = "";
        state.rendererName = "";
        state.godotVersion = "";
      } else {
        if (typeof p.headless === "boolean") {
          state.headless = p.headless;
        }
        if (typeof p.project_name === "string") {
          state.sessionName = p.project_name;
        }
        if (typeof p.renderer === "string") {
          state.rendererName = p.renderer;
        }
        if (typeof p.godot_version === "string") {
          state.godotVersion = p.godot_version;
        }
      }
      if ((p.connected === false || state.headless === true) && els.canvas) {
        els.canvas.dataset.hasFrame = "false";
      }
      updateViewControlsUi();
      updateStatusUi();
    } else if (method === "event.activity") {
      state.activityEntries.push(p);
      if (state.activityEntries.length > 100) {
        state.activityEntries.shift();
      }
      renderActivityFeed();
    } else if (method === "event.telemetry") {
      renderTelemetry(p);
    } else if (method === "event.log") {
      appendLogEntry(p);
      renderLogs();
    } else if (method === "event.logs_snapshot" && Array.isArray(p.entries)) {
      for (var i = 0; i < p.entries.length; i++) {
        appendLogEntry(p.entries[i]);
      }
      renderLogs();
    } else if (method === "event.recording_status") {
      state.recording = Boolean(p.recording);
      updateRecordingUi();
      if (!state.recording && (state.pendingClipDownload || p.auto_stopped) && p.ready) {
        state.pendingClipDownload = false;
        exportRecordedClip();
      } else if (!state.recording && state.pendingClipDownload) {
        state.pendingClipDownload = false;
        showToast("No frames recorded for clip export", true);
      }
    }
  }

  function scheduleReconnect() {
    if (state.unauthorizedError || state.reconnectTimer) {
      return;
    }
    if (!token && !state.authenticated) {
      return;
    }
    var delay = state.reconnectDelay;
    state.reconnectDelay = Math.min(RECONNECT_MAX_DELAY, Math.round(state.reconnectDelay * 1.6));
    state.reconnectTimer = window.setTimeout(function () {
      state.reconnectTimer = null;
      connect();
    }, delay);
  }

  function connect() {
    if (state.unauthorizedError) {
      updateStatusUi();
      return;
    }
    var proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    var wsUrl = proto + "//" + window.location.host + "/ws/viewer";
    var ws = new WebSocket(wsUrl);
    ws.binaryType = "arraybuffer";
    state.ws = ws;

    ws.addEventListener("open", function () {
      ws.send(JSON.stringify({ type: "auth", token: token }));
    });

    ws.addEventListener("message", function (event) {
      if (event.data instanceof ArrayBuffer) {
        state.latestBuffer = event.data;
        renderNextFrame();
        return;
      }
      if (typeof event.data !== "string") {
        return;
      }
      var msg;
      try {
        msg = JSON.parse(event.data);
      } catch (_err) {
        return;
      }
      if (msg.type === "auth_ok") {
        state.wsOpen = true;
        state.authenticated = true;
        state.unauthorizedError = false;
        state.reconnecting = false;
        state.reconnectDelay = RECONNECT_MIN_DELAY;
        state.godotConnected = Boolean(msg.connected);
        state.headless = Boolean(msg.headless);
        state.paused = Boolean(msg.paused);
        state.peekActive = Boolean(msg.peek_active);
        if (typeof msg.stream_fps === "number") {
          state.streamFps = msg.stream_fps;
        }
        state.lastViewControlsKey = "";
        state.recording = Boolean(msg.recording);
        state.sessionName = String(msg.project_name || "");
        state.rendererName = String(msg.renderer || "");
        state.godotVersion = String(msg.godot_version || "");
        if (typeof msg.clip_fps === "number") {
          state.clipFps = msg.clip_fps;
        }
        if (typeof msg.clip_max_seconds === "number") {
          state.clipMaxSeconds = msg.clip_max_seconds;
        }
        if (Array.isArray(msg.activity)) {
          state.activityEntries = msg.activity.slice(-100);
          renderActivityFeed();
        }
        if (Array.isArray(msg.logs)) {
          for (var i = 0; i < msg.logs.length; i++) {
            appendLogEntry(msg.logs[i]);
          }
          renderLogs();
        }
        if (msg.telemetry) {
          renderTelemetry(msg.telemetry);
        }
        updateRecordingUi();
        updateViewControlsUi();
        updateStatusUi();
        sendWs({ type: "request_telemetry" });
        sendWs({ type: "request_logs" });
      } else if (msg.type === "event") {
        handleServerEvent(msg.event);
      } else if (msg.type === "error" && msg.error) {
        if (els.btnPause) {
          els.btnPause.removeAttribute("aria-busy");
        }
        if (els.btnReturnAgent) {
          els.btnReturnAgent.removeAttribute("aria-busy");
        }
        if (state.pendingPeekRollback) {
          var prev = state.pendingPeekRollback;
          state.pendingPeekRollback = null;
          state.peekActive = prev.peekActive;
          state.viewSource = prev.viewSource;
          state.aspectPreset = prev.aspectPreset;
          state.orbitPreset = prev.orbitPreset;
          state.orbit = prev.orbit;
          state.cam2d = prev.cam2d;
          updateViewControlsUi();
          updateStatusUi();
        }
        showToast(String(msg.error), true);
      }
    });

    ws.addEventListener("close", function (event) {
      state.wsOpen = false;
      if (event.code === 4001) {
        state.unauthorizedError = true;
        showStageNotice("Unauthorized session token. Reopen the viewer from MCP.");
        updateStatusUi();
        return;
      }
      state.reconnecting = true;
      updateStatusUi();
      scheduleReconnect();
    });

    ws.addEventListener("error", function () {
      state.wsOpen = false;
      updateStatusUi();
    });
  }

  bindUiEvents();
  updateViewControlsUi();
  updateStatusUi();

  if (window.location.protocol !== "file:") {
    connect();
  }
})();
