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
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  property int freedomLevel: 1
  property string execMode: "watch"
  property bool isStopped: false
  property bool hasPending: false
  property bool backgroundRunning: false
  property bool isActive: false
  property string activeTool: ""
  property bool previewVisible: false
  property bool popupOpen: false

  readonly property bool shouldShow: root.previewVisible || root.isStopped || root.hasPending || root.backgroundRunning || root.isActive
  readonly property string homeDir: Quickshell.env("HOME") || ""

  function close() {
    popupOpen = false
  }

  function badgeText() {
    if (root.isStopped) return "STOP"
    if (root.hasPending) return "?"
    if (root.backgroundRunning) return "BG"
    return "L" + String(root.freedomLevel)
  }

  function statusSummary() {
    if (root.isStopped) return strings.t("status.stopped")
    if (root.hasPending) return strings.t("status.pending")
    if (root.backgroundRunning) return strings.t("status.background")
    return strings.t("status.active").arg(root.activeTool || "desktop-use")
  }

  function parseStatus(raw) {
    try {
      var d = JSON.parse(raw)
      if (typeof d.freedom_level === "number") root.freedomLevel = d.freedom_level
      if (typeof d.mode === "string") root.execMode = d.mode
      root.isStopped = !!d.stopped
      root.hasPending = !!d.has_pending_approval
      root.backgroundRunning = !!d.background_running
      root.activeTool = typeof d.active_tool === "string" ? d.active_tool : ""

      var untilMs = typeof d.active_until === "number" ? d.active_until * 1000 : 0
      var remaining = untilMs - Date.now()
      if (remaining > 0) {
        root.isActive = true
        activeExpiry.interval = Math.max(100, Math.round(remaining))
        activeExpiry.restart()
      } else {
        activeExpiry.stop()
        root.isActive = false
      }
    } catch (e) {}
  }

  Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  Timer {
    id: activeExpiry
    repeat: false
    running: false
    onTriggered: root.isActive = false
  }

  FileView {
    id: statusFile
    path: root.homeDir + "/.local/share/agy-desktop-use/status.json"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.parseStatus(text())
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    labelVisible: false
    hasVisualContent: root.shouldShow
    fixedWidth: root.shouldShow ? (pillRow.implicitWidth + Style.space(14)) : 0
    active: root.isStopped || root.hasPending
    tooltipText: root.isStopped
      ? strings.t("tooltip.stopped")
      : (root.hasPending
          ? strings.t("tooltip.pending")
          : (root.backgroundRunning
              ? strings.t("tooltip.background")
              : strings.t("tooltip.active").arg(String(root.freedomLevel)).arg(root.execMode)))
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

      Image {
        id: logoIcon
        width: Style.bar.iconSize
        height: Style.bar.iconSize
        source: Qt.resolvedUrl("assets/logo.svg")
        sourceSize.width: Style.bar.iconSize * 2
        sourceSize.height: Style.bar.iconSize * 2
        fillMode: Image.PreserveAspectFit
        smooth: true
        mipmap: true
        anchors.verticalCenter: parent.verticalCenter
      }

      Rectangle {
        width: Style.space(6)
        height: Style.space(6)
        radius: width / 2
        anchors.verticalCenter: parent.verticalCenter
        color: (root.isStopped || root.hasPending)
          ? (root.bar ? root.bar.urgent : Commons.Color.urgent)
          : "#3B82F6"
      }

      Text {
        textFormat: Text.PlainText
        text: root.badgeText()
        color: (root.isStopped || root.hasPending)
          ? (root.bar ? root.bar.urgent : Commons.Color.urgent)
          : (root.bar ? root.bar.barForeground : Commons.Color.foreground)
        font.family: root.bar ? root.bar.fontFamily : Style.font.family
        font.pixelSize: Style.font.caption
        font.bold: true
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
    contentWidth: popup.fittedContentWidth(Style.space(260))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: parent.width
      spacing: Style.space(8)

      Row {
        spacing: Style.space(8)
        Image {
          width: Style.space(18)
          height: Style.space(18)
          source: Qt.resolvedUrl("assets/logo.svg")
          sourceSize.width: 36
          sourceSize.height: 36
          fillMode: Image.PreserveAspectFit
          smooth: true
          anchors.verticalCenter: parent.verticalCenter
        }
        Text {
          textFormat: Text.PlainText
          text: strings.t("title")
          color: Commons.Color.popups.text
          font.family: Style.font.family
          font.pixelSize: Style.font.subtitle
          font.bold: true
          anchors.verticalCenter: parent.verticalCenter
        }
      }

      Text {
        textFormat: Text.PlainText
        text: root.statusSummary()
        color: (root.isStopped || root.hasPending) ? Commons.Color.urgent : Commons.Color.popups.text
        font.family: Style.font.family
        font.pixelSize: Style.font.body
        font.bold: root.isStopped || root.hasPending
      }

      Text {
        textFormat: Text.PlainText
        text: strings.t("level." + String(root.freedomLevel))
        color: Commons.Color.popups.text
        font.family: Style.font.family
        font.pixelSize: Style.font.body
      }

      Text {
        textFormat: Text.PlainText
        text: root.execMode === "background" ? strings.t("mode.background") : strings.t("mode.watch")
        color: Commons.Color.popups.text
        font.family: Style.font.family
        font.pixelSize: Style.font.body
      }

      WidgetButton {
        width: parent.width
        bar: root.bar
        active: !root.isStopped
        text: root.isStopped ? strings.t("action.resume") : strings.t("action.stop")
        onPressed: function() {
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
        text: strings.t("hint.right_click")
        color: Commons.Color.popups.text
        opacity: 0.7
        font.family: Style.font.family
        font.pixelSize: Style.font.caption
      }
    }
  }
}
