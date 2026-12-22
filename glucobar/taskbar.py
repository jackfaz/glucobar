"""Modalità "barra": il valore appoggiato sulla barra delle applicazioni di Windows.

Una finestrella senza bordi, con sfondo trasparente, sta sopra la barra a sinistra
delle icone vicino all'orologio ed è tenuta sempre in primo piano.

Perché non "dentro" la barra: su Windows 11 25H2 una finestra agganciata alla barra
(SetParent, come fa TrafficMonitor) viene disegnata SOTTO lo sfondo semitrasparente
della barra e non si vede.

Si nasconde quando un programma è a schermo intero sullo stesso monitor.
"""

import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
import traceback

from .config import log, save_config
from .i18n import t
from .menus import Item, menu_open, popup, radio_items
from .sources import TREND_ARROWS
from .theme import palette, taskbar_light
from . import stats
from .ui_common import (FONT, age_minutes, beside_value, bind_right_click, delta_beside,
                        fmt_delta, fmt_value, is_stale)

IS_WIN = sys.platform == "win32"

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowExW.restype = wintypes.HWND
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND,
                                     wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.GetParent.restype = wintypes.HWND
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_uint]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]

    MONITOR_DEFAULTTONEAREST = 2
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_TOPMOST = 0x00000008
    GW_HWNDPREV = 3
    user32.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
    user32.GetWindow.restype = wintypes.HWND
    HWND_TOPMOST = wintypes.HWND(-1)

    # Avviso di Windows quando cambia la finestra in primo piano (clic sulla barra,
    # finestra chiusa...): è proprio quando la barra si ridisegna sopra il valore
    WINEVENTPROC = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                      wintypes.LONG, wintypes.LONG, wintypes.DWORD,
                                      wintypes.DWORD)
    user32.SetWinEventHook.restype = wintypes.HANDLE
    user32.SetWinEventHook.argtypes = [wintypes.UINT, wintypes.UINT, wintypes.HMODULE,
                                       WINEVENTPROC, wintypes.DWORD, wintypes.DWORD,
                                       wintypes.UINT]
    user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                   wintypes.UINT, wintypes.UINT]
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM,
                                          wintypes.LPARAM]
    kernel32 = ctypes.windll.kernel32
    EVENT_SYSTEM_FOREGROUND = 0x0003
    EVENT_OBJECT_REORDER = 0x8004   # cambia l'ordine delle finestre (la barra passa sopra)
    WINEVENT_OUTOFCONTEXT = 0x0000
    WM_QUIT = 0x0012
    SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x1, 0x2, 0x10

# Finestre del desktop: se sono in primo piano non è "schermo intero"
DESKTOP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
# Menu Start, ricerca, centro notifiche e impostazioni rapide di Windows 10 e 11: coprono
# tutto il monitor ma non sono "app a schermo intero" (nascondevano il valore per un attimo)
SHELL_POPUPS = {"Windows.UI.Core.CoreWindow", "XamlExplorerHostIslandWindow", "XamlWindow",
                "Shell_InputSwitchTopLevelWindow", "ForegroundStaging"}


def enable_dpi_awareness():
    """Coordinate in pixel reali, così combaciano con quelle della barra.
    Va chiamata prima di creare qualsiasi finestra."""
    if not IS_WIN:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def window_rect(hwnd):
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def monitor_rect(hwnd):
    """Rettangolo del monitor su cui si trova la finestra."""
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST),
                           ctypes.byref(info))
    r = info.rcMonitor
    return r.left, r.top, r.right, r.bottom


def all_taskbars():
    """Barra del monitor principale seguita da quelle degli altri monitor
    (da sinistra a destra). Le altre esistono solo se in Windows è attivo
    "Mostra la barra delle applicazioni su tutti gli schermi"."""
    bars = []
    main = user32.FindWindowW("Shell_TrayWnd", None)
    if main:
        bars.append(main)
    others, h = [], None
    while True:
        h = user32.FindWindowExW(None, h, "Shell_SecondaryTrayWnd", None)
        if not h:
            break
        others.append(h)
    others.sort(key=lambda w: window_rect(w)[0])
    return bars + others


QUNS_BUSY, QUNS_D3D, QUNS_PRESENTATION = 2, 3, 4


def notification_state():
    """Lo stato con cui Windows decide se mostrare le sue notifiche
    (SHQueryUserNotificationState): 2 = app a schermo intero, 3 = gioco Direct3D a schermo
    intero, 4 = presentazione; 0 se non si sa."""
    state = ctypes.c_int(0)
    try:
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
            return state.value
    except (AttributeError, OSError):
        pass
    return 0


def fullscreen_app(screen=None, ignore=()):
    """Classe della finestra a schermo intero (gioco, video, presentazione) sul monitor
    `screen` (None: su qualsiasi monitor), o None. Conta la finestra in primo piano che
    copre tutto il suo monitor (con un pixel di tolleranza, per le finestre "senza bordi"
    dei giochi), e anche quello che dice Windows: un gioco a schermo intero esclusivo può
    avere una finestra più piccola del monitor, perché cambia la risoluzione."""
    if not IS_WIN:
        return None
    fg = user32.GetForegroundWindow()
    if not fg or fg in ignore:
        return None
    name = class_name(fg)
    if name in DESKTOP_CLASSES or name in SHELL_POPUPS or name.startswith("Tk"):
        # il desktop, i pannelli di Windows, o GlucoBar stesso
        return None
    monitor = monitor_rect(fg)
    same = screen is None or tuple(monitor) == tuple(screen)
    left, top, right, bottom = window_rect(fg)
    ml, mt, mr, mb = monitor
    if same and left <= ml + 1 and top <= mt + 1 and right >= mr - 1 and bottom >= mb - 1:
        return name or "?"
    state = notification_state()
    if state in (QUNS_D3D, QUNS_PRESENTATION) or (state == QUNS_BUSY and same):
        return name or "?"
    return None


def class_name(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def taskbar_colors():
    """Colori di sfondo/testo simili a quelli della barra (tema chiaro o scuro)."""
    return ("#eeeeee", "#5f6368") if taskbar_light() else ("#1f1f1f", "#a0a0a0")


def taskbar_edge(bar, screen):
    """Su quale bordo dello schermo sta la barra: bottom, top, left o right."""
    left, top, right, bottom = bar
    ml, mt, mr, mb = screen
    if right - left < bottom - top:
        return "left" if left - ml <= mr - right else "right"
    return "top" if top - mt < mb - bottom else "bottom"


def on_screen(bar, screen):
    """Spessore in pixel della parte di barra dentro lo schermo (0 se è tutta fuori)."""
    left, top, right, bottom = bar
    ml, mt, mr, mb = screen
    return max(0, min(min(right, mr) - max(left, ml), min(bottom, mb) - max(top, mt)))


if IS_WIN:
    class APPBARDATA(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND),
                    ("uCallbackMessage", wintypes.UINT), ("uEdge", wintypes.UINT),
                    ("rc", wintypes.RECT), ("lParam", wintypes.LPARAM)]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

# finestre in primo piano che vogliono dire "la barra è in uso" (lei stessa, Start, ricerca)
TASKBAR_IN_USE = DESKTOP_CLASSES | {"Windows.UI.Core.CoreWindow", "NotifyIconOverflowWindow",
                                    "TopLevelWindowForOverflowXamlIsland", "Xaml_WindowedPopupClass"}


def autohide_shown(tb, bar):
    """Con "Nascondi automaticamente la barra" attivo: la barra è davvero in vista? Sì se
    il mouse ci è sopra o se la si sta usando (clic, Start, area di notifica)."""
    data = APPBARDATA(cbSize=ctypes.sizeof(APPBARDATA), hWnd=tb)
    if not ctypes.windll.shell32.SHAppBarMessage(4, ctypes.byref(data)) & 1:   # ABM_GETSTATE
        return True
    point = POINT()
    user32.GetCursorPos(ctypes.byref(point))
    left, top, right, bottom = bar
    if left - 2 <= point.x <= right + 2 and top - 2 <= point.y <= bottom + 2:
        return True
    fg = user32.GetForegroundWindow()
    return bool(fg) and class_name(fg) in TASKBAR_IN_USE


def windows_above(hwnd, limit=400):
    """Classi delle finestre sopra `hwnd` nell'ordine di Windows (dalla più vicina)."""
    above, h = [], hwnd
    for _ in range(limit):
        h = user32.GetWindow(h, GW_HWNDPREV)
        if not h:
            break
        above.append(h)
    return above


SIZES = ((0.85, "size_small"), (1.0, "size_normal"), (1.12, "size_large"), (1.25, "size_xlarge"))
MAX_SCALE = 1.25


class TaskbarView:
    def __init__(self, ctl):
        self.ctl = ctl
        self.cfg = ctl.cfg
        self.alive = True
        self.hidden = False
        self._fixes = 0   # volte di fila che si è rimesso a posto il valore spostato da Windows
        self.last_geometry = None
        self.screen = None   # rettangolo del monitor della barra usata
        self.edge = "bottom"  # bordo dello schermo su cui sta la barra
        self._last_bars = None
        self._last_state = None   # per annotare nel log solo i cambiamenti
        self._checks = 0

        bg, dim = taskbar_colors()
        self.bg = self.cfg["taskbar_bg"] or bg
        self.dim = self.cfg.get("taskbar_text") or dim
        self.c = palette(self.cfg, light=taskbar_light())   # colori leggibili sulla barra

        self.root = tk.Toplevel(ctl.root)
        self.root.title("GlucoBar")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=self.bg)
        if self.cfg["taskbar_transparent"]:
            try:
                self.root.attributes("-transparentcolor", self.bg)
            except tk.TclError:
                pass  # solo Windows

        self.box = tk.Frame(self.root, bg=self.bg)
        self.box.place(relx=0.5, rely=0.5, anchor="center")
        self.value_lbl = tk.Label(self.box, text="…", bg=self.bg, fg=self.dim)
        self.value_lbl.grid(row=0, column=0, sticky="e")
        self.arrow_lbl = tk.Label(self.box, text="", bg=self.bg, fg=self.dim)
        self.arrow_lbl.grid(row=0, column=1, sticky="w")
        self.info_lbl = tk.Label(self.box, text="", bg=self.bg, fg=self.dim)
        self.info_lbl.grid(row=1, column=0, columnspan=2)
        for lbl in (self.value_lbl, self.arrow_lbl, self.info_lbl):
            lbl.configure(padx=0, pady=0, bd=0)
        self.extra = []   # le altre persone mostrate insieme: (valore, freccia, minuti)
        self._fonts = None

        # Con lo sfondo trasparente Windows fa passare i clic alla barra sotto, tranne che
        # sulle cifre: il clic destro apriva il menu della barra. Sopra il valore c'è
        # allora una finestra quasi invisibile (opaca all'1%) che i clic li riceve.
        self.hit = None
        if IS_WIN and self.cfg["taskbar_transparent"]:
            self.hit = tk.Toplevel(ctl.root)
            self.hit.overrideredirect(True)
            self.hit.attributes("-topmost", True)
            self.hit.attributes("-alpha", 0.01)
            self.hit.configure(bg=self.bg)
        from .peek import HoverWatch   # qui: peek.py usa questo modulo
        self.hover = HoverWatch(self)  # un secondo col mouse sopra: il grafico
        for w in (self.root, self.box, self.value_lbl, self.arrow_lbl, self.info_lbl,
                  *([self.hit] if self.hit else [])):
            bind_right_click(w, lambda e: self.show_menu(e.x_root, e.y_root))
            w.bind("<Double-Button-1>", lambda e: ctl.refresh())
            w.bind("<Enter>", self.hover.enter, add="+")

        self.root.update_idletasks()
        if IS_WIN:
            # Niente pulsante nella barra e niente Alt+Tab per queste finestre
            for win in (self.root, *([self.hit] if self.hit else [])):
                win.update_idletasks()
                hwnd = user32.GetParent(win.winfo_id())
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                      user32.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_TOOLWINDOW)
        self._hwnd = self.own_hwnd() if IS_WIN else None
        self._hit_hwnd = user32.GetParent(self.hit.winfo_id()) if self.hit else None
        if self.hit:
            log(f"finestra per i clic: {self._hit_hwnd}, valore: {self._hwnd}")
        self._bars = set()           # finestre della barra (le aggiorna taskbar_geometry)
        self._events = 0
        self._watch_thread_id = None
        self.reposition()
        self._keep_on_taskbar()
        if IS_WIN:
            threading.Thread(target=self._watch_zorder, daemon=True).start()

    def destroy(self):
        self.alive = False
        if self._watch_thread_id:
            user32.PostThreadMessageW(self._watch_thread_id, WM_QUIT, 0, 0)
        self.hover.destroy()
        if self.hit:
            self.hit.destroy()
        self.root.destroy()

    def raise_now(self):
        """Di nuovo sopra la barra, subito (senza attivare la finestra). Solo Win32:
        si può chiamare da qualsiasi thread."""
        if self.alive and not self.hidden and not menu_open():
            user32.SetWindowPos(self._hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            if self._hit_hwnd:
                # la finestra dei clic: sopra il valore e esattamente dov'è lui (la
                # posizione data a Tk non bastava: restava in alto a sinistra)
                left, top, right, bottom = window_rect(self._hwnd)
                user32.SetWindowPos(self._hit_hwnd, HWND_TOPMOST, left, top, right - left,
                                    bottom - top, SWP_NOACTIVATE)

    def bar_above(self):
        """La barra delle applicazioni è sopra il valore? Solo Win32."""
        h = self._hwnd
        for _ in range(64):   # le finestre "sempre in primo piano" sopra di noi sono poche
            h = user32.GetWindow(h, GW_HWNDPREV)
            if not h:
                return False
            if h in self._bars:
                return True
        return False

    def _watch_zorder(self):
        """Thread tutto suo: Windows avvisa quando cambia la finestra in primo piano o
        l'ordine delle finestre (clic sulla barra, app aperta o chiusa) e il valore torna
        sopra subito, senza aspettare il ciclo di Tkinter (0.8.2 lo faceva lì dentro e
        GlucoBar si chiudeva). Qui niente Tkinter: solo Win32."""
        try:
            self._watch_thread_id = kernel32.GetCurrentThreadId()
            proc = WINEVENTPROC(self._on_event)   # tenuta viva finché il thread gira
            hooks = [user32.SetWinEventHook(event, event, None, proc, 0, 0,
                                            WINEVENT_OUTOFCONTEXT)
                     for event in (EVENT_SYSTEM_FOREGROUND, EVENT_OBJECT_REORDER)]
            msg = wintypes.MSG()
            while self.alive and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                pass   # gli avvisi arrivano dentro GetMessage
            for hook in hooks:
                if hook:
                    user32.UnhookWinEvent(hook)
        except Exception:
            log("avvisi di Windows non disponibili:\n" + traceback.format_exc())

    def _on_event(self, _hook, event, _hwnd, _obj, _child, _thread, _time):
        try:
            self._events += 1
            if self._events == 1:
                log("avvisi di Windows sull'ordine delle finestre attivi")
            if self.alive and not self.hidden and self.bar_above():
                self.raise_now()
            if event == EVENT_SYSTEM_FOREGROUND:
                # a volte la barra si ridisegna un attimo dopo l'avviso
                for delay in (0.03, 0.1, 0.3):
                    timer = threading.Timer(delay, self._raise_if_needed)
                    timer.daemon = True
                    timer.start()
        except Exception:
            pass

    def _raise_if_needed(self):
        if self.alive and not self.hidden and self.bar_above():
            self.raise_now()

    # ---- posizione sopra la barra ----
    def own_hwnd(self):
        return user32.GetParent(self.root.winfo_id())

    def layout_for(self, height):
        """Caratteri e dimensioni in proporzione all'altezza della barra e alla
        dimensione scelta. Crescono valore e freccia; i minuti al massimo restano
        normali, così le due righe stanno sempre nell'altezza della barra."""
        k = min(max(float(self.cfg.get("taskbar_scale") or 1.0), 0.7), MAX_SCALE)
        self.value_lbl.configure(font=(FONT, -int(height * 0.42 * k), "bold"))
        self.arrow_lbl.configure(font=(FONT, -int(height * 0.36 * k), "bold"))
        self.info_lbl.configure(font=(FONT, -int(height * 0.21 * min(k, 1.0))))
        self._fonts = (self.value_lbl.cget("font"), self.arrow_lbl.cget("font"),
                       self.info_lbl.cget("font"))
        for labels in self.extra:
            for lbl, font in zip(labels, self._fonts):
                lbl.configure(font=font)
        width = int(height * 1.75 * k)
        if delta_beside(self.cfg):
            # più largo per il delta accanto al valore, pensando al caso più lungo, così
            # la finestra non cambia misura a ogni lettura
            mmol = self.cfg["unit"] == "mmol/L"
            sample = {"delta": " +8.8" if mmol else " +88",
                      "both": " ↗ +8.8" if mmol else " ↗ +88"}[self.cfg["trend_style"]]
            need = (tkfont.Font(font=self.value_lbl.cget("font")).measure("88.8" if mmol else "388")
                    + tkfont.Font(font=self.arrow_lbl.cget("font")).measure(sample))
            width = max(width, need + int(height * 0.3))
        if self.extra:   # una colonna in più per ogni persona, con un po' di spazio tra loro
            width = width * (1 + len(self.extra)) + int(height * 0.35) * len(self.extra)
        return width, height

    def value_rect(self):
        """Dov'è il valore sullo schermo (sinistra, alto, destra, basso)."""
        x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
        return x, y, x + self.root.winfo_width(), y + self.root.winfo_height()

    def show_menu(self, x, y):
        self.hover.stop()
        popup(self.root, self.ctl.menu_items(self.menu_items()), self.ctl.post, x, y)

    def menu_items(self):
        return [
            Item(t("menu_side"), self.toggle_side),
            Item(t("menu_monitor"), self.next_monitor),
            Item(t("menu_size"), children=radio_items(
                [(scale, t(key)) for scale, key in SIZES], float(self.cfg["taskbar_scale"]),
                self.set_scale)),
        ]

    def set_scale(self, scale):
        self.cfg["taskbar_scale"] = scale
        save_config(self.cfg)
        self.reposition()

    def taskbar_geometry(self):
        """La barra scelta: {"bar": parte visibile (sinistra, alto, destra, basso), "edge":
        bordo dello schermo, "tray": area di notifica e orologio, "start": pulsante Start,
        "visible", "secondary"}; None se non c'è."""
        if not IS_WIN:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            self.screen = (0, 0, sw, sh)
            return {"bar": (0, sh - 48, sw, sh), "edge": "bottom", "start": None,
                    "tray": (sw - 200, sh - 48, sw, sh), "visible": True, "secondary": False}
        bars = all_taskbars()
        self._bars = set(bars)
        if not bars:
            return None
        wanted = int(self.cfg["taskbar_monitor"])
        index = wanted - 1 if 1 <= wanted <= len(bars) else 0  # non c'è: principale
        tb = bars[index]
        left, top, right, bottom = window_rect(tb)
        self.screen = monitor_rect(tb)
        edge = taskbar_edge((left, top, right, bottom), self.screen)
        start = user32.FindWindowExW(tb, None, "Start", None)
        start = window_rect(start) if start else None
        # Sui PC touch con Windows 11 la finestra della barra è più alta di
        # quella visibile: come TrafficMonitor, si misura il pulsante Start
        if edge == "bottom" and start and 0 < start[3] - start[1] <= bottom - top:
            top = bottom - (start[3] - start[1])
        tray = user32.FindWindowExW(tb, None, "TrayNotifyWnd", None)
        tray = window_rect(tray) if tray else None
        # barra non visibile, o nascosta (nascondi automaticamente: Windows la sposta
        # quasi tutta fuori dallo schermo, o lascia la finestra dov'è e ne nasconde il
        # contenuto: allora conta dove è il mouse)
        visible = (bool(user32.IsWindowVisible(tb))
                   and on_screen((left, top, right, bottom), self.screen) > 4
                   and autohide_shown(tb, (left, top, right, bottom)))
        if (index, len(bars)) != self._last_bars:
            self._last_bars = (index, len(bars))
            log(f"barre trovate: {len(bars)} (monitor scelto {wanted}, uso il n. {index + 1})")
        return {"bar": (left, top, right, bottom), "edge": edge, "start": start, "tray": tray,
                "visible": visible, "secondary": index > 0}

    def reposition(self):
        geo = self.taskbar_geometry()
        if geo is None:
            return False
        left, top, right, bottom = geo["bar"]
        self.edge = edge = geo["edge"]
        tray, start = geo["tray"], geo["start"]
        offset = int(self.cfg["taskbar_offset"])
        if edge in ("top", "bottom"):
            w, h = self.layout_for(bottom - top)
            if tray and left < tray[0] < right:
                tray_left = tray[0]
            else:
                # Le barre secondarie hanno solo l'orologio (~88 px a 100%, come
                # TrafficMonitor); sulla principale lascia ~280 px per icone e orologio
                tray_left = right - int(h * (100 if geo["secondary"] else 280) / 48)
            if self.cfg["taskbar_side"] == "right":
                x = tray_left - w - int(h * 0.1)
            else:
                x = left + int(h * 0.25)
            x, y = x + offset, top
        else:
            # barra verticale (a sinistra o a destra, Windows 10): il valore largo quanto
            # la barra, sopra l'area di notifica ("right" = verso l'orologio) o sotto Start
            width = right - left
            base = start[3] - start[1] if start and 20 <= start[3] - start[1] <= 80 else 40
            w, h = self.layout_for(min(base, int(width / 1.75)))
            w = min(w, width)
            if self.cfg["taskbar_side"] == "right":
                tray_top = tray[1] if tray and top < tray[1] < bottom else bottom - width * 3
                y = tray_top - h - int(h * 0.15)
            else:
                y = (start[3] if start else top) + int(h * 0.25)
            x, y = left + (width - w) // 2, y + offset
        geometry = f"{w}x{h}+{x}+{y}"
        if geometry == self.last_geometry and IS_WIN and not self.hidden:
            # Windows sposta le finestre quando collega o cambia i monitor (all'accensione,
            # con più schermi): se il valore non è dove l'avevamo messo, lo si rimette
            real = window_rect(self.own_hwnd())
            off = max(abs(a - b) for a, b in zip(real, (x, y, x + w, y + h)))
            if off > 2 and real[2] > real[0] and self._fixes < 5:   # 5: mai all'infinito
                self._fixes += 1
                log(f"valore spostato da Windows in {real}: lo rimetto al suo posto")
                self.last_geometry = None
            elif off <= 2:
                self._fixes = 0
        if geometry != self.last_geometry:
            self.root.geometry(geometry)
            if self.hit:
                self.hit.geometry(geometry)
            # Tk sposta la finestra solo più tardi, quando è libero. Se prima raise_now() cambia
            # l'ordine delle finestre, Tk rilegge la posizione vecchia e lo spostamento si perde:
            # il valore restava sopra le icone quando l'area di notifica si allargava
            self.root.update_idletasks()
            self.last_geometry = geometry
            log(f"barra={geo['bar']} bordo={edge} icone={tray} -> valore in {geometry}")
            self._checks = 0   # ricontrolla subito dove è finita davvero
        return geo["visible"]

    def state(self):
        """Dove è davvero la finestra del valore e cosa le sta sopra (per il log)."""
        hwnd = self.own_hwnd()
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        bars = set(all_taskbars())
        bar_above = any(h in bars for h in windows_above(hwnd))
        return (f"finestra reale={window_rect(hwnd)} visibile={bool(user32.IsWindowVisible(hwnd))} "
                f"topmost={bool(style & WS_EX_TOPMOST)} barra_sopra={bar_above}")

    def fullscreen_app_active(self):
        """Classe della finestra a schermo intero sul monitor della barra, o None."""
        if not IS_WIN:
            return None
        return fullscreen_app(self.screen, (self.own_hwnd(), self._hit_hwnd))

    def _keep_on_taskbar(self):
        if not self.alive:
            return
        if menu_open():
            # Con la barra nascosta automaticamente, mentre scegli dal menu la barra
            # torna giù: nascondere il valore adesso faceva perdere le scelte del menu
            # (funzionava solo Esci, la voce più vicina alla barra). Si aspetta che si chiuda
            self.root.after(500, self._keep_on_taskbar)
            return
        try:
            visible = self.reposition()
            fullscreen = self.fullscreen_app_active()
            hide = not visible or fullscreen
            if hide and not self.hidden:
                self.hover.stop()
                self.root.withdraw()
                if self.hit:
                    self.hit.withdraw()
                self.hidden = True
                log("valore nascosto: " + ("barra non visibile" if not visible
                                           else f"app a schermo intero ({fullscreen})"))
            elif not hide and self.hidden:
                self.root.deiconify()
                if self.hit:
                    self.hit.deiconify()
                self.hidden = False
                log("valore di nuovo visibile")
            if IS_WIN and not self.hidden:
                # Se clicchi sulla barra, Windows la porta davanti: torna sopra (di solito
                # ci ha già pensato _on_event; questo è il controllo di riserva)
                self.raise_now()
                # ogni 30 s (e dopo ogni spostamento) annota se qualcosa è cambiato
                if self._checks % 60 == 1:
                    state = self.state()
                    if state != self._last_state:
                        self._last_state = state
                        log("valore sulla barra: " + state)
                self._checks += 1
        except Exception:
            log("controllo posizione:\n" + traceback.format_exc())
        self.root.after(500, self._keep_on_taskbar)

    def toggle_side(self):
        self.cfg["taskbar_side"] = "left" if self.cfg["taskbar_side"] == "right" else "right"
        save_config(self.cfg)
        self.reposition()

    def next_monitor(self):
        count = len(all_taskbars()) if IS_WIN else 1
        current = int(self.cfg["taskbar_monitor"])
        if not 1 <= current <= count:
            current = 1
        self.cfg["taskbar_monitor"] = current % max(count, 1) + 1
        save_config(self.cfg)
        self.reposition()

    def sync_extra(self):
        """Tante colonne quante le altre persone da mostrare (non sulle barre verticali,
        troppo strette)."""
        others = self.ctl.others if self.edge in ("top", "bottom") else []
        if len(others) == len(self.extra):
            return
        for labels in self.extra:
            for lbl in labels:
                lbl.destroy()
        self.extra = []
        gap = int((self.root.winfo_height() or 40) * 0.35)
        for i, _other in enumerate(others, 1):
            labels = []
            for row, column, sticky in ((0, 2 * i, "e"), (0, 2 * i + 1, "w"), (1, 2 * i, None)):
                lbl = tk.Label(self.box, text="", bg=self.bg, fg=self.dim, padx=0, pady=0, bd=0)
                lbl.grid(row=row, column=column, sticky=sticky,
                         columnspan=2 if row else 1, padx=(gap, 0) if column == 2 * i else 0)
                if self._fonts:
                    lbl.configure(font=self._fonts[len(labels)])
                bind_right_click(lbl, lambda e: self.show_menu(e.x_root, e.y_root))
                labels.append(lbl)
            self.extra.append(labels)
        self.last_geometry = None   # la larghezza cambia
        self.reposition()

    def render_extra(self):
        for (value, arrow, info), other in zip(self.extra, self.ctl.others):
            c = other["current"]
            stale = is_stale(self.cfg, c)
            color = self.c.stale if stale else self.c.value(self.cfg, c["mgdl"])
            value.config(text=fmt_value(self.cfg, c["mgdl"]), fg=color)
            mark = "" if stale else TREND_ARROWS.get(c["trend"], "")
            arrow.config(text=" " + mark if mark else "", fg=color)
            age = age_minutes(c)
            when = t("now") if age == 0 else t("min_short", n=age)
            info.config(text=f"{other['label']} · {when}" if other["label"] else when,
                        fg=self.c.error if stale else self.dim)

    def render(self):
        c, error = self.ctl.current, self.ctl.error
        self.hover.render()
        self.sync_extra()
        self.render_extra()
        if not c:
            self.value_lbl.config(text="--", fg=self.dim)
            self.arrow_lbl.config(text="")
            self.info_lbl.config(text=t("error_short") if error else "…",
                                 fg=self.c.error if error else self.dim)
            return
        age = age_minutes(c)
        stale = is_stale(self.cfg, c)
        color = self.c.stale if stale else self.c.value(self.cfg, c["mgdl"])
        self.value_lbl.config(text=fmt_value(self.cfg, c["mgdl"]), fg=color)
        beside = beside_value(self.cfg, self.ctl.readings, c)
        self.arrow_lbl.config(text=" " + beside if beside else "", fg=color)
        info = t("now") if age == 0 else t("min_short", n=age)
        name = self.ctl.display_name() if self.ctl.others else ""
        if name:
            info = f"{name} · {info}"
        delta = stats.delta(self.ctl.readings, c) \
            if self.cfg.get("show_delta") and not delta_beside(self.cfg) else None
        if delta is not None and not stale:
            info += " " + fmt_delta(self.cfg, delta)
        if error:
            info = "⚠ " + info
        self.info_lbl.config(text=info, fg=self.c.error if (stale or error) else self.dim)
