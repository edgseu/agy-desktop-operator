import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "edgseu.agy-desktop-status"
  visible: shouldShow
  implicitWidth: shouldShow ? button.implicitWidth : 0
  implicitHeight: root.bar ? root.bar.barSize : Style.bar.sizeHorizontal

  property int freedomLevel: 1
  property string execMode: "watch"
  property bool isStopped: false
  property bool hasPending: false
  property bool humanTakeover: false
  property bool backgroundRunning: false
  property bool peekRunning: false
  property bool isActive: false
  property string activeTool: ""
  property string pendingApprovalId: ""
  property string pendingSummary: ""
  property string pendingWindowClass: ""
  property string pendingPreviewPath: ""
  property var pendingSteps: []
  property string bannerKind: ""
  property string bannerText: ""
  property string planJobId: ""
  property string planName: ""
  property int planCurrent: 0
  property int planTotal: 0
  property int planPct: 0
  property bool hasPlan: false
  property var scopedWindows: []
  property var windowsList: []
  property int serverPid: 0
  property int swayPid: 0
  property bool previewVisible: false
  property bool popupOpen: false
  property string bgPreviewUrl: ""
  property int previewRev: 0
  property bool pulseHigh: false
  property var ctlQueue: []
  property string lastStatusRaw: ""

  readonly property bool shouldShow: root.previewVisible || root.popupOpen || root.isStopped || root.hasPending || root.hasPlan || root.humanTakeover || root.backgroundRunning || root.isActive
  readonly property bool isAlert: root.isStopped || root.hasPending
  readonly property bool needsLivenessCheck: !root.previewVisible && (
    ((root.isActive || root.hasPending || root.hasPlan || root.humanTakeover) && root.serverPid > 0)
    || (root.backgroundRunning && (root.swayPid > 0 || root.serverPid > 0))
  )
  readonly property bool isVertical: root.bar ? root.bar.vertical : false
  readonly property string homeDir: Quickshell.env("HOME") || ""
  readonly property string runtimeDir: (Quickshell.env("XDG_RUNTIME_DIR") || "") !== ""
    ? (Quickshell.env("XDG_RUNTIME_DIR") + "/agy-desktop-operator")
    : (root.homeDir + "/.local/share/agy-desktop-operator")
  readonly property string dataDir: root.homeDir + "/.local/share/agy-desktop-operator"
  readonly property color popupFg: Commons.Color.popups.text
  readonly property color stateAccent: root.isAlert
    ? (root.bar ? root.bar.urgent : Commons.Color.urgent)
    : Commons.Color.accent

  onShouldShowChanged: {
    if (!shouldShow) popupOpen = false
  }

  onPopupOpenChanged: {
    if (popupOpen && !root.previewVisible) {
      root.reloadStatus()
    }
  }

  function close() {
    popupOpen = false
  }

  function sanitizeText(value, maxLen) {
    var clean = String(value || "").replace(/[<>&\r\n\t\x00-\x1f]/g, " ").replace(/\s+/g, " ").trim()
    return clean.length > maxLen ? clean.slice(0, maxLen) : clean
  }

  function sanitizeId(value, maxLen) {
    return String(value || "").replace(/[^A-Za-z0-9._:@-]/g, "").slice(0, maxLen)
  }

  function safeImageUrl(path) {
    var p = String(path || "").trim()
    if (p === "" || p.indexOf("..") !== -1) return ""
    var okPrefix = (root.dataDir !== "" && p.indexOf(root.dataDir + "/") === 0)
      || (root.runtimeDir !== "" && p.indexOf(root.runtimeDir + "/") === 0)
    var okExt = p.endsWith(".jpg") || p.endsWith(".jpeg") || p.endsWith(".png")
    if (!okPrefix || !okExt) return ""
    return "file://" + p
  }

  function isWindowScoped(win) {
    if (!win || !Array.isArray(root.scopedWindows)) return false
    for (var i = 0; i < root.scopedWindows.length; i++) {
      var s = root.scopedWindows[i]
      if (s === win.stable_id || s === win.window_class) return true
    }
    return false
  }

  function statusGlyph() {
    if (root.isStopped) return "\u{F0CE6}"        // md-alert_octagon_outline
    if (root.hasPending) return "\u{F0ECD}"       // md-shield_alert_outline
    if (root.humanTakeover) return "\u{F0208}"    // md-eye_outline
    if (root.backgroundRunning) return "\u{F09FE}" // md-layers_outline
    return "\u{F08B9}"                             // md-remote_desktop
  }

  function badgeText() {
    if (root.isStopped) return strings.t("badge.stop")
    if (root.hasPending) return strings.t("badge.pending")
    if (root.hasPlan) return Commons.I18n.formatNumber(root.planPct) + "%"
    if (root.humanTakeover) return strings.t("badge.takeover")
    if (root.backgroundRunning) return strings.t("badge.background")
    return "L" + Commons.I18n.formatNumber(root.freedomLevel)
  }

  function statusSummary() {
    if (root.isStopped) return strings.t("status.stopped")
    if (root.hasPending) return strings.t("status.pending")
    if (root.humanTakeover) return strings.t("status.takeover")
    if (root.backgroundRunning) {
      return root.activeTool !== ""
        ? strings.t("status.background_tool").arg(root.activeTool)
        : strings.t("status.background")
    }
    if (root.activeTool !== "") return strings.t("status.active").arg(root.activeTool)
    return strings.t("status.active_generic")
  }

  function tooltipLabel() {
    if (root.isStopped) return strings.t("tooltip.stopped")
    if (root.hasPending) return strings.t("tooltip.pending")
    if (root.humanTakeover) return strings.t("tooltip.takeover")
    if (root.backgroundRunning) return strings.t("tooltip.background")
    var modeLabel = root.execMode === "background" ? strings.t("mode.background_short") : strings.t("mode.watch_short")
    return strings.t("tooltip.active").arg(Commons.I18n.formatNumber(root.freedomLevel)).arg(modeLabel)
  }

  function runCtl(args) {
    if (root.previewVisible) return
    var q = root.ctlQueue.slice()
    q.push(args)
    root.ctlQueue = q
    root.drainCtlQueue()
  }

  function drainCtlQueue() {
    if (root.previewVisible || ctlProc.running || root.ctlQueue.length === 0) return
    var q = root.ctlQueue.slice()
    var nextArgs = q.shift()
    root.ctlQueue = q
    var cmd = [root.homeDir + "/.local/bin/agy-desktop", "--quiet"]
    for (var i = 0; i < nextArgs.length; i++) {
      cmd.push(String(nextArgs[i]))
    }
    ctlProc.command = cmd
    ctlProc.running = true
  }

  function resetIdle() {
    activeExpiry.stop()
    root.isStopped = false
    root.hasPending = false
    root.humanTakeover = false
    root.backgroundRunning = false
    root.peekRunning = false
    root.isActive = false
    root.activeTool = ""
    root.pendingApprovalId = ""
    root.pendingSummary = ""
    root.pendingWindowClass = ""
    root.pendingPreviewPath = ""
    root.pendingSteps = []
    root.bannerKind = ""
    root.bannerText = ""
    root.planJobId = ""
    root.planName = ""
    root.planCurrent = 0
    root.planTotal = 0
    root.planPct = 0
    root.hasPlan = false
    root.serverPid = 0
    root.swayPid = 0
    root.popupOpen = false
  }

  function parseStatus(raw) {
    if (root.previewVisible) return
    if (!raw || !raw.trim()) {
      resetIdle()
      return
    }
    try {
      var d = JSON.parse(raw)
      if (!d || typeof d !== "object") {
        resetIdle()
        return
      }
      if (typeof d.freedom_level === "number" && isFinite(d.freedom_level)) {
        root.freedomLevel = Math.max(0, Math.min(3, Math.round(d.freedom_level)))
      }
      root.execMode = d.mode === "background" ? "background" : "watch"
      root.isStopped = !!d.stopped
      root.hasPending = !!d.has_pending_approval
      root.humanTakeover = !!d.human_takeover
      root.backgroundRunning = !!d.background_running
      root.peekRunning = !!d.peek_running
      root.activeTool = sanitizeText(d.active_tool, 40)
      root.bannerKind = sanitizeId(d.banner_kind, 24)
      root.bannerText = sanitizeText(d.banner_text, 140)
      if (d.plan_progress && typeof d.plan_progress === "object" && d.plan_progress.total > 0) {
        root.hasPlan = true
        root.planJobId = sanitizeId(d.plan_progress.job_id, 32)
        root.planName = sanitizeText(d.plan_progress.name, 48)
        root.planCurrent = Math.max(0, Math.floor(Number(d.plan_progress.current) || 0))
        root.planTotal = Math.max(1, Math.floor(Number(d.plan_progress.total) || 1))
        root.planPct = Math.max(0, Math.min(100, Math.round(Number(d.plan_progress.pct) || 0)))
      } else {
        root.hasPlan = false
        root.planJobId = ""
        root.planName = ""
        root.planCurrent = 0
        root.planTotal = 0
        root.planPct = 0
      }
      root.serverPid = (typeof d.server_pid === "number" && isFinite(d.server_pid) && d.server_pid > 1)
        ? Math.floor(d.server_pid) : 0
      root.swayPid = (typeof d.sway_pid === "number" && isFinite(d.sway_pid) && d.sway_pid > 1)
        ? Math.floor(d.sway_pid) : 0

      if (d.pending_approval && typeof d.pending_approval === "object") {
        root.pendingApprovalId = sanitizeId(d.pending_approval.approval_id, 24)
        root.pendingSummary = sanitizeText(d.pending_approval.summary, 140)
        root.pendingWindowClass = sanitizeText(d.pending_approval.window_class, 40)
        root.pendingPreviewPath = safeImageUrl(d.pending_approval.preview_path)
        var rawSteps = Array.isArray(d.pending_approval.steps) ? d.pending_approval.steps : []
        var cleanSteps = []
        for (var si = 0; si < Math.min(rawSteps.length, 6); si++) {
          cleanSteps.push(sanitizeText(rawSteps[si], 80))
        }
        root.pendingSteps = cleanSteps
      } else {
        root.pendingApprovalId = ""
        root.pendingSummary = ""
        root.pendingWindowClass = ""
        root.pendingPreviewPath = ""
        root.pendingSteps = []
      }

      if (Array.isArray(d.scoped_windows)) {
        var sc = []
        for (var j = 0; j < Math.min(d.scoped_windows.length, 32); j++) {
          sc.push(sanitizeId(d.scoped_windows[j], 80))
        }
        root.scopedWindows = sc
      }

      if (Array.isArray(d.windows)) {
        var wl = []
        for (var wi = 0; wi < Math.min(d.windows.length, 12); wi++) {
          var item = d.windows[wi]
          if (item && typeof item === "object") {
            wl.push({
              stable_id: sanitizeId(item.stable_id, 64),
              window_class: sanitizeText(item.window_class, 32),
              title: sanitizeText(item.title, 36)
            })
          }
        }
        root.windowsList = wl
      }

      var untilMs = (typeof d.active_until === "number" && isFinite(d.active_until)) ? d.active_until * 1000 : 0
      var remaining = untilMs - Date.now()
      if (remaining > 0) {
        root.isActive = true
        activeExpiry.interval = Math.max(100, Math.min(90000, Math.round(remaining)))
        activeExpiry.restart()
      } else {
        activeExpiry.stop()
        root.isActive = false
      }

      if (root.needsLivenessCheck) {
        runLivenessProbe()
      }
    } catch (e) {
      resetIdle()
    }
  }

  function runLivenessProbe() {
    if (!root.needsLivenessCheck || livenessProbe.running) return
    var sp = Math.max(0, Math.floor(root.serverPid))
    var bp = Math.max(0, Math.floor(root.swayPid))
    if (sp <= 0 && bp <= 0) return
    livenessProbe.command = [
      "sh", "-c",
      's=0; b=0; [ "$1" -gt 1 ] && kill -0 "$1" 2>/dev/null && s=1; [ "$2" -gt 1 ] && kill -0 "$2" 2>/dev/null && b=1; printf "%d %d\n" "$s" "$b"',
      "probe", String(sp), String(bp)
    ]
    livenessProbe.running = true
  }

  Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  Timer {
    id: activeExpiry
    repeat: false
    running: false
    onTriggered: {
      root.isActive = false
      if (!root.backgroundRunning && !root.hasPending) {
        root.activeTool = ""
      }
    }
  }

  // Subtle non-intrusive pulse ONLY while a Level 1 approval is waiting.
  Timer {
    id: pendingPulse
    interval: 750
    repeat: true
    running: root.hasPending && !root.previewVisible
    onTriggered: root.pulseHigh = !root.pulseHigh
    onRunningChanged: if (!running) root.pulseHigh = false
  }

  // Runs ONLY while status.json claims an active server/sway PID; idle widgets run zero timers/processes.
  Timer {
    id: livenessTimer
    interval: 5000
    repeat: true
    running: root.needsLivenessCheck
    onTriggered: root.runLivenessProbe()
  }

  Process {
    id: ctlProc
    onRunningChanged: {
      if (!running && root.ctlQueue.length > 0) {
        Qt.callLater(function() { root.drainCtlQueue() })
      }
    }
    stdout: StdioCollector {
      onStreamFinished: {
        var txt = String(text || "").trim()
        if (!txt) return
        try {
          var parsed = JSON.parse(txt)
          if (parsed && parsed.preview_path) {
            var u = root.safeImageUrl(parsed.preview_path)
            if (u !== "") {
              root.previewRev += 1
              root.bgPreviewUrl = u + "?r=" + String(root.previewRev)
            }
          }
        } catch (e) {}
      }
    }
  }

  Process {
    id: livenessProbe
    stdout: StdioCollector {
      onStreamFinished: {
        var parts = String(text || "").trim().split(/\s+/)
        var serverAlive = parts[0] === "1"
        var swayAlive = parts[1] === "1"
        if (root.serverPid > 0 && !serverAlive) {
          activeExpiry.stop()
          root.isActive = false
          root.hasPending = false
          root.hasPlan = false
          root.planJobId = ""
          root.planName = ""
          root.planCurrent = 0
          root.planTotal = 0
          root.planPct = 0
          root.humanTakeover = false
          root.activeTool = ""
          root.serverPid = 0
          if (root.swayPid <= 0) {
            root.backgroundRunning = false
          }
        }
        if (root.swayPid > 0 && !swayAlive) {
          root.backgroundRunning = false
          root.peekRunning = false
          root.swayPid = 0
        }
      }
    }
  }

  function reloadStatus() {
    if (root.previewVisible) return
    hudStatusReader.reload()
    var raw = hudStatusReader.text()
    if (!raw || !raw.trim()) {
      statusReader.reload()
      raw = statusReader.text()
    }
    if (raw === root.lastStatusRaw && raw && raw.trim()) return
    root.lastStatusRaw = raw || ""
    root.parseStatus(raw)
  }

  Component.onCompleted: Qt.callLater(function() { root.reloadStatus() })

  ShellIpc {
    target: "agyDesktop"
    function sync(): void {
      root.reloadStatus()
    }
    function toggle(): void {
      root.reloadStatus()
      root.popupOpen = !root.popupOpen
    }
  }

  // Synchronous readers (immune to FileView's async reload race on atomic rename).
  FileView {
    id: hudStatusReader
    path: root.dataDir + "/hud/status.json"
    printErrors: false
    preload: false
    blockAllReads: true
  }

  FileView {
    id: statusReader
    path: root.dataDir + "/status.json"
    printErrors: false
    preload: false
    blockAllReads: true
  }

  // Watch the dedicated hud/ directory (avoids audit.jsonl write storms while surviving atomic renames).
  FileView {
    id: statusDirWatch
    path: root.dataDir + "/hud"
    watchChanges: true
    printErrors: false
    preload: false
    onFileChanged: root.reloadStatus()
  }

  // Also watch status.json directly for in-place modifications or legacy writers.
  FileView {
    id: statusFile
    path: root.dataDir + "/status.json"
    watchChanges: true
    printErrors: false
    preload: false
    onFileChanged: root.reloadStatus()
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    labelVisible: false
    hasVisualContent: root.shouldShow
    fixedWidth: root.shouldShow
      ? (root.isVertical ? (root.bar ? root.bar.barSize : Style.bar.sizeHorizontal) : (pillRow.implicitWidth + Style.space(14)))
      : -1
    active: root.isAlert
    tooltipText: root.tooltipLabel()
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) {
        root.runCtl(["stop"])
      } else {
        root.popupOpen = !root.popupOpen
      }
    }

    Row {
      id: pillRow
      visible: root.shouldShow
      anchors.centerIn: parent
      spacing: Style.space(5)
      scale: button.pressScale
      opacity: (root.hasPending && root.pulseHigh) ? 0.62 : 1.0

      Behavior on opacity {
        NumberAnimation {
          duration: Style.duration(220)
          easing.type: Easing.OutCubic
        }
      }

      Text {
        id: barGlyph
        textFormat: Text.PlainText
        text: root.statusGlyph()
        color: root.isAlert
          ? (root.bar ? root.bar.urgent : Commons.Color.urgent)
          : (root.bar ? root.bar.barForeground : Commons.Color.foreground)
        font.family: root.bar ? root.bar.fontFamily : Style.font.family
        font.pixelSize: Style.bar.iconSize
        renderType: Text.NativeRendering
        anchors.verticalCenter: parent.verticalCenter
      }

      Rectangle {
        visible: !root.isVertical && !root.isAlert
        width: Style.space(5)
        height: Style.space(5)
        radius: width / 2
        anchors.verticalCenter: parent.verticalCenter
        color: Commons.Color.accent
      }

      Text {
        visible: !root.isVertical
        textFormat: Text.PlainText
        text: root.badgeText()
        color: root.isAlert
          ? (root.bar ? root.bar.urgent : Commons.Color.urgent)
          : (root.bar ? root.bar.barForeground : Commons.Color.foreground)
        font.family: root.bar ? root.bar.fontFamily : Style.font.family
        font.pixelSize: Style.font.caption
        font.bold: true
        renderType: Text.NativeRendering
        anchors.verticalCenter: parent.verticalCenter
      }
    }
  }

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    contentWidth: popup.fittedContentWidth(Style.space(336))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: parent.width
      spacing: Style.space(10)

      // Header
      Item {
        width: parent.width
        implicitHeight: Math.max(iconTile.implicitHeight, headerTextCol.implicitHeight)

        BorderSurface {
          id: iconTile
          anchors.left: parent.left
          anchors.verticalCenter: parent.verticalCenter
          width: Style.space(34)
          height: Style.space(34)
          implicitWidth: width
          implicitHeight: height
          radius: Style.cornerRadius
          color: Qt.rgba(root.stateAccent.r, root.stateAccent.g, root.stateAccent.b, 0.14)
          borderSpec: Border.controlSpec("normal", root.popupFg, root.stateAccent)

          Text {
            textFormat: Text.PlainText
            anchors.centerIn: parent
            text: root.statusGlyph()
            color: root.stateAccent
            font.family: Style.font.family
            font.pixelSize: Style.font.iconLarge
            renderType: Text.NativeRendering
          }
        }

        Column {
          id: headerTextCol
          anchors.left: iconTile.right
          anchors.leftMargin: Style.space(10)
          anchors.right: statusBadge.left
          anchors.rightMargin: Style.space(8)
          anchors.verticalCenter: parent.verticalCenter
          spacing: Style.space(2)

          Text {
            textFormat: Text.PlainText
            text: strings.t("title")
            color: root.popupFg
            font.family: Style.font.family
            font.pixelSize: Style.font.subtitle
            font.bold: true
            elide: Text.ElideRight
            width: parent.width
          }

          Text {
            textFormat: Text.PlainText
            text: root.statusSummary()
            color: root.isAlert
              ? Commons.Color.urgent
              : Qt.rgba(root.popupFg.r, root.popupFg.g, root.popupFg.b, 0.72)
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.bold: root.isAlert
            elide: Text.ElideRight
            width: parent.width
          }
        }

        BorderSurface {
          id: statusBadge
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          implicitWidth: badgeLabel.implicitWidth + Style.space(14)
          implicitHeight: Style.space(22)
          width: implicitWidth
          height: implicitHeight
          radius: Style.cornerRadius
          color: Qt.rgba(root.stateAccent.r, root.stateAccent.g, root.stateAccent.b, 0.16)
          borderSpec: Border.controlSpec("normal", root.stateAccent, root.stateAccent)

          Text {
            id: badgeLabel
            textFormat: Text.PlainText
            anchors.centerIn: parent
            text: root.badgeText()
            color: root.stateAccent
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            font.bold: true
          }
        }
      }

      // Running Plan Progress Card
      BorderSurface {
        visible: root.hasPlan
        width: parent.width
        implicitHeight: visible ? planCol.implicitHeight + Style.space(16) : 0
        radius: Style.cornerRadius
        color: Qt.rgba(Commons.Color.accent.r, Commons.Color.accent.g, Commons.Color.accent.b, 0.10)
        borderSpec: Border.controlSpec("normal", root.popupFg, Commons.Color.accent)

        Column {
          id: planCol
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.top: parent.top
          anchors.margins: Style.space(8)
          spacing: Style.space(6)

          PanelSectionHeader {
            text: strings.t("section.plan")
            foreground: Commons.Color.accent
          }

          Text {
            textFormat: Text.PlainText
            width: parent.width
            elide: Text.ElideRight
            text: (root.planName !== "" ? root.planName : root.planJobId) + " · " + String(root.planCurrent) + "/" + String(root.planTotal) + " (" + String(root.planPct) + "%)"
            color: root.popupFg
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.bold: true
          }

          Rectangle {
            width: parent.width
            height: Style.space(6)
            radius: height / 2
            color: Qt.rgba(root.popupFg.r, root.popupFg.g, root.popupFg.b, 0.16)

            Rectangle {
              width: parent.width * (root.planPct / 100.0)
              height: parent.height
              radius: parent.radius
              color: Commons.Color.accent
            }
          }

          Button {
            width: parent.width
            bordered: true
            text: strings.t("action.cancel_plan")
            foreground: Commons.Color.urgent
            accent: Commons.Color.urgent
            horizontalPadding: Style.space(8)
            verticalPadding: Style.space(4)
            onClicked: root.runCtl(["cancel-plan", root.planJobId])
          }
        }
      }

      // Agent notification banner (CAPTCHA / login / completion)
      BorderSurface {
        visible: root.bannerText !== ""
        width: parent.width
        implicitHeight: visible ? bannerLabel.implicitHeight + Style.space(14) : 0
        radius: Style.cornerRadius
        color: Qt.rgba(Commons.Color.accent.r, Commons.Color.accent.g, Commons.Color.accent.b, 0.12)
        borderSpec: Border.controlSpec("normal", root.popupFg, Commons.Color.accent)

        Text {
          id: bannerLabel
          textFormat: Text.PlainText
          anchors.fill: parent
          anchors.margins: Style.space(7)
          wrapMode: Text.WordWrap
          text: root.bannerText
          color: root.popupFg
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
        }
      }

      // Pending Level 1 Approval Card (top priority when active)
      BorderSurface {
        visible: root.hasPending
        width: parent.width
        implicitHeight: visible ? approvalCol.implicitHeight + Style.space(16) : 0
        radius: Style.cornerRadius
        color: Qt.rgba(Commons.Color.urgent.r, Commons.Color.urgent.g, Commons.Color.urgent.b, 0.10)
        borderSpec: Border.controlSpec("normal", Commons.Color.urgent, Commons.Color.urgent)

        Column {
          id: approvalCol
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.top: parent.top
          anchors.margins: Style.space(8)
          spacing: Style.space(6)

          PanelSectionHeader {
            text: strings.t("section.approval")
            foreground: Commons.Color.urgent
          }

          Text {
            textFormat: Text.PlainText
            width: parent.width
            wrapMode: Text.WordWrap
            text: root.pendingSummary !== "" ? root.pendingSummary : strings.t("status.pending")
            color: root.popupFg
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.bold: true
          }

          Repeater {
            model: root.pendingSteps
            delegate: Text {
              required property var modelData
              required property int index
              textFormat: Text.PlainText
              width: approvalCol.width
              elide: Text.ElideRight
              text: String(index + 1) + ". " + String(modelData)
              color: Qt.rgba(root.popupFg.r, root.popupFg.g, root.popupFg.b, 0.8)
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
            }
          }

          Image {
            visible: root.pendingPreviewPath !== ""
            width: parent.width
            height: visible ? Style.space(128) : 0
            source: root.pendingPreviewPath
            fillMode: Image.PreserveAspectFit
            cache: false
          }

          Row {
            width: parent.width
            spacing: Style.space(6)

            Button {
              width: (parent.width - Style.space(6)) / 2
              bordered: true
              text: strings.t("action.approve")
              foreground: root.popupFg
              accent: Commons.Color.accent
              background: Qt.rgba(Commons.Color.accent.r, Commons.Color.accent.g, Commons.Color.accent.b, 0.16)
              horizontalPadding: Style.space(8)
              verticalPadding: Style.space(5)
              onClicked: root.runCtl(["approve", root.pendingApprovalId])
            }

            Button {
              width: (parent.width - Style.space(6)) / 2
              bordered: true
              text: strings.t("action.deny")
              foreground: Commons.Color.urgent
              accent: Commons.Color.urgent
              background: Qt.rgba(Commons.Color.urgent.r, Commons.Color.urgent.g, Commons.Color.urgent.b, 0.12)
              horizontalPadding: Style.space(8)
              verticalPadding: Style.space(5)
              onClicked: root.runCtl(["deny", root.pendingApprovalId])
            }
          }

          Button {
            visible: root.pendingWindowClass !== ""
            width: parent.width
            bordered: true
            text: strings.t("action.trust_app").arg(root.pendingWindowClass)
            foreground: root.popupFg
            accent: Commons.Color.accent
            horizontalPadding: Style.space(8)
            verticalPadding: Style.space(5)
            onClicked: root.runCtl(["trust-app", root.pendingApprovalId])
          }
        }
      }

      PanelSeparator {
        foreground: root.popupFg
      }

      // Freedom Level + Mode Controls
      Column {
        width: parent.width
        spacing: Style.space(6)

        PanelSectionHeader {
          text: strings.t("section.controls")
          foreground: root.popupFg
        }

        // Freedom Level 0..3 segmented buttons
        Row {
          width: parent.width
          spacing: Style.space(4)

          Repeater {
            model: 4
            delegate: Button {
              required property int index
              width: (parent.width - Style.space(12)) / 4
              bordered: true
              selected: root.freedomLevel === index
              text: strings.t("level.short." + String(index))
              foreground: root.popupFg
              accent: Commons.Color.accent
              horizontalPadding: Style.space(4)
              verticalPadding: Style.space(4)
              onClicked: {
                root.runCtl(["level", String(index)])
                if (index === 2) root.runCtl(["refresh-windows"])
              }
            }
          }
        }

        // Mode switcher (Watch / Background)
        Row {
          width: parent.width
          spacing: Style.space(6)

          Button {
            width: (parent.width - Style.space(6)) / 2
            bordered: true
            selected: root.execMode === "watch"
            text: strings.t("mode.watch")
            foreground: root.popupFg
            accent: Commons.Color.accent
            horizontalPadding: Style.space(6)
            verticalPadding: Style.space(4)
            onClicked: root.runCtl(["mode", "watch"])
          }

          Button {
            width: (parent.width - Style.space(6)) / 2
            bordered: true
            selected: root.execMode === "background"
            text: strings.t("mode.background")
            foreground: root.popupFg
            accent: Commons.Color.accent
            horizontalPadding: Style.space(6)
            verticalPadding: Style.space(4)
            onClicked: root.runCtl(["mode", "background"])
          }
        }
      }

      // Level 2 Scoped Windows quick-toggles
      Column {
        visible: root.freedomLevel === 2 && root.windowsList.length > 0
        width: parent.width
        spacing: Style.space(4)

        PanelSectionHeader {
          text: strings.t("section.scope")
          foreground: root.popupFg
        }

        Repeater {
          model: root.windowsList
          delegate: Button {
            required property var modelData
            width: parent.width
            bordered: true
            selected: root.isWindowScoped(modelData)
            text: String(modelData.window_class || "window") + (modelData.title ? (" — " + String(modelData.title)) : "")
            foreground: root.popupFg
            accent: Commons.Color.accent
            horizontalPadding: Style.space(8)
            verticalPadding: Style.space(4)
            onClicked: {
              var cls = String(modelData.window_class || "")
              var sid = String(modelData.stable_id || "")
              var primary = cls !== "" ? cls : sid
              var args = ["scope-toggle", primary]
              if (sid !== "" && sid !== primary) args.push(sid)
              if (primary !== "") root.runCtl(args)
            }
          }
        }
      }

      // Background Sway Live Preview & 1-Click Take Over
      Column {
        visible: root.backgroundRunning
        width: parent.width
        spacing: Style.space(6)

        PanelSectionHeader {
          text: strings.t("section.background")
          foreground: root.popupFg
        }

        Image {
          visible: root.bgPreviewUrl !== ""
          width: parent.width
          height: visible ? Style.space(136) : 0
          source: root.bgPreviewUrl
          fillMode: Image.PreserveAspectFit
          cache: false
        }

        Row {
          width: parent.width
          spacing: Style.space(4)

          Button {
            width: (parent.width - Style.space(8)) / 3
            bordered: true
            text: strings.t("action.preview")
            foreground: root.popupFg
            accent: Commons.Color.accent
            horizontalPadding: Style.space(4)
            verticalPadding: Style.space(4)
            onClicked: root.runCtl(["preview"])
          }

          Button {
            width: (parent.width - Style.space(8)) / 3
            bordered: true
            selected: root.humanTakeover || root.peekRunning
            text: (root.humanTakeover || root.peekRunning) ? strings.t("action.release") : strings.t("action.takeover")
            foreground: root.popupFg
            accent: Commons.Color.accent
            horizontalPadding: Style.space(4)
            verticalPadding: Style.space(4)
            onClicked: root.runCtl([(root.humanTakeover || root.peekRunning) ? "takeover-stop" : "takeover"])
          }

          Button {
            width: (parent.width - Style.space(8)) / 3
            bordered: true
            text: strings.t("action.stop_bg")
            foreground: Commons.Color.urgent
            accent: Commons.Color.urgent
            horizontalPadding: Style.space(4)
            verticalPadding: Style.space(4)
            onClicked: root.runCtl(["stop-bg"])
          }
        }
      }

      PanelSeparator {
        foreground: root.popupFg
      }

      // Emergency Stop / Resume Button
      Button {
        width: parent.width
        bordered: true
        selected: root.isStopped
        iconText: root.isStopped ? "\u{F040D}" : "\u{F0CE6}"
        text: root.isStopped ? strings.t("action.resume") : strings.t("action.stop")
        foreground: root.isStopped ? root.popupFg : Commons.Color.urgent
        accent: root.isStopped ? Commons.Color.accent : Commons.Color.urgent
        background: root.isStopped
          ? "transparent"
          : Qt.rgba(Commons.Color.urgent.r, Commons.Color.urgent.g, Commons.Color.urgent.b, 0.12)
        horizontalPadding: Style.spacing.controlPaddingX
        verticalPadding: Style.spacing.controlPaddingY
        onClicked: {
          if (root.isStopped) {
            root.runCtl(["resume"])
          } else {
            root.runCtl(["stop"])
          }
          root.popupOpen = false
        }
      }

      Text {
        textFormat: Text.PlainText
        wrapMode: Text.WordWrap
        width: parent.width
        horizontalAlignment: Text.AlignHCenter
        text: strings.t("hint.right_click")
        color: Qt.rgba(root.popupFg.r, root.popupFg.g, root.popupFg.b, 0.58)
        font.family: Style.font.family
        font.pixelSize: Style.font.caption
      }
    }
  }
}
