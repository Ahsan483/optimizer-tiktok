from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import QUrl, QThread, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QProgressBar,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .media import (
    MediaInfo,
    MediaOptimizer,
    OptimizationError,
    OptimizationResult,
    ProcessingCancelled,
)


LOGGER = logging.getLogger(__name__)


def _format_size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _stream_summary(info: MediaInfo) -> str:
    lines = [
        f"File: {Path(info.path).name}",
        f"Size: {_format_size(info.file_size)}",
        f"Duration: {info.duration:.2f} seconds",
        f"Container atoms: {' > '.join(atom.type for atom in info.atoms)}",
        f"Fast-start: {'Yes' if info.is_faststart else 'No'}",
    ]
    if info.sample_tables:
        table_summary = ", ".join(
            f"{table['path'].rsplit('/', 1)[-1]}: {table['entries']}"
            for table in info.sample_tables
        )
        lines.append(f"Sample tables (entry counts): {table_summary}")
    for index, stream in enumerate(info.video_streams):
        fps = stream.get("avg_frame_rate", "unknown")
        try:
            from fractions import Fraction

            fps_value = float(Fraction(fps))
            fps = f"{fps_value:.3f} fps"
        except (ValueError, ZeroDivisionError, TypeError):
            pass
        color = ", ".join(
            str(stream.get(key))
            for key in ("color_primaries", "color_transfer", "color_space")
            if stream.get(key)
        ) or "unspecified"
        rotate = stream.get("tags", {}).get("rotate", "0")
        for side_data in stream.get("side_data_list", []):
            if "rotation" in side_data:
                rotate = side_data["rotation"]
                break
        lines.extend(
            [
                f"Video {index + 1}: {stream.get('codec_name', 'unknown')} "
                f"{stream.get('width', '?')}x{stream.get('height', '?')}, {fps}",
                f"  Bitrate: {stream.get('bit_rate', 'unknown')} b/s | "
                f"Pixel format: {stream.get('pix_fmt', 'unknown')}",
                f"  Color: {color} | Rotation: {rotate} deg",
            ]
        )
    for index, stream in enumerate(info.audio_streams):
        lines.append(
            f"Audio {index + 1}: {stream.get('codec_name', 'unknown')}, "
            f"{stream.get('sample_rate', '?')} Hz, "
            f"{stream.get('channels', '?')} channel(s), "
            f"{stream.get('bit_rate', 'unknown')} b/s"
        )
    return "\n".join(lines)


class OptimizationWorker(QThread):
    progress_changed = Signal(float, str, str)
    log_message = Signal(str)
    item_finished = Signal(str, object, str)
    batch_finished = Signal()

    def __init__(self, paths: list[str], output_dir: str) -> None:
        super().__init__()
        self.paths = paths
        self.output_dir = output_dir
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()

    def run(self) -> None:
        total = len(self.paths)
        try:
            optimizer = MediaOptimizer()
        except OptimizationError as error:
            self.log_message.emit(str(error))
            for path in self.paths:
                self.item_finished.emit(path, None, str(error))
            self.batch_finished.emit()
            return
        for index, path in enumerate(self.paths):
            if self.cancel_event.is_set():
                break

            def progress(percent: float, stage: str, current=path, item=index) -> None:
                overall = ((item + percent / 100) / total) * 100
                self.progress_changed.emit(overall, stage, current)

            try:
                result = optimizer.optimize(
                    path,
                    self.output_dir,
                    cancel_event=self.cancel_event,
                    progress=progress,
                    log=self.log_message.emit,
                )
                self.item_finished.emit(path, result, "")
            except ProcessingCancelled as error:
                self.log_message.emit(str(error))
                self.item_finished.emit(path, None, str(error))
                break
            except (OptimizationError, OSError) as error:
                LOGGER.exception("Optimization failed for %s", path)
                self.log_message.emit(f"Failed: {Path(path).name}: {error}")
                self.item_finished.emit(path, None, str(error))
        self.batch_finished.emit()


class PreviewDialog(QDialog):
    def __init__(self, video_path: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Preview - {Path(video_path).name}")
        self.resize(900, 600)
        layout = QVBoxLayout(self)
        self.video_widget = QVideoWidget(self)
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video_widget)
        layout.addWidget(self.video_widget)
        controls = QHBoxLayout()
        self.play_button = QPushButton("Play")
        self.play_button.clicked.connect(self._toggle_play)
        self.status = QLabel("")
        controls.addWidget(self.play_button)
        controls.addWidget(self.status, 1)
        layout.addLayout(controls)
        self.player.errorOccurred.connect(
            lambda _error, message: self.status.setText(f"Preview error: {message}")
        )
        self.player.setSource(QUrl.fromLocalFile(video_path))

    def _toggle_play(self) -> None:
        if self.player.isPlaying():
            self.player.pause()
            self.play_button.setText("Play")
        else:
            self.player.play()
            self.play_button.setText("Pause")


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("TikTok MP4 Optimizer")
        self.resize(1120, 800)
        self.setAcceptDrops(True)
        self.paths: list[str] = []
        self.worker: OptimizationWorker | None = None
        self.last_output_directory: str | None = None
        self._build_ui()
        self._apply_theme()

    def _build_ui(self) -> None:
        root = QWidget(self)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(24, 20, 24, 24)
        layout.setSpacing(14)

        title = QLabel("TikTok MP4 Optimizer")
        title.setObjectName("title")
        subtitle = QLabel(
            "Safe MP4 container optimization - video and audio are never re-encoded."
        )
        subtitle.setObjectName("subtitle")
        layout.addWidget(title)
        layout.addWidget(subtitle)

        input_row = QHBoxLayout()
        self.drop_label = QLabel("Drop MP4 files here or choose files to add")
        self.drop_label.setObjectName("dropArea")
        self.drop_label.setMinimumHeight(72)
        self.add_button = QPushButton("Add MP4 files")
        self.add_button.clicked.connect(self._select_files)
        input_row.addWidget(self.drop_label, 1)
        input_row.addWidget(self.add_button)
        layout.addLayout(input_row)

        panels = QHBoxLayout()
        self.file_list = QListWidget()
        self.file_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.file_list.currentRowChanged.connect(self._show_selected_info)
        self.file_list.setMinimumWidth(250)
        panels.addWidget(self.file_list, 1)

        details = QVBoxLayout()
        self.original_info = QTextEdit()
        self.original_info.setReadOnly(True)
        self.original_info.setPlaceholderText("Original video information")
        self.output_info = QTextEdit()
        self.output_info.setReadOnly(True)
        self.output_info.setPlaceholderText("Optimized video information and size comparison")
        details.addWidget(QLabel("Original"))
        details.addWidget(self.original_info, 1)
        details.addWidget(QLabel("Optimized result"))
        details.addWidget(self.output_info, 1)
        panels.addLayout(details, 3)
        layout.addLayout(panels, 1)

        actions = QHBoxLayout()
        self.preview_button = QPushButton("Preview selected")
        self.preview_button.clicked.connect(self._preview_selected)
        self.optimize_button = QPushButton("Start optimization")
        self.optimize_button.setObjectName("primary")
        self.optimize_button.clicked.connect(self._start_optimization)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel_optimization)
        self.open_folder_button = QPushButton("Open output folder")
        self.open_folder_button.setEnabled(False)
        self.open_folder_button.clicked.connect(self._open_output_folder)
        actions.addWidget(self.preview_button)
        actions.addWidget(self.optimize_button)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.open_folder_button)
        layout.addLayout(actions)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.status = QLabel("Ready")
        layout.addWidget(self.progress)
        layout.addWidget(self.status)
        layout.addWidget(QLabel("Processing log"))
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setMaximumHeight(120)
        layout.addWidget(self.log_output)
        self.setCentralWidget(root)
        self.statusBar().showMessage(
            "Container layout only. This cannot prevent TikTok server-side compression."
        )

    def _apply_theme(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow, QWidget { background: #10171d; color: #e6edf2; font-size: 13px; }
            QLabel#title { font-size: 27px; font-weight: 700; color: #f2f8fa; }
            QLabel#subtitle { color: #9aaeb8; font-size: 14px; }
            QLabel#dropArea { border: 2px dashed #21c99a; border-radius: 12px;
                color: #7de6c8; background: #14241f; padding: 14px; }
            QTextEdit, QListWidget { background: #172129; border: 1px solid #2b3b45;
                border-radius: 8px; padding: 8px; selection-background-color: #146c61; }
            QPushButton { background: #24333d; border: 1px solid #3a505c;
                border-radius: 7px; padding: 9px 13px; }
            QPushButton:hover { border-color: #27d6b1; color: #77f0d7; }
            QPushButton#primary { background: #087c68; border-color: #15cba4;
                color: white; font-weight: 700; }
            QPushButton:disabled { color: #70808a; background: #202a31; }
            QProgressBar { border: 1px solid #30434e; border-radius: 6px;
                background: #172129; text-align: center; min-height: 18px; }
            QProgressBar::chunk { background: #10b992; border-radius: 5px; }
            QStatusBar { color: #9aaeb8; }
            """
        )

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        self._add_paths([url.toLocalFile() for url in event.mimeData().urls()])

    def _select_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "Select MP4 videos", "", "MP4 videos (*.mp4)"
        )
        self._add_paths(files)

    def _add_paths(self, paths: list[str]) -> None:
        existing = set(self.paths)
        accepted = 0
        for path in paths:
            candidate = str(Path(path))
            if Path(candidate).suffix.lower() != ".mp4" or candidate in existing:
                continue
            self.paths.append(candidate)
            existing.add(candidate)
            self.file_list.addItem(Path(candidate).name)
            accepted += 1
        if accepted:
            self.file_list.setCurrentRow(len(self.paths) - accepted)
            self._log(f"Added {accepted} MP4 file(s).")
        elif paths:
            QMessageBox.information(self, "No MP4 files added", "Choose valid MP4 files.")

    def _show_selected_info(self, row: int) -> None:
        self.original_info.clear()
        self.output_info.clear()
        if row < 0 or row >= len(self.paths):
            return
        try:
            from .media import MediaTools

            info = MediaTools().probe(self.paths[row])
            self.original_info.setPlainText(_stream_summary(info))
        except (OptimizationError, OSError) as error:
            self.original_info.setPlainText(f"Unable to analyze input:\n{error}")

    def _preview_selected(self) -> None:
        row = self.file_list.currentRow()
        if row < 0:
            QMessageBox.information(self, "Preview", "Select a video first.")
            return
        dialog = PreviewDialog(self.paths[row], self)
        dialog.exec()

    def _start_optimization(self) -> None:
        if self.worker and self.worker.isRunning():
            return
        if not self.paths:
            QMessageBox.information(self, "No videos", "Add one or more MP4 files first.")
            return
        selected_paths = self.paths[:]
        output_dir = QFileDialog.getExistingDirectory(self, "Choose output folder")
        if not output_dir:
            return
        self.last_output_directory = output_dir
        self.progress.setValue(0)
        self.optimize_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.worker = OptimizationWorker(selected_paths, output_dir)
        self.worker.progress_changed.connect(self._on_progress)
        self.worker.log_message.connect(self._log)
        self.worker.item_finished.connect(self._on_item_finished)
        self.worker.batch_finished.connect(self._on_batch_finished)
        self.worker.start()

    def _cancel_optimization(self) -> None:
        if self.worker:
            self.worker.cancel()
            self.status.setText("Cancelling...")

    def _on_progress(self, percent: float, stage: str, path: str) -> None:
        self.progress.setValue(round(percent))
        self.status.setText(f"{stage}: {Path(path).name}")

    def _on_item_finished(self, source: str, result: object, error: str) -> None:
        if isinstance(result, OptimizationResult):
            saved = result.original_size - result.output_size
            direction = "saved" if saved >= 0 else "larger by"
            self.output_info.setPlainText(
                f"{_stream_summary(result.output_info)}\n\n"
                f"Output: {Path(result.output).name}\n"
                f"Size: {_format_size(result.output_size)} "
                f"({direction} {_format_size(abs(saved))})\n"
                f"Unchanged copy: {'Yes' if result.unchanged else 'No'}\n"
                f"Output SHA-256: {result.output_sha256}\n"
                f"Packet hashes: identical for all audio/video streams\n"
                f"Report: {result.report_path}"
            )
            self.open_folder_button.setEnabled(True)
        elif error:
            self.output_info.setPlainText(f"Processing failed for {Path(source).name}:\n{error}")

    def _on_batch_finished(self) -> None:
        self.optimize_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        if self.worker and self.worker.cancel_event.is_set():
            self.status.setText("Cancelled")
        else:
            self.progress.setValue(100)
            self.status.setText("Batch finished")

    def closeEvent(self, event) -> None:
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.status.setText("Stopping active processing before exit...")
            self.worker.wait()
        event.accept()

    def _open_output_folder(self) -> None:
        if not self.last_output_directory:
            return
        try:
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(self.last_output_directory)):
                raise OSError("The system could not open the output folder.")
        except OSError as error:
            QMessageBox.critical(self, "Could not open folder", str(error))

    def _log(self, message: str) -> None:
        LOGGER.info(message)
        self.log_output.append(message)
