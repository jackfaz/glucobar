"""Finestra per confrontare due versioni di un programma Python e spostare funzioni,
o solo pezzi di funzioni, da una versione all'altra. Può anche eseguire il programma
e portarti alla riga in cui si ferma.

Avvio:  python confronta_gui.py [vecchio nuovo]
        (oppure python confronta_py.py senza argomenti)

Serve confronta_py.py nella stessa cartella. Solo libreria standard (tkinter): funziona
senza internet. Prima di ogni modifica a un file viene salvata una copia in
.confronta_backup/ accanto al file, e "Annulla" rimette il file com'era.
"""

import difflib
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import confronta_py as cp  # noqa: E402

COLORI_STATO = {"uguale": "#777777", "descrizione": "#0b5866", "modificata": "#8a6100",
                "firma": "#7a1fa2", "valore": "#7a1fa2", "aggiunta": "#14622a",
                "rimossa": "#b42318"}
COLORI_CERTEZZA = {cp.CERTO: "#14622a", cp.PROBABILE: "#8a6100", cp.INCERTO: "#b42318"}
COLORI_GRAVITA = {cp.ERRORE: "#b42318", cp.ATTENZIONE: "#8a6100", cp.VERIFICARE: "#0b5866"}
IMPOSTAZIONI = os.path.join(os.path.expanduser("~"), ".confronta_py.json")
GUIDA = """Come si usa

1. Scegli la versione VECCHIA (quella che funzionava) e la NUOVA. Va bene qualsiasi
   combinazione: due file, due cartelle, oppure alcuni file vecchi sparsi (anche con nomi
   come calcoli_vecchio.py o "calcoli - Copia.py") e la cartella attuale del progetto:
   ogni file vecchio viene abbinato al suo file nuovo, e puoi cambiare l'abbinamento.
   Poi premi "Confronta" (F5).

2. A sinistra, nella scheda "Funzioni", trovi tutte le funzioni, le classi, i metodi e le
   costanti (NOMI_IN_MAIUSCOLO) con la loro descrizione e cosa è cambiato.
   Nella scheda "Problemi" ci sono le probabili cause del guasto: doppio clic per andarci.

3. Scegli una voce: qui vedi la versione vecchia (a sinistra) e la nuova (a destra).
   Le righe diverse sono raggruppate in blocchi: clicca su un blocco per sceglierlo.

4. Con i pulsanti copi il blocco scelto, o tutta la funzione, da una parte all'altra.
   Una funzione che non c'è più si rimette al suo posto con "Copia tutta nel nuovo".
   Con "Modifica" correggi a mano. Prima di ogni modifica il file viene copiato in
   .confronta_backup/ e "Annulla" (Ctrl+Z) torna indietro.

5. "Nel progetto" lavora su tutti i file collegati, cartelle e sottocartelle comprese:
   Collegamenti = dove la funzione è usata e cosa usa; Rinomina ovunque = cambia il nome
   anche negli import e nelle chiamate degli altri file; Adatta le chiamate = dopo aver
   cambiato i parametri, sistema tutte le chiamate. Prima di salvare vedi l'elenco dei
   punti e scegli quali cambiare. Copiando una funzione, se usa altre funzioni, costanti
   o import che mancano, puoi copiarli insieme.

6. Scheda "Cerca": scrivi una parola (es. brown_hair) e vedi dove compare in tutti i file,
   anche scritta in altri modi. "Togli dove si può…" propone di togliere tag dai testi,
   elementi dagli elenchi, condizioni, e le funzioni con quel nome insieme ai loro usi,
   solo nelle categorie spuntate in "Togli da" (le funzioni restano, se non le spunti);
   quello che non si può togliere senza rompere il programma resta da sistemare a mano.
   Per cercare basta il Nuovo: il Vecchio può restare vuoto.

7. In basso puoi eseguire il programma (es. python main.py): se si ferma con un errore,
   doppio clic sulla riga dell'errore per vedere quella funzione e cosa è cambiato.
"""


class Finestra:
    def __init__(self, radice, vecchio=None, nuovo=None, comando=None):
        self.r = radice
        self.r.title("Confronta Python")
        self.r.geometry("1400x880")
        self.rapporto = None
        self.voci = {}          # iid dell'albero -> (conf, voce)
        self.attuale = None     # (conf, voce) mostrata
        self.blocco = 0
        self.righe_blocco = {}  # numero del blocco -> prima riga mostrata
        self.blocco_di_riga = {}
        self.annulla_pila = []  # (percorso, contenuto di prima, descrizione)
        self.processo = None
        self.coda = queue.Queue()
        self.uscita = ""
        self.cartella_esecuzione = ""
        self.mappa_esecuzione = {}   # file della copia temporanea del vecchio -> Modulo
        self.copia_temporanea = None
        self.abbinamenti = {}        # file vecchio -> file nuovo scelto a mano (o None)
        self.conf_scelto = None
        self.modo_insieme = False
        self.lavoro = None   # confronto o aggiornamento in sottofondo
        self.risposte_progetto = {}   # file nuovi fuori dalla cartella Progetto: usarla o no
        salvate = self._leggi_impostazioni() if not (vecchio and nuovo) else {}
        self.var_vecchio = tk.StringVar(value=vecchio or salvate.get("vecchio", ""))
        self.var_nuovo = tk.StringVar(value=nuovo or salvate.get("nuovo", ""))
        self.var_comando = tk.StringVar(value=comando or salvate.get("comando", ""))
        self.var_progetto = tk.StringVar(value=salvate.get("progetto", "") if not (vecchio and nuovo)
                                         else "")
        self.var_solo = tk.BooleanVar(value=True)
        self.var_stato = tk.StringVar(value="Scegli il vecchio e il nuovo, poi premi Confronta.")
        self._costruisci()
        if vecchio and nuovo:
            self.r.after(50, self.confronta)

    # ------------------------------------------------------------ costruzione

    def _costruisci(self):
        fisso = "TkFixedFont"
        stile = ttk.Style()
        stile.configure("Treeview", rowheight=22)
        stile.configure("Grande.TButton", padding=(14, 6))

        alto = ttk.Frame(self.r, padding=(8, 8, 8, 4))
        alto.pack(fill="x")
        self.alto = alto
        self.cornice_lavoro = ttk.Frame(self.r)
        self.barra_lavoro = ttk.Progressbar(self.cornice_lavoro, mode="determinate", length=320)
        self.barra_lavoro.pack(side="left")
        ttk.Button(self.cornice_lavoro, text="Ferma il confronto",
                   command=self.ferma_lavoro).pack(side="left", padx=6)
        self.testo_lavoro = ttk.Label(self.cornice_lavoro, text="", foreground="#555")
        self.testo_lavoro.pack(side="left", fill="x")
        for riga, (etichetta, var) in enumerate((("Vecchio (funzionava):", self.var_vecchio),
                                                 ("Nuovo:", self.var_nuovo))):
            ttk.Label(alto, text=etichetta).grid(row=riga, column=0, sticky="w", padx=(0, 6))
            ttk.Entry(alto, textvariable=var).grid(row=riga, column=1, sticky="ew", pady=2)
            ttk.Button(alto, text="File…", command=lambda v=var: self._scegli(v, False)).grid(
                row=riga, column=2, padx=2)
            ttk.Button(alto, text="Cartella…", command=lambda v=var: self._scegli(v, True)).grid(
                row=riga, column=3, padx=2)
        ttk.Label(alto, text="Progetto (facoltativo):").grid(row=2, column=0, sticky="w")
        ttk.Entry(alto, textvariable=self.var_progetto).grid(row=2, column=1, sticky="ew", pady=2)
        ttk.Button(alto, text="Cartella…",
                   command=lambda: self._scegli(self.var_progetto, True)).grid(row=2, column=3, padx=2)
        ttk.Label(alto, foreground="#777", wraplength=900, justify="left",
                  text="Vecchio: una cartella, oppure uno o più file .py anche sparsi (con nomi come "
                       "calcoli_vecchio.py, \"calcoli - Copia.py\", calcoli.py.bak): ognuno viene "
                       "abbinato al file nuovo giusto. Nuovo: la cartella del progetto (o dei file). "
                       "Progetto: serve solo se il nuovo sono file singoli, per cercare anche nelle "
                       "sottocartelle.").grid(row=3, column=0, columnspan=4, sticky="w")
        self.b_confronta = ttk.Button(alto, text="Confronta (F5)", style="Grande.TButton",
                                      command=self.confronta)
        self.b_confronta.grid(row=0, column=4, rowspan=3, padx=(10, 4), sticky="ns")
        ttk.Checkbutton(alto, text="solo le differenze", variable=self.var_solo,
                        command=self._riempi_albero).grid(row=0, column=5, rowspan=3, padx=6)
        alto.columnconfigure(1, weight=1)

        verticale = ttk.PanedWindow(self.r, orient="vertical")
        verticale.pack(fill="both", expand=True, padx=8)
        orizzontale = ttk.PanedWindow(verticale, orient="horizontal")
        verticale.add(orizzontale, weight=4)

        # sinistra: funzioni e problemi
        sinistra = ttk.Frame(orizzontale)
        orizzontale.add(sinistra, weight=2)
        self.schede = ttk.Notebook(sinistra)
        self.schede.pack(fill="both", expand=True)
        self.b_abbina = ttk.Button(sinistra, text="Cambia abbinamento del file scelto…",
                                   command=self._cambia_abbinamento, state="disabled")
        self.b_abbina.pack(anchor="w", pady=(4, 0))
        self.albero = self._albero(self.schede, ("stato", "righe", "descrizione"),
                                   (("#0", "Nome", 260), ("stato", "Stato", 150),
                                    ("righe", "Righe", 70), ("descrizione", "Descrizione", 260)))
        self.schede.add(self.albero.master, text="Funzioni")
        self.albero.bind("<<TreeviewSelect>>", self._scelta_voce)
        for stato, colore in COLORI_STATO.items():
            self.albero.tag_configure(stato, foreground=colore)
        self.albero.tag_configure("file", font=("TkDefaultFont", 10, "bold"))
        scheda_problemi = ttk.Frame(self.schede)
        self.var_vicini = tk.BooleanVar(value=True)
        self.c_vicini = ttk.Checkbutton(scheda_problemi, variable=self.var_vicini,
                                        text="solo il mio progetto (e i file che usano quelli "
                                             "confrontati)", command=self._riempi_problemi)
        self.c_vicini.pack(anchor="w")
        self.problemi = self._albero(scheda_problemi, ("gravita", "dove", "messaggio"),
                                     (("#0", "", 0), ("gravita", "Gravità", 120),
                                      ("dove", "Dove", 280), ("messaggio", "Problema", 600)))
        self.problemi.master.pack(fill="both", expand=True)
        self.schede.add(scheda_problemi, text="Problemi")

        # scheda Cerca: una parola in tutti i file, e toglierla dove si può senza rompere
        scheda_cerca = ttk.Frame(self.schede)
        riga_cerca = ttk.Frame(scheda_cerca)
        riga_cerca.pack(fill="x", pady=(4, 2))
        ttk.Label(riga_cerca, text="Parola:").pack(side="left")
        self.var_parola = tk.StringVar()
        campo = ttk.Entry(riga_cerca, textvariable=self.var_parola, width=28)
        campo.pack(side="left", padx=4)
        campo.bind("<Return>", lambda e: self.cerca())
        self.b_cerca = ttk.Button(riga_cerca, text="Cerca", command=self.cerca)
        self.b_cerca.pack(side="left")
        self.var_commenti = tk.BooleanVar(value=True)
        ttk.Checkbutton(riga_cerca, text="anche nei commenti",
                        variable=self.var_commenti).pack(side="left", padx=8)
        self.b_togli = ttk.Button(riga_cerca, text="Togli dove si può…", command=self.togli,
                                  state="disabled")
        self.b_togli.pack(side="right")
        riga_scelte = ttk.Frame(scheda_cerca)
        riga_scelte.pack(fill="x")
        ttk.Label(riga_scelte, text="Togli da:").pack(side="left")
        self.var_categorie = {}
        brevi = {"tag": "tag nei testi", "elenco": "elenchi e dizionari",
                 "controllo": "controlli (if, chiamate)", "funzione": "funzioni con quel nome",
                 "commento": "commenti"}
        for chiave, testo in brevi.items():
            var = tk.BooleanVar(value=chiave != "funzione")   # le funzioni restano, se non dici
            self.var_categorie[chiave] = var
            ttk.Checkbutton(riga_scelte, text=testo, variable=var,
                            command=self._riempi_risultati).pack(side="left", padx=(6, 0))
        ttk.Label(scheda_cerca, foreground="#777", wraplength=700, justify="left",
                  text="Trova la parola anche scritta in altri modi (brown_hair = Brown hair = "
                       "BROWN-HAIR = brownHair) nei file nuovi e nel progetto. \"Togli\" propone "
                       "solo i cambi che non rompono il programma, nelle categorie spuntate sopra "
                       "(per smettere di controllare una parola ma tenere le funzioni, lascia "
                       "\"funzioni con quel nome\" senza spunta). Vedi l'elenco prima di salvare."
                  ).pack(fill="x")
        self.risultati = self._albero(scheda_cerca, ("dove", "cosa", "trovato", "proposta"),
                                      (("#0", "", 0), ("dove", "Dove", 200), ("cosa", "Che cos'è", 90),
                                       ("trovato", "Trovato", 170),
                                       ("proposta", "Cosa farei", 420)))
        self.risultati.column("proposta", stretch=True)
        self.risultati.master.pack(fill="both", expand=True)
        for certezza, colore in COLORI_CERTEZZA.items():
            self.risultati.tag_configure(certezza, foreground=colore)
        self.risultati.tag_configure("guardare", foreground="#777")
        self.risultati.bind("<Double-1>", self._apri_risultato)
        self.risultati.bind("<Return>", self._apri_risultato)
        self.schede.add(scheda_cerca, text="Cerca")
        self.occorrenze = []
        self.problemi.bind("<Double-1>", self._apri_problema)
        self.problemi.bind("<Return>", self._apri_problema)
        for gravita, colore in COLORI_GRAVITA.items():
            self.problemi.tag_configure(gravita, foreground=colore)

        # destra: le due versioni
        destra = ttk.Frame(orizzontale)
        orizzontale.add(destra, weight=3)
        self.titolo = ttk.Label(destra, text="", font=("TkDefaultFont", 11, "bold"))
        self.titolo.pack(fill="x", pady=(4, 0))
        self.info = ttk.Label(destra, text="", foreground="#555", wraplength=760, justify="left")
        self.info.pack(fill="x")

        barra1 = ttk.Frame(destra)
        barra1.pack(fill="x", pady=(6, 2))
        self.b_prec = ttk.Button(barra1, text="◀", width=3, command=lambda: self._vai_blocco(-1))
        self.b_prec.pack(side="left")
        self.etichetta_blocco = ttk.Label(barra1, text="", width=16, anchor="center")
        self.etichetta_blocco.pack(side="left")
        self.b_succ = ttk.Button(barra1, text="▶", width=3, command=lambda: self._vai_blocco(1))
        self.b_succ.pack(side="left", padx=(0, 10))
        self.b_blocco_nuovo = ttk.Button(barra1, text="Copia blocco  →",
                                         command=lambda: self._copia_blocco("nuovo"))
        self.b_blocco_nuovo.pack(side="left", padx=2)
        self.b_blocco_vecchio = ttk.Button(barra1, text="←  Copia blocco",
                                           command=lambda: self._copia_blocco("vecchio"))
        self.b_blocco_vecchio.pack(side="left", padx=2)

        barra2 = ttk.Frame(destra)
        barra2.pack(fill="x", pady=(0, 4))
        self.b_tutta_nuovo = ttk.Button(barra2, text="Copia tutta  →",
                                        command=lambda: self._copia_tutta("nuovo"))
        self.b_tutta_nuovo.pack(side="left", padx=2)
        self.b_tutta_vecchio = ttk.Button(barra2, text="←  Copia tutta",
                                          command=lambda: self._copia_tutta("vecchio"))
        self.b_tutta_vecchio.pack(side="left", padx=2)
        self.b_elimina = ttk.Button(barra2, text="Elimina dal nuovo", command=self._elimina)
        self.b_elimina.pack(side="left", padx=(12, 2))
        barra3 = ttk.Frame(destra)
        barra3.pack(fill="x", pady=(0, 4))
        self.b_mod_vecchio = ttk.Button(barra3, text="Modifica vecchio…",
                                        command=lambda: self._modifica("vecchio"))
        self.b_mod_vecchio.pack(side="left", padx=2)
        self.b_mod_nuovo = ttk.Button(barra3, text="Modifica nuovo…",
                                      command=lambda: self._modifica("nuovo"))
        self.b_mod_nuovo.pack(side="left", padx=2)
        self.b_annulla = ttk.Button(barra3, text="Annulla (Ctrl+Z)", command=self.annulla)
        self.b_annulla.pack(side="left", padx=(12, 2))
        barra4 = ttk.Frame(destra)
        barra4.pack(fill="x", pady=(0, 4))
        ttk.Label(barra4, text="Nel progetto:").pack(side="left")
        self.b_collegamenti = ttk.Button(barra4, text="Collegamenti…", command=self._collegamenti)
        self.b_collegamenti.pack(side="left", padx=2)
        self.b_rinomina = ttk.Button(barra4, text="Rinomina ovunque…", command=self._rinomina)
        self.b_rinomina.pack(side="left", padx=2)
        self.b_adatta = ttk.Button(barra4, text="Adatta le chiamate…", command=self._adatta)
        self.b_adatta.pack(side="left", padx=2)
        ttk.Label(destra, foreground="#777", wraplength=520, justify="left",
                  text="Sinistra = vecchio, destra = nuovo: le frecce dicono verso dove si copia. "
                       "Clicca su un blocco colorato per sceglierlo.").pack(fill="x")

        testi = ttk.Frame(destra)
        testi.pack(fill="both", expand=True)
        self.intest_v = ttk.Label(testi, text="VECCHIO", foreground="#b42318")
        self.intest_n = ttk.Label(testi, text="NUOVO", foreground="#14622a")
        self.intest_v.grid(row=0, column=0, sticky="w")
        self.intest_n.grid(row=0, column=1, sticky="w")
        self.txt_v = tk.Text(testi, wrap="none", font=fisso, width=50, undo=False)
        self.txt_n = tk.Text(testi, wrap="none", font=fisso, width=50, undo=False)
        self.scorri = ttk.Scrollbar(testi, orient="vertical", command=self._scorri_entrambi)
        self.txt_v.grid(row=1, column=0, sticky="nsew")
        self.txt_n.grid(row=1, column=1, sticky="nsew")
        self.scorri.grid(row=1, column=2, sticky="ns")
        for colonna, t in enumerate((self.txt_v, self.txt_n)):
            barra_x = ttk.Scrollbar(testi, orient="horizontal", command=t.xview)
            barra_x.grid(row=2, column=colonna, sticky="ew")
            t.configure(xscrollcommand=barra_x.set,
                        yscrollcommand=lambda a, b, t=t: self._sincronizza(t, a, b))
            self._solo_lettura(t)
            t.tag_configure("numero", foreground="#999")
            t.tag_configure("vuota", background="#f0f0f0")
            t.tag_configure("tolta", background="#fde7e7")
            t.tag_configure("aggiunta", background="#e3f6e6")
            t.tag_configure("scelto", background="#ffe08a")
            t.tag_configure("evidenziata", background="#9fd3ff")
            t.tag_raise("scelto")
            t.tag_raise("evidenziata")
            t.bind("<Button-1>", self._clic_testo, add="+")
            t.bind("<MouseWheel>", self._rotella)
            t.bind("<Button-4>", self._rotella)
            t.bind("<Button-5>", self._rotella)
        testi.columnconfigure(0, weight=1)
        testi.columnconfigure(1, weight=1)
        testi.rowconfigure(1, weight=1)

        # sotto: esecuzione del programma
        basso = ttk.Frame(verticale, padding=(0, 6, 0, 0))
        verticale.add(basso, weight=1)
        comandi = ttk.Frame(basso)
        comandi.pack(fill="x")
        ttk.Label(comandi, text="Comando:").pack(side="left")
        ttk.Entry(comandi, textvariable=self.var_comando).pack(side="left", fill="x", expand=True,
                                                               padx=4)
        self.b_esegui_n = ttk.Button(comandi, text="▶ Esegui il nuovo",
                                     command=lambda: self.esegui("nuovo"))
        self.b_esegui_n.pack(side="left", padx=2)
        self.b_esegui_v = ttk.Button(comandi, text="▶ Esegui il vecchio",
                                     command=lambda: self.esegui("vecchio"))
        self.b_esegui_v.pack(side="left", padx=2)
        self.b_ferma = ttk.Button(comandi, text="■ Ferma", command=self.ferma, state="disabled")
        self.b_ferma.pack(side="left", padx=2)
        ttk.Label(basso, foreground="#777",
                  text="{file} = il file scelto sopra. Il comando parte dalla cartella del nuovo "
                       "(o del vecchio). Doppio clic su una riga con 'File \"…\", line N' per "
                       "andare a quel punto.").pack(fill="x")
        cornice = ttk.Frame(basso)
        cornice.pack(fill="both", expand=True)
        self.txt_out = tk.Text(cornice, height=9, wrap="none", font=fisso)
        barra_out = ttk.Scrollbar(cornice, orient="vertical", command=self.txt_out.yview)
        self.txt_out.configure(yscrollcommand=barra_out.set)
        self.txt_out.pack(side="left", fill="both", expand=True)
        barra_out.pack(side="right", fill="y")
        self._solo_lettura(self.txt_out)
        self.txt_out.tag_configure("comando", foreground="#555")
        self.txt_out.tag_configure("collegamento", foreground="#0b57d0", underline=True)
        self.txt_out.tag_configure("ok", foreground="#14622a", font=("TkDefaultFont", 10, "bold"))
        self.txt_out.tag_configure("ko", foreground="#b42318", font=("TkDefaultFont", 10, "bold"))
        self.txt_out.tag_configure("spiega", font=("TkDefaultFont", 10, "bold"))
        self.txt_out.bind("<Double-1>", self._apri_riga_uscita)

        ttk.Label(self.r, textvariable=self.var_stato, anchor="w", relief="sunken",
                  padding=(6, 2)).pack(fill="x", side="bottom")

        self.r.bind("<F5>", lambda e: self.confronta())
        self.r.bind("<Control-z>", lambda e: self.annulla())
        self.r.bind("<Alt-Down>", lambda e: self._vai_blocco(1))
        self.r.bind("<Alt-Up>", lambda e: self._vai_blocco(-1))
        self._mostra_guida()

    def _albero(self, genitore, colonne, intestazioni):
        cornice = ttk.Frame(genitore)
        albero = ttk.Treeview(cornice, columns=colonne, selectmode="browse")
        for nome, testo, larghezza in intestazioni:
            albero.heading(nome, text=testo, anchor="w")
            albero.column(nome, width=larghezza, stretch=nome in ("descrizione", "messaggio"),
                          minwidth=0)
        barra = ttk.Scrollbar(cornice, orient="vertical", command=albero.yview)
        albero.configure(yscrollcommand=barra.set)
        albero.pack(side="left", fill="both", expand=True)
        barra.pack(side="right", fill="y")
        return albero

    def _solo_lettura(self, testo):
        """Si può selezionare e copiare (Ctrl+C), ma non scrivere."""
        def tasto(evento):
            if evento.keysym in ("Left", "Right", "Up", "Down", "Prior", "Next", "Home", "End"):
                return None
            if evento.state & 0x4 or evento.state & 0x8:   # Ctrl o Cmd: copia, seleziona tutto
                return None if evento.keysym.lower() in ("c", "a", "insert") else "break"
            return "break"
        testo.bind("<Key>", tasto)
        testo.bind("<<Paste>>", lambda e: "break")
        testo.bind("<<Cut>>", lambda e: "break")

    # ------------------------------------------------------------ impostazioni

    def _leggi_impostazioni(self):
        try:
            with open(IMPOSTAZIONI, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _salva_impostazioni(self):
        try:
            with open(IMPOSTAZIONI, "w", encoding="utf-8") as f:
                json.dump({"vecchio": self.var_vecchio.get(), "nuovo": self.var_nuovo.get(),
                           "comando": self.var_comando.get(),
                           "progetto": self.var_progetto.get()}, f)
        except OSError:
            pass

    def _scegli(self, var, cartella):
        if cartella:
            scelta = filedialog.askdirectory(title="Scegli la cartella")
        elif var is self.var_progetto:
            scelta = filedialog.askopenfilename(title="Scegli il file")
        else:
            scelte = filedialog.askopenfilenames(
                title="Scegli uno o più file (Ctrl o Maiusc per sceglierne più di uno)",
                filetypes=[("Python e copie", "*.py *.pyw *.bak *.old *.orig *.txt"),
                           ("Tutti", "*.*")])
            scelta = " | ".join(scelte) if scelte else ""
        if scelta:
            var.set(scelta)

    @staticmethod
    def _percorsi(var):
        return [p.strip() for p in var.get().split(" | ") if p.strip()]

    # ------------------------------------------------------------ confronto

    def confronta(self, mantieni=False, poi=None, dopo=None):
        """Confronta da capo, in sottofondo: la finestra resta usabile e si può fermare."""
        if self.lavoro is not None:
            return
        vecchi, nuovi = self._percorsi(self.var_vecchio), self._percorsi(self.var_nuovo)
        if not nuovi:
            messagebox.showinfo("Confronta", "Scegli prima il nuovo (e il vecchio, se vuoi "
                                             "confrontarli; per cercare una parola basta il nuovo).")
            return
        for p in vecchi + nuovi:
            if not os.path.exists(p):
                messagebox.showerror("Confronta", f"Non trovo:\n{p}")
                return
        nuovo = nuovi[0]
        progetto = self.var_progetto.get().strip() or None
        if progetto and not os.path.isdir(progetto):
            messagebox.showerror("Confronta", f"La cartella del progetto non esiste:\n{progetto}")
            return
        if progetto and not any(cp.dentro(p, progetto) for p in nuovi):
            chiave = (os.path.normcase(progetto), tuple(sorted(os.path.normcase(p) for p in nuovi)))
            if chiave not in self.risposte_progetto:
                risposta = messagebox.askyesnocancel(
                    "Cartella del progetto",
                    f"I file nuovi non sono dentro la cartella Progetto:\n{progetto}\n\n"
                    f"Progetto serve a trovare altri file che usano i file nuovi. I file nuovi "
                    f"tra loro (anche un file nuovo che usa le funzioni degli altri) vengono "
                    f"controllati comunque.\n\n"
                    f"Sì = confronta senza Progetto (più veloce)\n"
                    f"No = controlla lo stesso anche tutta la cartella Progetto")
                if risposta is None:
                    return
                self.risposte_progetto[chiave] = risposta
            if self.risposte_progetto[chiave]:
                progetto = None
        prima = self._posizione_attuale() if mantieni else None
        modo_insieme = not (len(vecchi) == len(nuovi) == 1 and os.path.isfile(vecchi[0])
                            and os.path.isfile(nuovo))
        manuali = dict(self.abbinamenti)

        def calcola(avanzamento):
            if modo_insieme:
                return cp.confronta_insieme(vecchi, nuovi, progetto, manuali, avanzamento)
            return cp.confronta_file(vecchi[0], nuovo, progetto, avanzamento)

        def fine(rapporto):
            self.modo_insieme = modo_insieme
            self._mostra_rapporto(rapporto, prima, poi, nuovo)
            if dopo:
                dopo()
        self._in_sottofondo("Confronto", calcola, fine)

    def aggiorna(self, percorsi, poi=None, messaggio=None, dopo=None):
        """Dopo una modifica: rilegge solo i file cambiati (e ricontrolla chi li importa)."""
        if self.rapporto is None:
            self.confronta(mantieni=True, poi=poi)
            return
        prima = self._posizione_attuale()
        rapporto = self.rapporto

        def fine(nuovo_rapporto):
            self._mostra_rapporto(nuovo_rapporto, prima, poi, None)
            if dopo:
                dopo()
            if messaggio:
                self.var_stato.set(messaggio)
        self._in_sottofondo("Aggiornamento", lambda av: cp.aggiorna_rapporto(rapporto, percorsi, av),
                            fine)

    def _posizione_attuale(self):
        if self.attuale:
            conf, voce = self.attuale
            return (conf.nome, (voce.nuova or voce.vecchia).nome, self.blocco)
        return None

    FASI = {"lettura": "Lettura dei file", "controlli": "Controlli", "abbinamento": "Abbinamento",
            "rilettura": "Rilettura dei file cambiati", "ricerca": "Ricerca"}

    def _in_sottofondo(self, titolo, calcola, fine):
        lavoro = {"stato": ("", 0, 0, ""), "risultato": None, "errore": None, "fermare": False,
                  "finito": False}
        self.lavoro = lavoro

        def avanzamento(fase, fatto, totale, dettaglio):
            if lavoro["fermare"]:
                raise cp.Interrotto()
            lavoro["stato"] = (fase, fatto, totale, dettaglio)

        def corpo():
            try:
                lavoro["risultato"] = calcola(avanzamento)
            except cp.Interrotto:
                lavoro["errore"] = "fermato"
            except Exception as e:   # un file strano non deve chiudere la finestra
                import traceback
                lavoro["errore"] = f"{e}\n\n{traceback.format_exc(limit=3)}"
            finally:
                lavoro["finito"] = True

        self.titolo_lavoro = titolo
        self.barra_lavoro.configure(value=0, maximum=1)
        self.testo_lavoro.configure(text=f"{titolo} in corso…")
        self.cornice_lavoro.pack(fill="x", padx=8, pady=(0, 4), after=self.alto)
        self.var_stato.set(f"{titolo} in corso… (puoi fermarlo)")
        self._aggiorna_pulsanti()
        threading.Thread(target=corpo, daemon=True).start()
        self.r.after(100, self._segui_lavoro, fine)

    def _segui_lavoro(self, fine):
        lavoro = self.lavoro
        fase, fatto, totale, dettaglio = lavoro["stato"]
        if totale:
            self.barra_lavoro.configure(maximum=totale, value=fatto)
            self.testo_lavoro.configure(text=f"{self.FASI.get(fase, fase)}: {fatto} di {totale}   "
                                             f"{dettaglio}")
        if not lavoro["finito"]:
            self.r.after(100, self._segui_lavoro, fine)
            return
        self.lavoro = None
        self.cornice_lavoro.pack_forget()
        self._aggiorna_pulsanti()
        if lavoro["errore"] == "fermato":
            self.var_stato.set(f"{self.titolo_lavoro} fermato.")
        elif lavoro["errore"]:
            messagebox.showerror(self.titolo_lavoro, f"Non è riuscito:\n{lavoro['errore']}")
            self.var_stato.set(f"{self.titolo_lavoro} non riuscito.")
        else:
            fine(lavoro["risultato"])

    def ferma_lavoro(self):
        if self.lavoro is not None:
            self.lavoro["fermare"] = True
            self.testo_lavoro.configure(text="Mi fermo…")

    def aspetta(self):
        """Aspetta che il lavoro in sottofondo finisca (per le prove automatiche)."""
        while self.lavoro is not None:
            self.r.update()
            time.sleep(0.02)

    def _mostra_rapporto(self, rapporto, prima, poi, nuovo):
        self.rapporto = rapporto
        if self.occorrenze:   # le righe sono cambiate: i risultati vecchi non valgono più
            self.occorrenze = []
            self.risultati.delete(*self.risultati.get_children())
            self.schede.tab(2, text="Cerca")
        if not self.var_comando.get().strip():
            radice = rapporto.radice_nuova or (nuovo if nuovo and os.path.isdir(nuovo) else "")
            if radice:
                principale = next((n for n in ("main.py", "app.py", "__main__.py")
                                   if os.path.exists(os.path.join(radice, n))), "main.py")
                self.var_comando.set(f"python {principale}")
            else:
                self.var_comando.set("python {file}")
        self._salva_impostazioni()
        self._riempi_albero()
        self._riempi_problemi()
        vicini = [p for p in rapporto.problemi if p.vicino]
        errori = sum(1 for p in vicini if p.gravita == cp.ERRORE)
        cambiate = sum(1 for c in rapporto.confronti for v in c.voci if v.stato != "uguale")
        lontani = len(rapporto.problemi) - len(vicini)
        self.var_stato.set(f"{cambiate} voci cambiate, {errori} errori, "
                           f"{len(vicini) - errori} cose da verificare nel tuo progetto "
                           f"({rapporto.file_controllati} file controllati"
                           f"{f', altri {lontani} problemi in file che non c’entrano' if lontani else ''}).")
        if poi and self._seleziona(*poi):
            pass
        elif prima and self._seleziona(*prima[:2]):
            self._scegli_blocco(prima[2])
        else:
            self._mostra_guida()

    def _riempi_albero(self):
        self.albero.delete(*self.albero.get_children())
        self.voci = {}
        if not self.rapporto:
            return
        solo = self.var_solo.get()
        for ci, conf in enumerate(self.rapporto.confronti):
            if solo and not conf.cambiato:
                continue
            if conf.vecchio is None:
                stato_file = "file nuovo"
            elif conf.nuovo is None:
                stato_file = "senza abbinamento" if self.rapporto.vecchi_sparsi else "file rimosso"
            else:
                n = sum(1 for v in conf.voci if v.stato != "uguale")
                stato_file = f"{n} cambiate" if n else "uguale"
            errore = next((m.errore for m in (conf.nuovo, conf.vecchio) if m and m.errore), "")
            if not errore and conf.abbinamento and conf.abbinamento != "stesso percorso":
                errore = f"abbinamento: {conf.abbinamento}"
            radice = self.albero.insert("", "end", iid=f"f{ci}", text=conf.nome, open=True,
                                        values=(stato_file, "", errore), tags=("file",))
            con_modifiche = {(v.nuova or v.vecchia).nome.rpartition(".")[0]
                             for v in conf.voci if v.stato != "uguale"}
            for v in conf.voci:
                f = v.nuova or v.vecchia
                if solo and v.stato == "uguale" and f.nome not in con_modifiche:
                    continue
                genitore = f"v{ci}|{f.nome.rpartition('.')[0]}"
                if not self.albero.exists(genitore):
                    genitore = radice
                righe = f"{v.vecchia.riga if v.vecchia else '–'}→{v.nuova.riga if v.nuova else '–'}"
                descrizione = f.descrizione + (f"  → {v.nota}" if v.nota else "")
                if v.stato == "valore":
                    descrizione = f"{cp.cambio_firma(v).strip(' =')}   {descrizione}"
                iid = f"v{ci}|{f.nome}"
                self.albero.insert(genitore, "end", iid=iid, open=True,
                                   text=cp.TIPI[f.tipo] + f.nome_breve,
                                   values=(cp.STATI[v.stato][1], righe, descrizione), tags=(v.stato,))
                self.voci[iid] = (conf, v)

    def _riempi_problemi(self):
        self.problemi.delete(*self.problemi.get_children())
        if not self.rapporto:
            return
        solo_vicini = self.var_vicini.get()
        mostrati = [p for p in self.rapporto.problemi if p.vicino or not solo_vicini]
        for i, p in enumerate(self.rapporto.problemi):
            if p.vicino or not solo_vicini:
                self.problemi.insert("", "end", iid=str(i), tags=(p.gravita,),
                                     values=(p.gravita, f"{p.file}:{p.riga}", p.messaggio))
        lontani = sum(1 for p in self.rapporto.problemi if not p.vicino)
        self.c_vicini.configure(text=f"solo il mio progetto (e i file che usano quelli confrontati)"
                                     f"{f': nascosti {lontani} problemi di altri file' if lontani and solo_vicini else ''}")
        errori = sum(1 for p in mostrati if p.gravita == cp.ERRORE)
        self.schede.tab(1, text=f"Problemi ({errori} errori, {len(mostrati) - errori} da verificare)")

    def _seleziona(self, nome_file, nome_voce):
        """Seleziona una voce nell'albero (anche se il filtro la nasconde). True se c'è."""
        for ripeti in (False, True):
            for iid, (conf, v) in self.voci.items():
                if conf.nome == nome_file and (v.nuova or v.vecchia).nome == nome_voce:
                    self.albero.selection_set(iid)
                    self.albero.see(iid)
                    self.albero.focus(iid)
                    self._mostra(conf, v)
                    return True
            if ripeti or not self.var_solo.get():
                break
            self.var_solo.set(False)
            self._riempi_albero()
        return False

    def _scelta_voce(self, _evento=None):
        scelta = self.albero.selection()
        self.conf_scelto = None
        if scelta and scelta[0] in self.voci:
            conf, v = self.voci[scelta[0]]
            self.conf_scelto = conf
            if self.attuale != (conf, v):
                self._mostra(conf, v)
        elif scelta and scelta[0].startswith("f"):
            self.conf_scelto = self.rapporto.confronti[int(scelta[0][1:])]
        self.b_abbina.configure(state="normal" if self.modo_insieme and self.conf_scelto is not None
                                and self.conf_scelto.vecchio is not None else "disabled")

    def _cambia_abbinamento(self):
        conf = self.conf_scelto
        if conf is None or conf.vecchio is None:
            return
        vecchio = conf.vecchio.percorso
        candidati = cp.candidati_per(self.rapporto, vecchio)
        finestra = tk.Toplevel(self.r)
        finestra.title(f"A quale file nuovo corrisponde {os.path.basename(vecchio)}?")
        finestra.geometry("760x460")
        ttk.Label(finestra, padding=6, wraplength=720, justify="left",
                  text=f"File vecchio: {vecchio}\nScegli il file del progetto nuovo che è la sua "
                       f"versione nuova (in cima i più simili). Doppio clic o OK.").pack(fill="x")
        albero = ttk.Treeview(finestra, columns=("simile", "file"), show="headings")
        albero.heading("simile", text="Somiglianza", anchor="w")
        albero.heading("file", text="File del progetto nuovo", anchor="w")
        albero.column("simile", width=100, stretch=False)
        albero.column("file", width=600)
        albero.insert("", "end", iid="nessuno", values=("", "(nessuno: lascialo senza abbinamento)"))
        radice = self.rapporto.cartella_controllata
        for punteggio, percorso in candidati:
            albero.insert("", "end", iid=percorso, values=(f"{punteggio:.0%}",
                                                          cp.relativo(percorso, radice)))
        attuale = conf.nuovo.percorso if conf.nuovo is not None else "nessuno"
        if albero.exists(attuale):
            albero.selection_set(attuale)
            albero.see(attuale)
        albero.pack(fill="both", expand=True, padx=6)

        def ok(_evento=None):
            scelta = albero.selection()
            if not scelta:
                return
            self.abbinamenti[vecchio] = None if scelta[0] == "nessuno" else scelta[0]
            finestra.destroy()
            self.confronta()
        albero.bind("<Double-1>", ok)
        pulsanti = ttk.Frame(finestra, padding=6)
        pulsanti.pack(fill="x")
        ttk.Button(pulsanti, text="OK", command=ok).pack(side="right", padx=4)
        ttk.Button(pulsanti, text="Annulla", command=finestra.destroy).pack(side="right")

    # ------------------------------------------------------------ le due versioni

    def _mostra_guida(self):
        self.attuale = None
        self.titolo.configure(text="")
        self.info.configure(text="")
        for t in (self.txt_v, self.txt_n):
            t.delete("1.0", "end")
        self.txt_v.insert("1.0", GUIDA)
        self.intest_v.configure(text="VECCHIO")
        self.intest_n.configure(text="NUOVO")
        self.etichetta_blocco.configure(text="")
        self._aggiorna_pulsanti()

    def _mostra(self, conf, v, blocco=0):
        self.attuale = (conf, v)
        f = v.nuova or v.vecchia
        self.titolo.configure(text=f"{cp.TIPI[f.tipo]}{f.nome}   —   {cp.STATI[v.stato][1]}"
                                   f"   ({conf.nome})")
        info = f.descrizione or "(nessuna descrizione)"
        if v.stato == "descrizione":
            info = f"prima: {v.vecchia.descrizione or '-'}\nora: {v.nuova.descrizione or '-'}"
        if v.stato in ("firma", "valore"):
            info += f"\n{'firma' if v.stato == 'firma' else 'valore'}: {cp.cambio_firma(v).strip(' =')}"
        if v.nota:
            info += f"\n→ {v.nota}"
        if f.tipo == "classe":
            info += "\nQui c'è tutta la classe; per un metodo solo, sceglilo nell'elenco."
        self.info.configure(text=info)

        fv, fn = v.vecchia, v.nuova
        try:
            if fv and fn:
                rv, rn = cp.righe_confronto(conf.vecchio, fv, conf.nuovo, fn)
            else:
                rv = cp.testo_entita(conf.vecchio, fv) if fv and fv.inizio else \
                    (fv.sorgente.splitlines() if fv else [])
                rn = cp.testo_entita(conf.nuovo, fn) if fn and fn.inizio else \
                    (fn.sorgente.splitlines() if fn else [])
        except cp.ErroreModifica:
            rv = fv.sorgente.splitlines() if fv else []
            rn = fn.sorgente.splitlines() if fn else []
        numeri_v = fv is not None and bool(fv.inizio)
        numeri_n = fn is not None and bool(fn.inizio)

        for t in (self.txt_v, self.txt_n):
            t.delete("1.0", "end")
        self.righe_blocco, self.blocco_di_riga = {}, {}
        riga_mostrata, numero_blocco = 0, -1
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, rv, rn, autojunk=False).get_opcodes():
            if tag != "equal":
                numero_blocco += 1
                self.righe_blocco[numero_blocco] = riga_mostrata
            for k in range(max(i2 - i1, j2 - j1)):
                iv, jn = i1 + k, j1 + k
                sinistra = rv[iv] if iv < i2 else None
                destra = rn[jn] if jn < j2 else None
                self._riga(self.txt_v, sinistra, fv.inizio + iv if numeri_v and sinistra is not None
                           else None, tag != "equal", "tolta")
                self._riga(self.txt_n, destra, fn.inizio + jn if numeri_n and destra is not None
                           else None, tag != "equal", "aggiunta")
                if tag != "equal":
                    self.blocco_di_riga[riga_mostrata] = numero_blocco
                riga_mostrata += 1
        self.numero_blocchi = numero_blocco + 1
        sede_v = conf.nome.split(" → ")[0] if conf.vecchio else "(file non presente)"
        sede_n = conf.nome.split(" → ")[-1] if conf.nuovo else "(file non presente)"
        if fv and fv.inizio:
            sede_v += f"  righe {fv.inizio}–{fv.fine}"
        if fn and fn.inizio:
            sede_n += f"  righe {fn.inizio}–{fn.fine}"
        self.intest_v.configure(text=f"VECCHIO   {sede_v if fv else '— non c’è —'}")
        self.intest_n.configure(text=f"NUOVO   {sede_n if fn else '— non c’è —'}")
        self._scegli_blocco(blocco)

    def _riga(self, testo, contenuto, numero, diversa, tag_diversa):
        inizio = testo.index("end-1c")
        if contenuto is None:
            testo.insert("end", "\n", ("vuota",))
            return
        numero_testo = f"{numero:>5} " if numero is not None else "      "
        testo.insert("end", numero_testo, ("numero",))
        testo.insert("end", contenuto + "\n")
        if diversa:
            testo.tag_add(tag_diversa, inizio, f"{inizio} lineend+1c")

    def _scegli_blocco(self, numero):
        for t in (self.txt_v, self.txt_n):
            t.tag_remove("scelto", "1.0", "end")
            t.tag_remove("evidenziata", "1.0", "end")
        if not self.numero_blocchi:
            self.blocco = 0
            self.etichetta_blocco.configure(text="nessuna differenza")
        else:
            self.blocco = max(0, min(numero, self.numero_blocchi - 1))
            righe = [r for r, b in self.blocco_di_riga.items() if b == self.blocco]
            for t in (self.txt_v, self.txt_n):
                t.tag_add("scelto", f"{min(righe) + 1}.0", f"{max(righe) + 2}.0")
            self.txt_v.see(f"{min(righe) + 1}.0")
            self.txt_n.see(f"{min(righe) + 1}.0")
            self.etichetta_blocco.configure(text=f"blocco {self.blocco + 1} di {self.numero_blocchi}")
        self._aggiorna_pulsanti()

    def _vai_blocco(self, passo):
        if self.attuale and self.numero_blocchi:
            self._scegli_blocco((self.blocco + passo) % self.numero_blocchi)

    def _clic_testo(self, evento):
        riga = int(evento.widget.index(f"@{evento.x},{evento.y}").split(".")[0]) - 1
        if riga in self.blocco_di_riga:
            self._scegli_blocco(self.blocco_di_riga[riga])

    def _scorri_entrambi(self, *argomenti):
        self.txt_v.yview(*argomenti)
        self.txt_n.yview(*argomenti)

    def _sincronizza(self, testo, primo, ultimo):
        self.scorri.set(primo, ultimo)
        altro = self.txt_n if testo is self.txt_v else self.txt_v
        if abs(altro.yview()[0] - float(primo)) > 1e-9:
            altro.yview_moveto(primo)

    def _rotella(self, evento):
        if evento.num == 4:
            passo = -3
        elif evento.num == 5:
            passo = 3
        else:
            passo = -1 * (evento.delta // 120 if abs(evento.delta) >= 120 else evento.delta) * 3
        self.txt_v.yview_scroll(passo, "units")
        self.txt_n.yview_scroll(passo, "units")
        return "break"

    def _aggiorna_pulsanti(self):
        def stato(b, attivo):
            b.configure(state="normal" if attivo else "disabled")
        conf, v = self.attuale if self.attuale else (None, None)
        fv = v.vecchia if v else None
        fn = v.nuova if v else None
        entrambi = bool(fv and fn and fv.inizio and fn.inizio)
        blocchi = entrambi and getattr(self, "numero_blocchi", 0) > 0
        for b in (self.b_blocco_nuovo, self.b_blocco_vecchio, self.b_prec, self.b_succ):
            stato(b, blocchi)
        diversa = v is not None and v.stato != "uguale"
        stato(self.b_tutta_nuovo, bool(diversa and fv and fv.inizio and conf.nuovo))
        stato(self.b_tutta_vecchio, bool(diversa and fn and fn.inizio and conf.vecchio))
        stato(self.b_elimina, bool(fn and fn.inizio))
        stato(self.b_mod_nuovo, bool(fn and fn.inizio))
        stato(self.b_mod_vecchio, bool(fv and fv.inizio))
        stato(self.b_annulla, bool(self.annulla_pila))
        nel_progetto = bool(v is not None and conf.nuovo is not None and (fn or fv).tipo != "modulo")
        stato(self.b_collegamenti, nel_progetto)
        stato(self.b_rinomina, bool(nel_progetto and fn and fn.inizio))
        stato(self.b_adatta, bool(v is not None and v.stato == "firma" and fv.parametri is not None
                                  and fn.parametri is not None))
        if self.lavoro is not None:   # mentre confronta o aggiorna non si cambia niente
            for b in (self.b_blocco_nuovo, self.b_blocco_vecchio, self.b_tutta_nuovo,
                      self.b_tutta_vecchio, self.b_elimina, self.b_mod_nuovo, self.b_mod_vecchio,
                      self.b_annulla, self.b_collegamenti, self.b_rinomina, self.b_adatta,
                      self.b_abbina, self.b_confronta, self.b_esegui_n, self.b_esegui_v,
                      self.b_cerca, self.b_togli):
                stato(b, False)
        elif self.processo is None:
            for b in (self.b_confronta, self.b_esegui_n, self.b_esegui_v, self.b_cerca):
                stato(b, True)
        if self.lavoro is None:
            stato(self.b_togli, any(o.cambi for o in cp.scelte(self.occorrenze,
                                                                self.categorie_scelte())))
        if v is not None and v.stato == "rimossa":
            self.b_tutta_nuovo.configure(text="Rimetti nel nuovo  →")
        else:
            self.b_tutta_nuovo.configure(text="Copia tutta nel nuovo  →")
        if v is not None and v.stato == "aggiunta":
            self.b_tutta_vecchio.configure(text="←  Metti anche nel vecchio")
        else:
            self.b_tutta_vecchio.configure(text="←  Copia tutta nel vecchio")

    # ------------------------------------------------------------ modifiche

    def _scrivi(self, mod, righe, descrizione):
        errore = cp.errore_sintassi(righe, mod.percorso)
        if errore and not messagebox.askyesno(
                "Attenzione", f"Dopo questa modifica {os.path.basename(mod.percorso)} avrebbe un "
                              f"errore di sintassi ({errore}).\n\nSalvare lo stesso?"):
            return False
        try:
            with open(mod.percorso, "rb") as f:
                prima = f.read()
            copia = cp.scrivi_modulo(mod, righe)
        except OSError as e:
            messagebox.showerror("Salvataggio", f"Non riesco a salvare:\n{e}")
            return False
        self.annulla_pila.append(([(mod.percorso, prima)], descrizione))
        self.aggiorna([mod.percorso], messaggio=f"{descrizione}: salvato {mod.percorso}  "
                                                f"(copia di sicurezza in {copia})")
        return True

    def _prova(self, azione):
        try:
            return azione()
        except cp.ErroreModifica as e:
            messagebox.showerror("Non si può fare", str(e))
            return None

    def _copia_blocco(self, verso):
        if not self.attuale:
            return
        conf, v = self.attuale
        risultato = self._prova(lambda: cp.applica_blocco(conf.vecchio, v.vecchia, conf.nuovo,
                                                          v.nuova, self.blocco, verso))
        if risultato:
            mod, righe = risultato
            self._scrivi(mod, righe, f"blocco {self.blocco + 1} di '{v.nuova.nome}' copiato "
                                     f"nel {verso}")

    def _copia_tutta(self, verso):
        if not self.attuale:
            return
        conf, v = self.attuale
        da_mod, da_f, a_mod, a_f = (conf.vecchio, v.vecchia, conf.nuovo, v.nuova) if verso == "nuovo" \
            else (conf.nuovo, v.nuova, conf.vecchio, v.vecchia)
        if da_f.tipo == "classe" and a_f is not None and not messagebox.askyesno(
                "Classe intera", f"Viene sostituita tutta la classe '{da_f.nome}', con tutti i "
                                 f"suoi metodi.\nPer un metodo solo, sceglilo nell'elenco.\n\n"
                                 f"Continuare?"):
            return
        try:
            primo, _ = cp.piano_copia(da_mod, da_f, a_mod, a_f, con_dipendenze=False)
            dopo = cp.rianalizza(a_mod, primo.righe_intere[a_mod.percorso])
            voci, importi = cp.dipendenze_mancanti(da_mod, da_f, dopo)
        except cp.ErroreModifica as e:
            messagebox.showerror("Non si può fare", str(e))
            return
        con_dipendenze = False
        if voci or importi:
            elenco = "\n".join([f"  • {cp.TIPI[x.tipo]}{x.nome}" + (f" — {x.descrizione}" if
                                                                    x.descrizione else "")
                                for x in voci] + [f"  • {i}" for i in importi])
            risposta = messagebox.askyesnocancel(
                "Funzioni collegate",
                f"'{da_f.nome}' usa anche queste cose, che nel {verso} non ci sono:\n\n{elenco}\n\n"
                f"Sì = copia anche queste (al loro posto)\nNo = copia solo '{da_f.nome}'")
            if risposta is None:
                return
            con_dipendenze = risposta
        risultato = self._prova(lambda: cp.piano_copia(da_mod, da_f, a_mod, a_f, con_dipendenze))
        if risultato:
            piano, copiati = risultato
            self._scrivi(a_mod, piano.righe_intere[a_mod.percorso],
                         f"copiato nel {verso}: {', '.join(copiati)}")

    # ------------------------------------------------------------ cercare e togliere una parola

    def cerca(self, dopo=None):
        parola = self.var_parola.get().strip()
        if not parola or self.lavoro is not None:
            return
        if self.rapporto is None:   # prima si leggono i file
            self.confronta(dopo=lambda: self.cerca(dopo))
            return
        indice, commenti = self.rapporto.indice, self.var_commenti.get()

        def fine(occorrenze):
            self.occorrenze = occorrenze
            self.parola_cercata = parola
            self._riempi_risultati()
            if dopo:
                dopo()
        self._in_sottofondo("Ricerca", lambda av: cp.cerca(indice, parola, commenti, av), fine)

    def categorie_scelte(self):
        return {c for c, var in self.var_categorie.items() if var.get()}

    def _riempi_risultati(self):
        self.risultati.delete(*self.risultati.get_children())
        scelti = {id(o) for o in cp.scelte(self.occorrenze, self.categorie_scelte())}
        for i, o in enumerate(self.occorrenze):
            proposta = o.proposta
            if not o.cambi:
                tag = "guardare"
            elif id(o) in scelti:
                tag = o.certezza
            else:
                tag = "guardare"
                proposta = f"non toccato ({cp.CATEGORIE.get(o.categoria, o.categoria)} senza spunta)"
            dove = f"{cp.relativo(o.mod.percorso)}:{o.riga}"
            cosa = o.tipo + (f" in {o.dentro}" if o.dentro and o.tipo not in
                             ("funzione", "classe", "metodo", "costante") else "")
            self.risultati.insert("", "end", iid=str(i), tags=(tag,),
                                  values=(dove, cosa, o.trovato, proposta))
        da_togliere = sum(1 for o in self.occorrenze if o.cambi and id(o) in scelti)
        self.schede.tab(2, text=f"Cerca ({len(self.occorrenze)})" if self.occorrenze else "Cerca")
        if self.occorrenze:
            self.var_stato.set(f"'{self.var_parola.get().strip()}': trovata in "
                               f"{len(self.occorrenze)} punti; con le scelte di \"Togli da\" ne "
                               f"toglierei {da_togliere}, gli altri restano come sono.")
            self.schede.select(2)
        self._aggiorna_pulsanti()

    def _apri_risultato(self, _evento=None):
        scelta = self.risultati.selection()
        if scelta:
            o = self.occorrenze[int(scelta[0])]
            self.vai_a(o.mod.percorso, o.riga)
            self.schede.select(2)

    def togli(self):
        if not self.occorrenze or self.lavoro is not None:
            return
        piano = cp.piano_togli(self.occorrenze, self.parola_cercata, self.categorie_scelte())
        if not piano.cambi:
            messagebox.showinfo("Togli", "Con le scelte di \"Togli da\" non c'è niente che posso "
                                         "togliere da solo: cambia le spunte o sistema a mano.")
            return
        finestra = self._anteprima(piano, rifai_ricerca=True)
        return finestra

    # ------------------------------------------------------------ modifiche nel progetto

    def _voce_nel_progetto(self):
        """(modulo del nuovo, voce) su cui lavorare nel progetto nuovo."""
        conf, v = self.attuale
        f = v.nuova or v.vecchia
        return conf.nuovo, f

    def _collegamenti(self):
        if not self.attuale:
            return
        mod, f = self._voce_nel_progetto()
        try:
            riferimenti = cp.trova_riferimenti(self.rapporto.indice, mod, f)
            usati = cp.usati_da(self.rapporto.indice, mod, f) if f.nome in mod.funzioni else []
        except Exception as e:   # un file strano non deve chiudere la finestra
            messagebox.showerror("Collegamenti", f"Non riesco a cercare i collegamenti:\n{e}")
            return
        finestra = tk.Toplevel(self.r)
        finestra.title(f"Collegamenti di {f.nome}")
        finestra.geometry("1000x520")
        albero = ttk.Treeview(finestra, columns=("dove", "cosa", "riga"), selectmode="browse")
        for nome, testo, larghezza in (("#0", "", 200), ("dove", "Dove", 260), ("cosa", "Cosa", 160),
                                       ("riga", "Riga di codice", 500)):
            albero.heading(nome, text=testo, anchor="w")
            albero.column(nome, width=larghezza, stretch=nome == "riga")
        for certezza, colore in COLORI_CERTEZZA.items():
            albero.tag_configure(certezza, foreground=colore)
        destinazioni = {}
        usi = [r for r in riferimenti if r.tipo != "definizione"]
        radice = albero.insert("", "end", text=f"Dove viene usata ({len(usi)})", open=True)
        for i, r in enumerate(usi):
            cosa = r.tipo + ("" if r.certezza == cp.CERTO else f" ({r.certezza})")
            iid = albero.insert(radice, "end", text="", tags=(r.certezza,),
                                values=(f"{cp.relativo(r.mod.percorso)}:{r.riga}", cosa,
                                        r.testo_riga.strip()))
            destinazioni[iid] = (r.mod.percorso, r.riga)
        radice = albero.insert("", "end", text=f"Cosa usa ({len(usati)})", open=True)
        for nome, m, g in usati:
            iid = albero.insert(radice, "end", text=nome,
                                values=(f"{cp.relativo(m.percorso)}:{g.riga}", cp.TIPI[g.tipo].strip()
                                        or g.tipo, g.descrizione))
            destinazioni[iid] = (m.percorso, g.riga)
        albero.pack(fill="both", expand=True)
        ttk.Label(finestra, foreground="#777", padding=4,
                  text="Doppio clic per andare a quel punto. Verde = sicuro, giallo = probabile, "
                       "rosso = incerto (potrebbe essere un'altra cosa con lo stesso nome).").pack(fill="x")

        def vai(_evento=None):
            scelta = albero.selection()
            if scelta and scelta[0] in destinazioni:
                self.vai_a(*destinazioni[scelta[0]])
        albero.bind("<Double-1>", vai)

    def _rinomina(self):
        if not self.attuale:
            return
        conf, v = self.attuale
        mod, f = conf.nuovo, v.nuova
        nuovo_nome = simpledialog.askstring(
            "Rinomina ovunque", f"Nuovo nome per '{f.nome}'.\nCambia la definizione e tutti i punti "
                                f"del progetto che la usano (vedrai l'elenco prima di salvare).",
            initialvalue=f.nome_breve, parent=self.r)
        if not nuovo_nome or nuovo_nome.strip() == f.nome_breve:
            return
        nuovo_nome = nuovo_nome.strip()
        piano = self._prova(lambda: cp.piano_rinomina(self.rapporto.indice, mod, f, nuovo_nome))
        if piano:
            prefisso = f.nome.rpartition(".")[0]
            self._anteprima(piano, poi=(conf.nome, f"{prefisso}.{nuovo_nome}" if prefisso
                                        else nuovo_nome))

    def _adatta(self):
        if not self.attuale:
            return
        conf, v = self.attuale
        vecchi, nuovi = v.vecchia.parametri, v.nuova.parametri
        rinomine = cp.rinomine_parametri(vecchi, nuovi)
        gia = {rinomine.get(n, n) for n in vecchi.posizionali + vecchi.solo_nome}
        valori = {}
        for nome in nuovi.richiesti + nuovi.richiesti_nome:
            if nome in gia:
                continue
            valore = simpledialog.askstring(
                "Parametro nuovo", f"'{v.nuova.nome}' ha il parametro nuovo obbligatorio '{nome}'.\n"
                                   f"Che cosa passare nelle chiamate che già ci sono?\n"
                                   f"(scrivilo come in Python: 20, None, \"testo\", self.{nome} …)",
                initialvalue="None", parent=self.r)
            if valore is None:
                return
            valori[nome] = valore.strip() or "None"
        piano = self._prova(lambda: cp.piano_adatta_chiamate(self.rapporto.indice, conf.nuovo,
                                                             v.nuova, vecchi, valori))
        if piano is None:
            return
        if not piano.cambi and not piano.saltati:
            messagebox.showinfo("Adatta le chiamate", "Nessuna chiamata da cambiare.")
            return
        self._anteprima(piano, poi=(conf.nome, v.nuova.nome))

    def _conta_errori(self):
        return sum(1 for p in self.rapporto.problemi if p.gravita == cp.ERRORE) \
            if self.rapporto else 0

    def _anteprima(self, piano, poi=None, rifai_ricerca=False):
        """Mostra tutti i cambi, file per file, con una spunta; applica solo quelli spuntati."""
        finestra = tk.Toplevel(self.r)
        finestra.title(piano.titolo)
        finestra.geometry("1200x600")
        ttk.Label(finestra, padding=6, text=f"{piano.titolo}: {len(piano.cambi)} punti in "
                  f"{len({c.percorso for c in piano.cambi})} file. Clic sulla colonna ✔ (o barra "
                  f"spaziatrice) per togliere o rimettere un punto. Niente viene salvato finché "
                  f"non premi Applica.").pack(fill="x")
        cornice = ttk.Frame(finestra)
        cornice.pack(fill="both", expand=True)
        albero = ttk.Treeview(cornice, columns=("si", "dove", "cosa", "prima", "dopo"),
                              show="headings", selectmode="browse")
        for nome, testo, larghezza in (("si", "✔", 40), ("dove", "Dove", 220), ("cosa", "Cosa", 170),
                                       ("prima", "Prima", 360), ("dopo", "Dopo", 360)):
            albero.heading(nome, text=testo, anchor="w")
            albero.column(nome, width=larghezza, stretch=nome in ("prima", "dopo"))
        for certezza, colore in COLORI_CERTEZZA.items():
            albero.tag_configure(certezza, foreground=colore)
        barra = ttk.Scrollbar(cornice, orient="vertical", command=albero.yview)
        albero.configure(yscrollcommand=barra.set)
        albero.pack(side="left", fill="both", expand=True)
        barra.pack(side="right", fill="y")
        scelti = {}
        for i, c in enumerate(piano.cambi):
            scelti[str(i)] = c.certezza != cp.INCERTO
            cosa = c.descrizione + ("" if c.certezza == cp.CERTO else f" — {c.certezza}")
            albero.insert("", "end", iid=str(i), tags=(c.certezza,),
                          values=("✔" if scelti[str(i)] else "", f"{cp.relativo(c.percorso)}:{c.riga}",
                                  cosa, c.prima, c.dopo))

        def cambia(iid):
            if iid in scelti:
                scelti[iid] = not scelti[iid]
                albero.set(iid, "si", "✔" if scelti[iid] else "")
                conta.configure(text=f"{sum(scelti.values())} scelti")

        def clic(evento):
            if albero.identify_column(evento.x) == "#1":
                cambia(albero.identify_row(evento.y))
        albero.bind("<Button-1>", clic)
        albero.bind("<space>", lambda e: cambia(albero.focus()))
        if piano.saltati:
            ttk.Label(finestra, foreground="#b42318", padding=(6, 4), justify="left",
                      text="Da controllare a mano:\n" + "\n".join(f"  {d}: {m}" for d, m in
                                                                piano.saltati)).pack(fill="x")
        ttk.Label(finestra, foreground="#777", padding=(6, 2),
                  text="Verde = sicuro. Giallo = probabile. Rosso = incerto (potrebbe essere un'altra "
                       "cosa con lo stesso nome): non è spuntato, controllalo.").pack(fill="x")
        pulsanti = ttk.Frame(finestra, padding=6)
        pulsanti.pack(fill="x")
        conta = ttk.Label(pulsanti, text=f"{sum(scelti.values())} scelti")
        conta.pack(side="left")

        def applica():
            da_fare = [c for i, c in enumerate(piano.cambi) if scelti[str(i)]]
            if not da_fare:
                finestra.destroy()
                return
            try:
                prima = cp.applica_piano(piano, da_fare)
            except (cp.ErroreModifica, OSError) as e:
                messagebox.showerror("Non si può fare", str(e), parent=finestra)
                return
            finestra.destroy()
            self.annulla_pila.append((prima, piano.titolo))
            errori_prima = self._conta_errori()

            def controllo():
                nuovi = self._conta_errori() - errori_prima
                if nuovi > 0 and messagebox.askyesno(
                        "Attenzione", f"Dopo questa modifica il controllo trova {nuovi} errori "
                                      f"nuovi (li vedi nella scheda Problemi).\n\nAnnullare la "
                                      f"modifica e rimettere i file com'erano?"):
                    self.annulla()
                    return
                if rifai_ricerca:
                    self.cerca()
            self.aggiorna([p for p, _ in prima], poi=poi, dopo=controllo,
                          messaggio=f"{piano.titolo}: cambiati {len(da_fare)} punti in {len(prima)} "
                                    f"file (copie di sicurezza in .confronta_backup/; Annulla torna "
                                    f"indietro)")

        ttk.Button(pulsanti, text="Applica", command=applica).pack(side="right", padx=4)
        ttk.Button(pulsanti, text="Chiudi senza cambiare", command=finestra.destroy).pack(side="right")
        return finestra

    def _elimina(self):
        if not self.attuale:
            return
        conf, v = self.attuale
        f = v.nuova
        if not messagebox.askyesno("Elimina", f"Eliminare '{f.nome}' (righe {f.inizio}–{f.fine}) "
                                              f"da {conf.nuovo.percorso}?\n\nSi può annullare."):
            return
        risultato = self._prova(lambda: cp.elimina_entita(conf.nuovo, f))
        if risultato is not None:
            self._scrivi(conf.nuovo, risultato, f"'{f.nome}' eliminata dal nuovo")

    def _modifica(self, quale):
        if not self.attuale:
            return
        conf, v = self.attuale
        mod, f = (conf.nuovo, v.nuova) if quale == "nuovo" else (conf.vecchio, v.vecchia)
        finestra = tk.Toplevel(self.r)
        finestra.title(f"Modifica {f.nome} — {quale} — {os.path.basename(mod.percorso)}")
        finestra.geometry("900x600")
        ttk.Label(finestra, padding=6, foreground="#555",
                  text=f"{mod.percorso}, righe {f.inizio}–{f.fine}. Puoi incollare qui righe "
                       f"copiate dall'altra versione (selezionale e Ctrl+C).").pack(fill="x")
        cornice = ttk.Frame(finestra)
        cornice.pack(fill="both", expand=True)
        editor = tk.Text(cornice, wrap="none", font="TkFixedFont", undo=True)
        barra = ttk.Scrollbar(cornice, orient="vertical", command=editor.yview)
        editor.configure(yscrollcommand=barra.set)
        editor.pack(side="left", fill="both", expand=True)
        barra.pack(side="right", fill="y")
        editor.insert("1.0", "\n".join(mod.righe[f.inizio - 1:f.fine]))
        editor.edit_reset()

        def salva():
            nuove = editor.get("1.0", "end-1c").split("\n")
            try:
                cp.controlla_aggiornato(mod)
            except cp.ErroreModifica as e:
                messagebox.showerror("Non si può salvare", str(e), parent=finestra)
                return
            righe = mod.righe[:f.inizio - 1] + nuove + mod.righe[f.fine:]
            if self._scrivi(mod, righe, f"'{f.nome}' modificata a mano nel {quale}"):
                finestra.destroy()

        pulsanti = ttk.Frame(finestra, padding=6)
        pulsanti.pack(fill="x")
        ttk.Button(pulsanti, text="Salva", command=salva).pack(side="right", padx=4)
        ttk.Button(pulsanti, text="Chiudi senza salvare", command=finestra.destroy).pack(side="right")
        editor.focus_set()

    def annulla(self):
        if not self.annulla_pila or self.lavoro is not None:
            return
        file, descrizione = self.annulla_pila.pop()
        for percorso, contenuto in file:
            try:
                with open(percorso, "wb") as f:
                    f.write(contenuto)
            except OSError as e:
                messagebox.showerror("Annulla", f"Non riesco a ripristinare {percorso}:\n{e}")
                return
        self.aggiorna([p for p, _ in file], messaggio=f"Annullato: {descrizione}")

    # ------------------------------------------------------------ problemi e salti

    def _apri_problema(self, _evento=None):
        scelta = self.problemi.selection()
        if scelta:
            p = self.rapporto.problemi[int(scelta[0])]
            self.vai_a(os.path.abspath(p.file), p.riga)

    def vai_a(self, percorso, riga):
        """Mostra la funzione che contiene quella riga, con la riga evidenziata."""
        if not self.rapporto:
            return
        percorso = os.path.normcase(os.path.abspath(self._traduci(percorso)))
        moduli = list(self.rapporto.indice.values())
        for conf in self.rapporto.confronti:
            moduli += [m for m in (conf.nuovo, conf.vecchio) if m is not None]
        mod = next((m for m in moduli if os.path.normcase(m.percorso) == percorso), None)
        if mod is None:
            self.var_stato.set(f"{percorso} non è tra i file confrontati")
            return
        f = cp.entita_alla_riga(mod, riga)
        conf, voce = cp.trova_voce(self.rapporto, mod.percorso, f.nome) if f else (None, None)
        if voce is None or not self._seleziona(conf.nome, (voce.nuova or voce.vecchia).nome):
            self._mostra_contesto(mod, riga)
            return
        self.schede.select(0)
        lato = self.txt_n if conf.nuovo is mod else self.txt_v
        posizione = lato.search(rf"^ *{riga} ", "1.0", stopindex="end", regexp=True)
        if posizione:
            lato.tag_add("evidenziata", posizione, f"{posizione} lineend")
            lato.see(posizione)

    def _mostra_contesto(self, mod, riga):
        """Una riga fuori dalle funzioni: si mostrano le righe intorno."""
        self.attuale = None
        self.titolo.configure(text=f"{cp.relativo(mod.percorso)}, riga {riga}")
        self.info.configure(text="Codice fuori dalle funzioni (import, variabili, avvio).")
        for t in (self.txt_v, self.txt_n):
            t.delete("1.0", "end")
        self.intest_v.configure(text="VECCHIO")
        self.intest_n.configure(text=f"FILE   {mod.percorso}")
        da, a = max(1, riga - 15), min(len(mod.righe), riga + 15)
        for n in range(da, a + 1):
            self.txt_n.insert("end", f"{n:>5} ", ("numero",))
            self.txt_n.insert("end", mod.righe[n - 1] + "\n", ("evidenziata",) if n == riga else ())
        self.txt_n.see(f"{riga - da + 1}.0")
        self.numero_blocchi = 0
        self.etichetta_blocco.configure(text="")
        self._aggiorna_pulsanti()

    # ------------------------------------------------------------ esecuzione

    def esegui(self, quale):
        if self.processo is not None:
            return
        comando = self.var_comando.get().strip()
        percorsi = self._percorsi(self.var_nuovo if quale == "nuovo" else self.var_vecchio)
        if not comando or not percorsi:
            messagebox.showinfo("Esegui", "Scrivi il comando (es. python main.py) e scegli i file.")
            return
        if self.lavoro is not None:
            return
        if not self.rapporto:
            self.confronta(dopo=lambda: self.esegui(quale))
            return
        self._pulisci_copia()
        try:
            cartella, file, mappa = cp.dove_eseguire(self.rapporto, quale, percorsi[0])
        except (cp.ErroreModifica, OSError) as e:
            messagebox.showerror("Esegui", f"{e}\n\nCon i file vecchi sparsi, il vecchio si esegue in "
                                           f"una copia del progetto: scegli come Nuovo la cartella "
                                           f"del progetto (o scrivila in Progetto).")
            return
        self.mappa_esecuzione = mappa
        if mappa:
            self.copia_temporanea = cartella
        comando_vero = cp.prepara_comando(comando, file)
        self._salva_impostazioni()
        self.txt_out.delete("1.0", "end")
        self.txt_out.insert("end", f"$ {comando_vero}    (cartella {cartella})\n", ("comando",))
        if mappa:
            self.txt_out.insert("end", "(copia temporanea del progetto con i file vecchi al loro "
                                       "posto)\n", ("comando",))
        self.uscita, self.cartella_esecuzione = "", cartella
        self.fermato = False
        try:
            self.processo = cp.avvia(comando_vero, cartella)
        except OSError as e:
            self.txt_out.insert("end", f"Non riesco ad avviarlo: {e}\n", ("ko",))
            return
        self.inizio_esecuzione = time.time()
        for b in (self.b_esegui_n, self.b_esegui_v):
            b.configure(state="disabled")
        self.b_ferma.configure(state="normal")
        self.var_stato.set(f"Esecuzione del {quale} in corso…")
        threading.Thread(target=self._leggi_uscita, args=(self.processo, quale, comando_vero, cartella),
                         daemon=True).start()
        self.r.after(100, self._svuota_coda)

    def _leggi_uscita(self, processo, quale, comando, cartella):
        for riga in iter(processo.stdout.readline, b""):
            self.coda.put(("riga", riga.decode("utf-8", "replace")))
        processo.wait()
        self.coda.put(("fine", (quale, comando, cartella, processo.returncode)))

    def _svuota_coda(self):
        finito = False
        while not self.coda.empty():
            tipo, dato = self.coda.get()
            if tipo == "riga":
                self._scrivi_uscita(dato)
            else:
                finito = True
                self._fine_esecuzione(*dato)
        if not finito:
            self.r.after(100, self._svuota_coda)

    def _scrivi_uscita(self, riga):
        self.uscita += riga
        corrispondenza = cp.RIGA_TRACEBACK.search(riga)
        inizio = self.txt_out.index("end-1c")
        self.txt_out.insert("end", riga)
        if corrispondenza and self._nel_progetto(corrispondenza.group("file")):
            self.txt_out.tag_add("collegamento", inizio, f"{inizio} lineend")
        self.txt_out.see("end")

    def _traduci(self, percorso):
        """Un file della copia temporanea del vecchio diventa il file vecchio vero."""
        reale = os.path.normcase(os.path.realpath(percorso))
        if reale in self.mappa_esecuzione:
            return self.mappa_esecuzione[reale].percorso
        return percorso

    def _pulisci_copia(self):
        if self.copia_temporanea and os.path.basename(self.copia_temporanea).startswith(
                "confronta_vecchio_"):
            import shutil
            shutil.rmtree(self.copia_temporanea, ignore_errors=True)
        self.copia_temporanea = None
        self.mappa_esecuzione = {}

    def _chiudi(self):
        if self.processo is not None:
            cp.ferma(self.processo)
        self._pulisci_copia()
        self.r.destroy()

    def _nel_progetto(self, file):
        completo = self._traduci(os.path.join(self.cartella_esecuzione, file))
        completo = os.path.normcase(os.path.abspath(completo))
        if not self.rapporto:
            return False
        if any(os.path.normcase(m.percorso) == completo for m in self.rapporto.indice.values()):
            return True
        return any(m is not None and os.path.normcase(m.percorso) == completo
                   for c in self.rapporto.confronti for m in (c.vecchio, c.nuovo))

    def _fine_esecuzione(self, quale, comando, cartella, codice):
        self.processo = None
        for b in (self.b_esegui_n, self.b_esegui_v):
            b.configure(state="normal")
        self.b_ferma.configure(state="disabled")
        es = cp.Esecuzione(quale, comando, cartella, None if self.fermato else codice, self.uscita,
                           time.time() - self.inizio_esecuzione, mappa=self.mappa_esecuzione)
        spiegazione = cp.spiega_esecuzione(es, self.rapporto) if self.rapporto else []
        self.txt_out.insert("end", "\n")
        for i, riga in enumerate(spiegazione):
            tag = ("ok" if es.codice == 0 else "ko") if i == 0 else "spiega"
            self.txt_out.insert("end", f"→ {riga}\n", (tag,))
        self.txt_out.see("end")
        self.var_stato.set(f"Esecuzione del {quale}: {spiegazione[0] if spiegazione else 'finita'}"
                           f" ({es.durata:.1f} s)")
        # se si è fermato con un errore in un nostro file, mostra subito quel punto
        passi = [m for m in cp.RIGA_TRACEBACK.finditer(self.uscita)
                 if self._nel_progetto(m.group("file"))]
        if es.codice not in (0, None) and passi:
            ultimo = passi[-1]
            self.vai_a(os.path.join(cartella, ultimo.group("file")), int(ultimo.group("riga")))

    def ferma(self):
        if self.processo is not None:
            self.fermato = True
            cp.ferma(self.processo)

    def _apri_riga_uscita(self, evento):
        riga = self.txt_out.get(f"@{evento.x},{evento.y} linestart", f"@{evento.x},{evento.y} lineend")
        corrispondenza = cp.RIGA_TRACEBACK.search(riga)
        if corrispondenza:
            self.vai_a(os.path.join(self.cartella_esecuzione, corrispondenza.group("file")),
                       int(corrispondenza.group("riga")))
        return "break"


def avvia(vecchio=None, nuovo=None, comando=None):
    if os.name == "nt":
        try:   # testo nitido sugli schermi ad alta risoluzione di Windows
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    radice = tk.Tk()
    finestra = Finestra(radice, vecchio, nuovo, comando)
    radice.protocol("WM_DELETE_WINDOW", finestra._chiudi)
    radice.mainloop()
    return 0


if __name__ == "__main__":
    argomenti = sys.argv[1:]
    sys.exit(avvia(*argomenti[:3]) if len(argomenti) in (0, 2, 3) else print(__doc__) or 2)
