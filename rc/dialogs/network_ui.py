"""Pantallas de red: adaptadores de una máquina y gestor de redes."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)

from rc.core.manager import VMManager
from rc.core.network import describe, host_bridges, host_interfaces, port_in_use
from rc.core.vm import MAC_RE, NET_ADAPTERS, NET_MODES, NETWORK_MODELS, VM
from rc.ui.widgets import combo

HINTS = {
    "nat": "La máquina sale a internet a través del anfitrión. Para entrar a ella, "
           "reenvía puertos (por ejemplo SSH: anfitrión 2222 → invitado 22).",
    "bridge": "La máquina aparece como un equipo más de tu red. Necesita un puente en el anfitrión "
              "y permiso en /etc/qemu/bridge.conf.",
    "internal": "Las máquinas con el mismo nombre de red interna se ven entre sí, sin acceso al anfitrión "
                "ni a internet.",
    "isolated": "La tarjeta existe, pero no llega a ninguna parte.",
}
ROW_HEADERS = ["Protocolo", "IP del anfitrión", "Puerto del anfitrión", "IP del invitado", "Puerto del invitado"]


class AdapterPage(QWidget):
    def __init__(self, index: int, adapter: dict, internal_names: list[str], vm: VM) -> None:
        super().__init__()
        self.index, self.vm = index, vm
        self.enabled = QCheckBox("Habilitar adaptador de red")
        self.enabled.setChecked(adapter["enabled"])
        self.mode = combo(NET_MODES, adapter["mode"])
        self.model = combo(NETWORK_MODELS, adapter["model"])
        self.bridge = QComboBox()
        self.bridge.setEditable(True)
        self.bridge.addItems(host_bridges())
        self.bridge.setCurrentText(adapter["bridge"])
        self.internal = QComboBox()
        self.internal.setEditable(True)
        self.internal.addItems(sorted({*internal_names, "intnet"}))
        self.internal.setCurrentText(adapter["internal"])
        self.mac = QLineEdit(adapter["mac"] or vm.mac_of(index))
        regenerate = QPushButton("Regenerar")
        regenerate.clicked.connect(self._regenerate)
        mac_row = QHBoxLayout()
        mac_row.addWidget(self.mac)
        mac_row.addWidget(regenerate)
        self.hint = QLabel()
        self.hint.setWordWrap(True)

        self.table = QTableWidget(0, len(ROW_HEADERS))
        self.table.setHorizontalHeaderLabels(ROW_HEADERS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for rule in adapter["forwards"]:
            self._add_row(rule)
        self.empty = QLabel("Sin reglas — añade una para SSH o VNC")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setEnabled(False)
        add = QPushButton("Añadir regla")
        add.clicked.connect(lambda: self._add_row())
        self.remove_button = QPushButton("Quitar regla")
        self.remove_button.clicked.connect(self._remove_row)
        buttons = QHBoxLayout()
        buttons.addWidget(add)
        buttons.addWidget(self.remove_button)
        buttons.addStretch(1)
        self.forward_box = QWidget()
        forward_layout = QVBoxLayout(self.forward_box)
        forward_layout.setContentsMargins(0, 0, 0, 0)
        forward_layout.addWidget(QLabel("Reenvío de puertos"))
        forward_layout.addWidget(self.table)
        forward_layout.addWidget(self.empty, 1)
        forward_layout.addLayout(buttons)

        self.form = QFormLayout()
        self.form.addRow(self.enabled)
        self.form.addRow("Conectado a:", self.mode)
        self.form.addRow("Puente:", self.bridge)
        self.form.addRow("Nombre de la red interna:", self.internal)
        self.form.addRow("Tipo de adaptador:", self.model)
        self.form.addRow("Dirección MAC:", mac_row)
        self.form.addRow(self.hint)
        layout = QVBoxLayout(self)
        layout.addLayout(self.form)
        layout.addWidget(self.forward_box, 1)

        self.mode.currentIndexChanged.connect(self._sync)
        self.enabled.toggled.connect(self._sync)
        self._sync_rows()
        self._sync()

    def _regenerate(self) -> None:
        import secrets
        self.mac.setText("52:54:00:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(3)))

    def _add_row(self, rule: dict | None = None) -> None:
        rule = rule or {"proto": "tcp", "host_ip": "", "host_port": 2222, "guest_ip": "", "guest_port": 22}
        row = self.table.rowCount()
        self.table.insertRow(row)
        proto = QComboBox()
        proto.addItems(["tcp", "udp"])
        proto.setCurrentText(rule["proto"])
        self.table.setCellWidget(row, 0, proto)
        self.table.setItem(row, 1, QTableWidgetItem(rule["host_ip"]))
        self.table.setCellWidget(row, 2, self._port(rule["host_port"]))
        self.table.setItem(row, 3, QTableWidgetItem(rule["guest_ip"]))
        self.table.setCellWidget(row, 4, self._port(rule["guest_port"]))
        self._sync_rows()

    @staticmethod
    def _port(value: int) -> QSpinBox:
        box = QSpinBox()
        box.setRange(1, 65535)
        box.setValue(int(value))
        return box

    def _remove_row(self) -> None:
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)
            self._sync_rows()

    def _sync_rows(self) -> None:
        has_rules = self.table.rowCount() > 0
        self.table.setVisible(has_rules)
        self.empty.setVisible(not has_rules)
        self.remove_button.setEnabled(has_rules)

    def _sync(self) -> None:
        mode = self.mode.currentData()
        for widget in (self.mode, self.model, self.bridge, self.internal, self.mac, self.forward_box):
            widget.setEnabled(self.enabled.isChecked())
        self.form.setRowVisible(self.bridge, mode == "bridge")
        self.form.setRowVisible(self.internal, mode == "internal")
        self.forward_box.setVisible(mode == "nat")
        self.hint.setText(HINTS[mode])

    def adapter(self) -> dict:
        forwards = []
        for row in range(self.table.rowCount()):
            forwards.append({
                "proto": self.table.cellWidget(row, 0).currentText(),
                "host_ip": (self.table.item(row, 1).text() if self.table.item(row, 1) else "").strip(),
                "host_port": self.table.cellWidget(row, 2).value(),
                "guest_ip": (self.table.item(row, 3).text() if self.table.item(row, 3) else "").strip(),
                "guest_port": self.table.cellWidget(row, 4).value(),
            })
        mac = self.mac.text().strip().lower()
        return {"enabled": self.enabled.isChecked(), "model": self.model.currentData(),
                "mode": self.mode.currentData(), "bridge": self.bridge.currentText().strip() or "br0",
                "internal": self.internal.currentText().strip() or "intnet",
                "mac": "" if mac == self.vm.mac_of(self.index) else mac, "forwards": forwards}

    def error(self) -> str:
        data = self.adapter()
        mac = data["mac"] or self.vm.mac_of(self.index)
        if not MAC_RE.match(mac):
            return f"Adaptador {self.index + 1}: la dirección MAC no es válida (formato 52:54:00:12:34:56)."
        seen = set()
        for rule in data["forwards"]:
            key = (rule["proto"], rule["host_ip"], rule["host_port"])
            if key in seen:
                return f"Adaptador {self.index + 1}: el puerto {rule['host_port']}/{rule['proto']} del anfitrión está repetido."
            seen.add(key)
        if data["enabled"] and data["mode"] == "nat":
            for rule in data["forwards"]:
                if port_in_use(rule["proto"], rule["host_ip"], rule["host_port"]):
                    return (f"Adaptador {self.index + 1}: el puerto {rule['host_port']}/{rule['proto']} "
                            "del anfitrión ya está en uso por otro programa.")
        return ""


class NetworkTab(QTabWidget):
    def __init__(self, vm: VM, manager: VMManager) -> None:
        super().__init__()
        used = [a["internal"] for other in manager.vms.values() for a in other.adapters
                if a["enabled"] and a["mode"] == "internal"]
        self.pages = [AdapterPage(i, a, used, vm) for i, a in enumerate(vm.adapters)]
        for i, page in enumerate(self.pages):
            self.addTab(page, "")
            self._label(i)
            page.enabled.toggled.connect(lambda _on, n=i: self._label(n))

    def _label(self, index: int) -> None:
        active = self.pages[index].enabled.isChecked()
        self.setTabText(index, f"Adaptador {index + 1}" + (" •" if active else ""))
        self.setTabToolTip(index, "Adaptador activo" if active else "Adaptador deshabilitado")

    def adapters(self) -> list[dict]:
        return [page.adapter() for page in self.pages]

    def error(self) -> str:
        return next((e for e in (p.error() for p in self.pages) if e), "")


class NetworkManagerDialog(QDialog):
    def __init__(self, manager: VMManager, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Gestor de redes")
        self.resize(680, 380)
        tabs = QTabWidget()
        tabs.addTab(self._table(["Interfaz", "Tipo", "Estado", "MAC", "Direcciones"],
                                [[i["name"], i["kind"], i["state"], i["mac"], ", ".join(i["addresses"])]
                                 for i in host_interfaces()]), "Interfaces del anfitrión")
        rows = [[vm.name, str(n + 1), NET_MODES[a["mode"]], describe(a), a["mac"] or vm.mac_of(n)]
                for vm in sorted(manager.vms.values(), key=lambda v: v.name.lower())
                for n, a in enumerate(vm.adapters) if a["enabled"]]
        tabs.addTab(self._table(["Máquina", "Adaptador", "Modo", "Detalle", "MAC"], rows), "Redes de las máquinas")
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        layout.addWidget(buttons)

    @staticmethod
    def _table(headers: list[str], rows: list[list[str]]) -> QTableWidget:
        table = QTableWidget(len(rows), len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for r, row in enumerate(rows):
            for c, text in enumerate(row):
                table.setItem(r, c, QTableWidgetItem(text))
        return table
