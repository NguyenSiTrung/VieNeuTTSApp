import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import ".."

// Shared voice catalog selector (Pro-Audio Studio edition). Group headers are
// informational; selectable rows display rich persona badges (gender, region,
// style chips) and a tactile per-row audition button.
//
// The catalog is the ACTIVE profile's own (Phase 6 Task 6.2): EngineState
// decides the source from the capability table — VieNeu keeps its
// region-grouped SDK catalog, Qwen CustomVoice offers its pinned speakers,
// Qwen Base only its enrolled clones. A profile with nothing to offer yet
// (Base before its first enrollment) is disabled with the reason in the
// trigger instead of an empty popup, and a selection that the incoming
// profile cannot serve is dropped on the spot, so no submission ever carries
// another engine's voice. The one exception is the app-wide default voice
// (`purpose: "default"`): that setting belongs to VieNeu, so under another
// profile the control is disabled with that reason and never writes.
//
// `compact: true` is the TransportDock's voice chip skin (Task 2.2): a 44 px
// pill with the voice's initials, its name and a chevron. It is the SAME
// control (same catalog, popup, audition rows and objectName), only the
// closed trigger is smaller and the popup opens upward because the dock is
// pinned to the bottom of the window.
ComboBox {
    id: root

    property string purpose: "select"
    property bool compact: false
    property string fieldLabel: qsTr("Giọng đọc")
    property string popupTitle: qsTr("Chọn giọng đọc")
    property string selectedVoice: ""
    property string filterText: ""
    // FR-3.4: emits only for a USER pick, never for the programmatic fallback
    // that syncSelection applies, so a speaker mapping is never overwritten
    // just by opening the card.
    signal voiceActivated(string id)
    readonly property bool popupOpen: voicePopup.visible
    // Set by an audition button before its click bubbles to the row/trigger:
    // consumed + cleared so comparing/auditioning never collapses the picker.
    property bool auditionClickGuard: false
    readonly property bool popupDim: voicePopup.dim
    readonly property string selectedVoiceLabel: {
        const row = rowForId(selectedVoice);
        return row ? displayLabel(row.label) : "";
    }
    // Why this profile has no voice to pick ("" = it has voices). The
    // default-voice control is VieNeu's own setting: under another profile it
    // says so instead, because its value would be written into a setting that
    // engine can never serve (EngineState.defaultVoiceNote).
    readonly property string unavailableReason: (purpose === "default"
            && !EngineState.defaultVoiceApplies)
        ? EngineState.defaultVoiceNote
        : (EngineState.hasNoVoices ? EngineState.noVoicesReason : "")
    // The voice a submission should carry: the picker's own choice, or the
    // profile-appropriate fallback when the user has not picked one. VieNeu
    // keeps the Settings default voice (validated against the catalog — an
    // unknown name must never be submitted); a Qwen profile has no such
    // setting, so its first offered voice is the fallback.
    readonly property string fallbackVoice: fallbackVoiceFor(flatModel)
    readonly property string effectiveVoice: selectedVoice !== ""
        ? selectedVoice : fallbackVoice
    property var flatModel: {
        const groups = EngineState.voiceGroups;
        const rows = [];
        for (let i = 0; i < groups.length; i++) {
            rows.push({ id: "", label: "▸ " + groups[i].label });
            const inner = groups[i].voices;
            for (let j = 0; j < inner.length; j++)
                rows.push({
                    id: inner[j].id,
                    label: "— " + inner[j].label,
                    // Persona fields a capability row may carry explicitly (a
                    // pinned speaker's native language has no label token).
                    region: inner[j].region !== undefined ? inner[j].region : "",
                    gender: inner[j].gender !== undefined ? inner[j].gender : "",
                    style: inner[j].style !== undefined ? inner[j].style : "",
                    featured: Boolean(inner[j].featured)
                });
        }
        return rows;
    }

    readonly property var filteredModel: {
        const rows = root.flatModel || [];
        const needle = root.filterText.trim().toLocaleLowerCase();
        const out = [];
        if (needle === "") {
            for (let i = 0; i < rows.length; i++) {
                const row = rows[i];
                out.push({
                    id: row.id,
                    label: row.label,
                    region: row.region !== undefined ? row.region : "",
                    gender: row.gender !== undefined ? row.gender : "",
                    style: row.style !== undefined ? row.style : "",
                    featured: Boolean(row.featured),
                    flatIndex: i
                });
            }
            return out;
        }
        let pendingGroup = null;
        for (let i = 0; i < rows.length; i++) {
            const row = rows[i];
            if (row.id === "") {
                pendingGroup = {
                    id: "",
                    label: row.label,
                    region: "",
                    gender: "",
                    style: "",
                    featured: false,
                    flatIndex: i
                };
                continue;
            }
            if (rowMatches(row)) {
                if (pendingGroup !== null) {
                    out.push(pendingGroup);
                    pendingGroup = null;
                }
                out.push({
                    id: row.id,
                    label: row.label,
                    region: row.region !== undefined ? row.region : "",
                    gender: row.gender !== undefined ? row.gender : "",
                    style: row.style !== undefined ? row.style : "",
                    featured: Boolean(row.featured),
                    flatIndex: i
                });
            }
        }
        return out;
    }
    readonly property int filteredVoiceCount: {
        let count = 0;
        const rows = root.filteredModel;
        for (let i = 0; i < rows.length; i++)
            if (rows[i].id !== "")
                count++;
        return count;
    }

    // Initials for the compact chip's avatar ("Ngọc Huyền" → "NH",
    // "Adam" → "AD").
    readonly property string voiceInitials: {
        const name = String(currentVoiceInfo.name || "").trim();
        if (name === "")
            return "";
        const words = name.split(/\s+/);
        if (words.length >= 2)
            return (words[0].charAt(0) + words[words.length - 1].charAt(0)).toLocaleUpperCase();
        return name.substring(0, 2).toLocaleUpperCase();
    }
    readonly property string triggerText: unavailableReason !== ""
        ? unavailableReason
        : (currentVoiceInfo.name !== ""
            ? currentVoiceInfo.name
            : (selectedVoiceLabel || qsTr("Chọn giọng đọc…")))

    objectName: "voicePicker"
    textRole: "label"
    model: flatModel
    implicitHeight: Theme.controlHitTarget
    // Compact chip: avatar + name (capped) + chevron, sized to its content.
    implicitWidth: compact
        ? 6 + 32 + Theme.spacingSm
          + Math.min(180, Math.ceil(triggerMetrics.advanceWidth))
          + Theme.spacingSm + 16 + Theme.spacingMd
        : 280
    // No voices for this profile yet: the trigger states why rather than
    // opening an empty catalog.
    enabled: unavailableReason === ""
        && ((typeof controller !== "undefined" && controller) ? !controller.busy : true)
    Accessible.name: compact && unavailableReason === "" && currentVoiceInfo.name !== ""
        ? qsTr("Đổi giọng đọc: %1").arg(currentVoiceInfo.name)
        : fieldLabel
    Accessible.description: unavailableReason !== "" ? unavailableReason : selectedVoiceLabel
    // The reason is a full sentence in a 48 px trigger, so it elides: the
    // tooltip is what makes it readable in place.
    ToolTip.text: unavailableReason
    ToolTip.visible: unavailableReason !== "" && hovered
    ToolTip.delay: 200

    /// The fallback voice for a catalog: the Settings default voice when the
    /// active profile is served by the VieNeu catalog AND the catalog actually
    /// offers it, otherwise the first voice the catalog offers.
    function fallbackVoiceFor(rows) {
        if (EngineState.voicesSource === "vieneu_catalog") {
            const preferred = (typeof controller !== "undefined" && controller)
                ? controller.defaultVoice : "";
            if (preferred !== "" && rowIn(rows, preferred) !== null)
                return preferred;
        }
        for (let i = 0; i < rows.length; i++)
            if (rows[i].id !== "")
                return rows[i].id;
        return "";
    }

    function rowIn(rows, id) {
        for (let i = 0; i < rows.length; i++)
            if (rows[i].id === id)
                return rows[i];
        return null;
    }

    // Row info for a model row: capability rows carry their persona fields
    // explicitly (a pinned speaker has a native language but no gender token),
    // the legacy VieNeu labels are parsed as before.
    function voiceInfoFor(row) {
        if (!row)
            return { name: "", gender: "", region: "", style: "" };
        if (row.region !== "" || row.gender !== "" || row.style !== "")
            return {
                name: displayLabel(row.label),
                gender: row.gender,
                region: row.region,
                style: row.style
            };
        return parseVoiceInfo(row.label);
    }

    function displayLabel(label) {
        return label ? label.replace(/^[▸—\-]\s*/, "") : "";
    }

    // Voice descriptions are "gender · region · style" and the region token is
    // the bare word "Nam" — identical to the male gender chip, so a southern
    // male voice rendered as two identical "Nam" tags. Prefix the region at
    // DISPLAY time only (the catalog + group ids stay untouched).
    function regionLabel(token) {
        if (!token)
            return "";
        if (token === "Bắc")
            return qsTr("Miền Bắc");
        if (token === "Trung")
            return qsTr("Miền Trung");
        if (token === "Nam")
            return qsTr("Miền Nam");
        return token;
    }

    // Gender and style come from the same catalog description, so they are
    // Vietnamese data rendered on an English UI unless mapped here. The
    // disambiguation comments keep the Vietnamese source text identical (the
    // catalog reuses "Nam" for the male gender AND the southern region).
    function genderLabel(token) {
        if (token === "Nam")
            return qsTr("Nam", "voice gender: male");
        if (token === "Nữ")
            return qsTr("Nữ", "voice gender: female");
        // A capability row may carry no gender token at all (a pinned speaker
        // has a native language but no gender in the model card): the chip is
        // hidden by its own binding, and the label must not be `undefined`.
        return token || "";
    }

    function styleLabel(token) {
        switch (token) {
        case "kể chuyện":
            return qsTr("kể chuyện", "voice style: storytelling");
        case "tin tức":
            return qsTr("tin tức", "voice style: news");
        case "tự nhiên":
            return qsTr("tự nhiên", "voice style: natural");
        case "đọc truyện":
            return qsTr("đọc truyện", "voice style: reading");
        }
        return token || "";
    }

    function parseVoiceInfo(rawLabel) {
        if (!rawLabel)
            return { name: "", gender: "", region: "", style: "" };
        const clean = displayLabel(rawLabel);
        if (!clean.includes(" — "))
            return { name: clean, gender: "", region: "", style: "" };
        const parts = clean.split(" — ");
        const name = parts[0].trim();
        const rest = parts.slice(1).join(" — ").trim();
        const tokens = rest.split(" · ").map(s => s.trim());
        let gender = "";
        let region = "";
        let style = "";
        if (tokens.length >= 1) gender = tokens[0];
        if (tokens.length >= 2) region = tokens[1];
        if (tokens.length >= 3) {
            style = tokens.slice(2).join(" · ")
                .replace(/^(Phong cách|Giọng đọc)\s*/i, "")
                .trim();
        }
        return { name: name, gender: gender, region: region, style: style };
    }

    readonly property var currentVoiceInfo: voiceInfoFor(rowForId(selectedVoice))

    readonly property bool isAuditioningSelected: {
        return typeof controller !== "undefined" && controller
            && controller.auditionVoiceId === root.selectedVoice
            && controller.auditionState !== "idle";
    }

    function rowForId(id) {
        // "" is a group header, not a voice: returning one would make an
        // unselected picker display the first group's name.
        if (id === "")
            return null;
        return rowIn(flatModel, id);
    }

    function indexFor(id) {
        for (let i = 0; i < flatModel.length; i++)
            if (flatModel[i].id !== "" && flatModel[i].id === id)
                return i;
        return 0;
    }

    function rowMatches(row) {
        const needle = filterText.trim().toLocaleLowerCase();
        if (needle === "")
            return true;
        if (!row)
            return false;
        if (row.label && row.label.toLocaleLowerCase().includes(needle))
            return true;
        if (row.region && regionLabel(row.region).toLocaleLowerCase().includes(needle))
            return true;
        if (row.gender && genderLabel(row.gender).toLocaleLowerCase().includes(needle))
            return true;
        if (row.style && styleLabel(row.style).toLocaleLowerCase().includes(needle))
            return true;
        return false;
    }

    function filteredIndexForFlat(flatIdx) {
        if (flatIdx < 0)
            return -1;
        const rows = root.filteredModel;
        for (let i = 0; i < rows.length; i++)
            if (rows[i].flatIndex === flatIdx)
                return i;
        return -1;
    }

    function firstSelectableFilteredFlatIndex() {
        const rows = root.filteredModel;
        for (let i = 0; i < rows.length; i++)
            if (rows[i].id !== "")
                return rows[i].flatIndex;
        return -1;
    }

    function openPopup() {
        voicePopup.open();
    }

    function closePopup() {
        voicePopup.close();
    }

    /// Select a voice of the current catalog by id (the Create inspector's
    /// recents use this, so the chip stays the ONE selection source).
    /// Returns false — selection unchanged — for an id the catalog lacks.
    function selectVoice(id) {
        if (purpose === "default" || rowForId(id) === null)
            return false;
        const index = indexFor(id);
        if (currentIndex !== index)
            currentIndex = index;
        selectedVoice = id;
        return true;
    }

    onCurrentIndexChanged: {
        const row = currentIndex >= 0 && currentIndex < flatModel.length ? flatModel[currentIndex] : null;
        selectedVoice = row && row.id !== "" ? row.id : "";
    }

    onActivated: function(index) {
        const row = index >= 0 && index < flatModel.length ? flatModel[index] : null;
        if (!row || row.id === "")
            return;
        if (purpose === "default") {
            // Only VieNeu's catalog feeds the app-wide default voice: under
            // another profile the control is disabled AND the write stays
            // refused, so a programmatic activation can never persist another
            // engine's speaker or clone id as this app's default voice.
            if (EngineState.defaultVoiceApplies)
                controller.defaultVoice = row.id;
            return;
        }
        selectedVoice = row.id;
        root.voiceActivated(row.id);
    }

    // A profile switch (or an enrollment change) republishes the catalog: a
    // selection the incoming catalog cannot serve is dropped rather than
    // carried into a submission the capability table would refuse. The
    // profile's own fallback then applies (VieNeu's default voice, or the
    // first voice a Qwen profile offers).
    //
    // Two ordering traps make this deferred: within a change handler the other
    // bindings may still hold their previous value, and the control has not
    // adopted the new model yet — an index set then is clamped away, which
    // leaves the picker on a group header while a run would use another voice.
    // Qt.callLater runs once the model has settled.
    onHighlightedIndexChanged: {
        voiceList.activeFlatIndex = root.highlightedIndex;
    }

    onFilteredModelChanged: {
        if (!voicePopup.visible)
            return;
        const pos = filteredIndexForFlat(voiceList.activeFlatIndex);
        if (pos < 0 || root.filteredModel[pos].id === "")
            voiceList.activeFlatIndex = firstSelectableFilteredFlatIndex();
    }

    onFlatModelChanged: Qt.callLater(syncSelection)

    function syncSelection() {
        if (selectedVoice !== "" && rowForId(selectedVoice) === null)
            selectedVoice = "";
        const target = selectedVoice !== "" ? selectedVoice : fallbackVoiceFor(flatModel);
        const index = indexFor(target);
        if (currentIndex !== index)
            currentIndex = index;
        if (target !== "" && selectedVoice !== target)
            selectedVoice = target;
    }

    Component.onCompleted: syncSelection()

    Connections {
        target: (typeof controller !== "undefined" && controller) ? controller : null

        function onDefaultVoiceChanged() {
            if (root.purpose !== "default")
                return;
            const index = root.indexFor(controller.defaultVoice);
            if (root.currentIndex !== index)
                root.currentIndex = index;
        }
    }

    indicator: Item {
        visible: false
        width: 0
        height: 0
    }

    TextMetrics {
        id: triggerMetrics

        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSizeBase
        font.weight: Theme.fontWeightHeading
        text: root.triggerText
    }

    // ── Studio Trigger Bar (Closed State) ──────────────────────────────
    contentItem: Item {
        implicitHeight: root.implicitHeight

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: root.compact ? 6 : Theme.spacingSm + 2
            anchors.rightMargin: Theme.spacingSm + 2
            spacing: Theme.spacingSm

            // Left Voice Avatar / Wave Badge (initials on the compact chip)
            Rectangle {
                Layout.preferredWidth: 32
                Layout.preferredHeight: 32
                radius: root.compact ? 16 : Theme.radiusSm
                color: root.popupOpen || root.isAuditioningSelected
                    ? Theme.accentSubtle
                    : (root.hovered ? Theme.surfaceAlt : Theme.surfaceCardAlt)
                border.width: 1
                border.color: root.popupOpen || root.isAuditioningSelected
                    ? Theme.accent
                    : (root.hovered ? Theme.border : Theme.borderSubtle)

                AppIcon {
                    anchors.centerIn: parent
                    visible: !root.compact || root.voiceInitials === ""
                    width: 16
                    height: 16
                    kind: "wave"
                    iconColor: root.popupOpen || root.hovered || root.isAuditioningSelected
                        ? Theme.accent : Theme.textMuted
                }

                Label {
                    objectName: "voiceChipInitials"
                    anchors.centerIn: parent
                    visible: root.compact && root.voiceInitials !== ""
                    text: root.voiceInitials
                    color: Theme.accent
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSizeXs
                    font.weight: Theme.fontWeightBold
                }

                Behavior on color { ColorAnimation { duration: Theme.durationFast } }
                Behavior on border.color { ColorAnimation { duration: Theme.durationFast } }
            }

            // Middle: Voice Persona Details
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 1
                clip: true
                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingXs

                    Label {
                        objectName: "voicePickerTriggerLabel"
                        text: root.triggerText
                        color: root.unavailableReason !== ""
                            ? Theme.warningText
                            : (root.selectedVoice !== "" ? Theme.text : Theme.textMuted)
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSizeBase
                        font.weight: Theme.fontWeightHeading
                        verticalAlignment: Text.AlignVCenter
                        // Bounded by the row when showing a full-sentence
                        // unavailableReason; sized to content when showing a
                        // voice name so the region pill sits right beside it.
                        Layout.fillWidth: root.compact || root.unavailableReason !== ""
                        Layout.maximumWidth: (!root.compact && root.unavailableReason === "")
                            ? Math.max(80, root.width - 190) : -1
                        elide: Text.ElideRight
                    }

                    // Region Pill
                    Rectangle {
                        visible: root.currentVoiceInfo.region !== "" && !root.compact
                        radius: Theme.radiusPill
                        color: Theme.accentSubtle
                        implicitHeight: 18
                        implicitWidth: regLbl.implicitWidth + 10

                        Label {
                            id: regLbl
                            anchors.centerIn: parent
                            text: root.regionLabel(root.currentVoiceInfo.region)
                            color: Theme.accent
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSizeXs
                            font.weight: Theme.fontWeightMedium
                        }
                    }

                    // Gender Pill
                    Rectangle {
                        visible: root.currentVoiceInfo.gender !== "" && root.width >= 380
                                 && !root.compact
                        radius: Theme.radiusPill
                        color: Theme.isDark ? "#232836" : "#e2e8f0"
                        implicitHeight: 18
                        implicitWidth: genLbl.implicitWidth + 10

                        Label {
                            id: genLbl
                            anchors.centerIn: parent
                            text: root.genderLabel(root.currentVoiceInfo.gender)
                            color: Theme.textMuted
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSizeXs
                            font.weight: Theme.fontWeightMedium
                        }
                    }

                    // Style Pill — surfaceAlt + hairline border so the chip reads
                    // as a chip in dark mode too (it used to vanish into the card).
                    Rectangle {
                        visible: root.currentVoiceInfo.style !== "" && root.width >= 440
                                 && !root.compact
                        radius: Theme.radiusPill
                        color: Theme.surfaceAlt
                        border.width: 1
                        border.color: Theme.borderSubtle
                        implicitHeight: 18
                        implicitWidth: styLbl.implicitWidth + 10

                        Label {
                            id: styLbl
                            anchors.centerIn: parent
                            text: root.styleLabel(root.currentVoiceInfo.style)
                            color: Theme.textMuted
                            font.family: Theme.fontFamily
                            font.pixelSize: Theme.fontSizeXs
                        }
                    }

                    Item {
                        Layout.fillWidth: true
                        visible: !root.compact
                    }
                }
            }

            // Right: Inline Audition Button (Quick-listen without opening popup)
            AppIconButton {
                id: triggerAuditionBtn
                visible: root.selectedVoice !== "" && !root.compact
                size: "sm"
                iconKind: root.isAuditioningSelected ? "stop" : "play"
                busy: typeof controller !== "undefined" && controller
                    && controller.auditionVoiceId === root.selectedVoice
                    && controller.auditionState === "loading"
                enabled: (typeof controller !== "undefined" && controller)
                    ? !controller.busy : true
                tooltipText: root.isAuditioningSelected
                    ? qsTr("Dừng nghe thử") : qsTr("Nghe thử giọng đang chọn")

                onClicked: {
                    root.auditionClickGuard = true;
                    if (typeof controller !== "undefined" && controller)
                        controller.auditionVoice(root.selectedVoice);
                }
            }

            // Divider
            Rectangle {
                visible: !root.compact
                Layout.preferredWidth: 1
                Layout.preferredHeight: 18
                color: Theme.borderSubtle
            }

            // Chevron Icon
            AppIcon {
                width: 16
                height: 16
                kind: "chevronDown"
                iconColor: root.popupOpen || root.hovered ? Theme.accent : Theme.textMuted
                rotation: root.popupOpen ? 180 : 0

                Behavior on rotation {
                    NumberAnimation {
                        duration: Theme.durationFast
                        easing.type: Easing.OutCubic
                    }
                }
            }
        }
    }

    HoverHandler {
        id: hoverHandler
        cursorShape: root.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
    }

    background: Rectangle {
        radius: root.compact ? Theme.radiusPill : Theme.radiusMd
        color: root.popupOpen ? Theme.surfaceAlt : (root.hovered ? Theme.surfaceHover : Theme.surface)
        border.width: root.activeFocus || root.popupOpen ? Theme.focusRingWidth : 1
        border.color: root.activeFocus || root.popupOpen ? Theme.accent : (root.hovered ? Theme.border : Theme.borderSubtle)

        Behavior on color { ColorAnimation { duration: Theme.durationFast } }
        Behavior on border.color { ColorAnimation { duration: Theme.durationFast } }
    }

    // ── Studio Voice Catalog (Dropdown Popup) ──────────────────────────
    popup: Popup {
        id: voicePopup

        // Position inside the window bounds: open upward when near the bottom
        // (dock chip or lower form rows) and clamp horizontally so a right-column
        // picker never overflows the right edge of the window.
        x: {
            let targetX = root.compact ? 0 : (root.width < width ? root.width - width : 0);
            if (!voicePopup.visible)
                return targetX;
            const winW = root.Window.width;
            if (winW > 0) {
                const originX = root.mapToItem(null, 0, 0).x;
                const margin = Theme.spacingMd;
                if (originX + targetX + width > winW - margin)
                    targetX = Math.min(root.width - width, (winW - margin) - originX - width);
                if (originX + targetX < margin)
                    targetX = margin - originX;
            }
            return targetX;
        }
        y: {
            const downY = root.height + Theme.spacingXs;
            const upY = -height - Theme.spacingXs;
            if (!voicePopup.visible)
                return root.compact ? upY : downY;
            const winH = root.Window.height;
            if (winH > 0) {
                const originY = root.mapToItem(null, 0, 0).y;
                const margin = Theme.spacingMd;
                const spaceBelow = winH - (originY + root.height) - margin;
                const spaceAbove = originY - margin;
                if (root.compact)
                    return (spaceAbove >= height || spaceAbove >= spaceBelow) ? upY : downY;
                return (spaceBelow >= height || spaceBelow >= spaceAbove) ? downY : upY;
            }
            return root.compact ? upY : downY;
        }
        // Pro-Audio layout: clamp width so ultra-wide layouts don't overstretch
        width: Math.max(380, Math.min(root.width, 520))
        padding: Theme.spacingMd
        modal: false
        dim: false
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutsideParent
        onOpened: {
            const initial = root.highlightedIndex >= 0 ? root.highlightedIndex : root.currentIndex;
            const pos = root.filteredIndexForFlat(initial);
            voiceList.activeFlatIndex = (pos >= 0 && root.filteredModel[pos].id !== "")
                ? initial : root.firstSelectableFilteredFlatIndex();
        }
        onClosed: {
            // An audition click bubbles through the row's guard AND the
            // popup's press-outside handling: reopen so back-to-back
            // compares never collapse the picker.
            if (root.auditionClickGuard) {
                root.auditionClickGuard = false;
                voicePopup.open();
                return;
            }
            voicePickerFilter.text = "";
            if (typeof controller !== "undefined" && controller)
                controller.stopAudition();
        }
        implicitHeight: Math.min(
            Theme.popupMaxHeight + 76,
            pickerContent.implicitHeight + Theme.spacingMd * 2
        )

        background: Rectangle {
            radius: Theme.radiusLg
            color: Theme.surfacePopup
            border.color: Theme.borderPopup
            border.width: 1

            // Soft shadow depth
            Rectangle {
                anchors.fill: parent
                anchors.margins: -1
                radius: parent.radius + 1
                color: "transparent"
                border.color: Theme.shadowPopup
                border.width: 1
                z: -1
            }
        }

        contentItem: ColumnLayout {
            id: pickerContent

            spacing: Theme.spacingSm

            // Popup Title Bar
            RowLayout {
                Layout.fillWidth: true
                Layout.leftMargin: 2
                Layout.rightMargin: 2

                Label {
                    text: root.popupTitle
                    color: Theme.text
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSizeSm
                    font.weight: Theme.fontWeightHeading
                }

                Item { Layout.fillWidth: true }

                Label {
                    text: qsTr("%n giọng", "", root.filteredVoiceCount)
                    color: Theme.textSubtle
                    font.family: Theme.fontFamily
                    font.pixelSize: Theme.fontSizeXs
                }
            }

            // Search / Filter Field
            Rectangle {
                Layout.fillWidth: true
                implicitHeight: 38
                radius: Theme.radiusSm
                color: Theme.surfaceAlt
                border.width: voicePickerFilter.activeFocus ? Theme.focusRingWidth : 1
                border.color: voicePickerFilter.activeFocus ? Theme.accent : Theme.borderSubtle

                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: Theme.spacingMd
                    anchors.rightMargin: Theme.spacingMd
                    spacing: Theme.spacingSm

                    AppIcon {
                        width: 14
                        height: 14
                        kind: "search"
                        iconColor: voicePickerFilter.activeFocus ? Theme.accent : Theme.textSubtle
                    }

                    TextField {
                        id: voicePickerFilter
                        objectName: "voicePickerFilter"

                        Layout.fillWidth: true
                        placeholderText: qsTr("Tìm giọng đọc…")
                        placeholderTextColor: Theme.textSubtle
                        color: Theme.text
                        selectedTextColor: Theme.accentText
                        selectionColor: Theme.accent
                        selectByMouse: true
                        font.family: Theme.fontFamily
                        font.pixelSize: Theme.fontSizeBase
                        padding: 0
                        background: null
                        onTextChanged: root.filterText = text
                        Keys.onDownPressed: (event) => {
                            voiceList.stepHighlight(1);
                            event.accepted = true;
                        }
                        Keys.onUpPressed: (event) => {
                            voiceList.stepHighlight(-1);
                            event.accepted = true;
                        }
                        Keys.onReturnPressed: (event) => {
                            voiceList.activateHighlighted();
                            event.accepted = true;
                        }
                        Keys.onEnterPressed: (event) => {
                            voiceList.activateHighlighted();
                            event.accepted = true;
                        }
                    }

                    AppIconButton {
                        visible: voicePickerFilter.text !== ""
                        size: "sm"
                        iconKind: "close"
                        tooltipText: qsTr("Xóa bộ lọc")
                        onClicked: voicePickerFilter.text = ""
                    }
                }
            }

            // Voice List
            ListView {
                id: voiceList

                property int activeFlatIndex: -1

                function stepHighlight(delta) {
                    const rows = root.filteredModel;
                    if (rows.length === 0)
                        return;
                    let idx = root.filteredIndexForFlat(activeFlatIndex);
                    if (idx < 0)
                        idx = delta > 0 ? -1 : rows.length;
                    for (let step = 0; step < rows.length; step++) {
                        idx = (idx + delta + rows.length) % rows.length;
                        if (rows[idx].id !== "") {
                            activeFlatIndex = rows[idx].flatIndex;
                            positionViewAtIndex(idx, ListView.Contain);
                            return;
                        }
                    }
                }

                function activateHighlighted() {
                    const idx = root.filteredIndexForFlat(activeFlatIndex);
                    if (idx < 0)
                        return;
                    const row = root.filteredModel[idx];
                    if (!row || row.id === "")
                        return;
                    root.currentIndex = row.flatIndex;
                    root.activated(row.flatIndex);
                    if (typeof controller !== "undefined" && controller)
                        controller.stopAudition();
                    voicePopup.close();
                }

                objectName: "voicePickerList"
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(296, contentHeight)
                clip: true
                model: root.filteredModel
                currentIndex: root.filteredIndexForFlat(activeFlatIndex)
                spacing: 4
                Keys.onDownPressed: (event) => {
                    stepHighlight(1);
                    event.accepted = true;
                }
                Keys.onUpPressed: (event) => {
                    stepHighlight(-1);
                    event.accepted = true;
                }
                Keys.onReturnPressed: (event) => {
                    activateHighlighted();
                    event.accepted = true;
                }
                Keys.onEnterPressed: (event) => {
                    activateHighlighted();
                    event.accepted = true;
                }

                ScrollBar.vertical: ScrollBar {
                    implicitWidth: 6
                    contentItem: Rectangle {
                        radius: 3
                        color: Theme.border
                    }
                }

                delegate: ItemDelegate {
                    id: voiceRow

                    required property var modelData
                    required property int index
                    readonly property int flatIndex: modelData && modelData.flatIndex !== undefined
                        ? modelData.flatIndex : index
                    readonly property bool isGroup: modelData && modelData.id === ""
                    readonly property bool isSelected: !isGroup && modelData.id === root.selectedVoice
                    readonly property bool filterActive: root.filterText.trim() !== ""
                    readonly property string rowLabel: modelData ? modelData.label : ""
                    readonly property var rowVoiceInfo: root.voiceInfoFor(modelData)
                    readonly property bool isAuditioningThis: {
                        return typeof controller !== "undefined" && controller
                            && controller.auditionVoiceId === (modelData ? modelData.id : "")
                            && controller.auditionState !== "idle";
                    }

                    objectName: "voicePickerRow"
                    width: voiceList.width - (voiceList.ScrollBar.vertical.visible ? 10 : 0)
                    height: isGroup ? 32 : 56
                    topPadding: isGroup ? Theme.spacingXs : 6
                    bottomPadding: isGroup ? Theme.spacingXs : 6
                    leftPadding: isGroup ? Theme.spacingXs : Theme.spacingSm + 2
                    rightPadding: isGroup ? Theme.spacingXs : Theme.spacingSm + 2
                    enabled: !isGroup
                    highlighted: !isGroup && voiceRow.flatIndex === voiceList.activeFlatIndex
                    hoverEnabled: !isGroup
                    onClicked: {
                        if (root.auditionClickGuard)
                            return;
                        const targetIndex = voiceRow.flatIndex;
                        if (targetIndex < 0)
                            return;
                        root.currentIndex = targetIndex;
                        root.activated(targetIndex);
                        if (typeof controller !== "undefined" && controller)
                            controller.stopAudition();
                        voicePopup.close();
                    }

                    contentItem: RowLayout {
                        spacing: Theme.spacingSm
                        // Alias rowLabel on the contentItem so target.parent().property("rowLabel")
                        // matches reliably regardless of child visual hierarchy.
                        property alias rowLabel: voiceRow.rowLabel

                        // --- Group Section Header ---
                        RowLayout {
                            visible: voiceRow.isGroup
                            Layout.fillWidth: true
                            spacing: Theme.spacingSm

                            Label {
                                text: root.displayLabel(voiceRow.rowLabel).toUpperCase()
                                color: Theme.accent
                                font.family: Theme.fontFamily
                                font.pixelSize: Theme.fontSizeXs
                                font.weight: Theme.fontWeightBold
                                font.letterSpacing: Theme.trackingWide
                            }

                            Rectangle {
                                Layout.fillWidth: true
                                height: 1
                                color: Theme.borderSubtle
                            }
                        }

                        // --- Individual Voice Row Content ---
                        RowLayout {
                            visible: !voiceRow.isGroup
                            Layout.fillWidth: true
                            spacing: Theme.spacingSm

                            // Voice Avatar Badge
                            Rectangle {
                                Layout.preferredWidth: 34
                                Layout.preferredHeight: 34
                                Layout.alignment: Qt.AlignVCenter
                                radius: Theme.radiusSm
                                color: voiceRow.isSelected
                                    ? Theme.accentSubtle
                                    : (voiceRow.hovered ? Theme.surfaceHover : Theme.surfaceAlt)
                                border.width: 1
                                border.color: voiceRow.isSelected
                                    ? Theme.accent
                                    : (voiceRow.hovered ? Theme.border : "transparent")

                                AppIcon {
                                    anchors.centerIn: parent
                                    width: 14
                                    height: 14
                                    kind: "wave"
                                    iconColor: voiceRow.isSelected || voiceRow.isAuditioningThis
                                        ? Theme.accent : Theme.textMuted
                                }
                            }

                            // Middle Info: Name + Tag Chips
                            ColumnLayout {
                                Layout.fillWidth: true
                                Layout.alignment: Qt.AlignVCenter
                                spacing: 3
                                Label {
                                    Layout.fillWidth: true
                                    text: voiceRow.rowVoiceInfo.name !== ""
                                        ? voiceRow.rowVoiceInfo.name
                                        : root.displayLabel(voiceRow.rowLabel)
                                    color: voiceRow.isSelected
                                        ? Theme.accent : Theme.text
                                    font.family: Theme.fontFamily
                                    font.pixelSize: Theme.fontSizeBase
                                    font.weight: voiceRow.isSelected
                                        ? Theme.fontWeightBold : Theme.fontWeightMedium
                                    elide: Text.ElideRight
                                }

                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 4

                                    // Featured Editor's Pick Tag
                                    Rectangle {
                                        objectName: "voicePickerFeaturedBadge"
                                        visible: Boolean(voiceRow.modelData && voiceRow.modelData.featured)
                                        radius: Theme.radiusPill
                                        color: Theme.accentSubtle
                                        implicitWidth: pickerFeaturedLabel.implicitWidth + 10
                                        implicitHeight: 18

                                        Label {
                                            id: pickerFeaturedLabel

                                            anchors.centerIn: parent
                                            text: qsTr("★ Nổi bật")
                                            color: Theme.accent
                                            font.family: Theme.fontFamily
                                            font.pixelSize: Theme.fontSizeXs
                                            font.weight: Theme.fontWeightBold
                                        }
                                    }

                                    // Region Tag
                                    Rectangle {
                                        visible: voiceRow.rowVoiceInfo.region !== ""
                                        radius: Theme.radiusPill
                                        color: Theme.accentSubtle
                                        implicitHeight: 18
                                        implicitWidth: rRegLbl.implicitWidth + 10

                                        Label {
                                            id: rRegLbl
                                            anchors.centerIn: parent
                                            text: root.regionLabel(voiceRow.rowVoiceInfo.region)
                                            color: Theme.accent
                                            font.family: Theme.fontFamily
                                            font.pixelSize: Theme.fontSizeXs
                                            font.weight: Theme.fontWeightMedium
                                        }
                                    }

                                    // Gender Tag
                                    Rectangle {
                                        visible: voiceRow.rowVoiceInfo.gender !== ""
                                        radius: Theme.radiusPill
                                        color: Theme.isDark ? "#232836" : "#e2e8f0"
                                        implicitHeight: 18
                                        implicitWidth: rGenLbl.implicitWidth + 10

                                        Label {
                                            id: rGenLbl
                                            anchors.centerIn: parent
                                            text: root.genderLabel(voiceRow.rowVoiceInfo.gender)
                                            color: Theme.textMuted
                                            font.family: Theme.fontFamily
                                            font.pixelSize: Theme.fontSizeXs
                                            font.weight: Theme.fontWeightMedium
                                        }
                                    }

                                    // Style Tag
                                    Rectangle {
                                        visible: voiceRow.rowVoiceInfo.style !== ""
                                        radius: Theme.radiusPill
                                        color: Theme.surfaceAlt
                                        border.width: 1
                                        border.color: Theme.borderSubtle
                                        implicitHeight: 18
                                        implicitWidth: rStyLbl.implicitWidth + 10

                                        Label {
                                            id: rStyLbl
                                            anchors.centerIn: parent
                                            text: root.styleLabel(voiceRow.rowVoiceInfo.style)
                                            color: Theme.textMuted
                                            font.family: Theme.fontFamily
                                            font.pixelSize: Theme.fontSizeXs
                                        }
                                    }

                                    Item { Layout.fillWidth: true }
                                }
                            }

                            // Audition Play Button (objectName: voiceAuditionButton)
                            AppIconButton {
                                objectName: "voiceAuditionButton"
                                Layout.alignment: Qt.AlignVCenter
                                visible: !voiceRow.isGroup
                                    && (voiceRow.hovered || voiceRow.isSelected
                                        || voiceRow.isAuditioningThis)
                                size: "sm"
                                iconKind: voiceRow.isAuditioningThis ? "stop" : "play"
                                busy: typeof controller !== "undefined" && controller
                                    && controller.auditionVoiceId === voiceRow.modelData.id
                                    && controller.auditionState === "loading"
                                enabled: (typeof controller !== "undefined" && controller)
                                    ? !controller.busy : true
                                tooltipText: voiceRow.isAuditioningThis
                                    ? qsTr("Dừng nghe thử") : qsTr("Nghe thử giọng này")

                                onClicked: {
                                    root.auditionClickGuard = true;
                                    if (typeof controller !== "undefined" && controller)
                                        controller.auditionVoice(voiceRow.modelData.id);
                                }
                            }

                            // Selected Checkmark
                            AppIcon {
                                objectName: "voicePickerSelectedMark"
                                Layout.alignment: Qt.AlignVCenter
                                visible: voiceRow.isSelected
                                width: 16
                                height: 16
                                kind: "check"
                                iconColor: Theme.accent
                            }
                        }
                    }

                    background: Rectangle {
                        radius: Theme.radiusSm
                        color: voiceRow.isGroup ? "transparent"
                            : (voiceRow.isSelected
                                ? Theme.accentSubtle
                                : (voiceRow.hovered || voiceRow.highlighted
                                    ? Theme.surfaceHover : "transparent"))
                        border.width: voiceRow.isSelected ? 1 : 0
                        border.color: voiceRow.isSelected ? Theme.accent : "transparent"

                        Behavior on color { ColorAnimation { duration: Theme.durationFast } }
                    }
                }
            }
        }
    }
}
