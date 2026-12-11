# Silent PC 3.0

The Windows desktop interface now uses Flet 0.28.3 (Flutter / Material 3). The original audio, control, configuration, updater and tray code is isolated in `engine.py`. Android remains in `Silent.zip` and retains its current protocol. The old Tkinter source remains in the archive only for rollback to build 134; it is no longer the Windows build entry point.

Windows build: `python -m pip install -r desktop/requirements.txt`, `python desktop/main.py --self-test`, then `flet pack` as in the Actions workflow. The release is gated on both builds and a packaged self-test. Real audio, tray and device testing is still required.
