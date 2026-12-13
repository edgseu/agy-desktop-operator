import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "edgseu.agy-desktop-status"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  property int freedomLevel: 1
  property string execMode: "watch"
  property bool isStopped: false
  property bool hasPending: false
  property bool popupOpen: false

  readonly property string homeDir: Quickshell.env("HOME") || ""

  function close() {
    popupOpen = false
  }

  function parseStatus(raw) {
    try {
      var d = JSON.parse(raw)
      if (typeof d.freedom_level === "number") root.freedomLevel = d.freedom_level
      if (typeof d.mode === "string") root.execMode = d.mode
      root.isStopped = !!d.stopped
      root.hasPending = !!d.has_pending_approval
    } catch (e) {}
  }

  Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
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
    active: root.isStopped || root.hasPending
    text: root.isStopped ? "\u{F04DB} STOP" : ("\u{F06A9} L" + String(root.freedomLevel))
    tooltipText: root.isStopped
      ? strings.t("tooltip.stopped")
      : (root.hasPending
          ? strings.t("tooltip.pending")
          : strings.t("tooltip.idle").arg(String(root.freedomLevel)).arg(root.execMode))
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) {
        root.bar.run("/home/edgseu/Projects/agy-desktop-use/bin/agy-desktop-stop")
      } else {
        root.popupOpen = !root.popupOpen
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

      Text {
        textFormat: Text.PlainText
        text: strings.t("title")
        color: Commons.Color.popups.text
        font.family: Style.font.family
        font.pixelSize: Style.font.subtitle
        font.bold: true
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
