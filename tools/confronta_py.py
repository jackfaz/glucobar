"""Confronta due script Python (o due cartelle) e cerca cosa si è rotto.

Elenca le funzioni, le classi e i metodi di ogni file con la loro descrizione
(docstring, o il commento sopra la def), dice cosa è stato aggiunto, rimosso,
rinominato o cambiato, e poi cerca nel codice nuovo le cause tipiche di un guasto:

  * nomi usati ma non più definiti (funzioni rimosse o rinominate);
  * `from modulo import x` e `modulo.x` quando x non esiste più in quel modulo;
  * chiamate con argomenti che non vanno più bene per la firma nuova
    (parametro aggiunto, tolto o rinominato);
  * `self.metodo()` quando la classe non ha più quel metodo;
  * funzioni definite due volte nello stesso file (vale solo l'ultima);
  * numeri cambiati in un punto ma non negli altri (un limite da 16 a 20, mentre una
    lista ha ancora 16 elementi o un messaggio dice ancora "16").

Con --esegui avvia anche il programma e dice in quale file, riga e funzione si ferma,
e se quella funzione è cambiata rispetto alla versione vecchia. Con la finestra
(confronta_gui.py) si possono copiare funzioni intere o solo pezzi da una versione
all'altra; prima di ogni modifica viene salvata una copia in .confronta_backup/.

Usa solo la libreria standard: funziona senza internet, con Python 3.9 o successivo.

Uso:
  python confronta_py.py vecchio.py nuovo.py
  python confronta_py.py vecchia_cartella nuova_cartella
  python confronta_py.py --vecchi calcoli_vecchio.py "genera - Copia.py" --nuovi cartella_progetto
  python confronta_py.py calcoli_vecchio.py cartella_progetto
  python confronta_py.py vecchio.py nuovo.py --progetto cartella_del_progetto
  python confronta_py.py vecchio.py nuovo.py --html rapporto.html --apri
  python confronta_py.py vecchio.py nuovo.py --diff --solo-differenze
  python confronta_py.py vecchio.py nuovo.py --esegui "python {file}"
  python confronta_py.py vecchia nuova --esegui "python main.py" --timeout 120
  python confronta_py.py        (senza argomenti: apre la finestra, vedi confronta_gui.py)

Con due file controlla anche gli altri .py nella cartella del file nuovo (chi lo
importa); con --progetto controlla tutta la cartella indicata, sottocartelle comprese.
Esce con codice 1 se trova errori, 0 altrimenti.
"""

import argparse
import ast
import builtins
import difflib
import hashlib
import html
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tokenize
import warnings
import webbrowser
from collections import Counter
from dataclasses import dataclass, field

CARTELLE_IGNORATE = {".git", ".hg", ".svn", "__pycache__", "venv", ".venv", "env", ".env",
                     "build", "dist", "node_modules", "site-packages", "dist-packages", ".tox",
                     ".nox", ".mypy_cache", ".pytest_cache", ".idea", ".vscode",
                     "python_embeded", "python_embedded"}


def relativo(percorso, base=None):
    """Il percorso relativo, per mostrarlo. Su Windows tra dischi diversi (C: e H:) un percorso
    relativo non esiste: allora quello completo."""
    try:
        return os.path.relpath(percorso, base) if base else os.path.relpath(percorso)
    except ValueError:
        return os.path.abspath(percorso)


def dentro(percorso, cartella):
    """True se il percorso sta nella cartella (o è la cartella), anche con dischi diversi."""
    if not cartella:
        return False
    p = os.path.normcase(os.path.abspath(percorso))
    c = os.path.normcase(os.path.abspath(cartella))
    return p == c or p.startswith(c.rstrip("\\/") + os.sep)


def comune(cartelle):
    """La cartella comune a tutte, o None (es. su dischi diversi)."""
    cartelle = [os.path.abspath(c) for c in cartelle]
    if not cartelle:
        return None
    try:
        return os.path.commonpath(cartelle)
    except ValueError:
        return None


def moduli_standard():
    """I nomi dei moduli della libreria standard (math, types, json…): mai file del progetto."""
    if not hasattr(moduli_standard, "nomi"):
        nomi = set(getattr(sys, "stdlib_module_names", ())) | set(sys.builtin_module_names)
        if not getattr(sys, "stdlib_module_names", None):   # Python 3.9
            import sysconfig
            cartella = sysconfig.get_paths()["stdlib"]
            for voce in os.listdir(cartella):
                nome, est = os.path.splitext(voce)
                if est == ".py" or (not est and os.path.isdir(os.path.join(cartella, voce))):
                    nomi.add(nome)
        nomi.discard("__main__")
        moduli_standard.nomi = nomi
    return moduli_standard.nomi


SEGNI_DI_PROGETTO = (".git", "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")


class Interrotto(Exception):
    """Il confronto è stato fermato da chi lo usa."""
DECORATORI_SICURI = {"staticmethod", "classmethod", "cache", "lru_cache",
                     "functools.cache", "functools.lru_cache"}
NOMI_MODULO = {"__name__", "__file__", "__doc__", "__spec__", "__loader__", "__package__",
               "__builtins__", "__path__", "__annotations__", "__class__", "__dict__",
               "__qualname__", "__module__", "__cached__"}
NOMI_PREDEFINITI = set(dir(builtins)) | NOMI_MODULO

ERRORE, ATTENZIONE, VERIFICARE = "ERRORE", "ATTENZIONE", "DA VERIFICARE"
ORDINE_GRAVITA = {ERRORE: 0, ATTENZIONE: 1, VERIFICARE: 2}


# ---------------------------------------------------------------- modello dei dati

@dataclass
class Parametri:
    """Cosa accetta una funzione, per controllare le chiamate."""
    posizionali: list
    solo_posizionali: list
    richiesti: list
    solo_nome: list
    richiesti_nome: list
    var_pos: bool
    var_nome: bool

    @classmethod
    def da_ast(cls, args, salta_primo=False):
        pos = [a.arg for a in args.posonlyargs + args.args]
        solo_pos = [a.arg for a in args.posonlyargs]
        richiesti = pos[:len(pos) - len(args.defaults)]
        if salta_primo and pos:
            pos, solo_pos, richiesti = pos[1:], solo_pos[1:], richiesti[1:]
        solo_nome = [a.arg for a in args.kwonlyargs]
        richiesti_nome = [a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is None]
        return cls(pos, solo_pos, richiesti, solo_nome, richiesti_nome,
                   args.vararg is not None, args.kwarg is not None)


@dataclass
class Funzione:
    """Una funzione, classe, metodo o costante. corpo (codice normalizzato, per riconoscere le
    rinomine), impronta (cambia se cambia il codice), sorgente (testo, per il diff) e numeri
    (Counter dei numeri scritti nel codice) si calcolano solo quando servono: in un progetto
    grande servono solo per i file confrontati."""
    nome: str              # "funzione", "Classe" o "Classe.metodo"
    tipo: str              # funzione, metodo, classe, costante, modulo
    firma: str
    descrizione: str
    riga: int
    decoratori: list
    parametri: object = None   # Parametri, o None se non si possono controllare le chiamate
    inizio: int = 0            # prima riga nel file, compresi decoratori e commenti sopra
    fine: int = 0              # ultima riga nel file
    rientro: str = ""          # spazi prima della def
    nodo: object = field(default=None, repr=False, compare=False)
    righe: object = field(default=None, repr=False, compare=False)

    def __getattr__(self, nome):
        if nome in ("corpo", "impronta", "sorgente", "numeri") and "nodo" in self.__dict__:
            completa_funzione(self)
            return self.__dict__[nome]
        raise AttributeError(nome)

    @property
    def nome_breve(self):
        return self.nome.rsplit(".", 1)[-1]


def completa_funzione(f):
    """Calcola corpo, impronta, sorgente e numeri dal nodo."""
    n, righe = f.nodo, f.righe
    if f.tipo == "modulo":   # n è l'elenco delle istruzioni fuori dalle funzioni
        corpo = "\n".join(ast.unparse(s) for s in n)
        f.corpo, f.impronta = corpo, impronta(corpo)
        f.sorgente = "\n".join(segmento(righe, s) for s in n)
        f.numeri = numeri_in(n)
    elif f.tipo == "classe":
        resto = [s for s in senza_docstring(n.body)
                 if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        corpo = "\n".join(ast.unparse(s) for s in resto)
        f.corpo, f.impronta = corpo, impronta("\n".join(f.decoratori) + f.firma + corpo)
        f.sorgente = "\n".join(righe[n.lineno - 1:n.lineno]) + "\n" + corpo
        f.numeri = numeri_in(resto)
    elif f.tipo == "costante":
        valore = ast.unparse(n.value)
        f.corpo, f.impronta = valore, impronta(valore)
        f.sorgente = segmento(righe, n)
        f.numeri = numeri_in([n.value])
    else:
        corpo = "\n".join(ast.unparse(s) for s in senza_docstring(n.body))
        f.corpo, f.impronta = corpo, impronta("\n".join(f.decoratori) + f.firma + corpo)
        f.sorgente = segmento(righe, n)
        f.numeri = numeri_in([n])


@dataclass
class Classe:
    nome: str
    basi: list
    metodi: dict
    attributi: set
    dinamica: bool         # ha __getattr__ / __getattribute__


@dataclass
class Modulo:
    percorso: str
    nome: str              # nome con i punti, es. "pacchetto.modulo"
    righe: list = field(default_factory=list)
    albero: object = None
    errore: str = ""
    riga_errore: int = 0
    funzioni: dict = field(default_factory=dict)
    classi: dict = field(default_factory=dict)
    nomi_globali: set = field(default_factory=set)
    dinamico: bool = False     # import *, __getattr__ di modulo o globals(): nomi non certi
    duplicati: list = field(default_factory=list)
    legami: dict = field(default_factory=dict)        # nome -> quante volte è assegnato nel file
    legami_modulo: dict = field(default_factory=dict)  # nome -> quante def/class di modulo
    codifica: str = "utf-8"
    a_capo: str = "\n"
    finale_a_capo: bool = True
    nodi: list = field(default_factory=list)   # tutti i nodi dell'albero, calcolati una volta

    @property
    def pacchetto(self):
        if os.path.basename(self.percorso) == "__init__.py":
            return self.nome
        return self.nome.rpartition(".")[0]


@dataclass
class Problema:
    gravita: str
    file: str
    riga: int
    messaggio: str
    vicino: bool = True   # nel progetto dei file confrontati (o in un file che li usa)


@dataclass
class Voce:
    stato: str     # uguale, modificata, firma, descrizione, aggiunta, rimossa
    vecchia: object
    nuova: object
    nota: str = ""


@dataclass
class ConfrontoFile:
    nome: str
    vecchio: object
    nuovo: object
    voci: list = field(default_factory=list)
    abbinamento: str = ""      # perché questo vecchio va con questo nuovo

    def conta(self, stato):
        return sum(1 for v in self.voci if v.stato == stato)

    @property
    def cambiato(self):
        return (self.vecchio is None or self.nuovo is None
                or any(v.stato != "uguale" for v in self.voci)
                or bool(self.vecchio.errore) != bool(self.nuovo.errore))


# ---------------------------------------------------------------- lettura dei file

def leggi(percorso, dettagli=False):
    """Il testo del file; con dettagli anche codifica, tipo di a capo e a capo finale."""
    with open(percorso, "rb") as f:
        dati = f.read()
    try:
        codifica = tokenize.detect_encoding(io.BytesIO(dati).readline)[0]
        testo = dati.decode(codifica)
    except (SyntaxError, UnicodeDecodeError, LookupError):
        codifica, testo = "latin-1", dati.decode("latin-1")
    if codifica == "utf-8-sig":
        testo = testo.lstrip("\ufeff")
    a_capo = "\r\n" if "\r\n" in testo else "\n"
    finale = testo.endswith(("\n", "\r"))
    testo = testo.replace("\r\n", "\n").replace("\r", "\n")
    return (testo, codifica, a_capo, finale) if dettagli else testo


def dividi_righe(testo):
    """Le righe come le conta Python (solo \\n: splitlines() taglierebbe anche altri caratteri)."""
    righe = testo.split("\n")
    if righe and righe[-1] == "":
        righe.pop()
    return righe


def segmento(righe, nodo):
    """Il testo di un nodo (come ast.get_source_segment, ma senza rileggere tutto il file)."""
    if getattr(nodo, "end_lineno", None) is None or nodo.end_lineno > len(righe):
        return ""
    r1, r2 = nodo.lineno - 1, nodo.end_lineno - 1
    if r1 == r2:
        return righe[r1].encode("utf-8")[nodo.col_offset:nodo.end_col_offset].decode("utf-8", "replace")
    primo = righe[r1].encode("utf-8")[nodo.col_offset:].decode("utf-8", "replace")
    ultimo = righe[r2].encode("utf-8")[:nodo.end_col_offset].decode("utf-8", "replace")
    return "\n".join([primo] + righe[r1 + 1:r2] + [ultimo])


def descrizione_di(nodo, righe):
    doc = ast.get_docstring(nodo)
    if doc:
        paragrafo = doc.strip().split("\n\n")[0]
        return " ".join(r.strip() for r in paragrafo.splitlines())
    inizio = min([nodo.lineno] + [d.lineno for d in nodo.decorator_list]) - 2
    commenti = []
    while inizio >= 0 and righe[inizio].strip().startswith("#"):
        commenti.insert(0, righe[inizio].strip().lstrip("#").strip())
        inizio -= 1
    if commenti:
        return " ".join(c for c in commenti if c)
    if nodo.body:  # commenti all'inizio del corpo, prima della prima istruzione
        i = nodo.body[0].lineno - 2
        while i >= nodo.lineno and righe[i].strip().startswith("#"):
            commenti.insert(0, righe[i].strip().lstrip("#").strip())
            i -= 1
        if commenti:
            return " ".join(c for c in commenti if c)
    return ""


def nome_decoratore(d):
    if isinstance(d, ast.Call):
        d = d.func
    return ast.unparse(d)


def senza_docstring(corpo):
    if (corpo and isinstance(corpo[0], ast.Expr) and isinstance(corpo[0].value, ast.Constant)
            and isinstance(corpo[0].value.value, str)):
        return corpo[1:]
    return corpo


def impronta(testo):
    return hashlib.sha1(testo.encode("utf-8")).hexdigest()


def numeri_in(nodi):
    numeri = Counter()
    for nodo in nodi:
        for n in ast.walk(nodo):
            if isinstance(n, ast.Constant) and type(n.value) in (int, float):
                numeri[n.value] += 1
            elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) \
                    and isinstance(n.operand, ast.Constant) and type(n.operand.value) in (int, float):
                numeri[-n.operand.value] += 1
                numeri[n.operand.value] -= 1
    return +numeri


def estensione(nodo, righe):
    """(prima riga, ultima riga, rientro): decoratori e commenti attaccati sopra compresi."""
    inizio = min([nodo.lineno] + [d.lineno for d in getattr(nodo, "decorator_list", [])])
    while inizio > 1 and righe[inizio - 2].strip().startswith("#"):
        inizio -= 1
    riga = righe[nodo.lineno - 1]
    return inizio, nodo.end_lineno, riga[:len(riga) - len(riga.lstrip())]


def crea_funzione(nodo, nome, tipo, righe, sorgente, in_classe):
    decoratori = [nome_decoratore(d) for d in nodo.decorator_list]
    firma = f"({ast.unparse(nodo.args)})"
    if nodo.returns is not None:
        firma += f" -> {ast.unparse(nodo.returns)}"
    if isinstance(nodo, ast.AsyncFunctionDef):
        firma = "async " + firma
    parametri = None
    if all(d in DECORATORI_SICURI for d in decoratori):
        statico = "staticmethod" in decoratori
        parametri = Parametri.da_ast(nodo.args, salta_primo=in_classe and not statico)
    return Funzione(nome, tipo, firma, descrizione_di(nodo, righe), nodo.lineno, decoratori,
                    parametri, *estensione(nodo, righe), nodo=nodo, righe=righe)


def crea_classe(nodo, nome, righe, sorgente):
    basi = [ast.unparse(b) for b in nodo.bases]
    decoratori = [nome_decoratore(d) for d in nodo.decorator_list]
    firma = f"({', '.join(basi + [ast.unparse(k) for k in nodo.keywords])})" if basi or nodo.keywords else ""
    return Funzione(nome, "classe", firma, descrizione_di(nodo, righe), nodo.lineno, decoratori,
                    None, *estensione(nodo, righe), nodo=nodo, righe=righe)


COSTANTE = re.compile(r"^_*[A-Z][A-Z0-9_]*$")
CODICE_SCIOLTO = "(codice fuori dalle funzioni)"


def crea_costante(stmt, prefisso, righe, sorgente):
    """NOME_IN_MAIUSCOLO = valore, nel modulo o in una classe."""
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        bersaglio = stmt.targets[0]
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        bersaglio = stmt.target
    else:
        return None
    if not isinstance(bersaglio, ast.Name) or not COSTANTE.match(bersaglio.id):
        return None
    valore = ast.unparse(stmt.value)
    breve = valore if len(valore) <= 70 else valore[:67] + "..."
    descrizione = ""
    coda = righe[stmt.end_lineno - 1][stmt.end_col_offset:].strip() if stmt.end_col_offset else ""
    if coda.startswith("#"):
        descrizione = coda.lstrip("#").strip()
    else:
        i, commenti = stmt.lineno - 2, []
        while i >= 0 and righe[i].strip().startswith("#"):
            commenti.insert(0, righe[i].strip().lstrip("#").strip())
            i -= 1
        descrizione = " ".join(c for c in commenti if c)
    return Funzione(prefisso + bersaglio.id, "costante", f" = {breve}", descrizione, stmt.lineno,
                    [], None, *estensione(stmt, righe), nodo=stmt, righe=righe)


def blocchi_figli(stmt):
    """I blocchi di istruzioni dentro if/try/with/for/while/match (non def né class)."""
    for nome in ("body", "orelse", "finalbody"):
        blocco = getattr(stmt, nome, None)
        if isinstance(blocco, list) and blocco and isinstance(blocco[0], ast.stmt):
            yield blocco
    for h in getattr(stmt, "handlers", []) or []:
        yield h.body
    for c in getattr(stmt, "cases", []) or []:
        yield c.body


def nomi_assegnati(nodo):
    """Nomi assegnati da un'istruzione di modulo, senza entrare in def, class e lambda."""
    trovati = set()
    da_visitare = [nodo]
    while da_visitare:
        n = da_visitare.pop()
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            trovati.add(n.id)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                if a.name != "*":
                    trovati.add(a.asname or a.name.split(".")[0])
        elif isinstance(n, ast.ExceptHandler) and n.name:
            trovati.add(n.name)
        elif type(n).__name__ in ("MatchAs", "MatchStar") and getattr(n, "name", None):
            trovati.add(n.name)
        elif type(n).__name__ == "MatchMapping" and getattr(n, "rest", None):
            trovati.add(n.rest)
        for figlio in ast.iter_child_nodes(n):
            if not isinstance(figlio, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                                       ast.Lambda)):
                da_visitare.append(figlio)
    return trovati


def conta_legami(nodi):
    """Per ogni nome, quante volte viene assegnato in tutto il file (in qualsiasi funzione)."""
    conta = {}

    def aggiungi(nome):
        conta[nome] = conta.get(nome, 0) + 1

    for n in nodi:
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            aggiungi(n.id)
        elif isinstance(n, ast.arg):
            aggiungi(n.arg)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not isinstance(getattr(n, "_padre", None), ast.ClassDef):
                aggiungi(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                if a.name != "*":
                    aggiungi(a.asname or a.name.split(".")[0])
        elif isinstance(n, ast.ExceptHandler) and n.name:
            aggiungi(n.name)
        elif type(n).__name__ in ("MatchAs", "MatchStar", "TypeVar", "ParamSpec",
                                  "TypeVarTuple") and getattr(n, "name", None):
            aggiungi(n.name)
        elif type(n).__name__ == "MatchMapping" and getattr(n, "rest", None):
            aggiungi(n.rest)
    return conta


def analizza(percorso, nome_modulo, testo=None):
    """Legge un file .py (o il testo dato) e ne ricava funzioni, classi e nomi definiti."""
    mod = Modulo(os.path.abspath(percorso), nome_modulo)
    try:
        if testo is None:
            sorgente, mod.codifica, mod.a_capo, mod.finale_a_capo = leggi(percorso, dettagli=True)
        else:
            sorgente = testo
    except OSError as e:
        mod.errore = f"impossibile leggere il file: {e}"
        return mod
    mod.righe = dividi_righe(sorgente)
    try:
        with warnings.catch_warnings():   # es. "invalid escape sequence" nei file degli altri
            warnings.simplefilter("ignore")
            mod.albero = ast.parse(sorgente, filename=percorso)
    except (SyntaxError, ValueError) as e:
        mod.errore = f"errore di sintassi: {getattr(e, 'msg', e)}"
        mod.riga_errore = getattr(e, "lineno", 0) or 0
        return mod
    nodi = [mod.albero]   # un solo giro sull'albero: elenco dei nodi e padre di ognuno
    for n in nodi:
        for figlio in ast.iter_child_nodes(n):
            figlio._padre = n
            nodi.append(figlio)
    mod.nodi = nodi
    mod.legami = conta_legami(nodi)
    mod.dinamico = "globals()" in sorgente

    def visita(blocco, prefisso, classe):
        visti, costanti_viste, voluti = {}, set(), set()
        for stmt in blocco:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                nome = prefisso + stmt.name
                duplicato = stmt.name in visti and not ridefinizione_voluta(stmt) \
                    and stmt.name not in voluti
                if ridefinizione_voluta(stmt) or any(nome_decoratore(d) in ("property", "overload",
                                                                             "typing.overload",
                                                                             "functools.singledispatch",
                                                                             "singledispatch")
                                                     for d in stmt.decorator_list):
                    voluti.add(stmt.name)
                if duplicato:
                    mod.duplicati.append((nome, visti[stmt.name], stmt.lineno))
                visti[stmt.name] = stmt.lineno
                if classe is None and not prefisso:
                    mod.nomi_globali.add(stmt.name)
                    mod.legami_modulo[stmt.name] = mod.legami_modulo.get(stmt.name, 0) + 1
                    if stmt.name == "__getattr__":
                        mod.dinamico = True
                if isinstance(stmt, ast.ClassDef):
                    voce = crea_classe(stmt, nome, mod.righe, sorgente)
                    info = Classe(nome, [ast.unparse(b) for b in stmt.bases], {}, set(),
                                  bool(stmt.keywords))
                    for s in stmt.body:
                        if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            info.attributi |= nomi_assegnati(s)
                    for a in ast.walk(stmt):
                        if isinstance(a, ast.Attribute) and isinstance(a.ctx, ast.Store):
                            info.attributi.add(a.attr)
                    _salva(voce, duplicato)
                    mod.classi[nome] = info
                    visita(stmt.body, nome + ".", info)
                    voce.parametri = parametri_classe(stmt, info)
                elif classe is not None:
                    f = crea_funzione(stmt, nome, "metodo", mod.righe, sorgente, True)
                    _salva(f, duplicato)
                    classe.metodi[stmt.name] = f
                    if stmt.name in ("__getattr__", "__getattribute__"):
                        classe.dinamica = True
                else:
                    _salva(crea_funzione(stmt, nome, "funzione", mod.righe, sorgente, False), duplicato)
            else:
                costante = crea_costante(stmt, prefisso, mod.righe, sorgente)
                if costante is not None:   # assegnata due volte: vale l'ultima, come in Python
                    _salva(costante, costante.nome in costanti_viste)
                    costanti_viste.add(costante.nome)
                if classe is None and not prefisso:
                    mod.nomi_globali |= nomi_assegnati(stmt)
                    if isinstance(stmt, ast.ImportFrom) and any(a.name == "*" for a in stmt.names):
                        mod.dinamico = True
                for sotto in blocchi_figli(stmt):
                    visita(sotto, prefisso, classe)

    def _salva(voce, duplicato):
        # nello stesso blocco l'ultima def vince; in rami diversi (if/else) si tiene la prima
        if duplicato or voce.nome not in mod.funzioni:
            mod.funzioni[voce.nome] = voce

    visita(mod.albero.body, "", None)
    sciolto = [s for s in senza_docstring(mod.albero.body)
               if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
               and crea_costante(s, "", mod.righe, sorgente) is None]
    if sciolto:
        sciolta = Funzione(
            CODICE_SCIOLTO, "modulo", "", "import, variabili e codice eseguito all'avvio del file",
            sciolto[0].lineno, [], nodo=sciolto, righe=mod.righe)
        mod.funzioni = {CODICE_SCIOLTO: sciolta, **mod.funzioni}
    for n in mod.nodi:  # `global x` in una funzione crea x nel modulo
        if isinstance(n, ast.Global):
            mod.nomi_globali.update(n.names)
    return mod


def ridefinizione_voluta(stmt):
    """@x.setter, @x.getter, @x.deleter, @overload, @x.register: definire di nuovo lo stesso
    nome è il modo normale di scriverli, non un errore."""
    for d in getattr(stmt, "decorator_list", []):
        testo = nome_decoratore(d)
        if testo in ("overload", "typing.overload") or testo.endswith(".register") or (
                isinstance(d if not isinstance(d, ast.Call) else d.func, ast.Attribute)
                and testo.split(".")[0] == stmt.name):
            return True
    return False


def parametri_classe(nodo, info):
    """Cosa si passa a Classe(...): i parametri di __init__, se si possono sapere."""
    if nodo.decorator_list or nodo.keywords or "__new__" in info.metodi:
        return None
    if "__init__" in info.metodi:
        return info.metodi["__init__"].parametri
    return None


# ---------------------------------------------------------------- confronto

def confronta_moduli(nome, vecchio, nuovo):
    conf = ConfrontoFile(nome, vecchio, nuovo)
    vecchie = vecchio.funzioni if vecchio else {}
    nuove = nuovo.funzioni if nuovo else {}
    for chiave, fn in nuove.items():
        fv = vecchie.get(chiave)
        if fv is None:
            conf.voci.append(Voce("aggiunta", None, fn))
        elif fv.tipo == "costante" and fv.impronta != fn.impronta:
            conf.voci.append(Voce("valore", fv, fn))
        elif fv.firma != fn.firma:
            compatibile = firma_compatibile(fv.parametri, fn.parametri)
            conf.voci.append(Voce("firma", fv, fn, "compatibile: le chiamate scritte per la firma "
                                                   "vecchia funzionano ancora" if compatibile else ""))
        elif fv.impronta != fn.impronta:
            conf.voci.append(Voce("modificata", fv, fn))
        elif fv.descrizione != fn.descrizione:
            conf.voci.append(Voce("descrizione", fv, fn))
        else:
            conf.voci.append(Voce("uguale", fv, fn))
    # le rimosse vanno dove erano prima: dopo l'ultima voce precedente ancora presente
    posizione = {(v.nuova or v.vecchia).nome: i for i, v in enumerate(conf.voci)}
    inserite, precedente = [], None
    for chiave, fv in vecchie.items():
        if chiave in nuove:
            precedente = chiave
        else:
            dopo = posizione[precedente] if precedente is not None else -1
            inserite.append((dopo, len(inserite), Voce("rimossa", fv, None)))
    for dopo, _, voce in sorted(inserite, key=lambda x: (x[0], x[1]), reverse=True):
        conf.voci.insert(dopo + 1, voce)
    trova_rinomine(conf.voci)
    return conf


def firma_compatibile(vecchi, nuovi):
    """True se ogni chiamata valida per la firma vecchia va bene anche per quella nuova
    (per esempio quando si aggiunge solo un parametro con un valore predefinito)."""
    if vecchi is None or nuovi is None:
        return False
    for i, nome in enumerate(vecchi.posizionali):
        if i < len(nuovi.posizionali):
            if nuovi.posizionali[i] != nome:
                return False
        elif not (nuovi.var_pos and nuovi.var_nome):
            return False
    for nome in vecchi.solo_nome:
        if nome not in nuovi.posizionali + nuovi.solo_nome and not nuovi.var_nome:
            return False
    if not set(nuovi.richiesti + nuovi.richiesti_nome) <= set(vecchi.richiesti + vecchi.richiesti_nome):
        return False
    if any(n in nuovi.solo_posizionali and n not in vecchi.solo_posizionali
           for n in vecchi.posizionali):
        return False
    return (nuovi.var_pos or not vecchi.var_pos) and (nuovi.var_nome or not vecchi.var_nome)


def simile(a, b):
    if a.tipo != b.tipo or a.tipo == "modulo":
        return 0.0
    if a.impronta == b.impronta or (a.corpo and a.corpo == b.corpo):
        return 1.0
    if not a.corpo or not b.corpo:
        return 0.0
    m = difflib.SequenceMatcher(None, a.corpo, b.corpo, autojunk=False)
    if m.real_quick_ratio() < 0.8 or m.quick_ratio() < 0.8:
        return 0.0
    return m.ratio()


def trova_rinomine(voci, altro_file=None):
    """Una funzione rimossa e una aggiunta con lo stesso codice: forse è una rinomina."""
    rimosse = [v for v in voci if v.stato == "rimossa"]
    aggiunte = [v for v in voci if v.stato == "aggiunta"]
    for r in rimosse:
        migliore, punteggio = None, 0.8
        for a in aggiunte:
            s = simile(r.vecchia, a.nuova)
            if s >= punteggio:
                migliore, punteggio = a, s
        if migliore:
            dove = f" in {altro_file}" if altro_file else ""
            r.nota = f"forse rinominata in '{migliore.nuova.nome}'{dove}"
            migliore.nota = f"forse è '{r.vecchia.nome}' rinominata"


# ---------------------------------------------------------------- indice del progetto

def nome_modulo_da_percorso(relativo):
    parti = relativo.replace("\\", "/").split("/")
    parti[-1] = parti[-1][:-3]
    if parti[-1] == "__init__":
        parti.pop()
    return ".".join(p for p in parti if p) or "__init__"


def file_python(cartella):
    for radice, cartelle, files in os.walk(cartella):
        cartelle[:] = sorted(c for c in cartelle
                             if c not in CARTELLE_IGNORATE and not c.endswith(".egg-info")
                             and not c.startswith(".")
                             and not os.path.exists(os.path.join(radice, c, "pyvenv.cfg")))
        for f in sorted(files):
            if f.endswith(".py"):
                completo = os.path.join(radice, f)
                yield completo, os.path.relpath(completo, cartella)


class Indice(dict):
    """I moduli del progetto per nome, con le tabelle per risolvere gli import in fretta.
    radice: la cartella da cui sono calcolati i nomi con i punti (es. pacchetto.modulo)."""

    def __init__(self, *args, radice=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.radice = os.path.abspath(radice) if radice else None

    def __setitem__(self, chiave, valore):
        super().__setitem__(chiave, valore)
        self._tabelle = None

    def tabelle(self):
        if getattr(self, "_tabelle", None) is None:
            per_ultimo, pacchetti, basi = {}, set(), set()
            for k, m in self.items():
                per_ultimo.setdefault(k.rsplit(".", 1)[-1], []).append(k)
                if os.path.basename(m.percorso) == "__init__.py":
                    pacchetti.add(os.path.dirname(m.percorso))
                for n in m.nodi:
                    if isinstance(n, ast.ClassDef):
                        basi.update(ast.unparse(b).rsplit(".", 1)[-1] for b in n.bases)
            self._tabelle = (per_ultimo, pacchetti, basi)
        return self._tabelle

    def prefisso(self, cartella):
        """Il nome con i punti di una cartella dentro la radice ("" per la radice, None fuori)."""
        if not self.radice or not dentro(cartella, self.radice):
            return None
        rel = os.path.relpath(cartella, self.radice)
        if rel == ".":
            return ""
        return rel.replace(os.sep, ".").replace("/", ".")


def radice_di_progetto(cartella, limite):
    """La cartella più vicina che sembra la radice di un progetto (.git, pyproject.toml…)."""
    cache = radice_di_progetto.__dict__.setdefault("cache", {})
    if limite and not dentro(cartella, limite):
        limite = None
    chiave = (cartella, limite)
    if chiave not in cache:
        corrente, trovata = cartella, None
        while True:
            if any(os.path.exists(os.path.join(corrente, s)) for s in SEGNI_DI_PROGETTO):
                trovata = corrente
                break
            if not limite or os.path.normcase(corrente) == os.path.normcase(limite):
                break
            sopra = os.path.dirname(corrente)
            if sopra == corrente:
                break
            corrente = sopra
        cache[chiave] = trovata or limite
    return cache[chiave]


def classi_usate_come_base(indice):
    """I nomi delle classi da cui eredita qualche altra classe del progetto."""
    if isinstance(indice, Indice):
        return indice.tabelle()[2]
    return {ast.unparse(b).rsplit(".", 1)[-1] for m in indice.values() for n in m.nodi
            if isinstance(n, ast.ClassDef) for b in n.bases}


def segnala_avanzamento(avanzamento, fase, fatto, totale, dettaglio=""):
    if avanzamento is not None:
        avanzamento(fase, fatto, totale, dettaglio)   # può sollevare Interrotto


def indicizza_cartella(cartella, ricorsiva=True, escludi=(), avanzamento=None):
    escludi = {os.path.normcase(os.path.abspath(e)) for e in escludi}
    indice = Indice(radice=cartella)
    if ricorsiva:
        elenco = list(file_python(cartella))
    else:
        elenco = [(os.path.join(cartella, f), f) for f in sorted(os.listdir(cartella))
                  if f.endswith(".py") and os.path.isfile(os.path.join(cartella, f))]
    for i, (completo, relativo) in enumerate(elenco):
        if os.path.normcase(os.path.abspath(completo)) in escludi:
            continue
        if i % 10 == 0:
            segnala_avanzamento(avanzamento, "lettura", i, len(elenco), relativo)
        nome = nome_modulo_da_percorso(relativo)
        indice[nome] = analizza(completo, nome)
    return indice


def risolvi_modulo(nome, mod, indice, livello=0):
    """Il Modulo del progetto a cui si riferisce un import, o None se è esterno."""
    if livello:
        base = mod.pacchetto.split(".") if mod.pacchetto else []
        if livello > 1:
            base = base[:len(base) - (livello - 1)]
        completo = ".".join(base + ([nome] if nome else []))
        return indice.get(completo)
    if nome.split(".")[0] in moduli_standard():   # import math, import types…: non è del progetto
        return None
    if nome in indice:
        return indice[nome]
    if not isinstance(indice, Indice):
        indice = Indice(indice, radice=comune(
            [os.path.dirname(m.percorso) for m in indice.values()]) if indice else None)
    per_ultimo, pacchetti, _ = indice.tabelle()
    # come Python: "import x" trova x in una cartella che sta nel percorso di ricerca, cioè la
    # cartella dello script o una sopra (mai la cartella di un pacchetto, con __init__.py)
    cartella = os.path.dirname(mod.percorso)
    while True:
        if cartella not in pacchetti:
            prefisso = indice.prefisso(cartella)
            if prefisso is not None:
                candidato = indice.get(f"{prefisso}.{nome}" if prefisso else nome)
                if candidato is not None:
                    return candidato
            elif os.path.normcase(cartella) == os.path.normcase(os.path.dirname(mod.percorso)):
                # fuori dalla cartella del progetto (anche su un altro disco): i file accanto
                for k in per_ultimo.get(nome.rsplit(".", 1)[-1], []):
                    m = indice[k]
                    if os.path.normcase(os.path.dirname(m.percorso)) == os.path.normcase(cartella) \
                            and os.path.basename(m.percorso) != "__init__.py" and "." not in nome:
                        return m
        if not indice.radice or not dentro(cartella, indice.radice) \
                or os.path.normcase(cartella) == os.path.normcase(indice.radice):
            break
        sopra = os.path.dirname(cartella)
        if sopra == cartella:
            break
        cartella = sopra
    # cartelle aggiunte a mano a sys.path (es. i test che importano da tools/): un solo file con
    # quel nome nello stesso progetto
    progetto = radice_di_progetto(os.path.dirname(mod.percorso), indice.radice)
    profondita = nome.count(".") + 1
    candidati = []
    for k in per_ultimo.get(nome.rsplit(".", 1)[-1], []):
        m = indice[k]
        if not (k == nome or k.endswith("." + nome)) or not progetto or not os.path.normcase(
                m.percorso).startswith(os.path.normcase(progetto) + os.sep):
            continue
        base = m.percorso   # la cartella che dovrebbe stare in sys.path: non un pacchetto
        for _ in range(profondita + (os.path.basename(m.percorso) == "__init__.py")):
            base = os.path.dirname(base)
        if base not in pacchetti:
            candidati.append(k)
    return indice[candidati[0]] if len(candidati) == 1 else None


def sottomodulo(m, nome, indice):
    return indice.get(f"{m.nome}.{nome}") if os.path.basename(m.percorso) == "__init__.py" \
        else None


def suggerimento(nome, possibili):
    simili = difflib.get_close_matches(nome, sorted(possibili), n=2, cutoff=0.6)
    return f" (forse intendevi: {', '.join(simili)})" if simili else ""


# ---------------------------------------------------------------- controlli

def controlla_chiamata(call, p):
    """Messaggio di errore se la chiamata non va bene per i parametri p, altrimenti None."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return None   # f(*lista) o f(**diz): non si può sapere
    n = len(call.args)
    passati = [k.arg for k in call.keywords]
    if n > len(p.posizionali) and not p.var_pos:
        massimo = len(p.posizionali)
        return (f"riceve {n} argomenti senza nome ma ne accetta al massimo {massimo}")
    gia = set(p.posizionali[:n])
    for k in passati:
        if k in p.solo_posizionali:
            return f"il parametro '{k}' non si può passare per nome"
        if k in gia:
            return f"il parametro '{k}' è passato due volte"
        if k not in p.posizionali and k not in p.solo_nome and not p.var_nome:
            return f"il parametro '{k}' non esiste{suggerimento(k, p.posizionali + p.solo_nome)}"
    mancanti = [r for r in p.richiesti if r not in gia and r not in passati]
    mancanti += [r for r in p.richiesti_nome if r not in passati]
    if mancanti:
        return "manca " + ", ".join(f"'{m}'" for m in mancanti)
    return None


def funzione_di_modulo(m, nome):
    f = m.funzioni.get(nome)
    return f if f and "." not in f.nome and f.tipo != "costante" else None


def membri_classe(mod, nome_classe, visti=None):
    """Metodi e attributi di una classe, anche ereditati da classi dello stesso file.
    Restituisce (metodi, attributi, completo): completo=False se una base è sconosciuta."""
    visti = visti or set()
    info = mod.classi.get(nome_classe)
    if info is None or nome_classe in visti:
        return {}, set(), False
    visti.add(nome_classe)
    metodi, attributi, completo = {}, set(), not info.dinamica
    for base in info.basi:
        if base == "object":
            continue
        if mod.legami.get(base, 0) > 1:   # definita due volte (es. una di riserva in try/except)
            completo = False
        bm, ba, bc = membri_classe(mod, base, visti)
        metodi.update(bm)
        attributi |= ba
        completo = completo and bc
    metodi.update(info.metodi)
    attributi |= info.attributi
    return metodi, attributi, completo


def controlla_modulo(mod, indice):
    problemi = []
    nomefile = relativo(mod.percorso)

    def segnala(gravita, riga, messaggio):
        problemi.append(Problema(gravita, nomefile, riga, messaggio))

    if mod.errore:
        segnala(ERRORE, mod.riga_errore, mod.errore + " (il file non si può nemmeno caricare)")
        return problemi

    for nome, prima, dopo in mod.duplicati:
        segnala(ATTENZIONE, dopo, f"'{nome}' è definita due volte (righe {prima} e {dopo}): "
                                  f"vale solo quella alla riga {dopo}")

    # nomi usati ma mai definiti
    star = any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
               for n in mod.nodi)
    if not star:
        non_definiti = {}
        for n in mod.nodi:
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) \
                    and n.id not in mod.legami and n.id not in NOMI_PREDEFINITI \
                    and not nome_della_classe(n):
                non_definiti.setdefault(n.id, []).append(n.lineno)
        for nome, righe in sorted(non_definiti.items(), key=lambda x: x[1][0]):
            dove = "" if len(righe) == 1 else f" (usato {len(righe)} volte, righe " \
                f"{', '.join(map(str, righe[:8]))}{'…' if len(righe) > 8 else ''})"
            segnala(ERRORE, righe[0], f"'{nome}' non è definito da nessuna parte{dove}"
                                      f"{suggerimento(nome, mod.legami)}")

    # import dal progetto e alias di moduli del progetto
    alias = {}           # nome nel file -> Modulo del progetto
    importati = {}       # nome nel file -> (Modulo, nome originale)
    for n in mod.nodi:
        if isinstance(n, ast.ImportFrom):
            sorgente = risolvi_modulo(n.module or "", mod, indice, n.level)
            if sorgente is None:
                continue
            for a in n.names:
                if a.name == "*":
                    continue
                locale = a.asname or a.name
                sub = sottomodulo(sorgente, a.name, indice) or (
                    indice.get(a.name) if n.level and not n.module else None)
                if sub is not None:
                    alias[locale] = sub
                elif a.name in sorgente.nomi_globali or sorgente.dinamico or sorgente.errore:
                    importati[locale] = (sorgente, a.name)
                else:
                    segnala(ERRORE, n.lineno,
                            f"importa '{a.name}' da '{sorgente.nome}', ma lì non esiste"
                            f"{suggerimento(a.name, sorgente.nomi_globali)}")
        elif isinstance(n, ast.Import):
            for a in n.names:
                m = risolvi_modulo(a.name, mod, indice)
                if m is None:
                    continue
                if a.asname:
                    alias[a.asname] = m
                elif "." not in a.name:
                    alias[a.name] = m
                else:
                    primo = risolvi_modulo(a.name.split(".")[0], mod, indice)
                    if primo is not None:
                        alias[a.name.split(".")[0]] = primo
    alias = {k: v for k, v in alias.items() if mod.legami.get(k, 0) == 1}
    importati = {k: v for k, v in importati.items() if mod.legami.get(k, 0) == 1}

    def modulo_di(espr):
        if isinstance(espr, ast.Name):
            return alias.get(espr.id)
        if isinstance(espr, ast.Attribute):
            base = modulo_di(espr.value)
            return sottomodulo(base, espr.attr, indice) if base else None
        return None

    for n in mod.nodi:
        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load):
            m = modulo_di(n.value)
            if m is None or m.dinamico or m.errore or sottomodulo(m, n.attr, indice):
                continue
            if n.attr not in m.nomi_globali and n.attr not in NOMI_MODULO:
                segnala(ERRORE, n.lineno, f"usa '{ast.unparse(n)}', ma in '{m.nome}' "
                                          f"'{n.attr}' non esiste{suggerimento(n.attr, m.nomi_globali)}")

    # chiamate a funzioni di cui si conosce la firma
    for n in mod.nodi:
        if not isinstance(n, ast.Call):
            continue
        bersaglio, sede = None, mod
        if isinstance(n.func, ast.Name):
            nome = n.func.id
            f = funzione_di_modulo(mod, nome)
            if f and mod.legami.get(nome, 0) == mod.legami_modulo.get(nome, 0) == 1:
                bersaglio = f
            elif nome in importati:
                sede, originale = importati[nome]
                if sede.legami_modulo.get(originale, 0) == 1:   # due definizioni (es. try/except):
                    bersaglio = funzione_di_modulo(sede, originale)   # non si sa quale vale
        elif isinstance(n.func, ast.Attribute):
            sede = modulo_di(n.func.value)
            if sede is not None and sede.legami_modulo.get(n.func.attr, 0) == 1:
                bersaglio = funzione_di_modulo(sede, n.func.attr)
        if bersaglio is None or bersaglio.parametri is None:
            continue
        errore = controlla_chiamata(n, bersaglio.parametri)
        if errore:
            mostrata = bersaglio
            if bersaglio.tipo == "classe":
                mostrata = sede.funzioni.get(bersaglio.nome + ".__init__", bersaglio)
            origine = f"riga {mostrata.riga}" + ("" if sede is mod else f" di {sede.nome}")
            segnala(ERRORE, n.lineno, f"la chiamata '{ast.unparse(n.func)}(...)' {errore}; "
                                      f"firma attuale: {mostrata.nome}{firma_breve(mostrata)} "
                                      f"({origine})")

    # self.metodo() dentro le classi (non per le classi da cui altre ereditano: i metodi e gli
    # argomenti possono venire dalle sottoclassi)
    basi = classi_usate_come_base(indice)
    for nome_classe in mod.classi:
        breve = nome_classe.rsplit(".", 1)[-1]
        if breve in basi or breve.endswith("Mixin") or mod.legami.get(breve, 0) > 1:
            continue
        metodi, attributi, completo = membri_classe(mod, nome_classe)
        for f in mod.classi[nome_classe].metodi.values():
            nodo = nodo_della_funzione(mod, f)
            if nodo is None or "staticmethod" in f.decoratori:
                continue
            argomenti = nodo.args.posonlyargs + nodo.args.args
            if not argomenti:
                continue
            se = argomenti[0].arg
            for n in ast.walk(nodo):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and isinstance(n.func.value, ast.Name) and n.func.value.id == se):
                    continue
                nome_metodo = n.func.attr
                m = metodi.get(nome_metodo)
                if m is not None:
                    if m.parametri is not None and "property" not in m.decoratori:
                        errore = controlla_chiamata(n, m.parametri)
                        if errore:
                            segnala(ERRORE, n.lineno,
                                    f"la chiamata '{se}.{nome_metodo}(...)' {errore}; "
                                    f"firma attuale: {m.nome}{firma_breve(m)} (riga {m.riga})")
                elif completo and nome_metodo not in attributi and not nome_metodo.startswith("__"):
                    segnala(ERRORE, n.lineno,
                            f"chiama '{se}.{nome_metodo}()', ma la classe '{nome_classe}' non ha "
                            f"un metodo '{nome_metodo}'{suggerimento(nome_metodo, metodi)}")
    return problemi


def nome_della_classe(n):
    """True se il nome è usato direttamente nel corpo di una classe (anche in un decoratore,
    es. @x.setter) ed è definito lì: un metodo, una classe interna o un attributo."""
    figlio, padre = n, getattr(n, "_padre", None)
    while padre is not None:
        if isinstance(padre, ast.ClassDef):
            if figlio in padre.bases or figlio in padre.keywords or figlio in padre.decorator_list:
                figlio, padre = padre, getattr(padre, "_padre", None)   # si leggono fuori
                continue
            break
        if isinstance(padre, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                and figlio not in padre.decorator_list \
                and figlio is not padre.args and figlio is not padre.returns:
            return False   # dentro un metodo: il corpo della classe non si vede (ma decoratori,
            #                annotazioni e valori predefiniti sì)
        if isinstance(padre, ast.Lambda):
            return False
        figlio, padre = padre, getattr(padre, "_padre", None)
    if padre is None:
        return False
    for stmt in padre.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name == n.id:
                return True
        elif n.id in nomi_assegnati(stmt):
            return True
    return False


def firma_breve(f):
    return f.firma.replace("(self, ", "(").replace("(self)", "()") \
        .replace("(cls, ", "(").replace("(cls)", "()")


def nodo_della_funzione(mod, f):
    for n in mod.nodi:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno == f.riga \
                and n.name == f.nome_breve:
            return n
    return None


def usi_da_verificare(confronti, indice, gia_segnalati):
    """Dove compaiono ancora i nomi di funzioni rimosse o con una firma non più compatibile."""
    cercati = {}   # nome breve -> (spiegazione, tipo, percorso del file, parametri nuovi o None)
    for conf in confronti:
        if conf.nuovo is None and conf.abbinamento in ("nessun file corrispondente",
                                                       "senza abbinamento (scelto da te)"):
            continue   # un file vecchio sparso senza il suo nuovo: le sue funzioni non sono "rimosse"
        sede = (conf.nuovo or conf.vecchio).percorso
        for v in conf.voci:
            if v.stato == "rimossa":
                f, motivo = v.vecchia, f"'{v.vecchia.nome}' è stata rimossa da {conf.nome}" \
                    + (f", {v.nota}" if v.nota else "")
                parametri = None
            elif v.stato == "firma" and not v.nota.startswith("compatibile") \
                    and v.nuova.tipo != "classe":
                f, motivo = v.nuova, (f"la firma di '{v.nuova.nome}' è cambiata: "
                                      f"{firma_breve(v.vecchia)} → {firma_breve(v.nuova)}")
                parametri = v.nuova.parametri
            else:
                continue
            if not f.nome_breve.startswith("__") and f.tipo != "modulo":
                cercati.setdefault(f.nome_breve, (motivo, f.tipo, sede, parametri))
    problemi = []
    for mod in indice.values():
        if mod.albero is None:
            continue
        nomefile = relativo(mod.percorso)
        trovati = {}   # (nome, testo) -> righe
        for n in mod.nodi:
            if isinstance(n, ast.Attribute) and n.attr in cercati \
                    and isinstance(n.ctx, ast.Load):
                nome = n.attr
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in cercati \
                    and cercati[n.id][1] != "metodo":
                nome = n.id
                # un'altra funzione con lo stesso nome definita in questo file: non è lei
                if mod.legami_modulo.get(nome) and mod.percorso != cercati[nome][2]:
                    continue
                if legato_localmente(n, nome):   # una variabile o un parametro con lo stesso nome
                    continue
            else:
                continue
            if (nomefile, n.lineno) in gia_segnalati:
                continue
            parametri = cercati[nome][3]
            if parametri is not None:
                # firma cambiata: conta solo una chiamata che non va bene per la firma nuova
                padre = getattr(n, "_padre", None)
                if not (isinstance(padre, ast.Call) and padre.func is n) \
                        or controlla_chiamata(padre, parametri) is None:
                    continue
            righe = trovati.setdefault((nome, ast.unparse(n)), [])
            if n.lineno not in righe:
                righe.append(n.lineno)
        for (nome, testo_uso), righe in trovati.items():
            righe = sorted(righe)
            altre = f" (anche alle righe {', '.join(map(str, righe[1:]))})" if len(righe) > 1 else ""
            problemi.append(Problema(VERIFICARE, nomefile, righe[0],
                                     f"usa '{testo_uso}'{altre}: {cercati[nome][0]}"))
    return problemi


# ---------------------------------------------------------------- esecuzione

@dataclass
class Rapporto:
    titolo: str
    confronti: list
    problemi: list
    file_controllati: int
    cartella_controllata: str
    indice: dict = field(default_factory=dict)
    esecuzioni: list = field(default_factory=list)
    problemi_moduli: dict = field(default_factory=dict)   # file -> problemi di controlla_modulo
    radice_nuova: str = ""     # cartella del progetto nuovo (per eseguire il vecchio in una copia)
    vecchi_sparsi: bool = False  # i vecchi sono file singoli, non un progetto da eseguire così com'è


def confronta_file(vecchio, nuovo, progetto=None, avanzamento=None):
    if progetto:
        indice = indicizza_cartella(progetto, ricorsiva=True, escludi=[vecchio],
                                    avanzamento=avanzamento)
        cartella = progetto
    else:
        cartella = os.path.dirname(os.path.abspath(nuovo))
        indice = indicizza_cartella(cartella, ricorsiva=False, escludi=[vecchio],
                                    avanzamento=avanzamento)
    mod_nuovo = next((m for m in indice.values()
                      if os.path.normcase(m.percorso) == os.path.normcase(os.path.abspath(nuovo))),
                     None)
    if mod_nuovo is None:   # il file nuovo è fuori dalla cartella del progetto
        nome = os.path.splitext(os.path.basename(nuovo))[0]
        mod_nuovo = indice[nome] = analizza(nuovo, nome)
    mod_vecchio = analizza(vecchio, mod_nuovo.nome)
    nome = os.path.basename(nuovo)
    if os.path.basename(vecchio) != nome:
        nome = f"{os.path.basename(vecchio)} → {nome}"
    confronti = [confronta_moduli(nome, mod_vecchio, mod_nuovo)]
    titolo = f"{relativo(vecchio)}  →  {relativo(nuovo)}"
    return esegui_controlli(titolo, confronti, indice, cartella, avanzamento)


def confronta_cartelle(vecchia, nuova, avanzamento=None):
    return confronta_insieme([vecchia], [nuova], avanzamento=avanzamento)


# nomi delle copie: "calcoli - Copia.py", "calcoli (2).py", "calcoli_vecchio.py", "calcoli_v3.py"…
SUFFISSI_COPIA = re.compile(
    r"(?:[ _.-]*(?:-\s*)?(?:copia|copy|old|vecchi[oa]|backup|bak|orig(?:inale)?|prima|"
    r"\(\d+\)|v\d+|\d{6,8}(?:[-_]\d{4,6})?))+$", re.I)


def nome_base(percorso):
    """Il nome del file senza i pezzi aggiunti alle copie: calcoli_vecchio.py -> calcoli.py."""
    nome = os.path.basename(percorso)
    nome = re.sub(r"\.(bak|old|orig|txt|backup)$", "", nome, flags=re.I)
    radice = os.path.splitext(nome)[0]
    return (SUFFISSI_COPIA.sub("", radice) or radice).lower() + ".py"


def somiglianza(a, b):
    """Da 0 a 1: quanto due file si somigliano (nomi delle funzioni e testo)."""
    if a is None or b is None:
        return 0.0
    na = {f.nome for f in a.funzioni.values() if f.tipo != "modulo"}
    nb = {f.nome for f in b.funzioni.values() if f.tipo != "modulo"}
    nomi = len(na & nb) / len(na | nb) if na and nb else 0.0
    testo = difflib.SequenceMatcher(None, a.righe, b.righe, autojunk=False).quick_ratio() \
        if a.righe and b.righe else 0.0
    return 0.7 * nomi + 0.3 * testo if na and nb else testo


def espandi(percorsi):
    """[(percorso assoluto, percorso relativo)] da file e cartelle, e la cartella se è una sola."""
    percorsi = [os.path.abspath(p) for p in percorsi]
    if len(percorsi) == 1 and os.path.isdir(percorsi[0]):
        return [(os.path.abspath(c), r) for c, r in file_python(percorsi[0])], percorsi[0]
    elenco = []
    for p in percorsi:
        if os.path.isdir(p):
            elenco += [(os.path.abspath(c), os.path.join(os.path.basename(p), r))
                       for c, r in file_python(p)]
        else:
            elenco.append((p, None))
    sciolti = [p for p, r in elenco if r is None]
    if sciolti:
        base = comune([os.path.dirname(p) for p in sciolti])
        elenco = [(p, r if r is not None else (os.path.relpath(p, base) if base
                                                else os.path.basename(p))) for p, r in elenco]
    return elenco, None


def abbina(vecchi, nuovi, analisi, manuali=None, stessa_struttura=True):
    """Per ogni file vecchio, il file nuovo che gli corrisponde.
    vecchi, nuovi: [(percorso, relativo)]; analisi(percorso) -> Modulo.
    Restituisce [(vecchio o None, nuovo o None, motivo)]."""
    manuali = {os.path.normcase(k): v for k, v in (manuali or {}).items()}
    liberi = {os.path.normcase(p): (p, r) for p, r in nuovi}
    coppie, restanti = [], []

    def prendi(chiave):
        return liberi.pop(os.path.normcase(chiave), (None, None))[0]

    for p, r in vecchi:   # 1. scelti a mano
        scelto = manuali.get(os.path.normcase(p), "")
        if scelto == "":
            restanti.append((p, r))
        elif scelto is None:
            coppie.append((p, None, "senza abbinamento (scelto da te)"))
        else:
            liberi.pop(os.path.normcase(scelto), None)
            coppie.append((p, scelto, "scelto da te"))
    per_rel = {r.replace("\\", "/").lower(): k for k, (_, r) in liberi.items()}
    ancora = []
    for p, r in restanti:   # 2. stesso percorso nel progetto (solo se i vecchi sono un progetto)
        k = per_rel.get(r.replace("\\", "/").lower()) if stessa_struttura else None
        if k is not None and k in liberi:
            coppie.append((p, prendi(liberi[k][0]), "stesso percorso"))
        else:
            ancora.append((p, r))

    def migliore(p, candidati):
        if len(candidati) == 1:
            return candidati[0], None
        punteggi = sorted(((somiglianza(analisi(p), analisi(c)), c) for c in candidati), reverse=True)
        return punteggi[0][1], punteggi[0][0]

    for regola, chiave in (("stesso nome", lambda x: os.path.basename(x).lower()),
                           ("nome simile", nome_base)):   # 3. e 4.
        restanti, ancora = ancora, []
        for p, r in restanti:
            candidati = [q for q, _ in liberi.values() if chiave(q) == chiave(p)]
            if not candidati:
                ancora.append((p, r))
                continue
            scelto, punteggio = migliore(p, candidati)
            prendi(scelto)
            motivo = regola if regola == "stesso nome" else f"nome simile ({os.path.basename(p)})"
            if punteggio is not None:
                motivo += f", il più simile tra {len(candidati)} file con quel nome"
            coppie.append((p, scelto, motivo))
    for p, r in ancora:   # 5. contenuto simile
        punteggi = sorted(((somiglianza(analisi(p), analisi(q)), q) for q, _ in liberi.values()),
                          reverse=True)
        if punteggi and punteggi[0][0] >= 0.5:
            coppie.append((p, prendi(punteggi[0][1]), f"contenuto simile ({punteggi[0][0]:.0%})"))
        else:
            coppie.append((p, None, "nessun file corrispondente"))
    coppie += [(None, p, "") for p, _ in liberi.values()]
    return coppie


def candidati_per(rapporto, percorso_vecchio):
    """I file del progetto nuovo, dal più simile al file vecchio."""
    vecchio = analizza(percorso_vecchio, "vecchio")
    return sorted(((somiglianza(vecchio, m), m.percorso) for m in rapporto.indice.values()),
                  key=lambda x: (-x[0], x[1]))


def confronta_insieme(vecchi, nuovi, progetto=None, manuali=None, avanzamento=None):
    """Confronta file e cartelle in qualsiasi combinazione: una cartella o dei file vecchi
    (anche sparsi, con nomi come calcoli_vecchio.py) con la cartella del progetto o dei file nuovi.
    manuali: {file vecchio: file nuovo (o None)} per gli abbinamenti scelti a mano."""
    file_v, radice_v = espandi(vecchi)
    file_n, radice_n = espandi(nuovi)
    vecchi_assoluti = [p for p, _ in file_v]
    if radice_n:
        cartella = radice_n
        indice = indicizza_cartella(radice_n, escludi=vecchi_assoluti, avanzamento=avanzamento)
    elif progetto:
        cartella = progetto
        indice = indicizza_cartella(progetto, escludi=vecchi_assoluti, avanzamento=avanzamento)
    else:
        cartella = comune([os.path.dirname(p) for p, _ in file_n]) or os.path.dirname(file_n[0][0])
        indice = Indice(radice=cartella)
    per_percorso = {os.path.normcase(m.percorso): m for m in indice.values()}
    rel_n = dict(file_n)

    def nome_per(p):
        """Il nome di modulo per un file nuovo: dalla cartella del progetto se ci sta dentro,
        altrimenti dalla cartella comune dei file scelti (anche su un altro disco)."""
        rel = os.path.relpath(p, cartella) if dentro(p, cartella) else (
            rel_n.get(p) or os.path.basename(p))
        nome = nome_modulo_da_percorso(rel if rel.endswith(".py") else nome_base(rel))
        n = 1
        while nome in indice:   # stesso nome di un file del progetto: chiave diversa
            n += 1
            nome = f"_altro{n}.{nome.rsplit('.', 1)[-1]}"
        return nome

    def modulo_nuovo(p):
        chiave = os.path.normcase(os.path.abspath(p))
        if chiave not in per_percorso:
            nome = nome_per(p)
            per_percorso[chiave] = indice[nome] = analizza(p, nome)
        return per_percorso[chiave]

    # i file nuovi scelti e quelli accanto a loro fanno parte del progetto da controllare:
    # così un file nuovo che usa le funzioni degli altri viene controllato con loro
    vecchi_chiavi = {os.path.normcase(v) for v in vecchi_assoluti}
    for d in sorted({os.path.dirname(p) for p, _ in file_n} if not radice_n else set()):
        for f in sorted(os.listdir(d)):
            completo = os.path.join(d, f)
            if f.endswith(".py") and os.path.isfile(completo) \
                    and os.path.normcase(completo) not in vecchi_chiavi:
                rel_n.setdefault(completo, rel_n.get(completo) or f)
                modulo_nuovo(completo)
    for p, _ in file_n:
        modulo_nuovo(p)

    cache_v = {}

    def analisi(p):
        chiave = os.path.normcase(p)
        if chiave in per_percorso:
            return per_percorso[chiave]
        if chiave not in cache_v:
            cache_v[chiave] = analizza(p, "x")
        return cache_v[chiave]

    rel_v = dict(file_v)
    # file vecchi sparsi (non un progetto con le sue cartelle): i file nuovi senza un vecchio
    # non sono "file nuovi", sono solo il resto del progetto
    sciolti = radice_v is None or (
        not any(os.sep in r or "/" in r for _, r in file_v) and any(os.sep in r or "/" in r
                                                                    for _, r in file_n))
    confronti = []
    segnala_avanzamento(avanzamento, "abbinamento", 0, len(file_v), "file vecchi e nuovi")
    for v, n, motivo in abbina(file_v, file_n, analisi, manuali, stessa_struttura=not sciolti):
        if v is None and sciolti and radice_n:
            continue   # il resto della cartella del progetto, non un file nuovo scelto
        mn = modulo_nuovo(n) if n else None
        if v is not None:
            nome_mod = mn.nome if mn else nome_modulo_da_percorso(nome_base(rel_v[v]))
            mv = analizza(v, nome_mod)
        else:
            mv = None
        rn = (rel_n.get(n) or relativo(n, cartella)) if n else None
        rv = rel_v.get(v) if v else None
        if rv is not None and rn is not None and rv.replace("\\", "/") == rn.replace("\\", "/"):
            nome = rn.replace("\\", "/")
        elif rv is None:
            nome = rn.replace("\\", "/")
        elif rn is None and not sciolti:
            nome = rv.replace("\\", "/")   # file rimosso dal progetto
        else:
            nome = f"{rv} → {rn if rn else '?'}".replace("\\", "/")
        conf = confronta_moduli(nome, mv, mn)
        conf.abbinamento = motivo if (n is not None or sciolti) else "file rimosso"
        if v is None:
            conf.abbinamento = "file nuovo: non c'è un file vecchio corrispondente"
        confronti.append(conf)
    confronti.sort(key=lambda c: (c.nuovo is None and c.vecchio is not None and sciolti, c.nome))
    segna_spostamenti(confronti)
    descrivi = (lambda ps, r: relativo(r) if r else
                (relativo(ps[0]) if len(ps) == 1 else f"{len(ps)} file"))
    titolo = f"{descrivi(vecchi, radice_v)}  →  {descrivi(nuovi, radice_n)}"
    rapporto = esegui_controlli(titolo, confronti, indice, cartella, avanzamento)
    # dove sta il programma nuovo (per eseguirlo): la cartella del progetto se contiene i file
    # nuovi, altrimenti la cartella dei file nuovi
    if radice_n:
        rapporto.radice_nuova = radice_n
    elif progetto and all(dentro(p, progetto) for p, _ in file_n):
        rapporto.radice_nuova = progetto
    else:
        rapporto.radice_nuova = comune([os.path.dirname(p) for p, _ in file_n]) or ""
    rapporto.vecchi_sparsi = sciolti
    return rapporto


def segna_spostamenti(confronti):
    """Una funzione rimossa da un file e aggiunta in un altro: forse è stata spostata."""
    for c1 in confronti:
        for v in c1.voci:
            if v.stato != "rimossa" or v.nota:
                continue
            for c2 in confronti:
                if c2 is c1:
                    continue
                for a in c2.voci:
                    if a.stato == "aggiunta" and simile(v.vecchia, a.nuova) >= 0.8:
                        v.nota = f"forse spostata in {c2.nome} come '{a.nuova.nome}'"
                        a.nota = a.nota or f"forse è '{v.vecchia.nome}' spostata da {c1.nome}"
                        break
                if v.nota:
                    break


def aggiorna_rapporto(rapporto, percorsi, avanzamento=None):
    """Dopo aver cambiato alcuni file: rilegge solo quelli e ricontrolla loro e i file che li
    importano, invece di rifare tutto il progetto. Restituisce un Rapporto nuovo."""
    cambiati = {os.path.normcase(os.path.abspath(p)) for p in percorsi}
    rianalizzati = {}

    def nuovo_di(m):
        if m is None or os.path.normcase(m.percorso) not in cambiati:
            return m
        chiave = os.path.normcase(m.percorso)
        if chiave not in rianalizzati:
            rianalizzati[chiave] = analizza(m.percorso, m.nome)
        return rianalizzati[chiave]

    segnala_avanzamento(avanzamento, "rilettura", 0, len(cambiati), "file cambiati")
    indice = Indice(radice=getattr(rapporto.indice, "radice", None))
    for k, m in rapporto.indice.items():
        indice[k] = nuovo_di(m)
    confronti = []
    for conf in rapporto.confronti:
        v, n = nuovo_di(conf.vecchio), nuovo_di(conf.nuovo)
        if v is conf.vecchio and n is conf.nuovo:
            confronti.append(conf)
        else:
            rifatto = confronta_moduli(conf.nome, v, n)
            rifatto.abbinamento = conf.abbinamento
            confronti.append(rifatto)
    segna_spostamenti(confronti)
    for m in indice.values():   # gli import risolti puntavano ai moduli di prima
        m.__dict__.pop("_collegamenti", None)
    da_rifare = set(cambiati)
    for m in indice.values():
        if m.albero is None:
            continue
        alias, importati = collegamenti_modulo(m, indice)
        if any(os.path.normcase(x.percorso) in cambiati for x in alias.values()) or any(
                os.path.normcase(x[0].percorso) in cambiati for x in importati.values()):
            da_rifare.add(os.path.normcase(m.percorso))
    problemi_moduli, fatti = {}, 0
    for m in indice.values():
        chiave = os.path.normcase(m.percorso)
        if chiave in da_rifare or chiave not in rapporto.problemi_moduli:
            segnala_avanzamento(avanzamento, "controlli", fatti, len(da_rifare),
                                relativo(m.percorso, rapporto.cartella_controllata))
            fatti += 1
            problemi_moduli[chiave] = controlla_modulo(m, indice)
        else:
            problemi_moduli[chiave] = rapporto.problemi_moduli[chiave]
    nuovo = unisci_problemi(rapporto.titolo, confronti, indice, rapporto.cartella_controllata,
                            problemi_moduli)
    nuovo.radice_nuova, nuovo.vecchi_sparsi = rapporto.radice_nuova, rapporto.vecchi_sparsi
    return nuovo


def copia_con_i_vecchi(rapporto):
    """Una copia del progetto nuovo in una cartella temporanea, con i file vecchi al posto dei
    loro nuovi: così si può eseguire "il vecchio" anche avendo solo alcuni file vecchi.
    Restituisce (cartella, {percorso nella copia: Modulo da mostrare})."""
    radice = rapporto.radice_nuova
    if not radice:
        raise ErroreModifica("per eseguire i file vecchi serve la cartella del progetto nuovo")
    copia = tempfile.mkdtemp(prefix="confronta_vecchio_")
    ignora = shutil.ignore_patterns(*CARTELLE_IGNORATE, ".confronta_backup", "*.pyc")
    shutil.copytree(radice, copia, ignore=ignora, dirs_exist_ok=True)
    mappa = {}
    for m in rapporto.indice.values():
        if dentro(m.percorso, radice):
            rel = os.path.relpath(m.percorso, radice)
            mappa[os.path.normcase(os.path.realpath(os.path.join(copia, rel)))] = m
    for conf in rapporto.confronti:
        if conf.vecchio is None or conf.nuovo is None:
            continue
        if not dentro(conf.nuovo.percorso, radice):
            continue
        rel = os.path.relpath(conf.nuovo.percorso, radice)
        destinazione = os.path.join(copia, rel)
        shutil.copyfile(conf.vecchio.percorso, destinazione)
        mappa[os.path.normcase(os.path.realpath(destinazione))] = conf.vecchio
    return copia, mappa


def esegui_controlli(titolo, confronti, indice, cartella, avanzamento=None):
    problemi_moduli = {}
    for i, mod in enumerate(list(indice.values())):
        if i % 10 == 0:
            segnala_avanzamento(avanzamento, "controlli", i, len(indice),
                                relativo(mod.percorso, cartella))
        problemi_moduli[os.path.normcase(mod.percorso)] = controlla_modulo(mod, indice)
    segnala_avanzamento(avanzamento, "controlli", len(indice), len(indice), "ultimi controlli")
    return unisci_problemi(titolo, confronti, indice, cartella, problemi_moduli)


def cartelle_vicine(confronti, indice, cartella):
    """Le cartelle "del mio progetto": quella dei file nuovi confrontati (la radice del loro
    progetto, se ha .git, pyproject.toml…) e i file che importano i file confrontati."""
    nuovi = [c.nuovo for c in confronti if c.nuovo is not None]
    if not nuovi:
        return set(), set()
    cartelle = set()
    for base in ({comune([os.path.dirname(m.percorso) for m in nuovi])} - {None}
                 or {os.path.dirname(m.percorso) for m in nuovi}):
        radice = radice_di_progetto(base, cartella)
        cartelle.add(os.path.normcase(radice if radice and radice != cartella else base))
    confrontati = {os.path.normcase(m.percorso) for m in nuovi}
    utenti = set()
    for m in indice.values():
        if m.albero is None:
            continue
        alias, importati = collegamenti_modulo(m, indice)
        if any(os.path.normcase(x.percorso) in confrontati for x in alias.values()) or any(
                os.path.normcase(x[0].percorso) in confrontati for x in importati.values()):
            utenti.add(os.path.normcase(m.percorso))
    return cartelle, utenti


def unisci_problemi(titolo, confronti, indice, cartella, problemi_moduli):
    problemi = [p for elenco in problemi_moduli.values() for p in elenco]
    segnalati = {(p.file, p.riga) for p in problemi}
    problemi += usi_da_verificare(confronti, indice, segnalati)
    problemi += controlla_numeri(numeri_cambiati(confronti), indice)
    cartelle, utenti = cartelle_vicine(confronti, indice, cartella)
    if cartelle:
        for p in problemi:
            completo = os.path.normcase(os.path.abspath(p.file))
            p.vicino = completo in utenti or any(completo.startswith(c + os.sep) or completo == c
                                                 for c in cartelle)
    problemi.sort(key=lambda p: (not p.vicino, ORDINE_GRAVITA[p.gravita], p.file, p.riga))
    return Rapporto(titolo, confronti, problemi, len(indice), cartella, indice,
                    problemi_moduli=problemi_moduli)


# ---------------------------------------------------------------- numeri cambiati

NUMERI_BANALI = {0, 1, 2, -1}


def mostra_numero(n):
    return repr(n)


def solo_struttura(f):
    """Il codice con i numeri tolti: uguale prima e dopo se sono cambiati solo i numeri."""
    return re.sub(r"(?<![\w.])\d[\d_]*(?:\.\d*)?(?:[eE][-+]?\d+)?", "N", f.firma + "\n" + f.corpo)


def numeri_cambiati(confronti):
    """Le voci in cui un numero è stato sostituito da un altro (es. un limite da 16 a 20):
    costanti con il valore cambiato, o funzioni in cui sono cambiati solo dei numeri."""
    cambi = []
    for conf in confronti:
        for v in conf.voci:
            if v.vecchia is None or v.nuova is None or v.stato in ("uguale", "descrizione"):
                continue
            if v.vecchia.numeri is None or v.nuova.numeri is None:
                continue
            if v.nuova.tipo != "costante" and \
                    solo_struttura(v.vecchia) != solo_struttura(v.nuova):
                continue   # codice riscritto: i numeri cambiati lì sono un dettaglio, non un limite
            tolti = sorted(n for n in v.vecchia.numeri - v.nuova.numeri if n not in NUMERI_BANALI)
            aggiunti = sorted(n for n in v.nuova.numeri - v.vecchia.numeri if n not in NUMERI_BANALI)
            if tolti and aggiunti:
                cambi.append((conf, v, tolti, aggiunti))
    return cambi


def controlla_numeri(cambi, indice):
    """Se un numero è cambiato in un punto, dove è rimasto il valore vecchio?
    Tipico: il limite passa da 16 a 20 ma una lista, un range() o un controllo usano ancora 16."""
    cercati = {}   # numero -> [(spiegazione, file in cui cercare o None = ovunque)]
    for conf, v, tolti, aggiunti in cambi:
        dove = v.nuova.nome if v.nuova.tipo != "modulo" else f"codice fuori dalle funzioni di {conf.nome}"
        # una costante con nome è un limite del programma: si cerca ovunque;
        # un numero cambiato dentro una funzione solo nello stesso file
        ambito = None if v.nuova.tipo == "costante" else os.path.normcase(conf.nuovo.percorso)
        for n in tolti:
            cercati.setdefault(n, []).append((f"in '{dove}' {mostra_numero(n)} è diventato "
                                              f"{', '.join(mostra_numero(a) for a in aggiunti)}",
                                              ambito))
    problemi = []
    if not cercati:
        return problemi
    for mod in indice.values():
        if mod.albero is None:
            continue
        qui = {n: next(sp for sp, ambito in voci if ambito in (None, os.path.normcase(mod.percorso)))
               for n, voci in cercati.items()
               if any(ambito in (None, os.path.normcase(mod.percorso)) for _, ambito in voci)}
        if not qui:
            continue
        nomefile = relativo(mod.percorso)
        trovati = {}   # (tipo, numero) -> righe

        def trova(tipo, n, riga):
            righe = trovati.setdefault((tipo, n), [])
            if riga not in righe:
                righe.append(riga)

        for nodo in mod.nodi:
            if isinstance(nodo, ast.Constant):
                valore = nodo.value
                for n in qui:
                    if type(valore) in (int, float) and valore == n:
                        trova("uguale", n, nodo.lineno)
                    elif type(valore) is int and type(n) is int and n >= 10 and valore == n - 1:
                        trova("meno1", n, nodo.lineno)
                    elif isinstance(valore, str) and re.search(
                            rf"(?<![\d.]){re.escape(mostra_numero(n))}(?![\d.])", valore):
                        trova("testo", n, nodo.lineno)
            elif isinstance(nodo, (ast.List, ast.Tuple)):
                for n in qui:
                    if type(n) is int and n >= 4 and len(nodo.elts) == n:
                        trova("lista", n, nodo.lineno)
        for (tipo, n), righe in sorted(trovati.items(), key=lambda x: min(x[1])):
            righe = sorted(righe)
            altre = f" (anche alle righe {', '.join(map(str, righe[1:]))})" if len(righe) > 1 else ""
            testo_n = mostra_numero(n)
            messaggio = {
                "uguale": f"c'è ancora il numero {testo_n}{altre}: {qui[n]}. "
                          f"Se è lo stesso limite, va cambiato anche qui",
                "meno1": f"c'è il numero {mostra_numero(n - 1)} (= {testo_n} − 1, spesso l'ultimo "
                         f"indice o un controllo con >){altre}: {qui[n]}",
                "lista": f"questa lista ha {testo_n} elementi{altre}: {qui[n]}. "
                         f"Se ne serve uno per ogni elemento, ora ne mancano",
                "testo": f"un testo contiene '{testo_n}'{altre}: {qui[n]}",
            }[tipo]
            problemi.append(Problema(VERIFICARE, nomefile, righe[0], messaggio))
    return problemi


# ---------------------------------------------------------------- modifiche ai file

class ErroreModifica(Exception):
    pass


def testo_entita(mod, f):
    if not f.inizio:
        raise ErroreModifica("questa parte non è un blocco unico e non si può copiare")
    return mod.righe[f.inizio - 1:f.fine]


def sposta_rientro(righe, da, a):
    """Cambia il rientro delle righe da `da` ad `a` (le righe vuote restano vuote)."""
    if da == a:
        return list(righe)
    risultato = []
    for r in righe:
        if not r.strip():
            risultato.append("")
        elif r.startswith(da):
            risultato.append(a + r[len(da):])
        else:
            risultato.append(r)
    return risultato


def righe_confronto(mod_v, fv, mod_n, fn):
    """Le righe delle due versioni di una voce, pronte per il confronto riga per riga."""
    if fv.inizio and fn.inizio:
        rv, rn = testo_entita(mod_v, fv), testo_entita(mod_n, fn)
        if fv.rientro != fn.rientro:
            rv = sposta_rientro(rv, fv.rientro, fn.rientro)
        return rv, rn
    return fv.sorgente.splitlines(), fn.sorgente.splitlines()


def blocchi(righe_v, righe_n):
    """I blocchi di righe diverse: (tipo, i1, i2, j1, j2) come difflib."""
    return [op for op in difflib.SequenceMatcher(None, righe_v, righe_n, autojunk=False)
            .get_opcodes() if op[0] != "equal"]


def controlla_aggiornato(mod):
    try:
        attuale = leggi(mod.percorso).split("\n")
    except OSError as e:
        raise ErroreModifica(f"impossibile leggere {mod.percorso}: {e}")
    if attuale[-1:] == [""]:
        attuale.pop()
    if attuale != mod.righe:
        raise ErroreModifica(f"{os.path.basename(mod.percorso)} è stato cambiato da un altro "
                             f"programma: premi 'Confronta' per rileggerlo")


def sostituisci_entita(da_mod, da_f, a_mod, a_f, verifica=True):
    """Mette in a_mod la versione di da_f al posto di a_f. Restituisce le righe nuove del file."""
    if verifica:
        controlla_aggiornato(a_mod)
    testo = sposta_rientro(testo_entita(da_mod, da_f), da_f.rientro, a_f.rientro)
    return a_mod.righe[:a_f.inizio - 1] + testo + a_mod.righe[a_f.fine:]


def applica_blocco(mod_v, fv, mod_n, fn, numero, verso="nuovo"):
    """Copia un solo blocco di righe diverse (numero = posizione in blocchi() delle righe di
    righe_confronto) dal vecchio al nuovo (verso="nuovo") o dal nuovo al vecchio.
    Restituisce (modulo da scrivere, righe nuove del file)."""
    if not (fv.inizio and fn.inizio):
        raise ErroreModifica("questa parte non si può copiare a blocchi")
    controlla_aggiornato(mod_n if verso == "nuovo" else mod_v)
    rv, rn = righe_confronto(mod_v, fv, mod_n, fn)
    elenco = blocchi(rv, rn)
    if not 0 <= numero < len(elenco):
        raise ErroreModifica("il blocco scelto non esiste più: premi 'Confronta'")
    _, i1, i2, j1, j2 = elenco[numero]
    if verso == "nuovo":
        nuove = rn[:j1] + rv[i1:i2] + rn[j2:]
        return mod_n, mod_n.righe[:fn.inizio - 1] + nuove + mod_n.righe[fn.fine:]
    nuove = sposta_rientro(rv[:i1] + rn[j1:j2] + rv[i2:], fn.rientro, fv.rientro)
    return mod_v, mod_v.righe[:fv.inizio - 1] + nuove + mod_v.righe[fv.fine:]


def inserisci_entita(da_mod, da_f, a_mod, verifica=True):
    """Copia in a_mod una voce che lì non c'è, nella stessa posizione che ha in da_mod."""
    if verifica:
        controlla_aggiornato(a_mod)
    testo = testo_entita(da_mod, da_f)
    genitore = da_f.nome.rpartition(".")[0]
    fratelli = sorted((f for f in da_mod.funzioni.values()
                       if f.nome.rpartition(".")[0] == genitore and f.inizio), key=lambda f: f.inizio)
    posizione = next(i for i, f in enumerate(fratelli) if f.nome == da_f.nome)
    vuote = 1 if genitore else 2
    righe = list(a_mod.righe)

    def presente(f):
        g = a_mod.funzioni.get(f.nome)
        return g if g is not None and g.inizio else None

    for f in reversed(fratelli[:posizione]):
        g = presente(f)
        if g is not None:
            spazio = 0 if g.tipo == da_f.tipo == "costante" else vuote
            testo = sposta_rientro(testo, da_f.rientro, g.rientro)
            return righe[:g.fine] + [""] * spazio + testo + righe[g.fine:]
    for f in fratelli[posizione + 1:]:
        g = presente(f)
        if g is not None:
            spazio = 0 if g.tipo == da_f.tipo == "costante" else vuote
            testo = sposta_rientro(testo, da_f.rientro, g.rientro)
            return righe[:g.inizio - 1] + testo + [""] * spazio + righe[g.inizio - 1:]
    if genitore:
        classe = a_mod.funzioni.get(genitore)
        if classe is None or not classe.inizio:
            raise ErroreModifica(f"nel file di destinazione non c'è la classe '{genitore}': "
                                 f"copia prima la classe")
        return righe[:classe.fine] + [""] + testo + righe[classe.fine:]
    while righe and not righe[-1].strip():
        righe.pop()
    return righe + ([""] * vuote if righe else []) + sposta_rientro(testo, da_f.rientro, "")


def elimina_entita(mod, f):
    controlla_aggiornato(mod)
    righe = mod.righe[:f.inizio - 1] + mod.righe[f.fine:]
    massimo = 1 if "." in f.nome else 2
    a = b = f.inizio - 1
    while a > 0 and not righe[a - 1].strip():
        a -= 1
    while b < len(righe) and not righe[b].strip():
        b += 1
    if b - a > massimo:
        del righe[a + massimo:b]
    return righe


def errore_sintassi(righe, percorso="<file>"):
    """Il messaggio dell'errore di sintassi che avrebbe il file con queste righe, o None."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ast.parse("\n".join(righe), filename=percorso)
    except (SyntaxError, ValueError) as e:
        return f"riga {getattr(e, 'lineno', '?')}: {getattr(e, 'msg', e)}"
    return None


def salva_copia(percorso):
    """Copia di sicurezza in .confronta_backup/ accanto al file, con data e ora."""
    cartella = os.path.join(os.path.dirname(os.path.abspath(percorso)), ".confronta_backup")
    os.makedirs(cartella, exist_ok=True)
    base = f"{os.path.basename(percorso)}.{time.strftime('%Y%m%d-%H%M%S')}"
    destinazione, n = os.path.join(cartella, base + ".bak"), 1
    while os.path.exists(destinazione):
        n += 1
        destinazione = os.path.join(cartella, f"{base}-{n}.bak")
    shutil.copy2(percorso, destinazione)
    return destinazione


def scrivi_modulo(mod, righe):
    """Salva le righe nel file del modulo (stessa codifica e stessi a capo). Restituisce la copia."""
    copia = salva_copia(mod.percorso)
    testo = mod.a_capo.join(righe) + (mod.a_capo if mod.finale_a_capo and righe else "")
    with open(mod.percorso, "w", encoding=mod.codifica, newline="") as f:
        f.write(testo)
    return copia


def entita_alla_riga(mod, riga):
    """La funzione o il metodo più interno che contiene la riga (o None)."""
    candidati = [f for f in mod.funzioni.values()
                 if f.inizio and f.inizio <= riga <= f.fine and f.tipo != "modulo"]
    return min(candidati, key=lambda f: f.fine - f.inizio, default=None)


def trova_voce(rapporto, percorso, nome):
    percorso = os.path.normcase(os.path.abspath(percorso))
    for conf in rapporto.confronti:
        for mod in (conf.nuovo, conf.vecchio):
            if mod is not None and os.path.normcase(mod.percorso) == percorso:
                for v in conf.voci:
                    if (v.nuova or v.vecchia).nome == nome:
                        return conf, v
    return None, None


# ---------------------------------------------------------------- modifiche collegate

CERTO, PROBABILE, INCERTO = "certo", "probabile", "incerto"


@dataclass
class Riferimento:
    """Un punto del progetto in cui compare il nome di una funzione, classe o costante."""
    mod: object
    riga: int
    colonna: int       # in caratteri, dove inizia il nome
    lunghezza: int
    tipo: str          # definizione, import, chiamata, uso, testo
    certezza: str      # certo, probabile, incerto
    nodo: object = None
    nota: str = ""
    alias: bool = False   # usata con un altro nome (import ... as): non si rinomina

    @property
    def testo_riga(self):
        return self.mod.righe[self.riga - 1] if 0 < self.riga <= len(self.mod.righe) else ""


@dataclass
class Cambio:
    """Sostituisce il testo da (riga, colonna) a (riga_fine, colonna_fine) con `testo`."""
    percorso: str
    riga: int
    colonna: int
    riga_fine: int
    colonna_fine: int
    testo: str
    descrizione: str
    certezza: str = CERTO
    prima: str = ""
    dopo: str = ""
    ritocco: bool = False   # togliendo l'ultimo elemento di un elenco: niente ", ]"


@dataclass
class Piano:
    """Un insieme di cambi su più file, da guardare prima e poi applicare tutti insieme."""
    titolo: str
    cambi: list = field(default_factory=list)
    moduli: dict = field(default_factory=dict)     # percorso -> Modulo
    righe_intere: dict = field(default_factory=dict)  # percorso -> righe nuove (file riscritti)
    saltati: list = field(default_factory=list)    # (file:riga, motivo) non cambiati


def colonna_caratteri(riga, col_byte):
    """ast conta le colonne in byte UTF-8: qui servono i caratteri (le lettere accentate!)."""
    return len(riga.encode("utf-8")[:col_byte].decode("utf-8", "replace"))


def cerca_parola(mod, da_riga, a_riga, parola, dopo=None):
    """Prima posizione (riga, colonna) di `parola` intera tra due righe, dopo il testo `dopo`."""
    schema = re.compile(rf"(?<![\w.]){re.escape(parola)}(?!\w)")
    partito = dopo is None
    for n in range(da_riga, a_riga + 1):
        testo = mod.righe[n - 1]
        inizio = 0
        if not partito:
            trovato = re.search(dopo, testo)
            if not trovato:
                continue
            partito, inizio = True, trovato.end()
        m = schema.search(testo, inizio)
        if m:
            return n, m.start()
    return None


def locali_di(funzione):
    """Nomi locali di una funzione (parametri e assegnazioni), senza quelli dichiarati global."""
    if hasattr(funzione, "_locali"):
        return funzione._locali
    nomi, globali = set(), set()
    if isinstance(funzione, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        a = funzione.args
        nomi |= {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs}
        nomi |= {x.arg for x in (a.vararg, a.kwarg) if x is not None}
    da_visitare = list(ast.iter_child_nodes(funzione))
    while da_visitare:
        n = da_visitare.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nomi.add(n.name)
            da_visitare.extend(n.decorator_list)
            continue
        if isinstance(n, ast.Lambda):
            continue
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            nomi.add(n.id)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            nomi |= {a.asname or a.name.split(".")[0] for a in n.names if a.name != "*"}
        elif isinstance(n, ast.ExceptHandler) and n.name:
            nomi.add(n.name)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            globali.update(n.names)
        da_visitare.extend(ast.iter_child_nodes(n))
    funzione._locali = nomi - globali
    return funzione._locali


def import_locali(funzione, nome):
    """Gli import dentro la funzione che danno il nome `nome` (non quelli di funzioni annidate)."""
    trovati, altri = [], False
    da_visitare = list(ast.iter_child_nodes(funzione))
    while da_visitare:
        n = da_visitare.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(n, (ast.Import, ast.ImportFrom)) and any(
                (a.asname or a.name.split(".")[0]) == nome for a in n.names):
            trovati.append(n)
        elif isinstance(n, ast.Name) and n.id == nome and isinstance(n.ctx, (ast.Store, ast.Del)):
            altri = True
        da_visitare.extend(ast.iter_child_nodes(n))
    return trovati, altri


def funzione_che_lega(nodo, nome):
    """La funzione più interna in cui `nome` è locale nel punto di `nodo` (o None)."""
    padre = getattr(nodo, "_padre", None)
    while padre is not None:
        if isinstance(padre, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) \
                and nome in locali_di(padre):
            return padre
        padre = getattr(padre, "_padre", None)
    return None


def legato_localmente(nodo, nome):
    """True se, nel punto di `nodo`, `nome` è una variabile locale di una funzione."""
    padre = getattr(nodo, "_padre", None)
    while padre is not None:
        if isinstance(padre, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) \
                and nome in locali_di(padre):
            return True
        if isinstance(padre, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            if any(isinstance(t, ast.Name) and t.id == nome
                   for g in padre.generators for t in ast.walk(g.target)):
                return True
        padre = getattr(padre, "_padre", None)
    return False


def classe_che_contiene(nodo):
    padre = getattr(nodo, "_padre", None)
    while padre is not None:
        if isinstance(padre, ast.ClassDef):
            return padre
        padre = getattr(padre, "_padre", None)
    return None


def nome_qualificato_classe(nodo_classe):
    parti = [nodo_classe.name]
    padre = getattr(nodo_classe, "_padre", None)
    while padre is not None:
        if isinstance(padre, ast.ClassDef):
            parti.insert(0, padre.name)
        padre = getattr(padre, "_padre", None)
    return ".".join(parti)


def collegamenti_modulo(mod, indice):
    """Gli import di un file verso il progetto: (alias di moduli, nomi importati)."""
    if hasattr(mod, "_collegamenti"):
        return mod._collegamenti
    alias, importati = {}, {}
    for n in mod.nodi:
        if isinstance(n, ast.ImportFrom):
            sorgente = risolvi_modulo(n.module or "", mod, indice, n.level)
            if sorgente is None:
                continue
            for a in n.names:
                if a.name == "*":
                    continue
                sub = sottomodulo(sorgente, a.name, indice) or (
                    indice.get(a.name) if n.level and not n.module else None)
                if sub is not None:
                    alias[a.asname or a.name] = sub
                else:
                    importati[a.asname or a.name] = (sorgente, a.name, n, a)
        elif isinstance(n, ast.Import):
            for a in n.names:
                m = risolvi_modulo(a.name, mod, indice)
                if m is not None:
                    chiave = a.asname or a.name.split(".")[0]
                    alias[chiave] = m if (a.asname or "." not in a.name) else \
                        risolvi_modulo(a.name.split(".")[0], mod, indice) or m
    mod._collegamenti = (alias, importati)
    return mod._collegamenti


def modulo_dell_espressione(espr, alias, indice):
    if isinstance(espr, ast.Name):
        return alias.get(espr.id)
    if isinstance(espr, ast.Attribute):
        base = modulo_dell_espressione(espr.value, alias, indice)
        return sottomodulo(base, espr.attr, indice) if base else None
    return None


def stesso_file(a, b):
    return os.path.normcase(a.percorso) == os.path.normcase(b.percorso)


def moduli_del_progetto(indice, *altri):
    visti, elenco = set(), []
    for m in list(indice.values()) + [m for m in altri if m is not None]:
        chiave = os.path.normcase(m.percorso)
        if chiave not in visti and m.albero is not None:
            visti.add(chiave)
            elenco.append(m)
    return elenco


def trova_riferimenti(indice, mod_def, f):
    """Tutti i punti del progetto collegati a f: definizione, import, chiamate e usi.
    Va bene anche per una voce rimossa (si cercano gli usi rimasti del suo nome)."""
    nome = f.nome_breve
    genitore = f.nome.rpartition(".")[0]
    trovati, visti = [], set()

    def aggiungi(mod, riga, colonna, tipo, certezza, nodo=None, nota="", lunghezza=None, alias=False):
        chiave = (os.path.normcase(mod.percorso), riga, colonna)
        if chiave not in visti:
            visti.add(chiave)
            trovati.append(Riferimento(mod, riga, colonna, lunghezza or len(nome), tipo, certezza,
                                       nodo, nota, alias))

    def importato_qui(mod, n, usato):
        """True se `usato` è locale solo perché importato da mod_def dentro la funzione."""
        funzione = funzione_che_lega(n, usato)
        if funzione is None:
            return False
        imp, altri = import_locali(funzione, usato)
        if altri or not imp:
            return False
        for i in imp:
            if isinstance(i, ast.ImportFrom):
                sorgente = risolvi_modulo(i.module or "", mod, indice, i.level)
                if sorgente is not None and stesso_file(sorgente, mod_def) and any(
                        a.name == nome and (a.asname or a.name) == usato for a in i.names):
                    continue
            return False
        return True

    def da_nodo(mod, n, tipo, certezza, nota="", alias=False):
        if isinstance(n, ast.Name):
            riga, col = n.lineno, n.col_offset
        else:   # Attribute: il nome è in fondo
            riga, col = n.end_lineno, n.end_col_offset - len(n.attr.encode("utf-8"))
        padre = getattr(n, "_padre", None)
        if tipo == "uso" and isinstance(padre, ast.Call) and padre.func is n:
            tipo = "chiamata"
        lunghezza = len(n.id if isinstance(n, ast.Name) else n.attr)
        aggiungi(mod, riga, colonna_caratteri(mod.righe[riga - 1], col), tipo, certezza, n, nota,
                 lunghezza, alias)

    moduli = moduli_del_progetto(indice, mod_def)
    mod_def = next((m for m in moduli if stesso_file(m, mod_def)), mod_def)
    definita = mod_def.funzioni.get(f.nome)

    # la definizione
    if definita is not None and definita.inizio and definita.tipo != "modulo":
        if definita.tipo == "costante":
            posizione = cerca_parola(mod_def, definita.riga, definita.riga, nome)
        else:
            posizione = cerca_parola(mod_def, definita.riga, definita.riga, nome,
                                     dopo=r"\b(def|class)\s+")
        if posizione:
            aggiungi(mod_def, *posizione, "definizione", CERTO)

    if not genitore:   # funzione, classe o costante del modulo
        for mod in moduli:
            alias, importati = collegamenti_modulo(mod, indice)
            altro_nome = None
            if stesso_file(mod, mod_def):
                locale = nome
                certezza = CERTO
            else:
                locale, certezza = None, CERTO
                for chiave, (sorgente, originale, imp, a) in importati.items():
                    if originale == nome and stesso_file(sorgente, mod_def):
                        if hasattr(a, "lineno"):
                            posizione = (a.lineno, colonna_caratteri(mod.righe[a.lineno - 1],
                                                                     a.col_offset))
                        else:
                            posizione = cerca_parola(mod, imp.lineno, imp.end_lineno, nome,
                                                     dopo=r"\bimport\b")
                        if posizione:
                            aggiungi(mod, *posizione, "import", CERTO, imp)
                        if a.asname is None:
                            locale = nome
                            if mod.legami_modulo.get(nome):
                                certezza = INCERTO   # nel file c'è anche un'altra def con quel nome
                        elif mod.legami.get(a.asname, 0) == 1:
                            altro_nome = a.asname
            for usato, come_alias in ((locale, False), (altro_nome, True)):
                if not usato:
                    continue
                for n in mod.nodi:
                    if isinstance(n, ast.Name) and n.id == usato and isinstance(n.ctx, ast.Load) \
                            and (not legato_localmente(n, usato) or importato_qui(mod, n, usato)):
                        da_nodo(mod, n, "uso", certezza if not come_alias else CERTO,
                                f"si chiama '{usato}' in questo file" if come_alias else "",
                                alias=come_alias)
            for n in mod.nodi:
                if isinstance(n, ast.Attribute) and n.attr == nome:
                    m = modulo_dell_espressione(n.value, alias, indice)
                    if m is not None and stesso_file(m, mod_def):
                        da_nodo(mod, n, "uso", CERTO)
                elif isinstance(n, ast.Call) and any(
                        modulo_dell_espressione(a, alias, indice) is not None
                        and stesso_file(modulo_dell_espressione(a, alias, indice), mod_def)
                        for a in n.args):
                    # getattr(modulo, "nome"), mock.patch.object(modulo, "nome"), ...
                    for a in n.args:
                        if isinstance(a, ast.Constant) and a.value == nome and a.lineno == a.end_lineno:
                            testo_riga = mod.righe[a.lineno - 1]
                            col = colonna_caratteri(testo_riga, a.col_offset)
                            col += len(re.match(r"[rRbBuU]*['\"]*", testo_riga[col:]).group())
                            aggiungi(mod, a.lineno, col, "testo", PROBABILE, a,
                                     "il nome scritto in un testo (es. mock.patch.object)")
                elif isinstance(n, ast.Constant) and isinstance(n.value, str) \
                        and f"{mod_def.nome}.{nome}" in n.value:   # es. mock.patch("pkg.mod.nome")
                    testo_riga = mod.righe[n.lineno - 1]
                    trovato = testo_riga.find(f"{mod_def.nome}.{nome}")
                    if trovato >= 0 and n.lineno == n.end_lineno:
                        aggiungi(mod, n.lineno, trovato + len(mod_def.nome) + 1, "testo", PROBABILE,
                                 n, "dentro un testo (es. mock.patch)")
        return trovati

    # metodo (o attributo di classe): self.nome nella classe, Classe.nome, e altri x.nome incerti
    nome_classe = genitore.rsplit(".", 1)[-1]
    altre_definizioni = sum(1 for m in moduli for g in m.funzioni.values()
                            if g.nome_breve == nome and "." in g.nome
                            and not (stesso_file(m, mod_def) and g.nome.rpartition(".")[0] == genitore))
    for mod in moduli:
        alias, importati = collegamenti_modulo(mod, indice)
        classe_qui = stesso_file(mod, mod_def) or any(
            originale == nome_classe and stesso_file(s, mod_def)
            for s, originale, _, _ in importati.values())
        for n in mod.nodi:
            if not (isinstance(n, ast.Attribute) and n.attr == nome):
                continue
            base = n.value
            if isinstance(base, ast.Name) and base.id in ("self", "cls") and stesso_file(mod, mod_def):
                contenitore = classe_che_contiene(n)
                if contenitore is not None and nome_qualificato_classe(contenitore) == genitore:
                    da_nodo(mod, n, "uso", CERTO)
                    continue
                if contenitore is not None and genitore in membri_basi(mod_def, contenitore):
                    da_nodo(mod, n, "uso", CERTO, "in una sottoclasse")
                    continue
            if isinstance(base, ast.Name) and base.id == nome_classe and classe_qui:
                da_nodo(mod, n, "uso", CERTO)
                continue
            if isinstance(base, ast.Attribute) and base.attr == nome_classe:
                m = modulo_dell_espressione(base.value, alias, indice)
                if m is not None and stesso_file(m, mod_def):
                    da_nodo(mod, n, "uso", CERTO)
                    continue
            if altre_definizioni:
                da_nodo(mod, n, "uso", INCERTO, "potrebbe essere un'altra classe con un metodo "
                                                "con lo stesso nome")
            else:
                da_nodo(mod, n, "uso", PROBABILE, "nel progetto nessun'altra classe ha questo nome "
                                                  "di metodo")
    return trovati


def membri_basi(mod, nodo_classe, visti=None):
    """I nomi (qualificati) delle classi da cui eredita, se sono nello stesso file."""
    visti = visti if visti is not None else set()
    risultato = set()
    for b in nodo_classe.bases:
        nome = ast.unparse(b)
        info = mod.classi.get(nome)
        if info is None or nome in visti:
            continue
        visti.add(nome)
        risultato.add(nome)
        for n in mod.nodi:
            if isinstance(n, ast.ClassDef) and nome_qualificato_classe(n) == nome:
                risultato |= membri_basi(mod, n, visti)
    return risultato


RIGA_TOLTA = "\x00riga tolta\x00"


def anteprima_cambi(piano):
    """Riempie prima/dopo di ogni cambio, con la riga com'era e come sarà."""
    for c in piano.cambi:
        mod = piano.moduli[c.percorso]
        righe = mod.righe[c.riga - 1:c.riga_fine]
        c.prima = " ⏎ ".join(r.strip() for r in righe)
        if c.testo == RIGA_TOLTA:
            c.dopo = "(tolta)" if c.riga == c.riga_fine else f"(tolte {c.riga_fine - c.riga + 1} righe)"
            continue
        nuove = righe_con_cambi(mod.righe, [c])[c.riga - 1:c.riga - 1 + len(
            (mod.righe[c.riga - 1][:c.colonna] + c.testo).split("\n"))]
        c.dopo = " ⏎ ".join(r.strip() for r in nuove)
    return piano


def righe_con_cambi(righe, cambi):
    """Le righe con i cambi applicati (dal fondo, così le posizioni restano giuste).
    Un cambio tutto dentro un altro (es. un elemento dentro una funzione tolta) non serve."""
    righe = list(righe)
    cambi = sorted(cambi, key=lambda c: ((c.riga, c.colonna), (-c.riga_fine, -c.colonna_fine)))
    esterni, fine_esterno = [], None
    for c in cambi:
        if fine_esterno is not None and (c.riga_fine, c.colonna_fine) <= fine_esterno:
            continue
        esterni.append(c)
        fine_esterno = (c.riga_fine, c.colonna_fine)
    limite = None
    for c in reversed(esterni):
        if limite is not None and (c.riga_fine, c.colonna_fine) > limite:
            continue   # si sovrappone a un altro cambio: si tiene il primo
        prima = righe[c.riga - 1][:c.colonna]
        dopo = righe[c.riga_fine - 1][c.colonna_fine:]
        if c.ritocco and re.match(r"\s*[\]\}]", dopo):
            prima = re.sub(r",\s*$", "", prima)
        originale = righe[c.riga - 1]
        righe[c.riga - 1:c.riga_fine] = (prima + c.testo + dopo).split("\n")
        if c.testo == "" and originale.strip() and not righe[c.riga - 1].strip():
            del righe[c.riga - 1]   # la riga è rimasta vuota: via
        limite = (c.riga, c.colonna)
    if RIGA_TOLTA in "\n".join(righe):
        righe = togli_righe_segnate(righe)
    return righe


def togli_righe_segnate(righe):
    """Toglie le righe segnate come tolte e non lascia più righe vuote di quante servono
    (2 prima di una def in cima al file, 1 dentro una classe o una funzione)."""
    risultato, segnate = [], []
    for r in righe:
        if r == RIGA_TOLTA or r.strip() == RIGA_TOLTA:
            segnate.append(len(risultato))
        else:
            risultato.append(r.replace(RIGA_TOLTA, ""))
    for posizione in reversed(segnate):
        inizio = posizione
        while inizio > 0 and not risultato[inizio - 1].strip():
            inizio -= 1
        fine = posizione
        while fine < len(risultato) and not risultato[fine].strip():
            fine += 1
        dopo = risultato[fine] if fine < len(risultato) else ""
        massimo = 0 if inizio == 0 or fine == len(risultato) else (
            2 if dopo and not dopo[0].isspace() and re.match(r"(def|class|async|@)", dopo) else 1)
        if inizio > 0 and fine < len(risultato) and dopo and dopo[0].isspace() \
                and risultato[inizio - 1].rstrip().endswith(":"):
            massimo = 0   # subito dopo "class X:" o "def f():"
        if fine - inizio > massimo:
            del risultato[inizio + massimo:fine]
    return risultato


def file_del_piano(piano, scelti=None):
    """percorso -> righe nuove, applicando solo i cambi scelti (default: certi e probabili)."""
    if scelti is None:
        scelti = [c for c in piano.cambi if c.certezza != INCERTO]
    risultato = {p: list(r) for p, r in piano.righe_intere.items()}
    per_file = {}
    for c in scelti:
        per_file.setdefault(c.percorso, []).append(c)
    for percorso, cambi in per_file.items():
        base = risultato.get(percorso, piano.moduli[percorso].righe)
        risultato[percorso] = righe_con_cambi(base, cambi)
    return risultato


def applica_piano(piano, scelti=None):
    """Scrive i file del piano (con copia di sicurezza). Restituisce [(percorso, dati di prima)]
    per poter annullare tutto insieme."""
    nuovi = file_del_piano(piano, scelti)
    for percorso in nuovi:
        controlla_aggiornato(piano.moduli[percorso])
    for percorso, righe in nuovi.items():
        errore = errore_sintassi(righe, percorso)
        if errore:
            raise ErroreModifica(f"{relativo(percorso)} avrebbe un errore di sintassi "
                                 f"({errore}): niente è stato cambiato")
    prima = []
    for percorso, righe in nuovi.items():
        with open(percorso, "rb") as f:
            prima.append((percorso, f.read()))
        scrivi_modulo(piano.moduli[percorso], righe)
    return prima


IDENTIFICATORE = re.compile(r"^[^\W\d]\w*$")


def piano_rinomina(indice, mod_def, f, nuovo_nome):
    """Rinomina f ovunque: definizione, import, chiamate, usi in tutti i file del progetto."""
    import keyword
    if not IDENTIFICATORE.match(nuovo_nome) or keyword.iskeyword(nuovo_nome):
        raise ErroreModifica(f"'{nuovo_nome}' non è un nome valido in Python")
    if nuovo_nome == f.nome_breve:
        raise ErroreModifica("il nome è lo stesso")
    prefisso = f.nome.rpartition(".")[0]
    completo = f"{prefisso}.{nuovo_nome}" if prefisso else nuovo_nome
    if completo in mod_def.funzioni or (not prefisso and nuovo_nome in mod_def.nomi_globali):
        raise ErroreModifica(f"in {os.path.basename(mod_def.percorso)} esiste già '{nuovo_nome}'")
    piano = Piano(f"Rinomina '{f.nome}' in '{nuovo_nome}'")
    for r in trova_riferimenti(indice, mod_def, f):
        if r.alias:
            continue
        piano.moduli[r.mod.percorso] = r.mod
        descrizione = {"definizione": "definizione", "import": "import", "chiamata": "chiamata",
                       "uso": "uso", "testo": "testo"}[r.tipo] + (f" ({r.nota})" if r.nota else "")
        piano.cambi.append(Cambio(r.mod.percorso, r.riga, r.colonna, r.riga, r.colonna + r.lunghezza,
                                  nuovo_nome, descrizione, r.certezza))
    if not piano.cambi:
        raise ErroreModifica(f"non trovo '{f.nome}' nel progetto")
    return anteprima_cambi(piano)


def chiamate_di(indice, mod_def, f):
    """Le chiamate a f nel progetto: (Riferimento, nodo Call). Per __init__, le chiamate alla classe."""
    if f.nome_breve == "__init__" and "." in f.nome:
        classe = mod_def.funzioni.get(f.nome.rpartition(".")[0])
        if classe is None:
            return []
        riferimenti = trova_riferimenti(indice, mod_def, classe)
    else:
        riferimenti = trova_riferimenti(indice, mod_def, f)
    risultato = []
    for r in riferimenti:
        padre = getattr(r.nodo, "_padre", None)
        if isinstance(padre, ast.Call) and padre.func is r.nodo:
            risultato.append((r, padre))
    return risultato


def rinomine_parametri(vecchi, nuovi):
    """Parametri rinominati: stesso posto, nome diverso, e il vecchio nome non c'è più."""
    tutti_v = set(vecchi.posizionali + vecchi.solo_nome)
    tutti_n = set(nuovi.posizionali + nuovi.solo_nome)
    return {a: b for a, b in zip(vecchi.posizionali, nuovi.posizionali)
            if a != b and a not in tutti_n and b not in tutti_v}


def riscrivi_argomenti(mod, call, vecchi, nuovi, valori):
    """Gli argomenti della chiamata adattati alla firma nuova: (lista di testi, None)
    oppure (None, motivo) se non si può fare da soli."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return None, "usa *argomenti o **argomenti: va controllata a mano"
    if any(isinstance(a, ast.GeneratorExp) for a in call.args):
        return None, "ha un generatore come argomento: va controllata a mano"
    rinomine = rinomine_parametri(vecchi, nuovi)
    nuovi_nomi = set(nuovi.posizionali + nuovi.solo_nome)
    valori_passati, ordine, extra = {}, [], []
    for i, a in enumerate(call.args):
        testo_a = segmento(mod.righe, a)
        if i < len(vecchi.posizionali):
            nome = rinomine.get(vecchi.posizionali[i], vecchi.posizionali[i])
            if nome in nuovi_nomi:
                valori_passati[nome] = (testo_a, True)
                ordine.append(nome)
        else:
            extra.append(testo_a)
    for k in call.keywords:
        nome = rinomine.get(k.arg, k.arg)
        if nome in nuovi_nomi or nuovi.var_nome:
            valori_passati[nome] = (segmento(mod.righe, k.value), False)
            ordine.append(nome)
    for nome in nuovi.richiesti + nuovi.richiesti_nome:
        if nome not in valori_passati:
            if nome not in valori:
                return None, f"manca il valore per il parametro nuovo '{nome}'"
            valori_passati[nome] = (valori[nome], False)
            ordine.append(nome)
    if extra and not nuovi.var_pos:
        return None, "ha più argomenti di quanti la firma nuova ne accetti: va controllata a mano"
    argomenti, usati = [], set()
    for nome in nuovi.posizionali:   # prima quelli senza nome, finché si può
        if nome in valori_passati and (valori_passati[nome][1] or nome in nuovi.solo_posizionali):
            argomenti.append(valori_passati[nome][0])
            usati.add(nome)
        else:
            break
    if extra and len(usati) == len(nuovi.posizionali):
        argomenti += extra
    for nome in ordine:
        if nome in usati:
            continue
        if nome in nuovi.solo_posizionali:
            return None, f"'{nome}' va passato senza nome ma non si può: va controllata a mano"
        argomenti.append(f"{nome}={valori_passati[nome][0]}")
        usati.add(nome)
    return argomenti, None


def piano_adatta_chiamate(indice, mod_def, f_nuova, vecchi, valori=None):
    """Adatta tutte le chiamate a f_nuova scritte per la firma vecchia (parametri `vecchi`).
    valori: testo da passare per i parametri nuovi obbligatori, es. {"velocita": "9600"}."""
    nuovi = f_nuova.parametri
    if vecchi is None or nuovi is None:
        raise ErroreModifica("questa funzione ha decoratori che possono cambiare gli argomenti: "
                             "le chiamate vanno adattate a mano")
    valori = valori or {}
    piano = Piano(f"Adatta le chiamate a '{f_nuova.nome}' alla firma nuova")
    for r, call in chiamate_di(indice, mod_def, f_nuova):
        mod = r.mod
        argomenti, motivo = riscrivi_argomenti(mod, call, vecchi, nuovi, valori)
        dove = f"{relativo(mod.percorso)}:{call.lineno}"
        if argomenti is None:
            piano.saltati.append((dove, motivo))
            continue
        # da "(" fino alla ")" finale
        func = call.func
        riga_p = func.end_lineno
        col_p = colonna_caratteri(mod.righe[riga_p - 1], func.end_col_offset)
        while mod.righe[riga_p - 1].find("(", col_p) < 0:
            riga_p, col_p = riga_p + 1, 0
        col_p = mod.righe[riga_p - 1].find("(", col_p)
        riga_f = call.end_lineno
        col_f = colonna_caratteri(mod.righe[riga_f - 1], call.end_col_offset)
        vecchio_testo = "\n".join(mod.righe[riga_p - 1:riga_f])
        vecchio_testo = vecchio_testo[col_p:len(vecchio_testo) - (len(mod.righe[riga_f - 1]) - col_f)]
        testo = "(" + ", ".join(argomenti) + ")"
        if len(mod.righe[riga_p - 1][:col_p] + testo) > 100 or "\n" in "".join(argomenti):
            rientro = re.match(r"\s*", mod.righe[call.lineno - 1]).group()
            testo = "(\n" + "".join(f"{rientro}    {a},\n" for a in argomenti) + f"{rientro})"
        if re.sub(r"\s+", "", vecchio_testo) == re.sub(r"\s+", "", testo).replace(",)", ")"):
            continue   # già giusta
        piano.moduli[mod.percorso] = mod
        piano.cambi.append(Cambio(mod.percorso, riga_p, col_p, riga_f, col_f, testo,
                                  f"chiamata a {ast.unparse(call.func)}", r.certezza))
    return anteprima_cambi(piano)


def nodo_di(mod, f):
    """Il nodo ast di una voce (def, class o assegnazione)."""
    for n in mod.nodi:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                and n.lineno == f.riga and n.name == f.nome_breve:
            return n
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.lineno == f.riga and f.tipo == "costante":
            return n
    return None


def nomi_usati(mod, f):
    """I nomi esterni che il codice di f usa, e i self.metodo() che chiama."""
    nodo = nodo_di(mod, f)
    if nodo is None:
        return set(), set()
    nomi, metodi = set(), set()
    for n in ast.walk(nodo):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in NOMI_PREDEFINITI \
                and not legato_localmente(n, n.id):
            nomi.add(n.id)
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) \
                and n.value.id in ("self", "cls"):
            metodi.add(n.attr)
    if f.tipo in ("funzione", "metodo"):   # i decoratori e i default sono valutati fuori
        nomi.discard(f.nome_breve)
    return nomi, metodi


def testo_import(mod, nome):
    """L'istruzione import che nel file definisce `nome` (solo quel nome), o None."""
    for stmt in mod.nodi:
        if isinstance(stmt, ast.Import):
            for a in stmt.names:
                if (a.asname or a.name.split(".")[0]) == nome:
                    return f"import {a.name}" + (f" as {a.asname}" if a.asname else "")
        elif isinstance(stmt, ast.ImportFrom):
            for a in stmt.names:
                if (a.asname or a.name) == nome:
                    return (f"from {'.' * stmt.level}{stmt.module or ''} import {a.name}"
                            + (f" as {a.asname}" if a.asname else ""))
    return None


def dipendenze_mancanti(da_mod, f, a_mod):
    """Cosa usa f nel file di partenza e manca nel file di arrivo: altre funzioni, classi,
    costanti e metodi della stessa classe (anche a catena), e gli import."""
    voci, importi, visti = [], [], {f.nome}
    coda = [f]
    while coda:
        g = coda.pop(0)
        nomi, metodi = nomi_usati(da_mod, g)
        for nome in sorted(nomi):
            if nome in visti or nome in a_mod.nomi_globali:
                continue
            visti.add(nome)
            dep = da_mod.funzioni.get(nome)
            if dep is not None and dep.inizio and dep.tipo != "modulo":
                voci.append(dep)
                coda.append(dep)
            else:
                imp = testo_import(da_mod, nome)
                if imp and imp not in importi:
                    importi.append(imp)
        classe = g.nome.rpartition(".")[0] if g.tipo == "metodo" else (
            g.nome if g.tipo == "classe" else "")
        if classe and g.tipo == "metodo":
            for m in sorted(metodi):
                completo = f"{classe}.{m}"
                dep = da_mod.funzioni.get(completo)
                if completo in visti or dep is None or completo in a_mod.funzioni:
                    continue
                visti.add(completo)
                voci.append(dep)
                coda.append(dep)
    return voci, importi


def rianalizza(mod, righe):
    nuovo = analizza(mod.percorso, mod.nome, "\n".join(righe))
    if nuovo.errore:
        raise ErroreModifica(f"{os.path.basename(mod.percorso)}: {nuovo.errore} "
                             f"(riga {nuovo.riga_errore})")
    nuovo.codifica, nuovo.a_capo, nuovo.finale_a_capo = mod.codifica, mod.a_capo, mod.finale_a_capo
    return nuovo


def aggiungi_import(mod, testi):
    """Righe del file con gli import aggiunti dopo l'ultimo import in cima al file."""
    righe = list(mod.righe)
    if not testi:
        return righe
    dopo = 0
    corpo = mod.albero.body
    if corpo and isinstance(corpo[0], ast.Expr) and isinstance(corpo[0].value, ast.Constant) \
            and isinstance(corpo[0].value.value, str):
        dopo = corpo[0].end_lineno
    for stmt in corpo:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            dopo = stmt.end_lineno
        elif not (isinstance(stmt, ast.Expr) and stmt is corpo[0]):
            break
    if dopo == 0:
        while dopo < len(righe) and righe[dopo].startswith("#"):
            dopo += 1   # #!/usr/bin/env python e # -*- coding
    aggiunte = list(testi)
    if dopo and not any(isinstance(s, (ast.Import, ast.ImportFrom)) for s in corpo):
        aggiunte = [""] + aggiunte
    return righe[:dopo] + aggiunte + righe[dopo:]


def piano_copia(da_mod, da_f, a_mod, a_f=None, con_dipendenze=True):
    """Copia da_f nell'altro file (al posto di a_f o al suo posto), insieme a quello che usa
    e lì manca. Restituisce (Piano, elenco di cosa viene copiato)."""
    controlla_aggiornato(a_mod)
    if a_f is not None:
        righe = sostituisci_entita(da_mod, da_f, a_mod, a_f, verifica=False)
    else:
        righe = inserisci_entita(da_mod, da_f, a_mod, verifica=False)
    copiati = [da_f.nome]
    if con_dipendenze:
        attuale = rianalizza(a_mod, righe)
        voci, importi = dipendenze_mancanti(da_mod, da_f, attuale)
        for v in voci:
            if v.nome in attuale.funzioni:
                continue
            righe = inserisci_entita(da_mod, v, attuale, verifica=False)
            attuale = rianalizza(a_mod, righe)
            copiati.append(v.nome)
        if importi:
            righe = aggiungi_import(attuale, importi)
            copiati += importi
    piano = Piano(f"Copia '{da_f.nome}'", moduli={a_mod.percorso: a_mod},
                  righe_intere={a_mod.percorso: righe})
    return piano, copiati


def usati_da(indice, mod, f):
    """Le funzioni, classi e costanti del progetto che f usa: [(nome, Modulo, Funzione)]."""
    nomi, metodi = nomi_usati(mod, f)
    alias, importati = collegamenti_modulo(mod, indice)
    risultato = []
    for nome in sorted(nomi):
        g = mod.funzioni.get(nome)
        if g is not None and g.inizio and g is not f:
            risultato.append((nome, mod, g))
        elif nome in importati:
            sorgente, originale, _, _ = importati[nome]
            g = sorgente.funzioni.get(originale)
            if g is not None:
                risultato.append((nome, sorgente, g))
    nodo = nodo_di(mod, f)
    if nodo is not None:
        for n in ast.walk(nodo):
            if isinstance(n, ast.Attribute):
                m = modulo_dell_espressione(n.value, alias, indice)
                if m is not None and n.attr in m.funzioni:
                    risultato.append((ast.unparse(n), m, m.funzioni[n.attr]))
    classe = f.nome.rpartition(".")[0]
    if classe:
        for nome in sorted(metodi):
            g = mod.funzioni.get(f"{classe}.{nome}")
            if g is not None and g is not f:
                risultato.append((f"self.{nome}", mod, g))
    visti, unici = set(), []
    for r in risultato:
        if (r[2].nome, r[1].percorso) not in visti:
            visti.add((r[2].nome, r[1].percorso))
            unici.append(r)
    return unici


# ---------------------------------------------------------------- cercare una parola e toglierla

@dataclass
class Occorrenza:
    """Un punto in cui compare la parola cercata, e cosa si può fare lì."""
    mod: object
    riga: int
    colonna: int
    trovato: str        # il testo trovato (es. "light_brown_hair")
    tipo: str           # funzione, classe, metodo, costante, tag, elenco, condizione, commento, nome…
    dentro: str         # la funzione o classe che la contiene ("" se fuori)
    proposta: str       # cosa farei, in parole
    cambi: list = field(default_factory=list)   # vuoto = da guardare o sistemare a mano
    certezza: str = PROBABILE
    categoria: str = "altro"   # tag, elenco, controllo, funzione, commento, altro
    padre: object = field(default=None, repr=False, compare=False)   # la definizione tolta

    @property
    def testo_riga(self):
        return self.mod.righe[self.riga - 1] if 0 < self.riga <= len(self.mod.righe) else ""


CATEGORIE = {
    "tag": "tag nei testi",
    "elenco": "elementi di elenchi e dizionari",
    "controllo": "controlli (condizioni if e chiamate da sole)",
    "funzione": "funzioni, classi e costanti con quel nome",
    "commento": "commenti",
}


def schema_parola(parola):
    """brown_hair trova anche Brown hair, BROWN-HAIR, brownHair, light_brown_hair."""
    pezzi = [re.escape(p) for p in re.split(r"[\s_\-]+", parola.strip()) if p]
    if not pezzi:
        raise ErroreModifica("scrivi la parola da cercare")
    return re.compile(r"[\s_\-]?".join(pezzi), re.I)


def normalizza_tag(testo):
    """ "(brown_hair:1.2)" -> "brown hair": senza pesi, parentesi, maiuscole e trattini."""
    testo = re.sub(r":\s*[\d.]+\s*$", "", testo.strip().strip("()[]{} ").strip())
    return re.sub(r"[\s_\-]+", " ", testo.strip("()[]{} ")).lower()


def lista_che_contiene(nodo):
    """La lista di istruzioni (body, orelse…) in cui sta l'istruzione, o None."""
    padre = getattr(nodo, "_padre", None)
    for campo in ("body", "orelse", "finalbody"):
        lista = getattr(padre, campo, None)
        if isinstance(lista, list) and any(x is nodo for x in lista):
            return lista
    for h in getattr(padre, "handlers", []) or []:
        if any(x is nodo for x in h.body):
            return h.body
    return None


def posizione(mod, riga, col_byte):
    return riga, colonna_caratteri(mod.righe[riga - 1], col_byte)


def inizio_di(mod, nodo):
    return posizione(mod, nodo.lineno, nodo.col_offset)


def fine_di(mod, nodo):
    return posizione(mod, nodo.end_lineno, nodo.end_col_offset)


def cambio_tra(mod, da, a, testo, descrizione, certezza, ritocco=False):
    return Cambio(mod.percorso, da[0], da[1], a[0], a[1], testo, descrizione, certezza,
                  ritocco=ritocco)


def cambio_togli_istruzione(mod, stmt, descrizione, certezza, da_riga=None):
    """Toglie le righe di un'istruzione (dalla riga da_riga, es. i decoratori), se occupa righe
    intere. None se sulla stessa riga c'è altro."""
    inizio = da_riga or stmt.lineno
    prima = mod.righe[inizio - 1][:colonna_caratteri(mod.righe[stmt.lineno - 1], stmt.col_offset)] \
        if inizio == stmt.lineno else ""
    dopo = mod.righe[stmt.end_lineno - 1][colonna_caratteri(mod.righe[stmt.end_lineno - 1],
                                                            stmt.end_col_offset):]
    if prima.strip() or (dopo.strip() and not dopo.strip().startswith("#")):
        return None
    c = Cambio(mod.percorso, inizio, 0, stmt.end_lineno, len(mod.righe[stmt.end_lineno - 1]),
               RIGA_TOLTA, descrizione, certezza)
    c.descrizione_base = descrizione
    c.lista = lista_che_contiene(stmt)
    c.rientro = re.match(r"\s*", mod.righe[stmt.lineno - 1]).group()
    return c


def cambio_togli_elemento(mod, contenitore, indice, descrizione, certezza):
    """Toglie un elemento da [..], (..), {..} o una coppia chiave: valore da un dizionario."""
    if isinstance(contenitore, ast.Dict):
        chiavi, valori = contenitore.keys, contenitore.values
        if any(k is None for k in chiavi):
            return None   # {**altro}: meglio a mano
        primi, ultimi = chiavi, valori
    else:
        primi = ultimi = contenitore.elts
    if len(primi) == 1:
        vuoto = {ast.List: "[]", ast.Tuple: "()", ast.Set: "set()", ast.Dict: "{}"}[type(contenitore)]
        return cambio_tra(mod, inizio_di(mod, contenitore), fine_di(mod, contenitore), vuoto,
                          descrizione, certezza)
    if indice < len(primi) - 1:
        return cambio_tra(mod, inizio_di(mod, primi[indice]), inizio_di(mod, primi[indice + 1]), "",
                          descrizione, certezza)
    da = inizio_di(mod, primi[indice])
    a = fine_di(mod, ultimi[indice])
    resto = mod.righe[a[0] - 1][a[1]:]
    virgola = re.match(r"\s*,", resto)
    if virgola:   # "x," alla fine di un elenco su più righe
        a = (a[0], a[1] + virgola.end())
    return cambio_tra(mod, da, a, "", descrizione, certezza, ritocco=not isinstance(contenitore,
                                                                                    ast.Tuple))


def condizione_che_contiene(nodo):
    """(if, operando) se il nodo sta nella condizione di un if: l'operando è il pezzo di un
    and/or che lo contiene (None se la condizione è tutta lì)."""
    figlio, padre = nodo, getattr(nodo, "_padre", None)
    operando = None
    while padre is not None and not isinstance(padre, ast.stmt):
        if isinstance(padre, ast.BoolOp) and operando is None:
            operando = (padre, figlio)
        figlio, padre = padre, getattr(padre, "_padre", None)
    if isinstance(padre, ast.If) and figlio is padre.test:
        return padre, operando
    return None, None


def azione_per(mod, nodo, cosa, schema):
    """Cosa fare di un nodo (un testo o un nome) per toglierlo senza rompere il codice.
    Restituisce (cambi, proposta, certezza, categoria)."""
    padre = getattr(nodo, "_padre", None)
    if isinstance(padre, (ast.List, ast.Tuple, ast.Set)) and any(e is nodo for e in padre.elts):
        i = next(i for i, e in enumerate(padre.elts) if e is nodo)
        c = cambio_togli_elemento(mod, padre, i, f"togli {cosa} dall'elenco", PROBABILE)
        if c is not None:
            return [c], "tolgo l'elemento dall'elenco", PROBABILE, "elenco"
    if isinstance(padre, ast.Dict):
        for i, (k, v) in enumerate(zip(padre.keys, padre.values)):
            if k is nodo or v is nodo:
                c = cambio_togli_elemento(mod, padre, i, f"togli {cosa} dal dizionario",
                                          PROBABILE if k is nodo else INCERTO)
                if c is not None:
                    return [c], "tolgo la coppia chiave: valore", c.certezza, "elenco"
    se, operando = condizione_che_contiene(nodo)
    if se is not None:
        if operando is not None:
            boolop, parte = operando
            altri = [v for v in boolop.values if v is not parte]
            if not any(schema.search(segmento(mod.righe, v)) for v in altri):
                i = next(i for i, v in enumerate(boolop.values) if v is parte)
                if i < len(boolop.values) - 1:
                    c = cambio_tra(mod, inizio_di(mod, parte), inizio_di(mod, boolop.values[i + 1]),
                                   "", f"togli {cosa} dalla condizione", PROBABILE)
                else:
                    c = cambio_tra(mod, fine_di(mod, boolop.values[i - 1]), fine_di(mod, parte), "",
                                   f"togli {cosa} dalla condizione", PROBABILE)
                return [c], "tolgo solo questo pezzo della condizione (and/or)", PROBABILE, "controllo"
        if se.orelse:
            return [], "è la condizione di un if con else/elif: va sistemato a mano", INCERTO, "controllo"
        certezza = PROBABILE if not [n for n in ast.walk(se.test) if isinstance(n, ast.Constant)
                                     and isinstance(n.value, str)
                                     and not schema.search(n.value)] else INCERTO
        c = cambio_togli_istruzione(mod, se, f"togli l'if con {cosa}", certezza)
        if c is not None:
            return [c], "tolgo tutto l'if (la condizione e quello che fa)", certezza, "controllo"
    if isinstance(padre, ast.Call) and padre.func is nodo:   # chiamata
        istruzione = getattr(padre, "_padre", None)
        if isinstance(istruzione, ast.Expr):
            c = cambio_togli_istruzione(mod, istruzione, f"togli la chiamata a {cosa}", PROBABILE)
            if c is not None:
                return [c], "tolgo la chiamata (il suo risultato non è usato)", PROBABILE, "controllo"
        sopra = getattr(padre, "_padre", None)
        if isinstance(sopra, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                and padre in sopra.decorator_list:
            nodo = padre
            padre = sopra
    if isinstance(padre, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
            and nodo in padre.decorator_list:
        c = cambio_togli_istruzione(mod, nodo, f"togli il decoratore {cosa}", PROBABILE)
        if c is not None:
            c.lista = None
            return [c], "tolgo il decoratore", PROBABILE, "controllo"
    return [], "", INCERTO, "altro"


def cambio_togli_tag(mod, costante, schema):
    """In un testo con tag separati da virgole ("1girl, brown_hair, smile") toglie solo i tag
    con la parola. None se il testo non è fatto così."""
    testo_sorgente = segmento(mod.righe, costante)
    m = re.match(r"(?is)^([rbuf]*)('''|\"\"\"|'|\")(.*)\2$", testo_sorgente)
    if not m or "," not in m.group(3) or "\\" in m.group(3):
        return None
    prefisso, virgolette, dentro_testo = m.groups()
    tag = dentro_testo.split(",")
    tenuti = [t for t in tag if not schema.search(t)]
    tolti = [t for t in tag if schema.search(t)]
    if not tolti or not tenuti and len(tag) == 1:
        return None
    if tenuti and schema.search(tag[0]):   # tolto il primo tag: niente spazio in testa
        tenuti[0] = tenuti[0].lstrip(" ")
    nuovo = prefisso + virgolette + ",".join(tenuti) + virgolette
    esatti = all(re.fullmatch(schema.pattern, normalizza_tag(t), re.I) for t in tolti)
    certezza = PROBABILE if esatti else INCERTO
    elenco = ", ".join(t.strip() for t in tolti)
    return cambio_tra(mod, inizio_di(mod, costante), fine_di(mod, costante), nuovo,
                      f"togli il tag {elenco}", certezza), elenco, certezza


def cerca(indice, parola, commenti=True, avanzamento=None):
    """Tutti i punti del progetto in cui compare la parola, con cosa si può fare in ognuno."""
    schema = schema_parola(parola)
    risultati = []
    moduli = [m for m in indice.values() if m.albero is not None]
    tolte = {}   # (percorso, nome) -> Occorrenza della funzione/costante tolta per intero
    for numero, mod in enumerate(moduli):
        if numero % 20 == 0:
            segnala_avanzamento(avanzamento, "ricerca", numero, len(moduli), relativo(mod.percorso))
        if not schema.search("\n".join(mod.righe)):
            continue
        risultati += cerca_nel_modulo(indice, mod, schema, commenti, tolte)
    segnala_avanzamento(avanzamento, "ricerca", len(moduli), len(moduli), "")
    # una funzione o costante tolta: i suoi usi negli altri file
    for (percorso, nome), occ in list(tolte.items()):
        risultati += usi_da_togliere(indice, occ, schema)
    # i punti dentro una funzione che si può togliere: se la si toglie, spariscono con lei
    definizioni = [o for o in risultati if o.tipo in ("funzione", "classe", "metodo", "costante")
                   and o.cambi and o.padre is None]
    finali, visti = [], set()
    for o in risultati:
        chiave = (os.path.normcase(o.mod.percorso), o.riga, o.colonna, o.tipo)
        if chiave in visti:
            continue
        visti.add(chiave)
        if o not in definizioni:
            for d in definizioni:
                c = d.cambi[0]
                if d.mod.percorso == o.mod.percorso and c.riga <= o.riga <= c.riga_fine:
                    o.contenitore = d
                    o.proposta += f" (se togli '{d.trovato}', sparisce con lei)"
                    break
        finali.append(o)
    gestiti = {(os.path.normcase(o.mod.percorso), o.riga) for o in finali if o.cambi}
    finali = [o for o in finali if not (o.tipo == "nome" and
                                        (os.path.normcase(o.mod.percorso), o.riga) in gestiti)]
    finali.sort(key=lambda o: (os.path.normcase(o.mod.percorso), o.riga, o.colonna))
    return finali


def riempi_pass(occorrenze):
    """Se si tolgono tutte le istruzioni di un blocco, al posto della prima va "pass"."""
    per_lista = {}
    for o in occorrenze:
        for c in o.cambi:
            lista = getattr(c, "lista", None)
            if lista is not None:
                per_lista.setdefault(id(lista), (lista, []))[1].append(c)
    for lista, cambi in per_lista.values():
        if len(cambi) >= len(lista):
            primo = min(cambi, key=lambda c: c.riga)
            primo.testo = f"{primo.rientro}pass"
            primo.descrizione += " (al suo posto pass: il blocco resterebbe vuoto)"


def cerca_nel_modulo(indice, mod, schema, commenti, tolte):
    risultati = []
    sorgente = "\n".join(mod.righe) + "\n"
    try:
        gettoni = list(tokenize.generate_tokens(io.StringIO(sorgente).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        gettoni = []
    costanti = {}
    for n in mod.nodi:
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            costanti[posizione(mod, n.lineno, n.col_offset)] = n
    nomi = {}
    for n in mod.nodi:
        if isinstance(n, ast.Name):
            nomi[posizione(mod, n.lineno, n.col_offset)] = n
        elif isinstance(n, ast.Attribute):
            nomi[posizione(mod, n.end_lineno, n.end_col_offset - len(n.attr.encode("utf-8")))] = n
    definizioni = {}
    for f in mod.funzioni.values():
        if f.tipo == "modulo" or not f.inizio:
            continue
        pos = cerca_parola(mod, f.riga, f.riga, f.nome_breve,
                           dopo=None if f.tipo == "costante" else r"\b(def|class)\s+")
        if pos:
            definizioni[pos] = f
    tipi_testo = {tokenize.STRING} | {getattr(tokenize, t) for t in ("FSTRING_START", "FSTRING_MIDDLE")
                                      if hasattr(tokenize, t)}
    for g in gettoni:
        if g.type not in tipi_testo | {tokenize.NAME, tokenize.COMMENT}:
            continue
        trovato = schema.search(g.string)
        if not trovato:
            continue
        riga, colonna = g.start
        funzione = entita_alla_riga(mod, riga)
        dentro_di = funzione.nome if funzione else ""
        base = dict(mod=mod, riga=riga, colonna=colonna, dentro=dentro_di)
        if g.type == tokenize.COMMENT:
            if not commenti:
                continue
            testo_riga = mod.righe[riga - 1]
            if testo_riga.strip().startswith("#"):
                c = Cambio(mod.percorso, riga, 0, riga, len(testo_riga), RIGA_TOLTA,
                           "togli la riga di commento", INCERTO)
                proposta = "tolgo la riga di commento"
            else:
                inizio = len(testo_riga[:colonna].rstrip())
                c = Cambio(mod.percorso, riga, inizio, riga, len(testo_riga), "",
                           "togli il commento in fondo alla riga", INCERTO)
                proposta = "tolgo il commento in fondo alla riga"
            risultati.append(Occorrenza(trovato=g.string.strip(), tipo="commento", proposta=proposta,
                                        cambi=[c], certezza=INCERTO, categoria="commento", **base))
            continue
        if g.type in tipi_testo:
            costante = costanti.get((riga, colonna))
            if costante is None:
                risultati.append(Occorrenza(trovato=trovato.group(), tipo="testo",
                                            proposta="testo composto (f-string): da guardare",
                                            certezza=INCERTO, **base))
                continue
            tag = cambio_togli_tag(mod, costante, schema)
            if tag is not None:
                c, elenco, certezza = tag
                risultati.append(Occorrenza(trovato=elenco, tipo="tag", certezza=certezza,
                                            proposta="tolgo solo questo tag dal testo",
                                            cambi=[c], categoria="tag", **base))
                continue
            cambi, proposta, certezza, categoria = azione_per(mod, costante, repr(costante.value),
                                                              schema)
            if cambi and normalizza_tag(costante.value).replace(" ", "") != \
                    normalizza_tag(trovato.group()).replace(" ", ""):
                certezza = INCERTO   # il testo dice anche altro
                for c in cambi:
                    c.certezza = INCERTO
            risultati.append(Occorrenza(trovato=costante.value if len(costante.value) < 60
                                        else costante.value[:57] + "...", tipo="testo",
                                        proposta=proposta or "da guardare: non so toglierlo da solo",
                                        cambi=cambi, certezza=certezza, categoria=categoria, **base))
            continue
        # un nome: una funzione, classe o costante da togliere per intero?
        f = definizioni.get((riga, colonna))
        if f is not None:
            occ = occorrenza_definizione(mod, f, base)
            risultati.append(occ)
            tolte[(mod.percorso, f.nome)] = occ
            continue
        nodo = nomi.get((riga, colonna))
        if nodo is not None and isinstance(nodo, (ast.Name, ast.Attribute)):
            continue   # gli usi delle funzioni tolte si cercano dopo, con usi_da_togliere
        risultati.append(Occorrenza(trovato=g.string, tipo="nome", certezza=INCERTO,
                                    proposta="nome di un parametro o di una variabile: da guardare",
                                    **base))
    # nomi usati (variabili, attributi) che non sono funzioni del progetto
    definite = {f.nome_breve for m in indice.values() for f in m.funzioni.values()}
    for n in mod.nodi:
        nome = n.id if isinstance(n, ast.Name) else (n.attr if isinstance(n, ast.Attribute) else None)
        if nome and schema.search(nome) and nome not in definite:
            riga, colonna = (posizione(mod, n.lineno, n.col_offset) if isinstance(n, ast.Name) else
                             posizione(mod, n.end_lineno,
                                       n.end_col_offset - len(n.attr.encode("utf-8"))))
            funzione = entita_alla_riga(mod, riga)
            risultati.append(Occorrenza(mod, riga, colonna, nome, "nome",
                                        funzione.nome if funzione else "",
                                        "variabile o attributo: da guardare", [], INCERTO))
    return risultati


def occorrenza_definizione(mod, f, base):
    tipo = f.tipo if f.tipo in ("funzione", "classe", "metodo", "costante") else "funzione"
    nodo = nodo_di(mod, f)
    c = cambio_togli_istruzione(mod, nodo, f"togli {TIPI[f.tipo]}{f.nome}", PROBABILE,
                                da_riga=f.inizio) if nodo is not None else None
    proposta = {"funzione": "tolgo la funzione", "classe": "tolgo la classe",
                "metodo": "tolgo il metodo", "costante": "tolgo la costante"}[tipo]
    if c is None:
        return Occorrenza(trovato=f.nome, tipo=tipo, proposta="da togliere a mano", certezza=INCERTO,
                          categoria="funzione", **base)
    return Occorrenza(trovato=f.nome, tipo=tipo, proposta=proposta, cambi=[c], categoria="funzione",
                      **base)


def usi_da_togliere(indice, occ, schema):
    """Gli usi di una funzione/costante tolta: quelli che si possono togliere senza rompere
    (import, elenchi, chiamate da sole, decoratori, condizioni) e gli altri da sistemare a mano.
    Se ne resta qualcuno da sistemare, la definizione resta (incerto) e in quei file resta
    anche l'import."""
    mod = occ.mod
    f = mod.funzioni.get(occ.trovato)
    if f is None:
        return []
    voci, bloccati = [], set()
    for r in trova_riferimenti(indice, mod, f):
        if r.tipo == "definizione" or r.alias and r.tipo == "import":
            continue
        funzione = entita_alla_riga(r.mod, r.riga)
        base = dict(mod=r.mod, riga=r.riga, colonna=r.colonna, trovato=r.testo_riga.strip()[:60],
                    dentro=funzione.nome if funzione else "")
        if r.tipo == "import":
            c = cambio_togli_import(r.mod, r.nodo, f.nome_breve)
            voci.append(("import", Occorrenza(tipo="uso", proposta=f"tolgo '{f.nome_breve}' "
                                              f"dall'import", cambi=[c] if c else [],
                                              certezza=PROBABILE, categoria="funzione", padre=occ,
                                              **base)))
            continue
        if r.tipo == "testo":
            voci.append(("altro", Occorrenza(tipo="uso", proposta="il nome in un testo (es. "
                                             "mock.patch): da guardare", certezza=INCERTO, padre=occ,
                                             **base)))
            continue
        cambi, proposta, certezza, categoria = azione_per(r.mod, r.nodo, f.nome_breve, schema)
        if r.certezza == INCERTO:
            certezza = INCERTO
            for c in cambi:
                c.certezza = INCERTO
        if not cambi and r.certezza != INCERTO:
            bloccati.add(os.path.normcase(r.mod.percorso))
            proposta = f"usa '{f.nome}' in un modo che non so togliere da solo: da sistemare a mano"
        elif not cambi:
            proposta = "forse è un'altra cosa con lo stesso nome: da guardare"
        voci.append(("uso", Occorrenza(tipo="uso", proposta=proposta, cambi=cambi,
                                       certezza=certezza, categoria=categoria if cambi else "funzione",
                                       padre=occ, **base)))
    risultati = []
    for genere, o in voci:
        if genere == "import" and os.path.normcase(o.mod.percorso) in bloccati:
            o.cambi, o.certezza = [], INCERTO
            o.proposta = "l'import resta: in questo file la funzione è ancora usata"
        risultati.append(o)
    if bloccati:
        punti = sum(1 for g, o in voci if g == "uso" and not o.cambi and o.certezza != INCERTO
                    or g == "uso" and "da sistemare a mano" in o.proposta)
        occ.certezza = INCERTO
        for c in occ.cambi:
            c.certezza = INCERTO
        occ.proposta += (f" — ma è ancora usata in {punti} punti da sistemare a mano: "
                         f"toglierla adesso romperebbe il programma")
    return risultati


def cambio_togli_import(mod, stmt, nome):
    """Toglie un nome da "from x import a, nome, b" (o tutta la riga se era l'unico)."""
    if not isinstance(stmt, ast.ImportFrom):
        return None
    restano = [a for a in stmt.names if a.name != nome]
    if not restano:
        c = cambio_togli_istruzione(mod, stmt, f"togli import {nome}", PROBABILE)
        return c
    nuovo = ast.ImportFrom(module=stmt.module, names=restano, level=stmt.level)
    testo = ast.unparse(nuovo)
    rientro = re.match(r"\s*", mod.righe[stmt.lineno - 1]).group()
    if len(rientro + testo) > 100:
        nomi = ",\n".join(f"{rientro}    {ast.unparse(a)}" for a in restano)
        testo = f"from {'.' * stmt.level}{stmt.module or ''} import (\n{nomi},\n{rientro})"
    return cambio_tra(mod, inizio_di(mod, stmt), fine_di(mod, stmt), testo,
                      f"togli {nome} dall'import", PROBABILE)


def scelte(occorrenze, categorie=None):
    """Le occorrenze da togliere: quelle delle categorie scelte, più gli usi delle funzioni che
    vengono tolte (senza di loro il programma si romperebbe)."""
    categorie = set(CATEGORIE) if categorie is None else set(categorie)
    tolte_def = {id(o) for o in occorrenze if o.categoria == "funzione" and o.padre is None
                 and "funzione" in categorie}
    return [o for o in occorrenze
            if id(getattr(o, "contenitore", None)) not in tolte_def   # sparisce con la funzione
            and (o.categoria in categorie
                 and (o.padre is None or o.categoria != "funzione" or id(o.padre) in tolte_def)
                 or o.padre is not None and id(o.padre) in tolte_def)]


def piano_togli(occorrenze, parola, categorie=None):
    """Il piano con i cambi proposti per le categorie scelte (tag, elenco, controllo, funzione,
    commento), da guardare e scegliere prima di applicarlo."""
    piano = Piano(f"Togli '{parola}'")
    occorrenze = scelte(occorrenze, categorie)
    for o in occorrenze:   # "pass" solo se si svuota davvero un blocco con queste scelte
        for c in o.cambi:
            if hasattr(c, "descrizione_base"):
                c.testo, c.descrizione = RIGA_TOLTA, c.descrizione_base
    riempi_pass(occorrenze)
    for o in occorrenze:
        if o.cambi:
            for c in o.cambi:
                piano.moduli[c.percorso] = o.mod
                if c not in piano.cambi:
                    piano.cambi.append(c)
        else:
            piano.saltati.append((f"{relativo(o.mod.percorso)}:{o.riga}", o.proposta))
    return anteprima_cambi(piano)


# ---------------------------------------------------------------- esecuzione del programma

RIGA_TRACEBACK = re.compile(r'File "(?P<file>[^"]+)", line (?P<riga>\d+)(?:, in (?P<funzione>[^\s]+))?')
RIGA_ERRORE = re.compile(r"^(?:[\w.]+(?:Error|Exception|Warning|Exit|Interrupt)|[\w.]+Error)\b.*")


@dataclass
class Esecuzione:
    quale: str            # "nuovo" o "vecchio"
    comando: str
    cartella: str
    codice: object        # codice di uscita, None se fermata
    uscita: str
    durata: float
    spiegazione: list = field(default_factory=list)
    mappa: dict = field(default_factory=dict)   # file della copia temporanea -> Modulo


def prepara_comando(comando, file=None):
    """{file} diventa il file scelto; 'python' diventa questo Python se non si trova."""
    if file:
        comando = comando.replace("{file}", f'"{file}"')
    primo = comando.split(" ", 1)[0]
    if primo in ("python", "python3", "py") and not shutil.which(primo):
        comando = f'"{sys.executable}"' + comando[len(primo):]
    return comando


def avvia(comando, cartella):
    """Avvia il comando e restituisce il processo, con l'uscita (stdout+stderr) leggibile."""
    ambiente = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    extra = {} if os.name == "nt" else {"start_new_session": True}
    return subprocess.Popen(comando, shell=True, cwd=cartella, env=ambiente,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, **extra)


def ferma(processo):
    """Ferma il programma avviato e quelli che ha avviato lui."""
    if processo.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(processo.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            import signal
            os.killpg(processo.pid, signal.SIGKILL)
    except OSError:
        processo.kill()


def esegui(comando, cartella, quale="nuovo", timeout=None):
    inizio = time.time()
    processo = avvia(comando, cartella)
    try:
        dati, _ = processo.communicate(timeout=timeout)
        codice = processo.returncode
    except subprocess.TimeoutExpired:
        ferma(processo)
        dati, _ = processo.communicate()
        codice = None
        dati += f"\n[fermato dopo {timeout} secondi]\n".encode()
    return Esecuzione(quale, comando, cartella, codice, dati.decode("utf-8", "replace"),
                      time.time() - inizio)


def spiega_esecuzione(es, rapporto):
    """Righe di spiegazione: che errore è, in quale file e funzione, e se quella è cambiata."""
    if es.codice == 0:
        return ["finito senza errori (codice di uscita 0)"]
    righe = []
    if es.codice is None:
        righe.append("fermato prima della fine")
    else:
        righe.append(f"finito con errore (codice di uscita {es.codice})")
    errore = next((r.strip() for r in reversed(es.uscita.splitlines())
                   if RIGA_ERRORE.match(r.strip())), None)
    if errore:
        righe.append(f"errore: {errore}")
    passi = [(m.group("file"), int(m.group("riga")), m.group("funzione") or "")
             for m in RIGA_TRACEBACK.finditer(es.uscita)]
    moduli = {os.path.normcase(m.percorso): m for m in rapporto.indice.values()}
    for conf in rapporto.confronti:
        for m in (conf.vecchio, conf.nuovo):
            if m is not None:
                moduli.setdefault(os.path.normcase(m.percorso), m)
    nostri = []
    for file, riga, funzione in passi:
        completo = os.path.normcase(os.path.abspath(os.path.join(es.cartella, file)))
        reale = os.path.normcase(os.path.realpath(os.path.join(es.cartella, file)))
        if reale in es.mappa:
            nostri.append((es.mappa[reale], riga, funzione))
        elif completo in moduli:
            nostri.append((moduli[completo], riga, funzione))
    if not passi:
        return righe
    if not nostri:
        righe.append("l'errore è avvenuto fuori dai file del progetto (in una libreria)")
        return righe
    for posizione, (mod, riga, funzione) in enumerate(reversed(nostri)):
        f = entita_alla_riga(mod, riga)
        stato = ""
        if f is not None:
            _, voce = trova_voce(rapporto, mod.percorso, f.nome)
            if voce is not None and voce.stato != "uguale":
                stato = f" — {STATI[voce.stato][1].lower()} rispetto al vecchio"
        nome = f"'{f.nome}'" if f else \
            "codice fuori dalle funzioni" if funzione == "<module>" else f"'{funzione}'"
        testo_riga = mod.righe[riga - 1].strip() if 0 < riga <= len(mod.righe) else ""
        prefisso = "è successo in" if posizione == 0 else "chiamato da"
        righe.append(f"{prefisso} {relativo(mod.percorso)}:{riga}, {nome}{stato}: {testo_riga}")
        if posizione >= 4:
            break
    return righe


# ---------------------------------------------------------------- testo per il terminale

STATI = {
    "uguale": ("=", "uguale", ""),
    "descrizione": ("≈", "descrizione cambiata", "36"),
    "modificata": ("~", "codice cambiato", "33"),
    "firma": ("!", "FIRMA CAMBIATA", "35;1"),
    "valore": ("!", "VALORE CAMBIATO", "35;1"),
    "aggiunta": ("+", "aggiunta", "32"),
    "rimossa": ("-", "RIMOSSA", "31;1"),
}
PLURALI = {"aggiunta": "aggiunte", "rimossa": "rimosse", "firma": "con firma cambiata",
           "valore": "costanti con valore cambiato",
           "modificata": "con codice cambiato", "descrizione": "con descrizione cambiata"}
COLORI_GRAVITA = {ERRORE: "31;1", ATTENZIONE: "33;1", VERIFICARE: "36"}


def testo(rapporto, colori=False, diff=False, solo_differenze=False):
    def c(codice, s):
        return f"\033[{codice}m{s}\033[0m" if colori and codice else s

    righe = [c("1", "=" * 78), c("1", f"CONFRONTO  {rapporto.titolo}"), c("1", "=" * 78)]
    for conf in rapporto.confronti:
        if solo_differenze and not conf.cambiato:
            continue
        righe.append("")
        if conf.vecchio is None:
            righe.append(c("32;1", f"### {conf.nome}  (FILE NUOVO)"))
        elif conf.nuovo is None:
            righe.append(c("31;1", f"### {conf.nome}  (FILE RIMOSSO)"))
        else:
            righe.append(c("1", f"### {conf.nome}"))
        if conf.abbinamento and conf.abbinamento != "stesso percorso":
            righe.append(c("36", f"    abbinamento: {conf.abbinamento}"))
        for mod, quale in ((conf.vecchio, "vecchio"), (conf.nuovo, "nuovo")):
            if mod is not None and mod.errore:
                righe.append(c("31;1", f"    file {quale}: {mod.errore} (riga {mod.riga_errore})"))
        prima = len(conf.vecchio.funzioni) if conf.vecchio else 0
        dopo = len(conf.nuovo.funzioni) if conf.nuovo else 0
        riepilogo = [f"{prima} definizioni prima, {dopo} dopo"]
        riepilogo += [f"{conf.conta(stato)} {etichetta}" for stato, etichetta in PLURALI.items()
                      if conf.conta(stato)]
        righe.append("    " + " | ".join(riepilogo))
        con_modifiche = {(v.nuova or v.vecchia).nome.rpartition(".")[0]
                         for v in conf.voci if v.stato != "uguale"}
        for v in conf.voci:
            if solo_differenze and v.stato == "uguale" and v.nuova.nome not in con_modifiche:
                continue
            simbolo, etichetta, colore = STATI[v.stato]
            f = v.nuova or v.vecchia
            rientro = "    " + "  " * f.nome.count(".")
            riga_v = v.vecchia.riga if v.vecchia else "-"
            riga_n = v.nuova.riga if v.nuova else "-"
            firma = firma_breve(f) if f.tipo != "classe" else f.firma
            if v.stato in ("firma", "valore"):
                firma = cambio_firma(v)
            tipo = TIPI[f.tipo]
            righe.append(f"{rientro}{c(colore, simbolo + ' ' + etichetta.ljust(20))} "
                         f"{tipo}{c('1', f.nome_breve)}{firma}   [righe {riga_v}→{riga_n}]")
            descr = f.descrizione or "(nessuna descrizione)"
            if v.stato == "descrizione":
                descr = f"prima: {v.vecchia.descrizione or '-'}\n{rientro}{' ' * 23}" \
                        f"ora:   {v.nuova.descrizione or '-'}"
            righe.append(f"{rientro}{' ' * 23}{c('2', descr)}")
            if v.nota:
                righe.append(f"{rientro}{' ' * 23}{c('33', '→ ' + v.nota)}")
            if diff and v.stato in ("modificata", "firma", "valore"):
                for d in diff_funzione(v.vecchia, v.nuova):
                    colore_d = "32" if d.startswith("+") else "31" if d.startswith("-") else "2"
                    righe.append(f"{rientro}{' ' * 25}{c(colore_d, d)}")
    for es in rapporto.esecuzioni:
        righe += ["", c("1", "=" * 78),
                  c("1", f"ESECUZIONE ({es.quale}): {es.comando}   [cartella {es.cartella}, "
                         f"{es.durata:.1f} s]"), c("1", "=" * 78)]
        uscita = es.uscita.rstrip().splitlines()
        if len(uscita) > 30:
            righe.append(c("2", f"... ({len(uscita) - 30} righe prima non mostrate)"))
        righe += ["  " + r for r in uscita[-30:]]
        colore = "32;1" if es.codice == 0 else "31;1"
        righe.append("")
        for i, r in enumerate(es.spiegazione):
            righe.append(c(colore if i == 0 else "1", "→ " + r))
    righe += ["", c("1", "=" * 78)]
    errori = sum(1 for p in rapporto.problemi if p.gravita == ERRORE)
    righe.append(c("1", f"PROBLEMI TROVATI  ({errori} errori, {len(rapporto.problemi) - errori} "
                        f"altri; controllati {rapporto.file_controllati} file in "
                        f"{relativo(rapporto.cartella_controllata)})"))
    righe.append(c("1", "=" * 78))
    if not rapporto.problemi:
        righe.append(c("32", "Nessun problema trovato."))
    separato = False
    for p in rapporto.problemi:
        if not p.vicino and not separato:
            altri = sum(1 for q in rapporto.problemi if not q.vicino)
            righe += ["", c("1", f"--- {altri} nei file della cartella che non c'entrano con quelli "
                                 f"confrontati ---")]
            separato = True
        righe.append(f"{c(COLORI_GRAVITA[p.gravita], p.gravita.ljust(13))} {p.file}:{p.riga}")
        righe.append(f"{' ' * 14}{p.messaggio}")
    return "\n".join(righe)


TIPI = {"classe": "class ", "metodo": "", "funzione": "def ", "costante": "", "modulo": ""}


def cambio_firma(v):
    if v.stato == "valore":
        return f"{v.vecchia.firma}  →  {v.nuova.firma[3:]}"
    return f"{firma_breve(v.vecchia)}  →  {firma_breve(v.nuova)}"


def diff_funzione(vecchia, nuova):
    righe = difflib.unified_diff(vecchia.sorgente.splitlines(), nuova.sorgente.splitlines(),
                                 lineterm="", n=1)
    return [r for r in righe if not r.startswith(("---", "+++"))]


# ---------------------------------------------------------------- HTML

CSS = """
body{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:24px;color:#1d1d1f;background:#fafafa}
h1{font-size:20px}h2{font-size:17px;margin-top:28px;border-bottom:1px solid #ddd;padding-bottom:4px}
table{border-collapse:collapse;width:100%;background:#fff;font-size:14px}
td,th{border-bottom:1px solid #eee;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#f0f0f0;position:sticky;top:0}
code{font-family:Consolas,Menlo,monospace;font-size:13px}
.descr{color:#555}.nota{color:#a15c00;font-size:13px}.riepilogo{color:#555;margin:4px 0 10px}
.s{font-weight:600;white-space:nowrap;border-radius:4px;padding:1px 6px;font-size:12px}
.uguale{color:#777}.descrizione{background:#e0f4f7}.modificata{background:#fff4d6}
.firma{background:#f3e0f7;color:#6b1d86}.aggiunta{background:#ddf5e1;color:#14622a}
.rimossa{background:#fde2e1;color:#9b1c1c}
.ERRORE{background:#fde2e1;color:#9b1c1c}.ATTENZIONE{background:#fff4d6;color:#7a5200}
.DA{background:#e0f4f7;color:#0b5866}
pre{background:#f6f6f6;padding:8px;overflow:auto;font-size:12px;margin:6px 0 0}
pre .p{color:#14622a;background:#e9f9ec}pre .m{color:#9b1c1c;background:#fdeeee}
.ok{color:#14622a;font-weight:600}label{font-size:14px;color:#555}
"""


def html_rapporto(rapporto):
    e = html.escape
    parti = [f"<!DOCTYPE html><html lang='it'><head><meta charset='utf-8'>"
             f"<title>Confronto {e(rapporto.titolo)}</title><style>{CSS}</style></head><body>",
             f"<h1>Confronto <code>{e(rapporto.titolo)}</code></h1>"]
    errori = sum(1 for p in rapporto.problemi if p.gravita == ERRORE)
    parti.append(f"<h2>Problemi trovati: {errori} errori, {len(rapporto.problemi) - errori} altri"
                 f"</h2><p class='riepilogo'>Controllati {rapporto.file_controllati} file in "
                 f"<code>{e(os.path.abspath(rapporto.cartella_controllata))}</code>.</p>")
    if rapporto.problemi:
        parti.append("<table><tr><th>Gravità</th><th>Dove</th><th>Problema</th></tr>")
        for p in rapporto.problemi:
            parti.append(f"<tr><td><span class='s {p.gravita.split()[0]}'>{e(p.gravita)}</span></td>"
                         f"<td><code>{e(p.file)}:{p.riga}</code></td><td>{e(p.messaggio)}</td></tr>")
        parti.append("</table>")
    else:
        parti.append("<p class='ok'>Nessun problema trovato.</p>")
    for es in rapporto.esecuzioni:
        parti.append(f"<h2>Esecuzione ({e(es.quale)}): <code>{e(es.comando)}</code></h2>"
                     f"<p class='riepilogo'>Cartella <code>{e(es.cartella)}</code>, "
                     f"{es.durata:.1f} s</p><ul>"
                     + "".join(f"<li>{e(r)}</li>" for r in es.spiegazione)
                     + f"</ul><details><summary>uscita del programma</summary><pre>"
                       f"{e(es.uscita[-20000:])}</pre></details>")
    parti.append("<p><label><input type='checkbox' id='solo' onchange=\"document.body.classList"
                 ".toggle('nascondi',this.checked)\"> mostra solo le differenze</label></p>"
                 "<style>.nascondi .tr-uguale,.nascondi .file-uguale{display:none}</style>")
    for conf in rapporto.confronti:
        classe = "" if conf.cambiato else " class='file-uguale'"
        etichetta = " (file nuovo)" if conf.vecchio is None else \
            " (file rimosso)" if conf.nuovo is None else ""
        parti.append(f"<div{classe}><h2><code>{e(conf.nome)}</code>{etichetta}</h2>")
        if conf.abbinamento and conf.abbinamento != "stesso percorso":
            parti.append(f"<p class='riepilogo'>Abbinamento: {e(conf.abbinamento)}</p>")
        for mod, quale in ((conf.vecchio, "vecchio"), (conf.nuovo, "nuovo")):
            if mod is not None and mod.errore:
                parti.append(f"<p class='s rimossa'>File {quale}: {e(mod.errore)} "
                             f"(riga {mod.riga_errore})</p>")
        prima = len(conf.vecchio.funzioni) if conf.vecchio else 0
        dopo = len(conf.nuovo.funzioni) if conf.nuovo else 0
        conteggi = ", ".join(f"{conf.conta(s)} {etichetta}" for s, etichetta in PLURALI.items()
                             if conf.conta(s))
        con_modifiche = {(v.nuova or v.vecchia).nome.rpartition(".")[0]
                         for v in conf.voci if v.stato != "uguale"}
        parti.append(f"<p class='riepilogo'>{prima} definizioni prima, {dopo} dopo"
                     f"{'; ' + conteggi if conteggi else ''}</p>")
        if not conf.voci:
            parti.append("</div>")
            continue
        parti.append("<table><tr><th>Stato</th><th>Nome e firma</th><th>Descrizione</th>"
                     "<th>Righe</th></tr>")
        for v in conf.voci:
            f = v.nuova or v.vecchia
            firma = firma_breve(f) if f.tipo != "classe" else f.firma
            if v.stato in ("firma", "valore"):
                firma = cambio_firma(v)
            tipo = TIPI[f.tipo]
            rientro = 18 * f.nome.count(".")
            descr = e(f.descrizione) if f.descrizione else "<i>(nessuna descrizione)</i>"
            if v.stato == "descrizione":
                descr = (f"<s>{e(v.vecchia.descrizione or '-')}</s><br>"
                         f"{e(v.nuova.descrizione or '-')}")
            if v.nota:
                descr += f"<div class='nota'>→ {e(v.nota)}</div>"
            if v.stato in ("modificata", "firma", "valore"):
                righe_diff = []
                for d in diff_funzione(v.vecchia, v.nuova):
                    cl = "p" if d.startswith("+") else "m" if d.startswith("-") else ""
                    righe_diff.append(f"<span class='{cl}'>{e(d)}</span>" if cl else e(d))
                descr += ("<details><summary>mostra le differenze</summary><pre>"
                          + "\n".join(righe_diff) + "</pre></details>")
            riga_v = v.vecchia.riga if v.vecchia else "–"
            riga_n = v.nuova.riga if v.nuova else "–"
            riga_classe = "tr-padre" if f.nome in con_modifiche else f"tr-{v.stato}"
            parti.append(f"<tr class='{riga_classe}'><td><span class='s {v.stato}'>"
                         f"{e(STATI[v.stato][1])}</span></td><td style='padding-left:{8 + rientro}px'>"
                         f"<code>{e(tipo)}<b>{e(f.nome_breve)}</b>{e(firma)}</code></td>"
                         f"<td class='descr'>{descr}</td><td>{riga_v}→{riga_n}</td></tr>")
        parti.append("</table></div>")
    parti.append("</body></html>")
    return "\n".join(parti)


# ---------------------------------------------------------------- avvio

def cartella_e_file(percorso):
    """Dove eseguire il comando e che cosa mettere al posto di {file}."""
    if os.path.isdir(percorso):
        return os.path.abspath(percorso), None
    return os.path.dirname(os.path.abspath(percorso)), os.path.abspath(percorso)


def dove_eseguire(rapporto, quale, percorso):
    """(cartella, file per {file}, mappa) per eseguire il nuovo o il vecchio."""
    if quale == "vecchio" and rapporto.vecchi_sparsi:
        cartella, mappa = copia_con_i_vecchi(rapporto)
        return cartella, None, mappa
    if rapporto.radice_nuova and quale == "nuovo":
        return rapporto.radice_nuova, None, {}
    cartella, file = cartella_e_file(percorso)
    return cartella, file, {}


def esegui_entrambi(rapporto, vecchio, nuovo, comando, timeout=None):
    """Esegue il nuovo; se fallisce, anche il vecchio, per confrontare. Se i vecchi sono
    file sparsi, il vecchio si esegue in una copia del progetto con i file vecchi al loro posto."""
    cartella, file, mappa = dove_eseguire(rapporto, "nuovo", nuovo)
    es = esegui(prepara_comando(comando, file), cartella, "nuovo", timeout)
    es.spiegazione = spiega_esecuzione(es, rapporto)
    rapporto.esecuzioni.append(es)
    if es.codice != 0 and (rapporto.vecchi_sparsi or os.path.isdir(vecchio) or "{file}" in comando):
        cartella, file, mappa = dove_eseguire(rapporto, "vecchio", vecchio)
        ev = esegui(prepara_comando(comando, file), cartella, "vecchio", timeout)
        ev.mappa = mappa
        ev.spiegazione = spiega_esecuzione(ev, rapporto)
        if mappa:
            ev.spiegazione.insert(0, "eseguito in una copia del progetto con i file vecchi al loro "
                                     f"posto ({cartella})")
        rapporto.esecuzioni.append(ev)
    return rapporto.esecuzioni


def apri_finestra(vecchio=None, nuovo=None, comando=None):
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import confronta_gui
    except ImportError as e:
        print(__doc__)
        print(f"La finestra non si può aprire ({e}). Metti confronta_gui.py nella stessa "
              f"cartella di questo file; su Linux serve anche il pacchetto python3-tk.")
        return 2
    return confronta_gui.avvia(vecchio, nuovo, comando)


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
        if not argv:
            return apri_finestra()
    parser = argparse.ArgumentParser(
        description="Confronta due file .py (o due cartelle): funzioni con descrizioni, "
                    "differenze e probabili cause dei guasti.")
    parser.add_argument("vecchio", nargs="?", help="file o cartella della versione che funzionava")
    parser.add_argument("nuovo", nargs="?", help="file o cartella della versione nuova")
    parser.add_argument("--vecchi", nargs="+", metavar="FILE",
                        help="più file vecchi, anche sparsi (es. calcoli_vecchio.py): ognuno viene "
                             "abbinato al file del nuovo con lo stesso nome o il contenuto più simile")
    parser.add_argument("--nuovi", nargs="+", metavar="FILE",
                        help="più file nuovi (oppure la cartella del progetto)")
    parser.add_argument("--progetto", help="cartella del progetto in cui cercare chi usa il file nuovo")
    parser.add_argument("--html", metavar="FILE", help="salva anche un rapporto HTML")
    parser.add_argument("--apri", action="store_true", help="apre il rapporto HTML nel browser")
    parser.add_argument("--diff", action="store_true", help="mostra le righe cambiate di ogni funzione")
    parser.add_argument("--solo-differenze", action="store_true",
                        help="nasconde funzioni e file rimasti uguali")
    parser.add_argument("--senza-colori", action="store_true", help="testo senza colori")
    parser.add_argument("--esegui", metavar="COMANDO",
                        help="esegue il programma (es. \"python main.py\"; {file} = il file "
                             "confrontato) e spiega dove si ferma; se il nuovo fallisce prova "
                             "anche il vecchio")
    parser.add_argument("--timeout", type=float, metavar="SECONDI",
                        help="ferma il programma eseguito dopo tanti secondi")
    parser.add_argument("--cerca", metavar="PAROLA",
                        help="cerca una parola (anche Brown hair, brown-hair, brownHair) nei file "
                             "nuovi e dice cosa si potrebbe togliere senza rompere il programma")
    parser.add_argument("--finestra", action="store_true",
                        help="apre la finestra per confrontare e spostare le funzioni")
    args = parser.parse_args(argv)
    posizionali = [p for p in (args.vecchio, args.nuovo) if p]
    if args.vecchi:   # con --vecchi, i percorsi senza opzione sono il nuovo
        vecchi, nuovi = args.vecchi, args.nuovi or posizionali
    else:
        vecchi = posizionali[:1]
        nuovi = args.nuovi or posizionali[1:]
    if args.cerca:
        dove = nuovi or posizionali or vecchi
        if not dove:
            parser.error("con --cerca serve la cartella o i file in cui cercare")
        rapporto = confronta_insieme([], dove, args.progetto)
        occorrenze = cerca(rapporto.indice, args.cerca)
        for o in occorrenze:
            stato = "" if not o.cambi else f"[{o.certezza}] "
            print(f"{relativo(o.mod.percorso)}:{o.riga}  {o.tipo}"
                  f"{f' in {o.dentro}' if o.dentro else ''}: {o.trovato}")
            print(f"    {stato}{o.proposta}")
        togliibili = sum(1 for o in occorrenze if o.cambi)
        print(f"\n'{args.cerca}': {len(occorrenze)} punti, {togliibili} che si possono togliere "
              f"(per toglierli usa la finestra: scheda Cerca)")
        return 0
    if args.finestra:
        return apri_finestra(" | ".join(vecchi) or None, " | ".join(nuovi) or None, args.esegui)
    if not vecchi or not nuovi:
        parser.error("servono il vecchio e il nuovo (o nessun argomento, per aprire la finestra)")

    for p in vecchi + nuovi:
        if not os.path.exists(p):
            parser.error(f"non trovo '{p}'")
    if len(vecchi) == 1 and len(nuovi) == 1 and os.path.isfile(vecchi[0]) and os.path.isfile(nuovi[0]):
        rapporto = confronta_file(vecchi[0], nuovi[0], args.progetto)
    else:
        rapporto = confronta_insieme(vecchi, nuovi, args.progetto)

    if args.esegui:
        esegui_entrambi(rapporto, vecchi[0], nuovi[0], args.esegui, args.timeout)
        for es in rapporto.esecuzioni:   # la copia temporanea per il vecchio non serve più
            if es.mappa and os.path.basename(es.cartella).startswith("confronta_vecchio_"):
                shutil.rmtree(es.cartella, ignore_errors=True)

    colori = not args.senza_colori and sys.stdout.isatty() and "NO_COLOR" not in os.environ
    if colori and os.name == "nt":
        os.system("")   # attiva i colori nella console di Windows
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    print(testo(rapporto, colori, args.diff, args.solo_differenze))
    if args.html:
        with open(args.html, "w", encoding="utf-8") as f:
            f.write(html_rapporto(rapporto))
        print(f"\nRapporto HTML: {os.path.abspath(args.html)}")
        if args.apri:
            webbrowser.open("file://" + os.path.abspath(args.html).replace("\\", "/"))
    errori = any(p.gravita == ERRORE for p in rapporto.problemi)
    fallito = any(es.quale == "nuovo" and es.codice != 0 for es in rapporto.esecuzioni)
    return 1 if errori or fallito else 0


if __name__ == "__main__":
    sys.exit(main())
