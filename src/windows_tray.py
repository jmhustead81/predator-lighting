"""Windows notification icon. Tk dispatches messages on the creating thread."""

from contextlib import suppress

import win32con as wc
import win32gui as gui


class TrayIcon:
    CALLBACK = wc.WM_APP + 1

    def __init__(self, path, events):
        self.events = events
        self.instance = gui.GetModuleHandle(None)
        self.window = self.icon = self.atom = None
        cls = gui.WNDCLASS()
        cls.hInstance = self.instance
        cls.lpszClassName = "PredatorLightingTray"
        cls.lpfnWndProc = {
            self.CALLBACK: self._click,
            gui.RegisterWindowMessage("TaskbarCreated"): self._add,
        }
        try:
            self.atom = gui.RegisterClass(cls)
            self.window = gui.CreateWindow(self.atom, "", 0, 0, 0, 0, 0, 0, 0, self.instance, None)
            if path.is_file():
                self.icon = gui.LoadImage(0, str(path), wc.IMAGE_ICON, 0, 0,
                                          wc.LR_LOADFROMFILE | wc.LR_DEFAULTSIZE)
            self._add()
        except gui.error as error:
            self.stop()
            raise OSError(str(error)) from error

    def _add(self, *args):
        flags = gui.NIF_ICON | gui.NIF_MESSAGE | gui.NIF_TIP
        icon = self.icon or gui.LoadIcon(0, wc.IDI_APPLICATION)
        try:
            gui.Shell_NotifyIcon(gui.NIM_ADD, (self.window, 1, flags, self.CALLBACK,
                                               icon, "Predator Lighting"))
        except gui.error:
            self.events.put("unavailable")
        else:
            self.events.put("ready")
        return 0

    def _click(self, hwnd, message, icon_id, event):
        if event == wc.WM_LBUTTONUP:
            self.events.put("show")
        elif event == wc.WM_RBUTTONUP:
            menu = gui.CreatePopupMenu()
            try:
                gui.AppendMenu(menu, wc.MF_STRING, 1, "Open Predator Lighting")
                gui.AppendMenu(menu, wc.MF_STRING, 2, "Exit and restore PredatorSense")
                x, y = gui.GetCursorPos()
                gui.SetForegroundWindow(hwnd)
                choice = gui.TrackPopupMenu(menu, wc.TPM_RETURNCMD | wc.TPM_RIGHTBUTTON,
                                            x, y, 0, hwnd, None)
                gui.PostMessage(hwnd, wc.WM_NULL, 0, 0)
                if choice in (1, 2):
                    self.events.put("show" if choice == 1 else "exit")
            finally:
                gui.DestroyMenu(menu)
        return 0

    def stop(self):
        if self.window:
            with suppress(gui.error):
                gui.Shell_NotifyIcon(gui.NIM_DELETE, (self.window, 1))
            gui.DestroyWindow(self.window)
        if self.icon:
            gui.DestroyIcon(self.icon)
        if self.atom:
            gui.UnregisterClass(self.atom, self.instance)
