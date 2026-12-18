"""Confronta due script Python (o due cartelle) e cerca cosa si è rotto.

Elenca le funzioni, le classi e i metodi di ogni file con la loro descrizione
(docstring, o il commento sopra la def), dice cosa è stato aggiunto, rimosso,
rinominato o cambiato, e poi cerca nel codice nuovo le cause tipiche di un guasto:

  * nomi usati ma non più definiti (funzioni rimosse o rinominate);
  * `from modulo import x` e `modulo.x` quando x non esiste più in quel modulo;
  * chiamate con argomenti che non vanno più bene per la firma nuova
    (parametro aggiunto, tolto o rinominato);
  * `self.metodo()` quando la classe non ha più quel metodo;
  * funzioni definite due volte nello stesso file (vale solo l'ultima).

Usa solo la libreria standard: funziona senza internet, con Python 3.9 o successivo.

Uso:
  python confronta_py.py vecchio.py nuovo.py
  python confronta_py.py vecchia_cartella nuova_cartella
  python confronta_py.py vecchio.py nuovo.py --progetto cartella_del_progetto
  python confronta_py.py vecchio.py nuovo.py --html rapporto.html --apri
  python confronta_py.py vecchio.py nuovo.py --diff --solo-differenze
  python confronta_py.py        (senza argomenti: finestre per scegliere i file)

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
import os
import sys
import tempfile
import tokenize
import webbrowser
from dataclasses import dataclass, field

CARTELLE_IGNORATE = {".git", ".hg", ".svn", "__pycache__", "venv", ".venv", "env", ".env",
                     "build", "dist", "node_modules", "site-packages", ".tox", ".nox",
                     ".mypy_cache", ".pytest_cache", ".idea", ".vscode"}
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
    nome: str              # "funzione", "Classe" o "Classe.metodo"
    tipo: str              # funzione, metodo, classe
    firma: str
    descrizione: str
    riga: int
    impronta: str          # cambia se cambia il codice (docstring esclusa)
    corpo: str             # codice normalizzato, per riconoscere le rinomine
    sorgente: str          # testo originale, per il diff
    decoratori: list
    parametri: object = None   # Parametri, o None se non si possono controllare le chiamate

    @property
    def nome_breve(self):
        return self.nome.rsplit(".", 1)[-1]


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

    def conta(self, stato):
        return sum(1 for v in self.voci if v.stato == stato)

    @property
    def cambiato(self):
        return (self.vecchio is None or self.nuovo is None
                or any(v.stato != "uguale" for v in self.voci)
                or bool(self.vecchio.errore) != bool(self.nuovo.errore))


# ---------------------------------------------------------------- lettura dei file

def leggi(percorso):
    try:
        with tokenize.open(percorso) as f:
            return f.read()
    except (SyntaxError, UnicodeDecodeError):
        with open(percorso, encoding="latin-1") as f:
            return f.read()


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


def crea_funzione(nodo, nome, tipo, righe, sorgente, in_classe):
    decoratori = [nome_decoratore(d) for d in nodo.decorator_list]
    firma = f"({ast.unparse(nodo.args)})"
    if nodo.returns is not None:
        firma += f" -> {ast.unparse(nodo.returns)}"
    if isinstance(nodo, ast.AsyncFunctionDef):
        firma = "async " + firma
    corpo = "\n".join(ast.unparse(s) for s in senza_docstring(nodo.body))
    parametri = None
    if all(d in DECORATORI_SICURI for d in decoratori):
        statico = "staticmethod" in decoratori
        parametri = Parametri.da_ast(nodo.args, salta_primo=in_classe and not statico)
    return Funzione(nome, tipo, firma, descrizione_di(nodo, righe), nodo.lineno,
                    impronta("\n".join(decoratori) + firma + corpo), corpo,
                    ast.get_source_segment(sorgente, nodo) or "", decoratori, parametri)


def crea_classe(nodo, nome, righe, sorgente):
    basi = [ast.unparse(b) for b in nodo.bases]
    decoratori = [nome_decoratore(d) for d in nodo.decorator_list]
    firma = f"({', '.join(basi + [ast.unparse(k) for k in nodo.keywords])})" if basi or nodo.keywords else ""
    resto = [s for s in senza_docstring(nodo.body)
             if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    corpo = "\n".join(ast.unparse(s) for s in resto)
    sorgente_breve = "\n".join(righe[nodo.lineno - 1:nodo.lineno]) + "\n" + corpo
    return Funzione(nome, "classe", firma, descrizione_di(nodo, righe), nodo.lineno,
                    impronta("\n".join(decoratori) + firma + corpo), corpo, sorgente_breve,
                    decoratori)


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


def conta_legami(albero):
    """Per ogni nome, quante volte viene assegnato in tutto il file (in qualsiasi funzione)."""
    conta = {}

    def aggiungi(nome):
        conta[nome] = conta.get(nome, 0) + 1

    for n in ast.walk(albero):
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


def analizza(percorso, nome_modulo):
    """Legge un file .py e ne ricava funzioni, classi e nomi definiti."""
    mod = Modulo(os.path.abspath(percorso), nome_modulo)
    try:
        sorgente = leggi(percorso)
    except OSError as e:
        mod.errore = f"impossibile leggere il file: {e}"
        return mod
    mod.righe = sorgente.splitlines()
    try:
        mod.albero = ast.parse(sorgente, filename=percorso)
    except SyntaxError as e:
        mod.errore = f"errore di sintassi: {e.msg}"
        mod.riga_errore = e.lineno or 0
        return mod
    for n in ast.walk(mod.albero):
        for figlio in ast.iter_child_nodes(n):
            figlio._padre = n
    mod.legami = conta_legami(mod.albero)
    mod.dinamico = "globals()" in sorgente

    def visita(blocco, prefisso, classe):
        visti = {}
        for stmt in blocco:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                nome = prefisso + stmt.name
                duplicato = stmt.name in visti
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
    for n in ast.walk(mod.albero):  # `global x` in una funzione crea x nel modulo
        if isinstance(n, ast.Global):
            mod.nomi_globali.update(n.names)
    return mod


def parametri_classe(nodo, info):
    """Cosa si passa a Classe(...): i parametri di __init__, se si possono sapere."""
    if nodo.decorator_list or nodo.keywords or "__new__" in info.metodi:
        return None
    if "__init__" in info.metodi:
        return info.metodi["__init__"].parametri
    if not nodo.bases:
        return Parametri([], [], [], [], [], False, False)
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
    if a.tipo != b.tipo:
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
                             if c not in CARTELLE_IGNORATE and not c.endswith(".egg-info"))
        for f in sorted(files):
            if f.endswith(".py"):
                completo = os.path.join(radice, f)
                yield completo, os.path.relpath(completo, cartella)


def indicizza_cartella(cartella, ricorsiva=True, escludi=()):
    escludi = {os.path.normcase(os.path.abspath(e)) for e in escludi}
    indice = {}
    if ricorsiva:
        elenco = file_python(cartella)
    else:
        elenco = ((os.path.join(cartella, f), f) for f in sorted(os.listdir(cartella))
                  if f.endswith(".py") and os.path.isfile(os.path.join(cartella, f)))
    for completo, relativo in elenco:
        if os.path.normcase(os.path.abspath(completo)) in escludi:
            continue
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
    if nome in indice:
        return indice[nome]
    cartella = os.path.dirname(mod.percorso)   # script che importano un file vicino
    for m in indice.values():
        if os.path.dirname(m.percorso) == cartella and m.nome.rsplit(".", 1)[-1] == nome \
                and os.path.basename(m.percorso) != "__init__.py":
            return m
    candidati = [m for k, m in indice.items() if k.endswith("." + nome)]
    return candidati[0] if len(candidati) == 1 else None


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
    return f if f and "." not in f.nome else None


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
        bm, ba, bc = membri_classe(mod, base, visti)
        metodi.update(bm)
        attributi |= ba
        completo = completo and bc
    metodi.update(info.metodi)
    attributi |= info.attributi
    return metodi, attributi, completo


def controlla_modulo(mod, indice):
    problemi = []
    nomefile = os.path.relpath(mod.percorso)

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
               for n in ast.walk(mod.albero))
    if not star:
        non_definiti = {}
        for n in ast.walk(mod.albero):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) \
                    and n.id not in mod.legami and n.id not in NOMI_PREDEFINITI:
                non_definiti.setdefault(n.id, []).append(n.lineno)
        for nome, righe in sorted(non_definiti.items(), key=lambda x: x[1][0]):
            dove = "" if len(righe) == 1 else f" (usato {len(righe)} volte, righe " \
                f"{', '.join(map(str, righe[:8]))}{'…' if len(righe) > 8 else ''})"
            segnala(ERRORE, righe[0], f"'{nome}' non è definito da nessuna parte{dove}"
                                      f"{suggerimento(nome, mod.legami)}")

    # import dal progetto e alias di moduli del progetto
    alias = {}           # nome nel file -> Modulo del progetto
    importati = {}       # nome nel file -> (Modulo, nome originale)
    for n in ast.walk(mod.albero):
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

    for n in ast.walk(mod.albero):
        if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load):
            m = modulo_di(n.value)
            if m is None or m.dinamico or m.errore or sottomodulo(m, n.attr, indice):
                continue
            if n.attr not in m.nomi_globali and n.attr not in NOMI_MODULO:
                segnala(ERRORE, n.lineno, f"usa '{ast.unparse(n)}', ma in '{m.nome}' "
                                          f"'{n.attr}' non esiste{suggerimento(n.attr, m.nomi_globali)}")

    # chiamate a funzioni di cui si conosce la firma
    for n in ast.walk(mod.albero):
        if not isinstance(n, ast.Call):
            continue
        bersaglio, sede = None, mod
        if isinstance(n.func, ast.Name):
            nome = n.func.id
            f = funzione_di_modulo(mod, nome)
            if f and mod.legami.get(nome, 0) == mod.legami_modulo.get(nome, 0):
                bersaglio = f
            elif nome in importati:
                sede, originale = importati[nome]
                bersaglio = funzione_di_modulo(sede, originale)
        elif isinstance(n.func, ast.Attribute):
            sede = modulo_di(n.func.value)
            if sede is not None:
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

    # self.metodo() dentro le classi
    for nome_classe in mod.classi:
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


def firma_breve(f):
    return f.firma.replace("(self, ", "(").replace("(self)", "()") \
        .replace("(cls, ", "(").replace("(cls)", "()")


def nodo_della_funzione(mod, f):
    for n in ast.walk(mod.albero):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno == f.riga \
                and n.name == f.nome_breve:
            return n
    return None


def usi_da_verificare(confronti, indice, gia_segnalati):
    """Dove compaiono ancora i nomi di funzioni rimosse o con una firma non più compatibile."""
    cercati = {}   # nome breve -> (spiegazione, tipo, percorso del file che la definiva)
    for conf in confronti:
        sede = (conf.nuovo or conf.vecchio).percorso
        for v in conf.voci:
            if v.stato == "rimossa":
                f, motivo = v.vecchia, f"'{v.vecchia.nome}' è stata rimossa da {conf.nome}" \
                    + (f", {v.nota}" if v.nota else "")
            elif v.stato == "firma" and not v.nota.startswith("compatibile") \
                    and v.nuova.tipo != "classe":
                f, motivo = v.nuova, (f"la firma di '{v.nuova.nome}' è cambiata: "
                                      f"{firma_breve(v.vecchia)} → {firma_breve(v.nuova)}")
            else:
                continue
            if not f.nome_breve.startswith("__"):
                cercati.setdefault(f.nome_breve, (motivo, f.tipo, sede))
    problemi = []
    for mod in indice.values():
        if mod.albero is None:
            continue
        nomefile = os.path.relpath(mod.percorso)
        trovati = {}   # (nome, testo) -> righe
        for n in ast.walk(mod.albero):
            if isinstance(n, ast.Attribute) and n.attr in cercati \
                    and isinstance(n.ctx, ast.Load):
                nome = n.attr
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in cercati \
                    and cercati[n.id][1] != "metodo":
                nome = n.id
                # un'altra funzione con lo stesso nome definita in questo file: non è lei
                if mod.legami_modulo.get(nome) and mod.percorso != cercati[nome][2]:
                    continue
            else:
                continue
            if (nomefile, n.lineno) in gia_segnalati:
                continue
            righe = trovati.setdefault((nome, ast.unparse(n)), [])
            if n.lineno not in righe:
                righe.append(n.lineno)
        for (nome, testo_uso), righe in trovati.items():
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


def confronta_file(vecchio, nuovo, progetto=None):
    if progetto:
        indice = indicizza_cartella(progetto, ricorsiva=True, escludi=[vecchio])
        cartella = progetto
    else:
        cartella = os.path.dirname(os.path.abspath(nuovo))
        indice = indicizza_cartella(cartella, ricorsiva=False, escludi=[vecchio])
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
    titolo = f"{os.path.relpath(vecchio)}  →  {os.path.relpath(nuovo)}"
    return esegui_controlli(titolo, confronti, indice, cartella)


def confronta_cartelle(vecchia, nuova):
    vecchi = indicizza_cartella(vecchia)
    nuovi = indicizza_cartella(nuova)
    per_file_v = {os.path.relpath(m.percorso, vecchia): m for m in vecchi.values()}
    per_file_n = {os.path.relpath(m.percorso, nuova): m for m in nuovi.values()}
    confronti = [confronta_moduli(rel.replace("\\", "/"), per_file_v.get(rel), per_file_n.get(rel))
                 for rel in sorted(set(per_file_v) | set(per_file_n))]
    # funzioni spostate da un file all'altro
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
    titolo = f"{os.path.relpath(vecchia)}  →  {os.path.relpath(nuova)}"
    return esegui_controlli(titolo, confronti, nuovi, nuova)


def esegui_controlli(titolo, confronti, indice, cartella):
    problemi = []
    for mod in indice.values():
        problemi += controlla_modulo(mod, indice)
    segnalati = {(p.file, p.riga) for p in problemi}
    problemi += usi_da_verificare(confronti, indice, segnalati)
    problemi.sort(key=lambda p: (ORDINE_GRAVITA[p.gravita], p.file, p.riga))
    return Rapporto(titolo, confronti, problemi, len(indice), cartella)


# ---------------------------------------------------------------- testo per il terminale

STATI = {
    "uguale": ("=", "uguale", ""),
    "descrizione": ("≈", "descrizione cambiata", "36"),
    "modificata": ("~", "codice cambiato", "33"),
    "firma": ("!", "FIRMA CAMBIATA", "35;1"),
    "aggiunta": ("+", "aggiunta", "32"),
    "rimossa": ("-", "RIMOSSA", "31;1"),
}
PLURALI = {"aggiunta": "aggiunte", "rimossa": "rimosse", "firma": "con firma cambiata",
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
            if v.stato == "firma":
                firma = f"{firma_breve(v.vecchia)}  →  {firma_breve(v.nuova)}"
            tipo = {"classe": "class ", "metodo": "", "funzione": "def "}[f.tipo]
            righe.append(f"{rientro}{c(colore, simbolo + ' ' + etichetta.ljust(20))} "
                         f"{tipo}{c('1', f.nome_breve)}{firma}   [righe {riga_v}→{riga_n}]")
            descr = f.descrizione or "(nessuna descrizione)"
            if v.stato == "descrizione":
                descr = f"prima: {v.vecchia.descrizione or '-'}\n{rientro}{' ' * 23}" \
                        f"ora:   {v.nuova.descrizione or '-'}"
            righe.append(f"{rientro}{' ' * 23}{c('2', descr)}")
            if v.nota:
                righe.append(f"{rientro}{' ' * 23}{c('33', '→ ' + v.nota)}")
            if diff and v.stato in ("modificata", "firma"):
                for d in diff_funzione(v.vecchia, v.nuova):
                    colore_d = "32" if d.startswith("+") else "31" if d.startswith("-") else "2"
                    righe.append(f"{rientro}{' ' * 25}{c(colore_d, d)}")
    righe += ["", c("1", "=" * 78)]
    errori = sum(1 for p in rapporto.problemi if p.gravita == ERRORE)
    righe.append(c("1", f"PROBLEMI TROVATI  ({errori} errori, {len(rapporto.problemi) - errori} "
                        f"altri; controllati {rapporto.file_controllati} file in "
                        f"{os.path.relpath(rapporto.cartella_controllata)})"))
    righe.append(c("1", "=" * 78))
    if not rapporto.problemi:
        righe.append(c("32", "Nessun problema trovato."))
    for p in rapporto.problemi:
        righe.append(f"{c(COLORI_GRAVITA[p.gravita], p.gravita.ljust(13))} {p.file}:{p.riga}")
        righe.append(f"{' ' * 14}{p.messaggio}")
    return "\n".join(righe)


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
    parti.append("<p><label><input type='checkbox' id='solo' onchange=\"document.body.classList"
                 ".toggle('nascondi',this.checked)\"> mostra solo le differenze</label></p>"
                 "<style>.nascondi .tr-uguale,.nascondi .file-uguale{display:none}</style>")
    for conf in rapporto.confronti:
        classe = "" if conf.cambiato else " class='file-uguale'"
        etichetta = " (file nuovo)" if conf.vecchio is None else \
            " (file rimosso)" if conf.nuovo is None else ""
        parti.append(f"<div{classe}><h2><code>{e(conf.nome)}</code>{etichetta}</h2>")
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
            if v.stato == "firma":
                firma = f"{firma_breve(v.vecchia)}  →  {firma_breve(v.nuova)}"
            tipo = {"classe": "class ", "metodo": "", "funzione": "def "}[f.tipo]
            rientro = 18 * f.nome.count(".")
            descr = e(f.descrizione) if f.descrizione else "<i>(nessuna descrizione)</i>"
            if v.stato == "descrizione":
                descr = (f"<s>{e(v.vecchia.descrizione or '-')}</s><br>"
                         f"{e(v.nuova.descrizione or '-')}")
            if v.nota:
                descr += f"<div class='nota'>→ {e(v.nota)}</div>"
            if v.stato in ("modificata", "firma"):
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

def scegli_con_finestre():
    """Senza argomenti: si scelgono i file con le finestre di dialogo."""
    try:
        import tkinter
        from tkinter import filedialog, messagebox
    except ImportError:
        return None
    radice = tkinter.Tk()
    radice.withdraw()
    file_singoli = messagebox.askyesnocancel(
        "Confronta Python", "Vuoi confrontare due FILE .py?\n\n"
        "Sì = due file\nNo = due cartelle (es. vecchia e nuova versione del progetto)")
    if file_singoli is None:
        return []
    tipi = [("Python", "*.py"), ("Tutti i file", "*.*")]
    if file_singoli:
        vecchio = filedialog.askopenfilename(title="Scegli il file VECCHIO (quello che funzionava)",
                                             filetypes=tipi)
        nuovo = vecchio and filedialog.askopenfilename(title="Scegli il file NUOVO", filetypes=tipi)
    else:
        vecchio = filedialog.askdirectory(title="Scegli la cartella VECCHIA (quella che funzionava)")
        nuovo = vecchio and filedialog.askdirectory(title="Scegli la cartella NUOVA")
    radice.destroy()
    if not vecchio or not nuovo:
        return []
    destinazione = os.path.join(tempfile.gettempdir(), "confronto_python.html")
    return [vecchio, nuovo, "--html", destinazione, "--apri"]


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
        if not argv:
            argv = scegli_con_finestre()
            if argv is None:
                print(__doc__)
                return 2
            if not argv:
                return 0
    parser = argparse.ArgumentParser(
        description="Confronta due file .py (o due cartelle): funzioni con descrizioni, "
                    "differenze e probabili cause dei guasti.")
    parser.add_argument("vecchio", help="file o cartella della versione che funzionava")
    parser.add_argument("nuovo", help="file o cartella della versione nuova")
    parser.add_argument("--progetto", help="cartella del progetto in cui cercare chi usa il file nuovo")
    parser.add_argument("--html", metavar="FILE", help="salva anche un rapporto HTML")
    parser.add_argument("--apri", action="store_true", help="apre il rapporto HTML nel browser")
    parser.add_argument("--diff", action="store_true", help="mostra le righe cambiate di ogni funzione")
    parser.add_argument("--solo-differenze", action="store_true",
                        help="nasconde funzioni e file rimasti uguali")
    parser.add_argument("--senza-colori", action="store_true", help="testo senza colori")
    args = parser.parse_args(argv)

    for p in (args.vecchio, args.nuovo):
        if not os.path.exists(p):
            parser.error(f"non trovo '{p}'")
    if os.path.isdir(args.vecchio) != os.path.isdir(args.nuovo):
        parser.error("servono due file oppure due cartelle, non uno e uno")
    if os.path.isdir(args.nuovo):
        rapporto = confronta_cartelle(args.vecchio, args.nuovo)
    else:
        rapporto = confronta_file(args.vecchio, args.nuovo, args.progetto)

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
    return 1 if any(p.gravita == ERRORE for p in rapporto.problemi) else 0


if __name__ == "__main__":
    sys.exit(main())
