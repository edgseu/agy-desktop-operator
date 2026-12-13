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
  property bool backgroundRunning: false
  property bool isActive: false
  property string activeTool: ""
  property int serverPid: 0
  property int swayPid: 0
  property bool previewVisible: false
  property bool popupOpen: false

  readonly property bool shouldShow: root.previewVisible || root.isStopped || root.hasPending || root.backgroundRunning || root.isActive
  readonly property bool isAlert: root.isStopped || root.hasPending
  readonly property bool needsLivenessCheck: !root.previewVisible && (
    ((root.isActive || root.hasPending) && root.serverPid > 0)
    || (root.backgroundRunning && (root.swayPid > 0 || root.serverPid > 0))
  )
  readonly property bool isVertical: root.bar ? root.bar.vertical : false
  readonly property string homeDir: Quickshell.env("HOME") || ""
  readonly property color popupFg: Commons.Color.popups.text
  readonly property color stateAccent: root.isAlert
    ? (root.bar ? root.bar.urgent : Commons.Color.urgent)
    : Commons.Color.accent

  onShouldShowChanged: {
    if (!shouldShow) popupOpen = false
  }

  function close() {
    popupOpen = false
  }

  function sanitizeText(value, maxLen) {
    var clean = String(value || "").replace(/[<>&\r\n\t\x00-\x1f]/g, " ").replace(/\s+/g, " ").trim()
    return clean.length > maxLen ? clean.slice(0, maxLen) : clean
  }

  function statusGlyph() {
    if (root.isStopped) return "\u{F0CE6}"        // md-alert_octagon_outline
    if (root.hasPending) return "\u{F0ECD}"       // md-shield_alert_outline
    if (root.backgroundRunning) return "\u{F09FE}" // md-layers_outline
    return "\u{F08B9}"                             // md-remote_desktop
  }

  function badgeText() {
    if (root.isStopped) return strings.t("badge.stop")
    if (root.hasPending) return strings.t("badge.pending")
    if (root.backgroundRunning) return strings.t("badge.background")
    return "L" + Commons.I18n.formatNumber(root.freedomLevel)
  }

  function statusSummary() {
    if (root.isStopped) return strings.t("status.stopped")
    if (root.hasPending) return strings.t("status.pending")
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
    if (root.backgroundRunning) return strings.t("tooltip.background")
    var modeLabel = root.execMode === "background" ? strings.t("mode.background_short") : strings.t("mode.watch_short")
    return strings.t("tooltip.active").arg(Commons.I18n.formatNumber(root.freedomLevel)).arg(modeLabel)
  }

  function resetIdle() {
    activeExpiry.stop()
    root.isStopped = false
    root.hasPending = false
    root.backgroundRunning = false
    root.isActive = false
    root.activeTool = ""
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
      root.backgroundRunning = !!d.background_running
      root.activeTool = sanitizeText(d.active_tool, 40)
      root.serverPid = (typeof d.server_pid === "number" && isFinite(d.server_pid) && d.server_pid > 1)
        ? Math.floor(d.server_pid) : 0
      root.swayPid = (typeof d.sway_pid === "number" && isFinite(d.sway_pid) && d.sway_pid > 1)
        ? Math.floor(d.sway_pid) : 0

      var untilMs = (typeof d.active_until === "number" && isFinite(d.active_until)) ? d.active_until * 1000 : 0
      var remaining = untilMs - Date.now()
      if (remaining > 0) {
        root.isActive = true
        activeExpiry.interval = Math.max(100, Math.min(30000, Math.round(remaining)))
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

  // Runs ONLY while status.json claims an active server/sway PID; idle widgets run zero timers/processes.
  Timer {
    id: livenessTimer
    interval: 5000
    repeat: true
    running: root.needsLivenessCheck
    onTriggered: root.runLivenessProbe()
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
          root.activeTool = ""
          root.serverPid = 0
          if (root.swayPid <= 0) {
            root.backgroundRunning = false
          }
        }
        if (root.swayPid > 0 && !swayAlive) {
          root.backgroundRunning = false
          root.swayPid = 0
        }
      }
    }
  }

  FileView {
    id: statusFile
    path: root.homeDir + "/.local/share/agy-desktop-use/status.json"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.parseStatus(text())
    onLoadFailed: root.resetIdle()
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
        root.bar.run("/home/edgseu/Projects/agy-desktop-use/bin/agy-desktop-stop")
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
    contentWidth: popup.fittedContentWidth(Style.space(304))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: parent.width
      spacing: Style.space(10)

      // Header: themed icon tile + title/status + level/state pill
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

      PanelSeparator {
        foreground: root.popupFg
      }

      // Session details
      Column {
        width: parent.width
        spacing: Style.space(6)

        PanelSectionHeader {
          text: strings.t("section.session")
          foreground: root.popupFg
        }

        // Policy row
        Item {
          width: parent.width
          implicitHeight: Math.max(policyKey.implicitHeight, policyVal.implicitHeight)

          Text {
            id: policyKey
            textFormat: Text.PlainText
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            text: strings.t("label.policy")
            color: Qt.rgba(root.popupFg.r, root.popupFg.g, root.popupFg.b, 0.65)
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }

          Text {
            id: policyVal
            textFormat: Text.PlainText
            anchors.right: parent.right
            anchors.left: policyKey.right
            anchors.leftMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            horizontalAlignment: Text.AlignRight
            text: strings.t("level." + String(root.freedomLevel))
            color: root.popupFg
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.bold: true
            elide: Text.ElideRight
          }
        }

        // Mode row
        Item {
          width: parent.width
          implicitHeight: Math.max(modeKey.implicitHeight, modeVal.implicitHeight)

          Text {
            id: modeKey
            textFormat: Text.PlainText
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            text: strings.t("label.mode")
            color: Qt.rgba(root.popupFg.r, root.popupFg.g, root.popupFg.b, 0.65)
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }

          Text {
            id: modeVal
            textFormat: Text.PlainText
            anchors.right: parent.right
            anchors.left: modeKey.right
            anchors.leftMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            horizontalAlignment: Text.AlignRight
            text: root.execMode === "background" ? strings.t("mode.background") : strings.t("mode.watch")
            color: root.popupFg
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideRight
          }
        }

        // Last tool row (only while a tool is reported)
        Item {
          visible: root.activeTool !== ""
          width: parent.width
          implicitHeight: visible ? Math.max(toolKey.implicitHeight, toolVal.implicitHeight) : 0

          Text {
            id: toolKey
            textFormat: Text.PlainText
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            text: strings.t("label.action")
            color: Qt.rgba(root.popupFg.r, root.popupFg.g, root.popupFg.b, 0.65)
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }

          Text {
            id: toolVal
            textFormat: Text.PlainText
            anchors.right: parent.right
            anchors.left: toolKey.right
            anchors.leftMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            horizontalAlignment: Text.AlignRight
            text: root.activeTool
            color: Commons.Color.accent
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.bold: true
            elide: Text.ElideRight
          }
        }
      }

      PanelSeparator {
        foreground: root.popupFg
      }

      // Primary action button (native Omarchy Button, not Bar WidgetButton)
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
            root.bar.run("/home/edgseu/Projects/agy-desktop-use/bin/agy-desktop-resume")
          } else {
            root.bar.run("/home/edgseu/Projects/agy-desktop-use/bin/agy-desktop-stop")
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
