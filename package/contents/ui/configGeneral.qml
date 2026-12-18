import QtQuick
import QtQuick.Layouts
import QtQuick.Controls as QQC2
import org.kde.kirigami as Kirigami
import org.kde.kcmutils as KCM
import org.kde.plasma.plasma5support as P5Support

KCM.SimpleKCM {
    property alias cfg_refreshSeconds: refresh.value
    property alias cfg_panelPeriod: period.currentIndex
    property alias cfg_showCost: showCost.checked
    property alias cfg_showTokens: showTokens.checked
    property alias cfg_showReset: showReset.checked
    property alias cfg_showIcon: showIcon.checked
    property alias cfg_showLimit: showLimit.checked
    property alias cfg_useServerLimits: useServerLimits.checked
    property alias cfg_alertLimitPercent: alertLimit.value
    property alias cfg_remotes: remotes.text
    property alias cfg_hideWhenIdle: hideWhenIdle.checked
    property alias cfg_topItems: topItems.value
    property alias cfg_alertBlockCost: alertBlock.value
    property alias cfg_alertDayCost: alertDay.value

    readonly property var dollars: (v) => v === 0 ? i18n("Off") : "$" + v
    readonly property var parseDollars: (t) => /off/i.test(t) ? 0 : (parseInt(String(t).replace(/[^0-9]/g, "")) || 0)

    // Updates: checked only when the button is clicked, installed only on a second click.
    readonly property string updater: Qt.resolvedUrl("../code/update.py").toString().replace(/^file:\/\//, "")
    property string updateState: ""   // checking | current | available | installing | installed | error
    property string updateMessage: ""
    property var release: null        // update.py --check output
    readonly property bool updateBusy: updateState === "checking" || updateState === "installing"
    readonly property var shellQuote: (s) => "'" + String(s).replace(/'/g, "'\\''") + "'"

    function runUpdater(args, state) {
        updateState = state
        updateMessage = ""
        const cmd = "python3 -I " + shellQuote(updater) + " " + args
        updateSource.disconnectSource(cmd)
        updateSource.connectSource(cmd)
    }
    function checkForUpdates() {
        release = null
        runUpdater("--check", "checking")
    }
    function installUpdate() {
        runUpdater("--install " + shellQuote(release.asset) + " " + shellQuote(release.latest), "installing")
    }

    P5Support.DataSource {
        id: updateSource
        engine: "executable"
        connectedSources: []
        onNewData: (source, data) => {
            disconnectSource(source)
            const installing = updateState === "installing"
            let out
            try {
                out = JSON.parse(data.stdout)
            } catch (e) {
                out = {ok: false, error: (data.stderr || "").trim() || i18n("Updater exited with code %1", data["exit code"])}
            }
            if (!out.ok) {
                updateState = "error"
                updateMessage = installing ? i18n("Install failed: %1", out.error) : i18n("Couldn't check: %1", out.error)
            } else if (installing) {
                updateState = "installed"
                updateMessage = i18n("Installed %1. Log out and back in, or restart Plasma, to load it.", out.installed)
            } else {
                release = out
                updateState = out.newer ? "available" : "current"
                updateMessage = out.newer ? i18n("Version %1 is available (installed: %2).", out.latest, out.installed)
                                          : i18n("Up to date (%1).", out.installed)
            }
        }
    }

    Kirigami.FormLayout {
        QQC2.SpinBox {
            id: refresh
            Kirigami.FormData.label: i18n("Refresh every:")
            from: 10
            to: 3600
            stepSize: 10
            textFromValue: (v) => i18np("%1 second", "%1 seconds", v)
            valueFromText: (t) => parseInt(t)
        }

        QQC2.ComboBox {
            id: period
            Kirigami.FormData.label: i18n("Panel shows:")
            model: [i18n("Current 5-hour block"), i18n("Today"), i18n("Last 7 days")]
        }

        QQC2.CheckBox {
            id: showIcon
            Kirigami.FormData.label: i18n("In the panel:")
            text: i18n("Icon")
        }
        QQC2.CheckBox {
            id: showTokens
            text: i18n("Tokens")
        }
        QQC2.CheckBox {
            id: showCost
            text: i18n("Estimated cost")
        }
        QQC2.CheckBox {
            id: showLimit
            enabled: useServerLimits.checked
            text: i18n("Percent of the 5-hour limit used")
        }
        QQC2.CheckBox {
            id: showReset
            text: i18n("Time until the 5-hour block resets")
        }
        QQC2.CheckBox {
            id: hideWhenIdle
            text: i18n("Only the icon when no 5-hour block is active")
        }

        QQC2.SpinBox {
            id: topItems
            Kirigami.FormData.label: i18n("Projects and models:")
            from: 0
            to: 50
            editable: true
            textFromValue: (v) => v === 0 ? i18n("Show all") : i18n("Top %1, then others", v)
            // The shown text is "Top 5, then others", so take its digits ("Show all" has none).
            valueFromText: (t) => parseInt(String(t).replace(/[^0-9]/g, "")) || 0
        }

        Item { Kirigami.FormData.isSection: true }

        QQC2.CheckBox {
            id: useServerLimits
            Kirigami.FormData.label: i18n("Plan limits:")
            text: i18n("Show usage limits from Anthropic")
        }
        QQC2.Label {
            Layout.maximumWidth: Kirigami.Units.gridUnit * 18
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.7
            text: i18n("The same 5-hour and weekly percentages the Claude apps show, read with Claude Code's sign-in on this computer. They include chat and other devices. Off: the 5-hour block is estimated from local logs.")
        }
        QQC2.SpinBox {
            id: alertLimit
            enabled: useServerLimits.checked
            Kirigami.FormData.label: i18n("Notify when a plan limit passes:")
            from: 0
            to: 100
            stepSize: 5
            editable: true
            textFromValue: (v) => v === 0 ? i18n("Off") : v + "%"
            valueFromText: (t) => /off/i.test(t) ? 0 : (parseInt(String(t).replace(/[^0-9]/g, "")) || 0)
        }

        QQC2.SpinBox {
            id: alertBlock
            Kirigami.FormData.label: i18n("Notify when the 5-hour block passes:")
            from: 0
            to: 100000
            stepSize: 5
            editable: true
            textFromValue: (v) => dollars(v)
            valueFromText: (t) => parseDollars(t)
        }
        QQC2.SpinBox {
            id: alertDay
            Kirigami.FormData.label: i18n("Notify when today passes:")
            from: 0
            to: 100000
            stepSize: 5
            editable: true
            textFromValue: (v) => dollars(v)
            valueFromText: (t) => parseDollars(t)
        }
        QQC2.Label {
            Layout.maximumWidth: Kirigami.Units.gridUnit * 18
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.7
            text: i18n("Estimated API-equivalent cost. At most one notification per block and per day.")
        }

        Item { Kirigami.FormData.isSection: true }

        QQC2.TextArea {
            id: remotes
            Kirigami.FormData.label: i18n("Remote hosts:")
            Layout.minimumWidth: Kirigami.Units.gridUnit * 18
            Layout.minimumHeight: Kirigami.Units.gridUnit * 4
            placeholderText: "server:~/.claude"
        }
        QQC2.Label {
            Layout.maximumWidth: Kirigami.Units.gridUnit * 18
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            opacity: 0.7
            text: i18n("One per line: an SSH host (from ~/.ssh/config) and its Claude folder. Needs key-based SSH and python3 on the host. Only token counts are transferred.")
        }

        Item { Kirigami.FormData.isSection: true }

        RowLayout {
            Kirigami.FormData.label: i18n("Updates:")
            QQC2.Button {
                text: i18n("Check for Updates")
                icon.name: "view-refresh"
                // After an install this page is the previous version's until Plasma restarts.
                enabled: !updateBusy && updateState !== "installed"
                onClicked: checkForUpdates()
            }
            QQC2.Button {
                visible: updateState === "available"
                text: release ? i18n("Install %1", release.latest) : ""
                icon.name: "download"
                onClicked: installUpdate()
            }
            QQC2.BusyIndicator {
                visible: updateBusy
                running: visible
                Layout.preferredHeight: Kirigami.Units.iconSizes.medium
                Layout.preferredWidth: Layout.preferredHeight
            }
        }
        QQC2.Label {
            visible: updateMessage !== ""
            Layout.maximumWidth: Kirigami.Units.gridUnit * 18
            wrapMode: Text.WordWrap
            font: Kirigami.Theme.smallFont
            color: updateState === "error" ? Kirigami.Theme.negativeTextColor : Kirigami.Theme.textColor
            opacity: updateState === "error" ? 1 : 0.7
            text: updateMessage
        }
        Kirigami.UrlButton {
            visible: !!release && (updateState === "available" || updateState === "current")
            url: release ? release.page : ""
            text: updateState === "available" ? i18n("What's new in %1", release ? release.latest : "") : i18n("Release notes")
        }
    }
}
