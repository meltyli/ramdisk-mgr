#!/usr/bin/python3
"""Check restore against throwaway folders: python3 test_restore.py"""
import importlib.util
import os
import tempfile
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
spec = importlib.util.spec_from_file_location("guard", Path(__file__).with_name("ramdisk-guard.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
app = guard.QApplication([])
errors = []
guard.check_mounts = lambda: None
guard.QMessageBox.critical = lambda *args: errors.append(args[2])
guard.QMessageBox.information = lambda *args: None
guard.QInputDialog.exec = lambda box: accept

with tempfile.TemporaryDirectory() as tmp:
    ram = guard.SOURCE = Path(tmp, "ram")
    guard.ARCHIVE = Path(tmp, "archive")
    (ram / "sub/empty").mkdir(parents=True)
    (ram / "[a] 全.txt").write_text("saved")
    (ram / "sub/link").symlink_to("../[a] 全.txt")
    guard.move_ramdisk()
    saved, = guard.ARCHIVE.iterdir()
    assert not guard.source_names(ram)

    accept = False
    assert guard.restore() == 0 and guard.source_names(saved)

    accept = True
    (ram / "[a] 全.txt").write_text("newer")
    assert guard.restore() == 1 and "immutable" in errors[-1]
    assert (ram / "[a] 全.txt").read_text() == "newer" and len(guard.source_names(saved)) == 2

    (ram / "[a] 全.txt").unlink()
    (ram / "other").write_text("kept")
    assert guard.restore() == 0, errors
    assert (ram / "sub/link").read_text() == "saved" and (ram / "sub/empty").is_dir()
    assert (ram / "other").exists() and not saved.exists()

    assert guard.restore() == 1 and "No saved files" in errors[-1]
print("ok")
