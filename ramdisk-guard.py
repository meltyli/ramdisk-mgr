#!/usr/bin/python3
"""Warn before Plasma ends the session and on direct logind shutdowns."""
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import QEventLoop, QObject, QProcess, Qt, QTimer, pyqtSlot
from PyQt6.QtDBus import QDBusConnection, QDBusMessage
from PyQt6.QtGui import QSessionManager
from PyQt6.QtWidgets import QApplication, QCheckBox, QInputDialog, QMessageBox, QProgressDialog

LOGIN = "org.freedesktop.login1"
MANAGER = LOGIN + ".Manager"
PATH = "/org/freedesktop/login1"
SERVICE = "local.melty.RamdiskGuard"
SOURCE = Path("/mnt/ramdisk")
ARCHIVE = Path("/mnt/tempsteam/ramdisk")


def run_rclone(progress, label, args, data=b""):
    progress.setLabelText(label)
    process = QProcess()
    loop = QEventLoop()
    process.finished.connect(loop.quit)
    progress.canceled.connect(process.kill)
    process.start("/usr/bin/rclone", args)
    if not process.waitForStarted():
        raise OSError(process.errorString())
    if data:
        process.write(data)
    process.closeWriteChannel()
    if process.state() != QProcess.ProcessState.NotRunning:
        loop.exec()
    if progress.wasCanceled():
        raise OSError("Transfer canceled.")
    if process.exitStatus() != QProcess.ExitStatus.NormalExit or process.exitCode():
        detail = bytes(process.readAllStandardError()).decode(errors="replace")
        raise OSError(f"rclone {args[0]} failed:\n{detail[-1000:]}")
    return bytes(process.readAllStandardOutput())


def transfer(progress, source, target):
    common = [str(source), str(target), "--links", "--one-file-system",
              "--config", "/dev/null", "--retries", "1"]
    run_rclone(progress, "Copying files…",
               ["copy", *common, "--metadata", "--create-empty-src-dirs",
                "--checksum", "--immutable"])
    matched = run_rclone(progress, "Verifying file contents…",
                         ["check", *common, "--one-way", "--download", "--match", "-"])
    # --files-from-raw is line based; never move an unverified or misparsed path.
    pending = set(matched.split(b"\n"))
    pending.discard(b"")
    if pending != source_names(source):
        raise OSError("Files changed or could not be verified. No source files moved.")
    if matched:
        # Move only verified names. Refuse to overwrite a checked copy if its source changed.
        run_rclone(progress, "Moving verified files…",
                   ["move", *common, "--checksum", "--immutable", "--disable", "Move,DirMove",
                    "--files-from-raw", "-"], matched)
    if source_names(source):
        raise OSError(f"Files remain in {source}. Close programs writing there and retry.")


def source_names(source):
    def fail(error):
        raise error

    names = set()
    for root, dirs, files in source.walk(on_error=fail):
        if any((root / d).is_mount() for d in dirs):
            raise OSError(f"Nested mount under {root}. Unmount it before moving files.")
        for name in files:
            path = root / name
            if "\n" in name or "\r" in name or name.endswith(".rclonelink"):
                raise OSError(f"Rename this file before moving: {path!r}")
            relative = os.fsencode(path.relative_to(source))
            names.add(relative + b".rclonelink" if path.is_symlink() else relative)
    return names


def check_mounts():
    if not SOURCE.is_mount() or not ARCHIVE.parent.is_mount() or ARCHIVE.is_symlink():
        raise OSError("Check that /mnt/ramdisk and /mnt/tempsteam are mounted and accessible.")


def move_ramdisk():
    check_mounts()
    ARCHIVE.mkdir(mode=0o700, exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=ARCHIVE))
    run_transfer(SOURCE, target, "Save RAM disk before logout", "Cancel logout")


def run_transfer(source, target, title, cancel):
    progress = QProgressDialog("Preparing transfer…", cancel, 0, 0)
    progress.setWindowTitle(title)
    progress.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    progress.setMinimumDuration(0)
    progress.show()
    try:
        transfer(progress, source, target)
    except OSError as error:
        raise OSError(f"{error}\n\nCheck both folders:\n{source}\n{target}") from error
    finally:
        progress.close()


def saved_versions():
    versions = {}
    folders = ARCHIVE.iterdir() if ARCHIVE.is_dir() else []
    for folder in sorted(folders, reverse=True):
        if folder.is_symlink() or not folder.is_dir():
            continue
        sizes = [(root / name).lstat().st_size
                 for root, _, files in folder.walk() for name in files]
        if not sizes:
            continue
        try:
            when = datetime.strptime(folder.name[:15], "%Y%m%d-%H%M%S").strftime("%a %d %b %Y, %H:%M:%S")
        except ValueError:
            when = folder.name
        size = sum(sizes)
        versions[f"{when} — {len(sizes)} files, {size / 2**20:.1f} MiB"] = folder, size
    return versions


def restore():
    title = "Restore RAM disk files"
    try:
        check_mounts()
        versions = saved_versions()
        if not versions:
            QMessageBox.information(None, title, f"No saved files in {ARCHIVE}.")
            return 0
        box = QInputDialog()
        box.setWindowTitle(title)
        box.setLabelText("Move a saved version back to /mnt/ramdisk.\n"
                         "Existing files are never overwritten.")
        box.setComboBoxItems(list(versions))
        box.setOkButtonText("Move Back")
        if not box.exec():
            return 0
        folder, size = versions[box.textValue()]
        if size > shutil.disk_usage(SOURCE).free:
            raise OSError("Not enough free space on the RAM disk for this version.")
        run_transfer(folder, SOURCE, title, "Cancel")
        for root, _, _ in folder.walk(top_down=False):
            root.rmdir()
    except OSError as error:
        QMessageBox.critical(None, "Restore failed", str(error))
        return 1
    QMessageBox.information(None, title, "Files moved back to /mnt/ramdisk.")
    return 0


def confirm(preview=False):
    box = QMessageBox()
    box.setWindowTitle("Log out of Plasma?" if not preview else "Logout preview — no files will move")
    box.setIcon(QMessageBox.Icon.Warning)
    box.setText("Log out and continue with the requested action?")
    box.setInformativeText(
        "Restarting or shutting down erases /mnt/ramdisk. Cancel to stay signed in.\n\n"
        "If selected, files move to a new dated folder after verification. "
        "A failed transfer cancels logout."
    )
    save = QCheckBox("Move RAM disk files to /mnt/tempsteam/ramdisk")
    box.setCheckBox(save)
    stay = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    proceed = box.addButton("Log Out", QMessageBox.ButtonRole.DestructiveRole)
    box.setDefaultButton(stay)
    box.setEscapeButton(stay)
    box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    box.exec()
    if box.clickedButton() != proceed:
        return False
    if save.isChecked() and not preview:
        try:
            move_ramdisk()
        except OSError as error:
            QMessageBox.critical(None, "Logout canceled", str(error))
            return False
    return True


def commit(session):
    if session.allowsInteraction():
        if not confirm():
            # Qt sends the cancellation when this callback returns. Do not release first.
            session.cancel()
    else:
        session.cancel()


class ShutdownWarning(QObject):
    """A direct logind request is already committed; only a brief delay is available."""

    def __init__(self):
        super().__init__()
        self.bus = QDBusConnection.systemBus()
        self.delay = None
        self.warning = None
        if not self.bus.connect(LOGIN, PATH, MANAGER, "PrepareForShutdown", self.prepare):
            raise RuntimeError(self.bus.lastError().message())
        self.arm()

    def arm(self):
        msg = QDBusMessage.createMethodCall(LOGIN, PATH, MANAGER, "Inhibit")
        msg.setArguments(["shutdown", "RAM disk guard", "Warn before RAM disk loss", "delay"])
        reply = self.bus.call(msg)
        if reply.errorMessage() or not reply.arguments():
            print("Shutdown delay unavailable:", reply.errorMessage(), file=sys.stderr)
            return
        self.delay = reply.arguments()[0]

    @pyqtSlot(bool)
    def prepare(self, starting):
        if not starting:
            if self.warning:
                self.warning.close()
            if not self.delay:
                self.arm()
            return
        if self.warning and self.warning.isVisible():
            return
        self.warning = QMessageBox(
            QMessageBox.Icon.Critical, "Shutdown in progress",
            "The system is shutting down or restarting outside Plasma.\n"
            "Files on /mnt/ramdisk will be lost. This warning cannot cancel shutdown.",
        )
        self.warning.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self.warning.finished.connect(self.release)
        self.warning.show()
        QTimer.singleShot(4500, self.warning.close)

    def release(self):
        self.delay = None


def main():
    # Plasma's cancelable session protocol is XSMP, available through XWayland.
    os.environ["QT_QPA_PLATFORM"] = "xcb"
    app = QApplication(["ramdisk-guard"])
    app.setQuitOnLastWindowClosed(False)
    if sys.argv[1:] == ["--preview"]:
        print("Preview only:", "log out" if confirm(preview=True) else "cancel")
        return 0
    if sys.argv[1:] == ["--restore"]:
        return restore()
    if sys.argv[1:] not in ([], ["--check"]):
        sys.exit("Usage: ramdisk-guard.py [--preview | --check | --restore]")
    if not os.environ.get("SESSION_MANAGER") or not app.sessionId():
        sys.exit("Plasma session manager unavailable. Check SESSION_MANAGER and XWayland.")
    app.commitDataRequest.connect(commit, Qt.ConnectionType.DirectConnection)
    app.saveStateRequest.connect(
        lambda session: session.setRestartHint(QSessionManager.RestartHint.RestartNever)
    )
    bus = QDBusConnection.sessionBus()
    if not bus.registerService(SERVICE):
        if bus.interface().isServiceRegistered(SERVICE).value():
            print("RAM disk guard already running.")
            return 0
        sys.exit(bus.lastError().message())
    listener = ShutdownWarning()
    if sys.argv[1:] == ["--check"]:
        if not listener.delay or not listener.delay.isValid():
            sys.exit("No shutdown delay available.")
        print("Plasma session connected; logind delay acquired. Check only, exiting.")
        QTimer.singleShot(100, app.quit)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
