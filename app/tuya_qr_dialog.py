"""PyQt6 dialog for linking a Tuya / Smart Life account via QR code."""

import threading

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout,
)

from tuya_qr import (
    TuyaCloudError, fetch_devices, load_session, mint_qr_token, poll_login,
    qr_png_bytes, save_session,
)


class TuyaQrDialog(QDialog):
    """Link Smart Life via QR (or saved session) and fetch local keys."""

    qr_ready = pyqtSignal(bytes, str)
    poll_finished = pyqtSignal(object)
    sync_finished = pyqtSignal(list)
    failed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Sync Tuya / Smart Life devices")
        self.setMinimumWidth(380)
        self.token = None
        self.polling = False
        self.poll_checks = 0
        self.fetched_devices = []

        layout = QVBoxLayout(self)
        help_text = QLabel(
            "In Smart Life: Settings → Account and Security → User Code.\n"
            "Enter your User Code to generate a QR, then scan it (+ → Scan)."
        )
        help_text.setWordWrap(True)
        layout.addWidget(help_text)

        saved = load_session()
        self.code_input = QLineEdit(saved["user_code"] if saved else "")
        self.code_input.setPlaceholderText("Smart Life User Code")
        layout.addWidget(self.code_input)

        buttons = QHBoxLayout()
        self.qr_button = QPushButton("Generate QR")
        self.qr_button.clicked.connect(self.start_qr)
        buttons.addWidget(self.qr_button)

        self.saved_button = QPushButton("Use saved session")
        self.saved_button.setVisible(saved is not None)
        self.saved_button.clicked.connect(lambda: self.sync_session(saved, save=False))
        buttons.addWidget(self.saved_button)
        layout.addLayout(buttons)

        self.qr_label = QLabel()
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setMinimumHeight(240)
        self.qr_label.hide()
        layout.addWidget(self.qr_label)

        self.status_label = QLabel(
            "Saved session found. Click 'Use saved session' or generate a new QR."
            if saved else "Enter your User Code and click 'Generate QR'."
        )
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(2000)
        self.poll_timer.timeout.connect(self._check_login)

        self.qr_ready.connect(self._on_qr_ready)
        self.poll_finished.connect(self._on_poll_finished)
        self.sync_finished.connect(self._on_sync_finished)
        self.failed.connect(self._on_failed)

    def _set_busy(self, busy):
        self.qr_button.setEnabled(not busy)
        self.saved_button.setEnabled(not busy)
        self.code_input.setEnabled(not busy)

    def start_qr(self):
        user_code = self.code_input.text().strip()
        if not user_code:
            self.status_label.setText("Please enter your Smart Life User Code.")
            return
        self.poll_timer.stop()
        self._set_busy(True)
        self.status_label.setText("Requesting QR code from Tuya…")

        def worker():
            try:
                token, url = mint_qr_token(user_code)
                png = qr_png_bytes(url)
                self.qr_ready.emit(png, token)
            except (TuyaCloudError, OSError, ValueError) as error:
                self.failed.emit(str(error))

        threading.Thread(target=worker, daemon=True).start()

    def _on_qr_ready(self, png_bytes, token):
        image = QImage.fromData(png_bytes, "PNG")
        pixmap = QPixmap.fromImage(image).scaled(
            240, 240, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation
        )
        self.qr_label.setPixmap(pixmap)
        self.qr_label.show()
        self.token = token
        self.poll_checks = 0
        self.polling = False
        self.status_label.setText("Scan the QR code in Smart Life (+ → Scan) and confirm login…")
        self.poll_timer.start()

    def _check_login(self):
        if self.polling or not self.token:
            return
        self.poll_checks += 1
        if self.poll_checks > 75:
            self.poll_timer.stop()
            self._on_failed("QR login timed out. Click 'Generate QR' to try again.")
            return
        self.polling = True
        token = self.token
        user_code = self.code_input.text().strip()

        def worker():
            self.poll_finished.emit(poll_login(token, user_code))

        threading.Thread(target=worker, daemon=True).start()

    def _on_poll_finished(self, session):
        self.polling = False
        if session is None:
            return
        self.poll_timer.stop()
        self.sync_session(session, save=True)

    def sync_session(self, session, save):
        self._set_busy(True)
        self.status_label.setText("Downloading devices and local keys from Tuya…")

        def worker():
            try:
                if save:
                    save_session(session)
                devices = fetch_devices(session)
                self.sync_finished.emit(devices)
            except Exception as error:
                self.failed.emit(f"Sync failed: {error}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_sync_finished(self, devices):
        self.fetched_devices = devices
        self.accept()

    def _on_failed(self, message):
        self.poll_timer.stop()
        self._set_busy(False)
        self.status_label.setText(message)

    def closeEvent(self, event):
        self.poll_timer.stop()
        super().closeEvent(event)
