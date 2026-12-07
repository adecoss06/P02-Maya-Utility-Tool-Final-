import os
import re
from collections import Counter, defaultdict

import maya.cmds as cmds
import maya.mel as mel
import maya.OpenMayaUI as omui

from PySide6 import QtCore, QtGui, QtWidgets
from shiboken6 import wrapInstance


WINDOW_OBJECT_NAME = "RIGFLOW"
WINDOW_TITLE = "RIGFLOW | Rig Management"


# MAYA INTEGRATION vvv

def maya_main_window():
    """Return Maya's main window as a QWidget, when available."""
    pointer = omui.MQtUtil.mainWindow()
    if pointer is None:
        return None
    return wrapInstance(int(pointer), QtWidgets.QWidget)


def safe_node_type(node):
    try:
        return cmds.nodeType(node)
    except Exception:
        return "unknown"


def short_name(node):
    """Return the leaf name from a Maya DAG path."""
    return node.rsplit("|", 1)[-1]


# SCENE ANALYSIS vvv

CONSTRAINT_TYPES = (
    "parentConstraint",
    "pointConstraint",
    "orientConstraint",
    "aimConstraint",
    "scaleConstraint",
    "poleVectorConstraint",
)


def classify_region(node_name):
    """Use explicit side markers before anatomical keyword matching."""
    name = short_name(node_name).split(":")[-1]
    name = re.sub(r"^(?:rig_|SH_)+", "", name, flags=re.I)
    if re.match(r"^root(?:j|cg|c|_|$)", name, re.I):
        return "Root / Pelvis"
    name = re.sub(r"IKHandle.*$", "", name, flags=re.I)
    side = None
    match = re.match(r"^([Ll]eft|[Rr]ight|[LlRr])(?:[_-]|(?=[A-Z]))", name)
    if match:
        side = "Left" if match.group(1).lower().startswith("l") else "Right"
        name = name[match.end():]
    else:
        match = re.search(r"(?:^|_)(left|right|l|r)(?:_|$)", name, re.I)
        if match:
            side = "Left" if match.group(1).lower().startswith("l") \
                else "Right"
    value = name.lower()
    if any(t in value for t in (
        "finger", "thumb", "index", "middle", "ring", "pinky"
    )):
        return "Hands / Fingers"
    if any(t in value for t in (
        "arm", "shoulder", "clavicle", "elbow", "wrist", "hand", "palm"
    )):
        return side + " Arm" if side else "Other / Unclassified"
    if any(t in value for t in (
        "leg", "thigh", "knee", "ankle", "foot", "toe", "ball", "hip"
    )):
        return side + " Leg" if side else "Root / Pelvis" if "hip" in value \
            else "Other / Unclassified"
    for region, terms in (
        ("Root / Pelvis", ("root", "pelvis")),
        ("Spine", ("spine", "torso", "chest", "abdomen")),
        ("Neck / Head", ("neck", "head", "jaw", "face", "eye")),
        ("Tail", ("tail",)),
    ):
        if any(t in value for t in terms):
            return region
    return "Other / Unclassified"


def controller_confidence(transform):
    """Name-based role inference; never a guarantee of functionality."""
    raw = short_name(transform).split(":")[-1]
    name = raw.lower()
    if any(part.lower().split(":")[-1] in (
        "geo_group", "proxy_geogroup"
    ) for part in transform.split("|")[:-1]):
        return "Likely helper curve"
    if any(t in name for t in (
        "guide", "connector", "helper", "cluster", "spline"
    )):
        return "Likely helper curve"
    control = raw.endswith("C") or name.endswith(("_c", "ctrl", "control",
                                                 "controller"))
    if control:
        if "switch" in name or "ikfk" in name or "fkik" in name:
            return "Likely IK/FK switch"
        if "pole" in name or re.search(r"(?:PV|Pv)(?:C|Ctrl)?$", raw):
            return "Likely pole vector control"
        if "fk" in name:
            return "Likely FK control"
        if "ik" in name:
            return "Likely IK control"
        return "Likely controller"
    if name.endswith(("curve", "lengthcx")):
        return "Likely helper curve"
    return "Curve candidate"


def get_curve_transforms():
    """Find transforms with non-intermediate NURBS curve shapes."""
    results = []
    seen = set()

    shapes = cmds.ls(type="nurbsCurve", long=True) or []
    for shape in shapes:
        try:
            if cmds.getAttr(shape + ".intermediateObject"):
                continue
        except Exception:
            pass

        parents = cmds.listRelatives(shape, parent=True, fullPath=True) or []
        if not parents:
            continue

        transform = parents[0]
        if transform not in seen:
            seen.add(transform)
            results.append(transform)

    return sorted(results, key=lambda item: item.lower())


def connected_joint_names(node):
    ('Return connected joint names as supporting co'
        'ntext for classification.')
    try:
        connected = cmds.listConnections(node, source=True, destination=True,
                                         type="joint") or []
    except Exception:
        connected = []
    return sorted(set(connected))


def scan_scene():
    """
    Scan the current Maya scene and return a dictionary of component records.
    This function is read-only.
    """
    records = []
    seen_ids = set()

    def add_record(node, category, confidence="Detected", extra=""):
        ids = cmds.ls(node, uuid=True) or []
        identity = ids[0] if len(ids) == 1 else node
        if identity in seen_ids:
            return
        seen_ids.add(identity)
        leaf = short_name(node)
        region = classify_region(leaf)

        # For IK/constraint nodes, connected joint names can improve the
        # region guess if the node's own name is generic.
        if region == "Other / Unclassified":
            related = connected_joint_names(node)
            guesses = {classify_region(n) for n in related}
            guesses.discard("Other / Unclassified")
            if len(guesses) == 1:
                region = guesses.pop()

        records.append({
            "node": node,
            "uuid": identity,
            "name": leaf,
            "type": safe_node_type(node),
            "category": category,
            "region": region,
            "confidence": confidence,
            "extra": extra,
        })

    # Joints
    for node in (cmds.ls(type="joint", long=True) or []):
        add_record(node, "Skeleton")

    # IK handles
    for node in (cmds.ls(type="ikHandle", long=True) or []):
        add_record(node, "IK Handles")

    # Constraint nodes
    for constraint_type in CONSTRAINT_TYPES:
        for node in (cmds.ls(type=constraint_type, long=True) or []):
            add_record(node, "Constraints")

    # NURBS curve transforms: candidate controls, guides, and helper curves.
    for transform in get_curve_transforms():
        add_record(
            transform,
            "Curve Transforms",
            confidence=controller_confidence(transform),
            extra="Has a non-intermediate NURBS curve shape",
        )

    # De-duplicate by full DAG path / node name.
    unique = {}
    for record in records:
        unique[record["node"]] = record

    return sorted(unique.values(),
                  key=lambda item: (item["category"], item["region"],
                                    item["name"].lower()))


def collect_diagnostics(records):
    """Create cautious, non-destructive observations from the scan."""
    findings = []
    counts = Counter(record["category"] for record in records)

    if counts["Skeleton"] == 0:
        findings.append(("Error", 'No joints were found in the current '
                                  'scene.'))
    else:
        findings.append(("Info", "{} joints detected.".format(counts[
            "Skeleton"])))

    if counts["IK Handles"] == 0:
        findings.append((
            "Info",
            'No IK handles detected. This may be '
            'intentional.',
        ))

    curve_records = [
        r for r in records
        if r["category"] == "Curve Transforms"
    ]
    helpers = sum(
        r["confidence"] == "Likely helper curve"
        for r in curve_records
    )
    candidates = sum(
        r["confidence"] == "Curve candidate"
        for r in curve_records
    )
    likely = len(curve_records) - helpers - candidates
    findings.append((
        "Info",
        '{} curves: {} likely controls, {} '
        'likely helpers, {} unclassified.'.format(
            len(curve_records), likely, helpers, candidates
        )
    ))

    unclassified = [
        r for r in records
        if r["region"] == "Other / Unclassified"
        and r["category"] in ("Skeleton", "IK Handles")
    ]
    if unclassified:
        findings.append((
            "Review",
            "{} joints/IK handles could not be assigned to a body region by "
            "name. Review them manually; this is not necessarily an error."
            .format(len(unclassified))
        ))

    ambiguous_curves = [r for r in curve_records
                        if r["confidence"] == "Curve candidate"]
    if ambiguous_curves:
        findings.append((
            "Review",
            '{} curve transforms may be controls, '
            'guides, or rigging helpers. '
            "RIGFLOW does not assume every curve is an animator control."
            .format(len(ambiguous_curves))
        ))

    for role, count in sorted(
        Counter(r["confidence"] for r in curve_records).items()
    ):
        findings.append(("Info", "{}: {}".format(role, count)))
    names = Counter(r["name"] for r in records)
    repeated = sum(n > 1 for n in names.values())
    if repeated:
        findings.append((
            "Review",
            "{} repeated short names across distinct records; inspect full "
            "paths before renaming.".format(repeated)
        ))
    constraint_total = counts["Constraints"]
    findings.append(("Info", "{} constraint nodes detected.".format(
        constraint_total)))
    findings.append((
        "Note",
        "This scanner reports node types and name-based region guesses. "
        "It does not certify that a rig is functionally correct."
    ))

    return findings


# ---------------------------------------------------------------------------
# User interface
# ---------------------------------------------------------------------------

def validate_rig(records):
    ('Read-only structural checks; query failures a'
        're reported, not hidden.')
    findings = []

    def add(level, category, message, nodes=(), detail=''):
        findings.append(dict(level=level, category=category, message=message,
                             nodes=list(nodes), detail=detail))
    for level, message in collect_diagnostics(records):
        add('Review' if level == 'Error' else 'Info' if level == 'Note'
            else level,
            'Inventory', message)
    names = defaultdict(list)
    for r in records:
        names[r['name']].append(r)
    for name, group in names.items():
        if len(group) > 1:
            add('Review', 'Naming', 'Repeated short name: ' + name, group,
                'Distinct scanned nodes share a short '
                'name. This can be legal in Maya.')
    checked = Counter()
    for r in records:
        node, category = r['node'], r['category']
        try:
            if category == 'Skeleton':
                ancestors = node.split("|")[:-1]
                parents = ["|".join(ancestors[:i])
                           for i in range(2, len(ancestors) + 1)]
                children = cmds.listRelatives(
                    node, allDescendents=True, type="joint", fullPath=True
                ) or []
                incoming = cmds.listConnections(
                    node, source=True, destination=False, type="constraint"
                ) or []
                if not children and not any(
                    safe_node_type(p) == "joint" for p in parents
                ) and not incoming:
                    add("Review", "Skeleton",
                        "No joint hierarchy or incoming constraint: "
                        + r["name"], [r],
                        "May be intentional or driven by utility nodes. "
                        "Review manually; this is not proof of isolation.")
            elif category == 'IK Handles':
                start = cmds.ikHandle(node, q=True, startJoint=True)
                effector = cmds.ikHandle(node, q=True, endEffector=True)
                solver = cmds.ikHandle(node, q=True, solver=True)
                pv = cmds.listConnections(
                    node, source=True, destination=False,
                    type='poleVectorConstraint') or []
                # Resolve ambiguous names against exact candidate paths.
                connected = []
                for record in records:
                    if record["type"] != "poleVectorConstraint":
                        continue
                    path = record["node"]
                    for axis in "XYZ":
                        source = path + ".constraintTranslate" + axis
                        dest = node + ".poleVector" + axis
                        if cmds.isConnected(source, dest):
                            connected.append(path)
                            break
                pv = sorted(set(connected)) if connected else sorted(set(pv))
                add('Info' if start and effector and solver else 'Review',
                    'IK System', r['name'], [r],
                    'Start joint: {}\nEnd effector: '
                    '{}\nSolver: {}\nIncoming pole-vector '
                    'constraints: {}'.format(
                        start, effector, solver,
                        ', '.join(pv) or 'None detected (may be intentional)'))
            elif category == 'Constraints':
                query = getattr(cmds, r['type'])
                # Read target matrix connections on the exact constraint.
                targets = []
                indices = cmds.getAttr(
                    node + ".target", multiIndices=True
                ) or []
                for index in indices:
                    plug = f"{node}.target[{index}].targetParentMatrix"
                    targets.extend(cmds.listConnections(
                        plug, source=True, destination=False
                    ) or [])
                if not targets:
                    targets = query(node, q=True, targetList=True) or []
                targets = sorted(set(targets))
                add('Info' if targets else 'Review',
                    'Pole Vector' if r['type'] == 'poleVectorConstraint'
                    else 'Constraints', r['name'],
                    [r],
                    'Type: {}\nTargets: {}\nA target list '
                    'alone does not establish functional '
                    'correctness.'.format(
                        r['type'],
                        ', '.join(targets) or 'None returned'))
            elif (
                category == 'Curve Transforms'
                and r['confidence'].startswith('Likely')
                and r['confidence'] != 'Likely helper curve'
            ):
                outputs = cmds.listConnections(
                    node, source=False, destination=True, plugs=True
                ) or []
                if not outputs:
                    add('Review', 'Controllers',
                        'No direct outgoing connections: ' + r['name'], [r],
                        'May drive descendants through '
                        'hierarchy or be used by scripts. Not '
                        'proof of an unused control.')
            checked[category] += 1
        except Exception as exc:
            add('Review', category, 'Query incomplete: ' + r['name'], [r],
                str(exc))
    add('Info', 'Inventory', 'Structural queries completed', detail='\n'.join(
        '{}: {}'.format(k, v) for k, v in sorted(checked.items())))
    return findings


class CountCard(QtWidgets.QFrame):
    def __init__(self, title, value="—", parent=None):
        super().__init__(parent)
        self.setObjectName("CountCard")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(3)

        self.value_label = QtWidgets.QLabel(str(value))
        self.value_label.setObjectName("CardValue")
        self.title_label = QtWidgets.QLabel(title)
        self.title_label.setObjectName("CardTitle")

        layout.addWidget(self.value_label)
        layout.addWidget(self.title_label)

    def set_value(self, value):
        self.value_label.setText(str(value))


class RigflowScannerWindow(QtWidgets.QDialog):
    HEADERS = ("Name", "Region", "Maya Type", "Identification")

    def __init__(self, parent=maya_main_window()):
        super().__init__(parent)

        self.setObjectName(WINDOW_OBJECT_NAME)
        self.setWindowTitle(WINDOW_TITLE)
        self.setMinimumSize(960, 650)
        self.resize(1120, 740)

        self.records = []
        self.record_by_node = {}
        self._build_ui()
        self._apply_style()
        self._set_scene_label()

    def _build_ui(self):
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        # Header
        header = QtWidgets.QHBoxLayout()
        title_block = QtWidgets.QVBoxLayout()
        title = QtWidgets.QLabel("RIGFLOW")
        title.setObjectName("AppTitle")
        subtitle = QtWidgets.QLabel(
            'RIG MANAGEMENT  /  SCENE '
            'SCANNER')
        subtitle.setObjectName("AppSubtitle")
        title_block.addWidget(title)
        title_block.addWidget(subtitle)

        header.addLayout(title_block)
        header.addStretch()

        self.scene_label = QtWidgets.QLabel("Scene: not scanned")
        self.scene_label.setObjectName("SceneLabel")
        header.addWidget(self.scene_label)

        self.scan_button = QtWidgets.QPushButton("Scan Scene")
        self.scan_button.setObjectName("PrimaryButton")
        self.scan_button.clicked.connect(self.run_scan)
        header.addWidget(self.scan_button)
        root.addLayout(header)

        # Main tabs
        self.tabs = QtWidgets.QTabWidget()
        root.addWidget(self.tabs, 1)

        self.overview_tab = QtWidgets.QWidget()
        self.contents_tab = QtWidgets.QWidget()
        self.diagnostics_tab = QtWidgets.QWidget()

        self.tabs.addTab(self.overview_tab, "Overview")
        self.tabs.addTab(self.contents_tab, "Scene Contents")
        self.tabs.addTab(self.diagnostics_tab, "Diagnostics")

        self._build_overview_tab()
        self._build_contents_tab()
        self._build_diagnostics_tab()
        self._build_naming_tab()

        # Footer/status
        footer = QtWidgets.QHBoxLayout()
        self.status_label = QtWidgets.QLabel(
            'Ready. Scan the current Maya scene ' 'to begin.')
        self.status_label.setObjectName("StatusLabel")
        footer.addWidget(self.status_label, 1)

        self.copy_report_button = QtWidgets.QPushButton("Copy Scan Summary")
        self.copy_report_button.clicked.connect(self.copy_summary)
        footer.addWidget(self.copy_report_button)
        root.addLayout(footer)

    def _build_naming_tab(self):
        self.naming_tab = QtWidgets.QWidget()
        self.tabs.addTab(self.naming_tab, "Naming Manager")
        layout = QtWidgets.QVBoxLayout(self.naming_tab)
        layout.addWidget(QtWidgets.QLabel(
            'Audit names or preview explicit edits. Namespaces are preserved; '
            'referenced and locked nodes are protected.'
        ))
        rules = QtWidgets.QGridLayout()
        self.naming_category = QtWidgets.QComboBox()
        self.naming_category.addItems(["Skeleton", "Likely controls",
                                      "IK Handles", "All scanned components"])
        self.naming_search = QtWidgets.QLineEdit()
        self.naming_search.setClearButtonEnabled(True)
        self.naming_search.setPlaceholderText("Filter current names")
        self.naming_suffix = QtWidgets.QLineEdit()
        self.naming_suffix.setPlaceholderText(
            'Optional required suffix, e.g. J or ' '_JNT')
        self.naming_prefix = QtWidgets.QLineEdit()
        self.naming_prefix.setPlaceholderText(
            "Optional required prefix, e.g. rig_")
        self.naming_find = QtWidgets.QLineEdit()
        self.naming_replace = QtWidgets.QLineEdit()
        self.naming_mode = QtWidgets.QComboBox()
        self.naming_mode.addItems(["Audit only", "Literal search and replace",
                                  "Add missing prefix / suffix"])
        for i, (label, widget) in enumerate([
            ("Category", self.naming_category),
            ("Filter", self.naming_search),
            ("Required prefix", self.naming_prefix),
            ("Required suffix", self.naming_suffix),
            ("Find", self.naming_find),
            ("Replace with", self.naming_replace),
            ("Operation", self.naming_mode),
        ]):
            rules.addWidget(QtWidgets.QLabel(label), i // 2, (i % 2) * 2)
            rules.addWidget(widget, i // 2, (i % 2) * 2 + 1)
        layout.addLayout(rules)
        self.naming_table = QtWidgets.QTableWidget(0, 4)
        self.naming_table.setHorizontalHeaderLabels(
            ["Current name", "Proposed name", "Region", "Status"])
        self.naming_table.setAlternatingRowColors(True)
        self.naming_table.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.naming_table.setSelectionMode(
            QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.naming_table.setEditTriggers(
            QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.naming_table.horizontalHeader().setSectionResizeMode(
            QtWidgets.QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.naming_table, 1)
        buttons = QtWidgets.QHBoxLayout()
        for label, callback in [
            ("Preview / Audit", self.refresh_naming),
            ("Select rows in Maya", self.select_naming),
            ("Apply selected renames", self.apply_naming),
        ]:
            b = QtWidgets.QPushButton(label)
            b.clicked.connect(callback)
            buttons.addWidget(b)
            if label == "Apply selected renames":
                self.apply_rename_button = b
                b.setEnabled(False)
        layout.addLayout(buttons)
        self.naming_note = QtWidgets.QLabel(
            'Scan the scene first. Select rows to '
            'apply; no automatic renaming.')
        layout.addWidget(self.naming_note)
        self.naming_rows = []
        self.naming_table.itemSelectionChanged.connect(
            self.update_rename_button)
        for widget in (self.naming_search, self.naming_suffix,
                       self.naming_prefix, self.naming_find,
                       self.naming_replace):
            widget.textChanged.connect(self.refresh_naming)
        for widget in (self.naming_category, self.naming_mode):
            widget.currentIndexChanged.connect(self.refresh_naming)

    def naming_path(self, record):
        paths = cmds.ls(record["uuid"], long=True) or []
        if len(paths) != 1:
            raise RuntimeError("Node missing or ambiguous")
        return paths[0]

    def naming_protection(self, path):
        if cmds.referenceQuery(path, isNodeReferenced=True):
            return "Referenced node"
        if any(cmds.lockNode(path, query=True, lock=True) or []):
            return "Locked node"
        return ""

    def refresh_naming(self, *_):
        category = self.naming_category.currentText()
        mode = self.naming_mode.currentIndex()
        prefix, suffix = self.naming_prefix.text(), self.naming_suffix.text()
        find, replacement = (
            self.naming_find.text(),
            self.naming_replace.text(),
        )
        self.naming_rows = []
        for record in self.records:
            if category == "Likely controls":
                if (record["category"] != "Curve Transforms"
                        or "helper" in record["confidence"].lower()
                        or not record["confidence"].startswith("Likely")):
                    continue
            elif (category != "All scanned components"
                  and record["category"] != category):
                continue
            old = record["name"]
            if self.naming_search.text().lower() not in old.lower():
                continue
            ns, sep, leaf = old.rpartition(":")
            proposed = leaf
            if mode == 1 and find:
                proposed = leaf.replace(find, replacement)
            elif mode == 2:
                if prefix and not proposed.startswith(prefix):
                    proposed = prefix + proposed
                if suffix and not proposed.endswith(suffix):
                    proposed += suffix
            target = ns + sep + proposed
            status = ("Compliant"
                      if (not prefix or leaf.startswith(prefix))
                      and (not suffix or leaf.endswith(suffix))
                      else "Review naming")
            if mode:
                status = "Unchanged" if target == old else "Ready"
                if mode == 1 and not find:
                    status = "Enter search text"
                if target != old:
                    try:
                        path = self.naming_path(record)
                        status = self.naming_protection(path) or status
                        if not re.fullmatch(
                            r"[A-Za-z_][A-Za-z0-9_]*", proposed
                        ):
                            status = "Invalid name"
                        elif cmds.ls(target, long=True):
                            status = "Existing name conflict"
                    except Exception:
                        status = "Unavailable / protected"
            self.naming_rows.append([record, target, status])
        counts = Counter(t for r, t, st in self.naming_rows if st == "Ready")
        self.naming_table.clearSelection()
        self.naming_table.setRowCount(len(self.naming_rows))
        for i, row in enumerate(self.naming_rows):
            r, t, st = row
            if st == "Ready" and counts[t] > 1:
                row[2] = st = "Preview conflict"
            for j, value in enumerate((r["name"], t, r["region"], st)):
                item = QtWidgets.QTableWidgetItem(value)
                item.setToolTip(r["node"] if j == 0 else value)
                if j == 3:
                    color = ("#83c9a0" if st in ("Ready", "Compliant")
                             else "#aeb8c5" if st == "Unchanged"
                             else "#f0bd68")
                    item.setForeground(QtGui.QBrush(QtGui.QColor(color)))
                self.naming_table.setItem(i, j, item)
        self.naming_note.setText(
            f"{len(self.naming_rows)} rows | "
            f"{sum(r[2] == 'Ready' for r in self.naming_rows)} ready. "
            "Ctrl/Shift select rows. Conflicts are "
            "conservatively blocked scene-wide.")
        self.update_rename_button()

    def update_rename_button(self):
        """Enable Apply only when a selected preview row is eligible."""
        rows = self.naming_table.selectionModel().selectedRows()
        self.apply_rename_button.setEnabled(any(
            i.row() < len(self.naming_rows)
            and self.naming_rows[i.row()][2] == "Ready" for i in rows))

    def selected_naming_rows(self):
        return [self.naming_rows[i.row()] for i
                in self.naming_table.selectionModel().selectedRows()]

    def select_naming(self):
        try:
            paths = [self.naming_path(r) for r, t, s
                     in self.selected_naming_rows()]
            if paths:
                cmds.select(paths, replace=True)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Selection", str(exc))

    def apply_naming(self):
        rows = self.selected_naming_rows()
        if not rows or any(s != "Ready" for r, t, s in rows):
            QtWidgets.QMessageBox.warning(self, "Rename",
                                          "Select only rows marked Ready.")
            return
        if not cmds.undoInfo(query=True, state=True):
            QtWidgets.QMessageBox.warning(
                self, "Rename", "Enable Maya undo first.")
            return
        if (QtWidgets.QMessageBox.question(
                self, "Confirm rename",
                f"Rename {len(rows)} selected nodes? Save a backup first. "
                "Name-dependent scripts may break. "
                "Maya Undo can reverse the batch.")
                != QtWidgets.QMessageBox.StandardButton.Yes):
            return
        completed = 0
        error = None
        try:
            for r, t, s in rows:
                path = self.naming_path(r)
                if (short_name(path) != r["name"]
                        or self.naming_protection(path)
                        or cmds.ls(t, long=True)):
                    raise RuntimeError(
                        'Scene changed or name conflict; '
                        'rescan and preview again.')
            cmds.undoInfo(openChunk=True, chunkName="RIGFLOW Rename")
            try:
                for r, t, s in rows:
                    path = self.naming_path(r)
                    if self.naming_protection(path) or cmds.ls(t, long=True):
                        raise RuntimeError("New conflict or protection")
                    result = cmds.rename(path, ":" + t, ignoreShape=True)
                    completed += 1
                    if short_name(result).lstrip(":") != t:
                        raise RuntimeError("Maya returned an unexpected name")
            finally:
                cmds.undoInfo(closeChunk=True)
        except Exception as exc:
            error = str(exc)
        if error:
            QtWidgets.QMessageBox.warning(
                self, "Rename stopped",
                f"{completed} rename calls completed. {error}\n"
                "If changes occurred, use Maya Undo once "
                "to reverse the batch.")
        else:
            QtWidgets.QMessageBox.information(
                self, "Rename",
                f"Renamed {completed} nodes. Maya Undo "
                "reverses the batch.")
        self.run_scan()

    def _build_overview_tab(self):
        layout = QtWidgets.QVBoxLayout(self.overview_tab)
        layout.setContentsMargins(12, 14, 12, 12)
        layout.setSpacing(12)

        intro = QtWidgets.QLabel(
            "Inspect the current Maya scene without changing its contents. "
            "Counts are based on Maya node types; controller identification "
            "uses NURBS curves and naming clues."
        )
        intro.setWordWrap(True)
        intro.setObjectName("IntroText")
        layout.addWidget(intro)

        cards_layout = QtWidgets.QGridLayout()
        cards_layout.setSpacing(10)

        self.cards = {
            "Skeleton": CountCard("JOINTS"),
            "IK Handles": CountCard("IK HANDLES"),
            "Curve Transforms": CountCard("CURVE TRANSFORMS"),
            "Constraints": CountCard("CONSTRAINTS"),
        }

        positions = ((0, 0), (0, 1), (1, 0), (1, 1))
        for (key, card), (row, column) in zip(self.cards.items(), positions):
            cards_layout.addWidget(card, row, column)

        layout.addLayout(cards_layout)
        composition = QtWidgets.QGroupBox("Component distribution")
        bars = QtWidgets.QFormLayout(composition)
        self.component_bars = {}
        for category in self.cards:
            bar = QtWidgets.QProgressBar()
            bar.setRange(0, 1000)
            bar.setValue(0)
            bar.setFormat("0 components")
            self.component_bars[category] = bar
            bars.addRow(category, bar)
        layout.addWidget(composition)
        self.validation_summary = QtWidgets.QLabel(
            "Structural validation: not run for this scan.")
        self.validation_summary.setWordWrap(True)
        self.validation_summary.setObjectName("HintText")
        layout.addWidget(self.validation_summary)

        summary_group = QtWidgets.QGroupBox("Scan summary")
        summary_layout = QtWidgets.QVBoxLayout(summary_group)
        self.summary_text = QtWidgets.QTextEdit()
        self.summary_text.setReadOnly(True)
        self.summary_text.setPlaceholderText('Run Scan Scene to populate the '
                                             'summary.')
        summary_layout.addWidget(self.summary_text)
        layout.addWidget(summary_group, 1)

    def _build_contents_tab(self):
        layout = QtWidgets.QVBoxLayout(self.contents_tab)
        layout.setContentsMargins(10, 12, 10, 10)
        layout.setSpacing(8)

        controls = QtWidgets.QHBoxLayout()
        self.search_edit = QtWidgets.QLineEdit()
        self.search_edit.setPlaceholderText(
            'Search names, regions, or Maya node ' 'types...')
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.filter_tree)
        controls.addWidget(self.search_edit, 1)

        self.category_filter = QtWidgets.QComboBox()
        self.category_filter.addItems([
            "All categories", "Skeleton", "IK Handles",
            "Curve Transforms", "Constraints"
        ])
        self.category_filter.currentTextChanged.connect(self.filter_tree)
        controls.addWidget(self.category_filter)
        layout.addLayout(controls)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)

        self.tree = QtWidgets.QTreeWidget()
        self.tree.setColumnCount(4)
        self.tree.setHeaderLabels(self.HEADERS)
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(
            QtWidgets.QAbstractItemView.SingleSelection)
        self.tree.itemSelectionChanged.connect(self.show_selected_details)
        self.tree.itemDoubleClicked.connect(self.select_item_in_maya)
        self.tree.setMinimumWidth(540)
        self.tree.setColumnWidth(0, 210)
        self.tree.setColumnWidth(1, 130)
        self.tree.setColumnWidth(2, 110)
        splitter.addWidget(self.tree)

        detail_panel = QtWidgets.QWidget()
        detail_layout = QtWidgets.QVBoxLayout(detail_panel)
        detail_layout.setContentsMargins(10, 4, 4, 4)

        detail_title = QtWidgets.QLabel("Component details")
        detail_title.setObjectName("PanelTitle")
        detail_layout.addWidget(detail_title)

        self.details_text = QtWidgets.QTextEdit()
        self.details_text.setReadOnly(True)
        self.details_text.setPlaceholderText(
            'Select a component to inspect its ' 'details.')
        detail_layout.addWidget(self.details_text, 1)

        self.select_button = QtWidgets.QPushButton("Select in Maya")
        self.select_button.clicked.connect(self.select_item_in_maya)
        detail_layout.addWidget(self.select_button)

        self.frame_button = QtWidgets.QPushButton("Frame in Viewport")
        self.frame_button.clicked.connect(self.frame_item_in_maya)
        detail_layout.addWidget(self.frame_button)

        splitter.addWidget(detail_panel)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)
        self.tree_matches = QtWidgets.QLabel("No components scanned.")
        self.tree_matches.setObjectName("HintText")
        layout.addWidget(self.tree_matches)

        hint = QtWidgets.QLabel(
            "Tip: double-click a component to select it in Maya. "
            "Region labels are best-effort guesses based primarily on names."
        )
        hint.setObjectName("HintText")
        layout.addWidget(hint)

    def _build_diagnostics_tab(self):
        layout = QtWidgets.QVBoxLayout(self.diagnostics_tab)
        layout.addWidget(QtWidgets.QLabel(
            'Read-only structural inspection. '
            'Review findings are not proof of a broken rig.'))
        self.validation_findings = []
        self.validation_scene = None
        self.diag_counts = QtWidgets.QLabel('Run Validation to inspect node '
                                            'relationships.')
        layout.addWidget(self.diag_counts)
        filters = QtWidgets.QHBoxLayout()
        self.diag_search = QtWidgets.QLineEdit()
        self.diag_search.setClearButtonEnabled(True)
        self.diag_search.setPlaceholderText(
            'Search findings, categories or node ' 'names...')
        self.diag_level = QtWidgets.QComboBox()
        self.diag_level.addItems(['All severities', 'Info', 'Review'])
        filters.addWidget(self.diag_search, 1)
        filters.addWidget(self.diag_level)
        self.diag_category = QtWidgets.QComboBox()
        self.diag_category.addItems([
            "All categories", "Inventory", "Naming", "Skeleton",
            "Constraints", "Pole Vector", "IK System", "Controllers",
            "IK Handles", "Curve Transforms"
        ])
        filters.addWidget(self.diag_category)
        self.diag_category.currentIndexChanged.connect(
            self.render_diagnostics)
        layout.addLayout(filters)
        self.diagnostics_list = QtWidgets.QTreeWidget()
        self.diagnostics_list.setHeaderLabels(
            ['Level', 'Category', 'Finding'])
        self.diagnostics_list.setColumnWidth(0, 90)
        self.diagnostics_list.setColumnWidth(1, 145)
        self.diagnostics_list.setAlternatingRowColors(True)
        layout.addWidget(self.diagnostics_list, 3)
        self.diag_empty = QtWidgets.QLabel(
            "No matching findings. Try clearing the search or filters.")
        self.diag_empty.setObjectName("HintText")
        layout.addWidget(self.diag_empty)
        self.diag_empty.hide()
        self.diag_details = QtWidgets.QPlainTextEdit()
        self.diag_details.setReadOnly(True)
        self.diag_details.setPlaceholderText(
            'Select a finding to inspect details ' 'and affected nodes.')
        layout.addWidget(self.diag_details, 2)
        buttons = QtWidgets.QHBoxLayout()
        for label, callback in [
                ('Run Validation', self.run_validation),
                ('Select Affected Nodes', self.select_diagnostic),
                ('Export Report', self.export_diagnostics)]:
            button = QtWidgets.QPushButton(label)
            button.clicked.connect(callback)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.diag_search.textChanged.connect(self.render_diagnostics)
        self.diag_level.currentIndexChanged.connect(self.render_diagnostics)
        self.diagnostics_list.itemSelectionChanged.connect(
            self.show_diagnostic)

    def run_validation(self):
        self.run_scan()
        try:
            if self.status_label.text() == "Scan failed.":
                return
            self.validation_findings = validate_rig(self.records)
            self.validation_scene = cmds.file(q=True, sceneName=True)
            self.render_diagnostics()
            counts = Counter(f["level"] for f in self.validation_findings)
            self.validation_summary.setText(
                f"Structural validation: {counts['Info']} information | "
                f"{counts['Review']} review findings. "
                "Review findings are not proof of a broken rig.")
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, 'Validation incomplete', str(
                exc))

    def render_diagnostics(self, *_):
        self.diagnostics_list.clear()
        self.diag_details.clear()
        counts = Counter(f['level'] for f in self.validation_findings)
        self.diag_counts.setText(
            'Information: {}    |    Review: {}   |    Findings: {}'.format(
                counts['Info'], counts['Review'],
                len(self.validation_findings)))
        search = self.diag_search.text().lower()
        level = self.diag_level.currentText()
        category = self.diag_category.currentText()
        visible = 0
        for i, f in enumerate(self.validation_findings):
            if category != "All categories" and category != f["category"]:
                continue
            if level != 'All severities' and level != f['level']:
                continue
            if search not in str(f).lower():
                continue
            item = QtWidgets.QTreeWidgetItem([f['level'], f['category'], f[
                'message']])
            item.setData(0, QtCore.Qt.ItemDataRole.UserRole, i)
            item.setForeground(0, QtGui.QBrush(QtGui.QColor('#f0bd68' if f[
                'level'] == 'Review' else '#75b8ff')))
            self.diagnostics_list.addTopLevelItem(item)
            visible += 1
        self.diag_counts.setText(
            self.diag_counts.text() + f" | Visible: {visible}")
        self.diag_empty.setVisible(visible == 0)

    def current_diagnostic(self):
        item = self.diagnostics_list.currentItem()
        if item:
            index = item.data(0, QtCore.Qt.ItemDataRole.UserRole)
            return self.validation_findings[index]
        return None

    def show_diagnostic(self):
        f = self.current_diagnostic()
        if f:
            self.diag_details.setPlainText(
                f['message'] + '\n\n' + f['detail']
                + '\n\nAffected scanned nodes:\n'
                + '\n'.join(
                    r['node'] for r in f['nodes']))

    def select_diagnostic(self):
        f = self.current_diagnostic()
        if not f or not f['nodes']:
            return
        if self.validation_scene != cmds.file(q=True, sceneName=True):
            QtWidgets.QMessageBox.warning(self, 'Scene changed',
                                          'Run Validation again.')
            return
        paths = [self.naming_path(r) for r in f['nodes']]
        paths = [p for p in paths if p]
        if paths:
            cmds.select(paths, replace=True)

    def export_diagnostics(self):
        if not self.validation_findings:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, 'Export validation report', 'RIGFLOW_validation.txt',
            'Text files (*.txt)')
        if path:
            try:
                with open(path, 'w', encoding='utf-8') as out:
                    out.write('RIGFLOW validation snapshot\nScene: {}\n\n'
                              .format(self.validation_scene))
                    counts = Counter(f["level"] for f in
                                     self.validation_findings)
                    out.write(f"Findings: {len(self.validation_findings)}\n")
                    out.write(f"Info: {counts['Info']}\n")
                    out.write(f"Review: {counts['Review']}\n\n")
                    for f in self.validation_findings:
                        out.write('{} | {} | {}\n{}\n{}\n\n'.format(
                            f['level'], f['category'], f['message'],
                            f['detail'], '\n'.join(
                                r['node'] for r in f['nodes'])))
            except OSError as exc:
                QtWidgets.QMessageBox.warning(self, 'Export failed', str(exc))

    def _apply_style(self):
        self.setStyleSheet("""
            QDialog {
                background: #20242b;
                color: #e7eaf0;
            }
            QLabel { color: #e7eaf0; }
            QLabel#AppTitle {
                font-size: 25px;
                font-weight: 700;
                letter-spacing: 2px;
                color: #f4f6fa;
            }
            QLabel#AppSubtitle {
                color: #8e9aaa;
                font-size: 10px;
                font-weight: 600;
                letter-spacing: 1px;
            }
            QLabel#SceneLabel, QLabel#StatusLabel, QLabel#HintText {
                color: #aab4c2;
            }
            QLabel#IntroText {
                color: #c1cad6;
                padding: 6px 2px;
            }
            QLabel#PanelTitle {
                font-size: 15px;
                font-weight: 600;
            }
            QFrame#CountCard {
                background: #2a3039;
                border: 1px solid #3b4552;
                border-radius: 8px;
            }
            QLabel#CardValue {
                color: #75b8ff;
                font-size: 26px;
                font-weight: 700;
            }
            QLabel#CardTitle {
                color: #9eabba;
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 1px;
            }
            QGroupBox {
                border: 1px solid #3b4552;
                border-radius: 7px;
                margin-top: 12px;
                padding: 10px;
                font-weight: 600;
                color: #dce3ec;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
            }
            QTabWidget::pane {
                border: 1px solid #3b4552;
                border-radius: 6px;
                top: -1px;
            }
            QTabBar::tab {
                background: #292f38;
                color: #aeb8c6;
                padding: 9px 16px;
                margin-right: 3px;
                border-top-left-radius: 5px;
                border-top-right-radius: 5px;
            }
            QTabBar::tab:selected {
                background: #35465b;
                color: #ffffff;
            }
            QLineEdit, QComboBox, QTextEdit, QPlainTextEdit,
            QTableWidget, QTreeWidget {
                background: #181c22;
                color: #e7eaf0;
                border: 1px solid #3b4552;
                border-radius: 5px;
                padding: 6px;
                selection-background-color: #376a9e;
            }
            QTreeWidget, QTableWidget {
                alternate-background-color: #222831;
            }
            QHeaderView::section {
                background: #303844;
                color: #dce3ec;
                padding: 7px;
                border: none;
                border-right: 1px solid #414c59;
            }
            QPushButton {
                background: #343d49;
                color: #edf2f8;
                border: 1px solid #4a5665;
                border-radius: 5px;
                padding: 8px 12px;
            }
            QProgressBar {
                background: #181c22;
                border: 1px solid #3b4552;
                border-radius: 4px;
                text-align: center;
                color: #edf2f8;
                min-height: 19px;
            }
            QProgressBar::chunk {
                background: #397caf;
                border-radius: 3px;
            }
            QPushButton:disabled {
                background: #272d35;
                color: #778392;
                border-color: #343d49;
            }
            QPushButton:hover { background: #405064; }
            QPushButton#PrimaryButton {
                background: #276aa6;
                border: 1px solid #3988ca;
                font-weight: 600;
                padding-left: 18px;
                padding-right: 18px;
            }
            QPushButton#PrimaryButton:hover { background: #337fbd; }
        """)

    # SCAN + POPULATE vvv

    def _set_scene_label(self):
        scene = cmds.file(query=True, sceneName=True) or "Untitled scene"
        self.scene_label.setText("Scene: " + short_name(scene))

    def run_scan(self):
        self.scan_button.setEnabled(False)
        self.status_label.setText("Scanning Maya scene...")
        QtWidgets.QApplication.processEvents()

        try:
            self.records = scan_scene()
            self.record_by_node = {
                record["node"]: record
                for record in self.records
            }
            self.populate_overview()
            self.populate_tree()
            self.populate_diagnostics()
            self.refresh_naming()
            self._set_scene_label()

            self.status_label.setText(
                'Scan complete: {} components ' 'identified.'.format(len(
                    self.records))
            )
        except Exception as exc:
            self.status_label.setText("Scan failed.")
            cmds.warning("RIGFLOW scan failed: {}".format(exc))
            QtWidgets.QMessageBox.critical(
                self, "RIGFLOW Scan Error",
                "The scene scan could not be completed:\n\n{}".format(exc)
            )
        finally:
            self.scan_button.setEnabled(True)

    def populate_overview(self):
        counts = Counter(record["category"] for record in self.records)
        for category, card in self.cards.items():
            card.set_value(counts.get(category, 0))
            count = counts[category]
            share = count / max(1, len(self.records))
            bar = self.component_bars[category]
            bar.setValue(round(share * 1000))
            bar.setFormat(f"{count} components ({share:.1%})")

        by_category = defaultdict(list)
        for record in self.records:
            by_category[record["category"]].append(record)

        lines = [
            "SCENE: {}".format(cmds.file(query=True, sceneName=True)
                               or "Untitled"),
            "TOTAL IDENTIFIED COMPONENTS: {}".format(len(self.records)),
            "",
        ]

        for category in ("Skeleton", "IK Handles", "Curve Transforms",
                         "Constraints"):
            lines.append("{}: {}".format(category, counts.get(category, 0)))

        lines.extend(["", "CURVE ROLES (NAME-BASED)"])
        for role, count in sorted(
                Counter(
                    r["confidence"]
                    for r in by_category["Curve Transforms"]
                ).items()
        ):
            lines.append("  {}: {}".format(role, count))
        lines.extend(["", "COMPONENTS BY BODY REGION"])
        region_counts = Counter(record["region"] for record in self.records)
        for region, count in sorted(region_counts.items()):
            lines.append("  {}: {}".format(region, count))

        lines.extend([
            "",
            'NOTE: Curve transforms are '
            'candidates. Some may be guides or helpers,',
            'not animator-facing controllers. '
            'Review the identification column.',
        ])
        self.summary_text.setPlainText("\n".join(lines))

    def populate_tree(self):
        self.tree.clear()

        grouped = defaultdict(lambda: defaultdict(list))
        for record in self.records:
            grouped[record["category"]][record["region"]].append(record)

        category_order = ("Skeleton", "IK Handles", "Curve Transforms",
                          "Constraints")

        for category in category_order:
            region_map = grouped.get(category, {})
            if not region_map:
                continue

            category_item = QtWidgets.QTreeWidgetItem([category, "", "", ""])
            category_item.setFirstColumnSpanned(True)
            category_item.setExpanded(True)
            category_item.setData(0, QtCore.Qt.UserRole, None)
            self.tree.addTopLevelItem(category_item)

            for region in sorted(region_map.keys()):
                region_item = QtWidgets.QTreeWidgetItem(
                    [region, "", "", "{} items".format(len(region_map[
                        region]))]
                )
                region_item.setFirstColumnSpanned(True)
                region_item.setExpanded(region != "Other / Unclassified")
                category_item.addChild(region_item)

                for record in sorted(region_map[region],
                                     key=lambda item: item["name"].lower()):
                    item = QtWidgets.QTreeWidgetItem([
                        record["name"],
                        record["region"],
                        record["type"],
                        record["confidence"],
                    ])
                    item.setData(0, QtCore.Qt.UserRole, record["node"])
                    item.setToolTip(0, record["node"])
                    item.setToolTip(
                        3, record["extra"] or record["confidence"]
                    )
                    region_item.addChild(item)

        self.tree.expandToDepth(0)
        self.filter_tree()

    def populate_diagnostics(self):
        self.validation_summary.setText(
            "Structural validation: not run for this scan.")
        self.validation_scene = cmds.file(q=True, sceneName=True)
        self.validation_findings = [dict(
            level='Review' if level in ('Error', 'Review') else 'Info',
            category='Inventory', message=message,
            nodes=[], detail='Run Validation for structural ' 'inspection.')
            for level, message in collect_diagnostics(self.records)]
        self.render_diagnostics()

    # FILTERING + DETAILS

    def filter_tree(self, *_):
        search = self.search_edit.text().strip().lower()
        selected_category = self.category_filter.currentText()

        total_visible = 0
        for i in range(self.tree.topLevelItemCount()):
            category_item = self.tree.topLevelItem(i)
            category_match = (
                selected_category == "All categories"
                or selected_category == category_item.text(0)
            )
            visible_category_children = 0

            for j in range(category_item.childCount()):
                region_item = category_item.child(j)
                visible_region_children = 0

                for k in range(region_item.childCount()):
                    item = region_item.child(k)
                    node = item.data(0, QtCore.Qt.UserRole) or ""
                    haystack = " ".join([
                        item.text(0), item.text(1), item.text(2), item.text(
                            3), node
                    ]).lower()

                    visible = category_match and (
                        not search or search in haystack
                    )
                    item.setHidden(not visible)
                    if visible:
                        visible_region_children += 1

                total_visible += visible_region_children
                region_item.setText(3, f"{visible_region_children} items")
                region_visible = visible_region_children > 0
                if search and region_visible:
                    region_item.setExpanded(True)
                    category_item.setExpanded(True)
                region_item.setHidden(not region_visible)
                if region_visible:
                    visible_category_children += 1

            category_item.setHidden(visible_category_children == 0)
        self.tree_matches.setText(
            f"{total_visible} matching components" if total_visible else
            "No matching components. Clear the search or category filter.")

    def _selected_node(self):
        items = self.tree.selectedItems()
        if not items:
            return None
        return items[0].data(0, QtCore.Qt.UserRole)

    def show_selected_details(self):
        node = self._selected_node()
        if not node:
            self.details_text.clear()
            return

        record = self.record_by_node.get(node)
        if not record:
            self.details_text.setPlainText("No component data available.")
            return

        try:
            parent = cmds.listRelatives(node, parent=True, fullPath=True) or [
                ]
            children = cmds.listRelatives(
                node, children=True, fullPath=True
            ) or []
            connections = cmds.listConnections(node, source=True,
                                               destination=True) or []
        except Exception:
            parent, children, connections = [], [], []

        details = [
            "NAME: {}".format(record["name"]),
            "UUID: {}".format(record["uuid"]),
            "CATEGORY: {}".format(record["category"]),
            "BODY REGION GUESS: {}".format(record["region"]),
            "MAYA NODE TYPE: {}".format(record["type"]),
            "IDENTIFICATION: {}".format(record["confidence"]),
            "",
            "PARENT:",
            (short_name(parent[0]) if parent else
             "(no DAG parent / not applicable)"),
            "",
            "CHILDREN ({}):".format(len(children)),
        ]
        details.extend([short_name(c) for c in children[:30]] if children
                       else ["(none found)"])
        if len(children) > 30:
            details.append("... and {} more".format(len(children) - 30))

        unique_connections = sorted(set(connections))
        details.extend(["", "CONNECTED NODES ({}):".format(len(
            unique_connections))])
        details.extend(unique_connections[:40] if unique_connections else [
            "(none found)"])
        if len(unique_connections) > 40:
            details.append("... and {} more".format(len(
                unique_connections) - 40))

        if record["extra"]:
            details.extend(["", "NOTES:", record["extra"]])

        details.extend(["", "FULL PATH:", record["node"]])
        self.details_text.setPlainText("\n".join(details))

    # MAYA SELECTION ACTIONS vvv

    def select_item_in_maya(self, *_):
        node = self._selected_node()
        if not node:
            return
        if not cmds.objExists(node):
            QtWidgets.QMessageBox.warning(
                self, "Object not found",
                'This object no longer exists in the '
                'current Maya scene. Scan again.'
            )
            return

        try:
            cmds.select(node, replace=True)
            self.status_label.setText("Selected: {}".format(short_name(node)))
        except Exception as exc:
            cmds.warning("RIGFLOW could not select {}: {}".format(node, exc))

    def frame_item_in_maya(self):
        node = self._selected_node()
        if not node:
            return
        if not cmds.objExists(node):
            QtWidgets.QMessageBox.warning(
                self, "Object not found",
                'This object no longer exists in the current Maya scene. '
                'Scan again.'
            )
            return

        try:
            cmds.select(node, replace=True)
            cmds.viewFit(node)
            self.status_label.setText("Framed: {}".format(short_name(node)))
        except Exception as exc:
            cmds.warning("RIGFLOW could not frame {}: {}".format(node, exc))

    def copy_summary(self):
        if not self.records:
            QtWidgets.QMessageBox.information(
                self, "Nothing to copy", "Run a scene scan first."
            )
            return

        counts = Counter(record["category"] for record in self.records)
        lines = [
            "RIGFLOW SCENE SCAN",
            "Scene: {}".format(
                cmds.file(query=True, sceneName=True) or "Untitled"
            ),
            "Total identified components: {}".format(len(self.records)),
        ]
        for category in (
            "Skeleton", "IK Handles", "Curve Transforms", "Constraints"
        ):
            lines.append("{}: {}".format(category, counts.get(category, 0)))

        lines.append("")
        for record in self.records:
            lines.append(
                '{category} | {region} | {type} | '
                '{name} | {confidence}'.format(**record)
            )

        QtWidgets.QApplication.clipboard().setText("\n".join(lines))
        self.status_label.setText("Scan summary copied to clipboard.")


# PUBLIC LAUNCH OPTION vvv

_RIGFLOW_WINDOW = None


def show_rigflow_scanner():
    """Close any previous RIGFLOW window and show a fresh instance."""
    global _RIGFLOW_WINDOW
    for widget in QtWidgets.QApplication.topLevelWidgets():
        if (
            widget.objectName() == WINDOW_OBJECT_NAME
            and widget is not _RIGFLOW_WINDOW
        ):
            widget.close()
            widget.deleteLater()

    try:
        if _RIGFLOW_WINDOW is not None:
            _RIGFLOW_WINDOW.close()
            _RIGFLOW_WINDOW.deleteLater()
    except Exception:
        pass

    _RIGFLOW_WINDOW = RigflowScannerWindow()
    _RIGFLOW_WINDOW.show()
    _RIGFLOW_WINDOW.raise_()
    _RIGFLOW_WINDOW.activateWindow()
    return _RIGFLOW_WINDOW


# SHELF INTEGRATION vvv


def create_shelf_icon():
    """Draw the RIGFLOW icon in Maya's user preferences directory."""
    directory = os.path.join(cmds.internalVar(userPrefDir=True), "icons")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "rigflow_icon.png")
    image = QtGui.QImage(64, 64, QtGui.QImage.Format.Format_ARGB32)
    image.fill(QtGui.QColor("#20252D"))
    painter = QtGui.QPainter(image)
    try:
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        blue = QtGui.QColor("#69B4FF")
        pen = QtGui.QPen(blue, 4)
        pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        for x1, y1, x2, y2 in (
            (32, 12, 32, 30), (32, 30, 15, 49), (32, 30, 49, 49)
        ):
            painter.drawLine(x1, y1, x2, y2)
        painter.setBrush(blue)
        for x, y in ((32, 12), (32, 30), (15, 49), (49, 49)):
            painter.drawEllipse(QtCore.QPointF(x, y), 5, 5)
    finally:
        painter.end()
    if not image.save(path):
        raise RuntimeError("Could not save the RIGFLOW shelf icon.")
    return path


def install_shelf_button():
    """Create or update the RIGFLOW button on the active Maya shelf."""
    top = mel.eval("$tmp = $gShelfTopLevel")
    shelf = cmds.tabLayout(top, query=True, selectTab=True)
    if not shelf or not cmds.shelfLayout(shelf, exists=True):
        raise RuntimeError("Select a Maya shelf before installing RIGFLOW.")
    path = create_shelf_icon()
    command = (
        "import P02_RIGFLOW\n"
        "P02_RIGFLOW.show_rigflow_scanner()"
    )
    settings = dict(
        label="RIGFLOW",
        annotation="RIGFLOW - Existing Rig Management",
        image=path,
        sourceType="python",
        command=command,
    )
    children = cmds.shelfLayout(shelf, query=True, childArray=True) or []
    button = None
    for child in children:
        if cmds.objectTypeUI(child) != "shelfButton":
            continue
        if cmds.shelfButton(child, query=True, label=True) == "RIGFLOW":
            button = child
            break
    if button is None:
        button = cmds.shelfButton(parent=shelf, **settings)
    else:
        cmds.shelfButton(button, edit=True, **settings)
    print("RIGFLOW shelf button installed successfully.")
    return button


if __name__ == "__main__":
    show_rigflow_scanner()
