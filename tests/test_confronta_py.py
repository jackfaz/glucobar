import io
import os
import sys
import tempfile
import textwrap
import unittest
from unittest import mock
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "tools"))
import confronta_py  # noqa: E402

VECCHIO = '''
"""Calcoli."""


def media(valori):
    """Media dei valori."""
    return sum(valori) / len(valori)


# Da mg/dL a mmol/L
def converti(valore):
    return valore / 18.0


def tendenza(a, b):
    return "su" if b > a else "giu"


def soglia(valore, limite=70):
    return valore < limite


class Lettore:
    """Legge il sensore."""

    def __init__(self, porta):
        self.porta = porta

    def leggi(self):
        return self._grezzo()

    def _grezzo(self):
        return 100
'''

NUOVO = '''
"""Calcoli."""


def media(valori):
    """Media dei valori, senza i vuoti."""
    return sum(valori) / len(valori)


# Da mg/dL a mmol/L
def converti_mmol(valore):
    return valore / 18.0


def tendenza(a, b, margine):
    return "su" if b > a + margine else "giu"


def soglia(valore, limite=70, avviso=False):
    return valore < limite


def riassunto(valori):
    return converti(valori[-1])


def riassunto(valori):
    return media(valori)


class Lettore:
    """Legge il sensore."""

    def __init__(self, porta, velocita):
        self.porta = porta

    def leggi(self):
        return self._valore_grezzo()
'''

APP = '''
from calcoli import media, converti, Lettore
import calcoli


def mostra(valori):
    lettore = Lettore("COM3")
    print(media(valori), calcoli.tendenza(1, 2), calcoli.soglia(80))
    print(calcoli.converti(valori[-1]))
'''


class ConfrontaPyTest(unittest.TestCase):
    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        self.dir = self.cartella.name
        for nome, testo in (("calcoli_vecchio.py", VECCHIO), ("calcoli.py", NUOVO), ("app.py", APP)):
            with open(os.path.join(self.dir, nome), "w", encoding="utf-8") as f:
                f.write(textwrap.dedent(testo))

    def tearDown(self):
        self.cartella.cleanup()

    def percorso(self, nome):
        return os.path.join(self.dir, nome)

    def rapporto(self):
        return confronta_py.confronta_file(self.percorso("calcoli_vecchio.py"),
                                           self.percorso("calcoli.py"))

    def stati(self, rapporto):
        return {(v.nuova or v.vecchia).nome: v for v in rapporto.confronti[0].voci}

    def messaggi(self, rapporto, gravita=confronta_py.ERRORE):
        return [(os.path.basename(p.file), p.riga, p.messaggio)
                for p in rapporto.problemi if p.gravita == gravita]

    def test_elenco_con_descrizioni_e_stati(self):
        voci = self.stati(self.rapporto())
        self.assertEqual(voci["media"].stato, "descrizione")
        self.assertEqual(voci["media"].nuova.descrizione, "Media dei valori, senza i vuoti.")
        self.assertEqual(voci["converti"].stato, "rimossa")
        self.assertEqual(voci["converti"].vecchia.descrizione, "Da mg/dL a mmol/L")
        self.assertIn("converti_mmol", voci["converti"].nota)
        self.assertEqual(voci["converti_mmol"].stato, "aggiunta")
        self.assertEqual(voci["tendenza"].stato, "firma")
        self.assertEqual(voci["tendenza"].nota, "")
        self.assertTrue(voci["soglia"].nota.startswith("compatibile"))
        self.assertEqual(voci["Lettore.__init__"].stato, "firma")
        self.assertEqual(voci["Lettore._grezzo"].stato, "rimossa")
        self.assertEqual(voci["Lettore"].nuova.descrizione, "Legge il sensore.")

    def test_rimosse_restano_al_loro_posto(self):
        nomi = [(v.nuova or v.vecchia).nome for v in self.rapporto().confronti[0].voci]
        self.assertEqual(nomi.index("converti") + 1, nomi.index("converti_mmol"))
        self.assertEqual(nomi[-1], "Lettore._grezzo")

    def test_trova_le_cause_dei_guasti(self):
        errori = self.messaggi(self.rapporto())
        testo = "\n".join(f"{f}:{r} {m}" for f, r, m in errori)
        self.assertIn("app.py:2 importa 'converti' da 'calcoli', ma lì non esiste", testo)
        self.assertIn("app.py:7 la chiamata 'Lettore(...)' manca 'velocita'", testo)
        self.assertIn("app.py:8 la chiamata 'calcoli.tendenza(...)' manca 'margine'", testo)
        self.assertIn("app.py:9 usa 'calcoli.converti', ma in 'calcoli' 'converti' non esiste", testo)
        self.assertIn("calcoli.py:24 'converti' non è definito da nessuna parte", testo)
        self.assertIn("chiama 'self._valore_grezzo()', ma la classe 'Lettore' non ha", testo)
        self.assertNotIn("soglia", testo)   # parametro aggiunto con un valore predefinito
        avvisi = self.messaggi(self.rapporto(), confronta_py.ATTENZIONE)
        self.assertEqual(avvisi, [("calcoli.py", 27, "'riassunto' è definita due volte "
                                                     "(righe 23 e 27): vale solo quella alla riga 27")])

    def test_il_file_vecchio_non_viene_controllato(self):
        file_controllati = {os.path.basename(p.file) for p in self.rapporto().problemi}
        self.assertNotIn("calcoli_vecchio.py", file_controllati)

    def test_nessun_falso_allarme_su_codice_sano(self):
        rapporto = confronta_py.confronta_file(self.percorso("calcoli_vecchio.py"),
                                               self.percorso("calcoli_vecchio.py"))
        voci = rapporto.confronti[0].voci
        self.assertTrue(all(v.stato == "uguale" for v in voci))
        problemi = [p for p in rapporto.problemi if os.path.basename(p.file) == "calcoli_vecchio.py"]
        self.assertEqual(problemi, [])

    def test_errore_di_sintassi(self):
        with open(self.percorso("calcoli.py"), "w", encoding="utf-8") as f:
            f.write("def rotta(:\n    pass\n")
        errori = self.messaggi(self.rapporto())
        self.assertIn(("calcoli.py", 1), [(f, r) for f, r, _ in errori])

    def test_cartelle(self):
        vecchia, nuova = os.path.join(self.dir, "v1"), os.path.join(self.dir, "v2")
        for cartella, calcoli in ((vecchia, VECCHIO), (nuova, NUOVO)):
            os.makedirs(os.path.join(cartella, "pacchetto"))
            for nome, testo in (("pacchetto/__init__.py", ""), ("pacchetto/calcoli.py", calcoli),
                                ("pacchetto/app.py", APP.replace("from calcoli", "from .calcoli")
                                 .replace("import calcoli", "from . import calcoli"))):
                with open(os.path.join(cartella, nome), "w", encoding="utf-8") as f:
                    f.write(textwrap.dedent(testo))
        rapporto = confronta_py.confronta_cartelle(vecchia, nuova)
        self.assertEqual([c.nome for c in rapporto.confronti],
                         ["pacchetto/__init__.py", "pacchetto/app.py", "pacchetto/calcoli.py"])
        testo = "\n".join(p.messaggio for p in rapporto.problemi)
        self.assertIn("importa 'converti' da 'pacchetto.calcoli', ma lì non esiste", testo)
        self.assertIn("'calcoli.tendenza(...)' manca 'margine'", testo)

    def test_main_testo_e_html(self):
        html = self.percorso("rapporto.html")
        uscita = io.StringIO()
        with redirect_stdout(uscita):
            codice = confronta_py.main([self.percorso("calcoli_vecchio.py"), self.percorso("calcoli.py"),
                                        "--html", html, "--diff", "--senza-colori"])
        self.assertEqual(codice, 1)
        self.assertIn("FIRMA CAMBIATA", uscita.getvalue())
        self.assertIn("+    return \"su\" if b > a + margine else \"giu\"", uscita.getvalue())
        with open(html, encoding="utf-8") as f:
            pagina = f.read()
        self.assertIn("Media dei valori, senza i vuoti.", pagina)
        self.assertIn("manca &#x27;velocita&#x27;", pagina)

    def test_controlla_chiamata(self):
        import ast
        p = confronta_py.Parametri.da_ast(ast.parse("def f(a, /, b, c=1, *, d, e=2): pass")
                                          .body[0].args)

        def prova(codice):
            return confronta_py.controlla_chiamata(ast.parse(codice).body[0].value, p)

        self.assertIsNone(prova("f(1, 2, d=3)"))
        self.assertIsNone(prova("f(1, b=2, d=3, e=4)"))
        self.assertIsNone(prova("f(*x)"))
        self.assertIn("manca 'd'", prova("f(1, 2)"))
        self.assertIn("al massimo 3", prova("f(1, 2, 3, 4, d=1)"))
        self.assertIn("'a' non si può passare per nome", prova("f(a=1, b=2, d=3)"))
        self.assertIn("'b' è passato due volte", prova("f(1, 2, b=2, d=3)"))
        self.assertIn("'x' non esiste", prova("f(1, 2, d=3, x=4)"))


PDF_V1 = {
    "main.py": """
        from pdfapp.config import MAX_IMMAGINI
        from pdfapp.genera import genera_pdf

        if __name__ == "__main__":
            print(genera_pdf([f"foto_{i}.jpg" for i in range(MAX_IMMAGINI)]))
        """,
    "pdfapp/__init__.py": "",
    "pdfapp/config.py": "MAX_IMMAGINI = 16  # immagini per pagina\n",
    "pdfapp/griglia.py": """
        POSIZIONI = [
            (0, 0), (1, 0), (2, 0), (3, 0), (0, 1), (1, 1), (2, 1), (3, 1),
            (0, 2), (1, 2), (2, 2), (3, 2), (0, 3), (1, 3), (2, 3), (3, 3),
        ]


        def posizione(indice):
            return POSIZIONI[indice]
        """,
    "pdfapp/genera.py": """
        from .config import MAX_IMMAGINI
        from .griglia import posizione


        def genera_pdf(immagini):
            if len(immagini) > MAX_IMMAGINI:
                raise ValueError("massimo 16 immagini")
            return [posizione(i) for i, _ in enumerate(immagini)]
        """,
}


class ProgrammaPdfTest(unittest.TestCase):
    """Il limite passa da 16 a 20, ma la griglia ha ancora 16 caselle."""

    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        self.v1 = os.path.join(self.cartella.name, "v1")
        self.v2 = os.path.join(self.cartella.name, "v2")
        for radice, limite in ((self.v1, "16"), (self.v2, "20")):
            for nome, testo in PDF_V1.items():
                percorso = os.path.join(radice, nome)
                os.makedirs(os.path.dirname(percorso), exist_ok=True)
                testo = textwrap.dedent(testo)
                if nome.endswith("config.py"):
                    testo = testo.replace("16", limite)
                with open(percorso, "w", encoding="utf-8") as f:
                    f.write(testo)

    def tearDown(self):
        self.cartella.cleanup()

    def test_costante_e_numeri_rimasti(self):
        rapporto = confronta_py.confronta_cartelle(self.v1, self.v2)
        config = next(c for c in rapporto.confronti if c.nome == "pdfapp/config.py")
        voce = config.voci[0]
        self.assertEqual((voce.stato, voce.nuova.nome, voce.nuova.descrizione),
                         ("valore", "MAX_IMMAGINI", "immagini per pagina"))
        self.assertEqual(confronta_py.cambio_firma(voce), " = 16  →  20")
        testo = "\n".join(f"{os.path.basename(p.file)}:{p.riga} {p.messaggio}"
                          for p in rapporto.problemi)
        self.assertIn("griglia.py:2 questa lista ha 16 elementi: in 'MAX_IMMAGINI' 16 è diventato 20",
                      testo)
        self.assertIn("genera.py:8 un testo contiene '16'", testo)

    def test_esegue_e_spiega_dove_si_ferma(self):
        rapporto = confronta_py.confronta_cartelle(self.v1, self.v2)
        comando = f'"{sys.executable}" main.py'
        nuovo, vecchio = confronta_py.esegui_entrambi(rapporto, self.v1, self.v2, comando, timeout=60)
        self.assertEqual(nuovo.quale, "nuovo")
        self.assertNotEqual(nuovo.codice, 0)
        spiegazione = "\n".join(nuovo.spiegazione)
        self.assertIn("IndexError: list index out of range", spiegazione)
        self.assertRegex(spiegazione, r"è successo in .*griglia\.py:9, 'posizione'")
        self.assertRegex(spiegazione, r"chiamato da .*genera\.py:9, 'genera_pdf'")
        self.assertEqual(vecchio.codice, 0)
        self.assertEqual(vecchio.spiegazione, ["finito senza errori (codice di uscita 0)"])


class ModificheTest(unittest.TestCase):
    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        self.vecchio = os.path.join(self.cartella.name, "vecchio.py")
        self.nuovo = os.path.join(self.cartella.name, "nuovo.py")
        with open(self.vecchio, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(VECCHIO))
        with open(self.nuovo, "w", encoding="utf-8", newline="\r\n") as f:   # file di Windows
            f.write(textwrap.dedent(NUOVO))

    def tearDown(self):
        self.cartella.cleanup()

    def analisi(self):
        v = confronta_py.analizza(self.vecchio, "calcoli")
        n = confronta_py.analizza(self.nuovo, "calcoli")
        return v, n

    def test_rimette_una_funzione_al_suo_posto(self):
        v, n = self.analisi()
        righe = confronta_py.inserisci_entita(v, v.funzioni["converti"], n)
        testo = "\n".join(righe)
        self.assertIn('    return sum(valori) / len(valori)\n\n\n# Da mg/dL a mmol/L\n'
                      'def converti(valore):\n    return valore / 18.0\n\n\n# Da mg/dL a mmol/L\n'
                      'def converti_mmol', testo)
        copia = confronta_py.scrivi_modulo(n, righe)
        self.assertTrue(os.path.exists(copia))
        with open(self.nuovo, "rb") as f:
            dati = f.read()
        self.assertIn(b"def converti(valore):\r\n", dati)          # a capo di Windows rispettati
        self.assertNotIn(b"\n", dati.replace(b"\r\n", b""))
        self.assertEqual(confronta_py.analizza(self.nuovo, "calcoli").funzioni["converti"].riga, 11)

    def test_rimette_un_metodo_nella_classe(self):
        v, n = self.analisi()
        righe = confronta_py.inserisci_entita(v, v.funzioni["Lettore._grezzo"], n)
        self.assertEqual(righe[-5:], ["    def leggi(self):", "        return self._valore_grezzo()",
                                      "", "    def _grezzo(self):", "        return 100"])

    def test_copia_un_blocco_nei_due_versi(self):
        v, n = self.analisi()
        fv, fn = v.funzioni["tendenza"], n.funzioni["tendenza"]
        mod, righe = confronta_py.applica_blocco(v, fv, n, fn, 0, "nuovo")
        self.assertIs(mod, n)   # le due righe cambiate sono un solo blocco
        self.assertEqual(righe[fn.inizio - 1:fn.fine],
                         ["def tendenza(a, b):", '    return "su" if b > a else "giu"'])
        self.assertEqual(righe[fn.fine:], n.righe[fn.fine:])
        mod, righe = confronta_py.applica_blocco(v, fv, n, fn, 0, "vecchio")
        self.assertIs(mod, v)
        self.assertEqual(righe[fv.inizio - 1:fv.fine],
                         ["def tendenza(a, b, margine):",
                          '    return "su" if b > a + margine else "giu"'])
        with self.assertRaises(confronta_py.ErroreModifica):
            confronta_py.applica_blocco(v, fv, n, fn, 1, "nuovo")

    def test_sostituisci_ed_elimina(self):
        v, n = self.analisi()
        righe = confronta_py.sostituisci_entita(v, v.funzioni["Lettore.__init__"], n,
                                                n.funzioni["Lettore.__init__"])
        self.assertIn("    def __init__(self, porta):", righe)
        self.assertNotIn("    def __init__(self, porta, velocita):", righe)
        primo = n.funzioni["riassunto"]
        righe = confronta_py.elimina_entita(n, primo)
        testo = "\n".join(righe)
        self.assertEqual(testo.count("def riassunto"), 1)
        self.assertNotIn("\n\n\n\n", testo)
        self.assertIsNone(confronta_py.errore_sintassi(righe))

    def test_file_cambiato_nel_frattempo(self):
        v, n = self.analisi()
        with open(self.nuovo, "a", encoding="utf-8") as f:
            f.write("X = 1\n")
        with self.assertRaises(confronta_py.ErroreModifica):
            confronta_py.inserisci_entita(v, v.funzioni["converti"], n)


PROGETTO = {
    "app/__init__.py": "",
    "app/servizi/__init__.py": "",
    "app/ui/__init__.py": "",
    "app/servizi/calcoli.py": """
        \"\"\"Calcoli.\"\"\"


        def converti(valore):
            return valore / 18.0


        def riassunto(valori):
            return f"ultimo: {converti(valori[-1])}"


        class Lettore:
            def leggi(self):
                return self._grezzo() * 1

            def _grezzo(self):
                return 100
        """,
    "app/ui/finestra.py": """
        from ..servizi.calcoli import converti as conv, Lettore
        from app.servizi import calcoli
        import app.servizi.calcoli as calc


        def mostra(valore):
            print("è pronto", conv(valore), calcoli.converti(valore), calc.converti(3))
            return Lettore()._grezzo()


        def con_parametro(converti):
            return converti(1)


        def pigra(v):
            from app.servizi.calcoli import converti
            return converti(v)
        """,
    "main.py": """
        from app.servizi.calcoli import converti, riassunto


        def avvio():
            lista = [converti(v) for v in (90, 180)]
            return riassunto(lista), converti(
                250,
            )
        """,
    "tests/test_calcoli.py": """
        from unittest import mock

        from app.servizi import calcoli
        from app.servizi.calcoli import converti


        @mock.patch("app.servizi.calcoli.converti", return_value=0)
        def prova(finto):
            with mock.patch.object(calcoli, "converti"):
                return converti(18, )
        """,
}


class ModificheNelProgettoTest(unittest.TestCase):
    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        self.dir = self.cartella.name
        for nome, testo in PROGETTO.items():
            percorso = os.path.join(self.dir, nome)
            os.makedirs(os.path.dirname(percorso), exist_ok=True)
            with open(percorso, "w", encoding="utf-8") as f:
                f.write(textwrap.dedent(testo).lstrip("\n"))

    def tearDown(self):
        self.cartella.cleanup()

    def leggi(self, nome):
        with open(os.path.join(self.dir, nome), encoding="utf-8") as f:
            return f.read()

    def indice(self):
        return confronta_py.indicizza_cartella(self.dir)

    def errori(self):
        indice = self.indice()
        return [p.messaggio for m in indice.values() for p in confronta_py.controlla_modulo(m, indice)
                if p.gravita == confronta_py.ERRORE]

    def test_rinomina_ovunque(self):
        indice = self.indice()
        calcoli = indice["app.servizi.calcoli"]
        piano = confronta_py.piano_rinomina(indice, calcoli, calcoli.funzioni["converti"], "in_mmol")
        self.assertEqual(len(piano.cambi), 14)
        self.assertEqual(len({c.percorso for c in piano.cambi}), 4)
        prima = confronta_py.applica_piano(piano)
        self.assertEqual(len(prima), 4)
        finestra = self.leggi("app/ui/finestra.py")
        self.assertIn("from ..servizi.calcoli import in_mmol as conv, Lettore", finestra)
        self.assertIn('print("è pronto", conv(valore), calcoli.in_mmol(valore), calc.in_mmol(3))',
                      finestra)
        self.assertIn("def con_parametro(converti):\n    return converti(1)", finestra)  # parametro
        self.assertIn("    from app.servizi.calcoli import in_mmol\n    return in_mmol(v)", finestra)
        test = self.leggi("tests/test_calcoli.py")
        self.assertIn('@mock.patch("app.servizi.calcoli.in_mmol", return_value=0)', test)
        self.assertIn('mock.patch.object(calcoli, "in_mmol")', test)
        self.assertNotIn("converti", self.leggi("main.py"))
        self.assertEqual(self.errori(), [])

    def test_rinomina_un_metodo(self):
        indice = self.indice()
        calcoli = indice["app.servizi.calcoli"]
        piano = confronta_py.piano_rinomina(indice, calcoli, calcoli.funzioni["Lettore._grezzo"], "_raw")
        certezze = sorted((os.path.basename(c.percorso), c.certezza) for c in piano.cambi)
        self.assertEqual(certezze, [("calcoli.py", "certo"), ("calcoli.py", "certo"),
                                    ("finestra.py", "probabile")])

    def test_nomi_non_validi_o_gia_usati(self):
        indice = self.indice()
        calcoli = indice["app.servizi.calcoli"]
        for nome in ("class", "1abc", "riassunto", "Lettore"):
            with self.assertRaises(confronta_py.ErroreModifica):
                confronta_py.piano_rinomina(indice, calcoli, calcoli.funzioni["converti"], nome)

    def test_adatta_le_chiamate(self):
        calcoli_py = os.path.join(self.dir, "app/servizi/calcoli.py")
        vecchi = self.indice()["app.servizi.calcoli"].funzioni["converti"].parametri
        testo = self.leggi("app/servizi/calcoli.py").replace("def converti(valore):",
                                                             "def converti(mgdl, decimali):")
        with open(calcoli_py, "w", encoding="utf-8") as f:
            f.write(testo.replace("return valore / 18.0", "return round(mgdl / 18.0, decimali)"))
        self.assertEqual(len(self.errori()), 7)
        indice = self.indice()
        calcoli = indice["app.servizi.calcoli"]
        piano = confronta_py.piano_adatta_chiamate(indice, calcoli, calcoli.funzioni["converti"],
                                                   vecchi, {"decimali": "1"})
        self.assertEqual(piano.saltati, [])
        confronta_py.applica_piano(piano)
        self.assertEqual(self.errori(), [])
        self.assertIn("return riassunto(lista), converti(250, decimali=1)", self.leggi("main.py"))
        self.assertIn("conv(valore, decimali=1), calcoli.converti(valore, decimali=1), "
                      "calc.converti(3, decimali=1)", self.leggi("app/ui/finestra.py"))
        self.assertIn("return converti(18, decimali=1)", self.leggi("tests/test_calcoli.py"))
        self.assertIn("return converti(1)", self.leggi("app/ui/finestra.py"))   # il parametro
        self.assertIn("return converti(v, decimali=1)", self.leggi("app/ui/finestra.py"))  # import nella funzione

    def test_parametro_rinominato(self):
        vecchi = confronta_py.Parametri(["valore", "decimali"], [], ["valore"], [], [], False, False)
        nuovi = confronta_py.Parametri(["mgdl", "decimali"], [], ["mgdl"], [], [], False, False)
        import ast
        sorgente = "converti(valore=5, decimali=2)\n"
        mod = confronta_py.analizza("x.py", "x", sorgente)
        call = mod.albero.body[0].value
        argomenti, motivo = confronta_py.riscrivi_argomenti(mod, call, vecchi, nuovi, {})
        self.assertEqual((argomenti, motivo), (["mgdl=5", "decimali=2"], None))
        call = ast.parse("converti(5, 2, 3)").body[0].value
        argomenti, motivo = confronta_py.riscrivi_argomenti(mod, call, vecchi, nuovi, {})
        self.assertIsNone(argomenti)

    def test_copia_con_le_dipendenze(self):
        vecchio = os.path.join(self.dir, "vecchio.py")
        nuovo = os.path.join(self.dir, "nuovo.py")
        with open(vecchio, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent("""\
                import math

                LIMITE = 5


                def soglia(valori):
                    return max(LIMITE, sum(valori) / 20)


                def tendenza(a, b, valori):
                    return "=" if math.fabs(b - a) < soglia(valori) else "su"
                """))
        with open(nuovo, "w", encoding="utf-8") as f:
            f.write('"""Nuovo."""\nimport os\n\n\ndef altro():\n    return os.sep\n')
        v, n = confronta_py.analizza(vecchio, "v"), confronta_py.analizza(nuovo, "n")
        voci, importi = confronta_py.dipendenze_mancanti(v, v.funzioni["tendenza"], n)
        self.assertEqual([x.nome for x in voci], ["soglia", "LIMITE"])
        self.assertEqual(importi, ["import math"])
        piano, copiati = confronta_py.piano_copia(v, v.funzioni["tendenza"], n)
        self.assertEqual(copiati, ["tendenza", "soglia", "LIMITE", "import math"])
        confronta_py.applica_piano(piano)
        spazio = {}
        exec(compile(self.leggi("nuovo.py"), nuovo, "exec"), spazio)
        self.assertEqual(spazio["tendenza"](100, 101, [100]), "=")

    def test_piano_con_errore_di_sintassi_non_salva_niente(self):
        indice = self.indice()
        calcoli = indice["app.servizi.calcoli"]
        piano = confronta_py.piano_rinomina(indice, calcoli, calcoli.funzioni["converti"], "nuovo")
        piano.cambi[0].testo = "nuovo("   # rotto apposta
        prima = self.leggi("main.py")
        with self.assertRaises(confronta_py.ErroreModifica):
            confronta_py.applica_piano(piano)
        self.assertEqual(self.leggi("main.py"), prima)


class FileSparsiTest(unittest.TestCase):
    """Solo alcuni file vecchi, sparsi e con nomi da copia, contro la cartella del progetto."""

    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        base = self.cartella.name
        self.progetto = os.path.join(base, "progetto")
        self.vecchi = os.path.join(base, "vecchi")
        for nome, testo in PDF_V1.items():
            percorso = os.path.join(self.progetto, nome)
            os.makedirs(os.path.dirname(percorso), exist_ok=True)
            testo = textwrap.dedent(testo)
            if nome.endswith("config.py"):
                testo = testo.replace("16", "20")
            with open(percorso, "w", encoding="utf-8") as f:
                f.write(testo)
        os.makedirs(os.path.join(self.progetto, "pdfapp/strumenti"))
        for nome, testo in (("pdfapp/utils.py", "def pulisci(t):\n    return t.strip()\n"),
                            ("pdfapp/strumenti/utils.py",
                             "def margine():\n    return 20\n\n\ndef colonne():\n    return 5\n")):
            with open(os.path.join(self.progetto, nome), "w", encoding="utf-8") as f:
                f.write(testo)
        os.makedirs(self.vecchi)
        for nome, testo in (("config - Copia.py", "MAX_IMMAGINI = 16  # immagini per pagina\n"),
                            ("utils.py", "def margine():\n    return 20\n\n\ndef colonne():\n"
                                         "    return 4\n"),
                            ("genera.py.bak", textwrap.dedent(PDF_V1["pdfapp/genera.py"])),
                            ("appunti.py", "def niente_a_che_fare():\n    pass\n")):
            with open(os.path.join(self.vecchi, nome), "w", encoding="utf-8") as f:
                f.write(testo)
        self.file_vecchi = sorted(os.path.join(self.vecchi, n) for n in os.listdir(self.vecchi))

    def tearDown(self):
        self.cartella.cleanup()

    def test_nome_base(self):
        for nome in ("calcoli_vecchio.py", "calcoli - Copia.py", "calcoli (2).py", "calcoli.py.bak",
                     "Calcoli_v3.py", "calcoli_20240131.py", "calcoli - Copia (2).py", "calcoli_old.py"):
            self.assertEqual(confronta_py.nome_base(nome), "calcoli.py", nome)
        self.assertEqual(confronta_py.nome_base("app_utils.py"), "app_utils.py")

    def test_abbina_i_file_sparsi(self):
        rapporto = confronta_py.confronta_insieme(self.file_vecchi, [self.progetto])
        abbinati = {c.nome: c.abbinamento for c in rapporto.confronti}
        self.assertEqual(abbinati, {
            "config - Copia.py → pdfapp/config.py": "nome simile (config - Copia.py)",
            "genera.py.bak → pdfapp/genera.py": "nome simile (genera.py.bak)",
            "utils.py → pdfapp/strumenti/utils.py": "stesso nome, il più simile tra 2 file con quel nome",
            "appunti.py → ?": "nessun file corrispondente",
        })
        self.assertTrue(rapporto.vecchi_sparsi)
        config = next(c for c in rapporto.confronti if c.nome.startswith("config"))
        self.assertEqual(config.voci[0].stato, "valore")
        self.assertEqual(rapporto.file_controllati, 7)
        testo = "\n".join(p.messaggio for p in rapporto.problemi)
        self.assertIn("questa lista ha 16 elementi", testo)

    def test_abbinamento_scelto_a_mano(self):
        appunti = os.path.join(self.vecchi, "appunti.py")
        utils = os.path.join(self.vecchi, "utils.py")
        rapporto = confronta_py.confronta_insieme(
            self.file_vecchi, [self.progetto],
            manuali={appunti: os.path.join(self.progetto, "pdfapp/utils.py"), utils: None})
        abbinati = {c.nome: c.abbinamento for c in rapporto.confronti}
        self.assertEqual(abbinati["appunti.py → pdfapp/utils.py"], "scelto da te")
        self.assertEqual(abbinati["utils.py → ?"], "senza abbinamento (scelto da te)")
        candidati = confronta_py.candidati_per(rapporto, utils)
        self.assertEqual(os.path.relpath(candidati[0][1], self.progetto),
                         os.path.join("pdfapp", "strumenti", "utils.py"))

    def test_esegue_il_vecchio_in_una_copia(self):
        rapporto = confronta_py.confronta_insieme(self.file_vecchi, [self.progetto])
        comando = f'"{sys.executable}" main.py'
        nuovo, vecchio = confronta_py.esegui_entrambi(rapporto, self.file_vecchi[0], self.progetto,
                                                      comando, timeout=60)
        self.assertNotEqual(nuovo.codice, 0)
        self.assertEqual(vecchio.codice, 0)
        self.assertIn("copia del progetto con i file vecchi", vecchio.spiegazione[0])
        self.assertTrue(os.path.basename(vecchio.cartella).startswith("confronta_vecchio_"))
        with open(os.path.join(vecchio.cartella, "pdfapp/config.py"), encoding="utf-8") as f:
            self.assertIn("MAX_IMMAGINI = 16", f.read())
        with open(os.path.join(self.progetto, "pdfapp/config.py"), encoding="utf-8") as f:
            self.assertIn("MAX_IMMAGINI = 20", f.read())   # il progetto vero non si tocca
        import shutil
        shutil.rmtree(vecchio.cartella)

    def test_un_file_vecchio_contro_la_cartella(self):
        rapporto = confronta_py.confronta_insieme([os.path.join(self.vecchi, "config - Copia.py")],
                                                  [self.progetto])
        self.assertEqual([c.nome for c in rapporto.confronti], ["config - Copia.py → pdfapp/config.py"])

    def test_cartelle_complete_mostrano_file_nuovi_e_rimossi(self):
        vecchia = os.path.join(self.cartella.name, "v1")
        import shutil
        shutil.copytree(self.progetto, vecchia)
        os.remove(os.path.join(vecchia, "pdfapp/utils.py"))
        with open(os.path.join(vecchia, "pdfapp/vecchio_modulo.py"), "w", encoding="utf-8") as f:
            f.write("def tolta():\n    pass\n")
        rapporto = confronta_py.confronta_cartelle(vecchia, self.progetto)
        stati = {c.nome: (c.vecchio is None, c.nuovo is None) for c in rapporto.confronti if c.cambiato}
        self.assertEqual(stati, {"pdfapp/utils.py": (True, False),
                                 "pdfapp/vecchio_modulo.py": (False, True)})


class CartellaGrandeTest(unittest.TestCase):
    """Una cartella con più progetti (come H:/AI): niente falsi errori, avanzamento, stop."""

    FILE = {
        # progetto 1: un file che si chiama come un modulo standard e un pacchetto "diffusers"
        "uno/main.py": "import math\nimport types\nimport diffusers\nfrom libreria.utile import utile\n"
                       "print(math.ceil(1.5), types.SimpleNamespace(), diffusers.__version__, utile())\n",
        "uno/libreria/__init__.py": "",
        "uno/libreria/utile.py": "def utile():\n    return 1\n",
        "uno/libreria/ipex/__init__.py": "",
        "uno/libreria/ipex/diffusers.py": "X = 1\n",
        "uno/libreria/flux/math.py": "def attenzione():\n    return 0\n",
        # progetto 2: cartella senza __init__.py, classi con trucchi del corpo della classe
        "due/app.py": textwrap.dedent("""\
            from __future__ import annotations
            from typing import TypedDict

            try:
                from veloce import Tensore
            except ImportError:
                class Tensore:
                    pass


            class Gaussiana:
                @property
                def colore(self):
                    return self._c

                @colore.setter
                def colore(self, valore):
                    self._c = valore

                class Info(TypedDict):
                    x: int

                Tipo = Info

                class Figlia(Info):
                    pass

                def esegui(self, info: Info) -> Info:
                    return Tensore(1, 2, 3)

                vecchio_nome = esegui


            class Base:
                def fai(self):
                    return self.passo(1, extra=2)

                def passo(self, n):
                    return n


            class Derivata(Base):
                def passo(self, n, extra=0):
                    return n + extra


            from typing import overload


            @overload
            def doppia(x: int) -> int: ...
            @overload
            def doppia(x: str) -> str: ...
            def doppia(x):
                return x * 2


            class SalvaMixin:
                def salva(self):
                    return self.scrivi()
            """),
        "due/strumenti/live.py": "def controlla():\n    return True\n",
        "due/tests/test_live.py": "import live\nlive.controlla()\n",
        "due/requirements.txt": "",
    }

    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        self.dir = self.cartella.name
        for nome, testo in self.FILE.items():
            percorso = os.path.join(self.dir, nome)
            os.makedirs(os.path.dirname(percorso), exist_ok=True)
            with open(percorso, "w", encoding="utf-8") as f:
                f.write(testo)

    def tearDown(self):
        self.cartella.cleanup()

    def test_nessun_falso_errore(self):
        indice = confronta_py.indicizza_cartella(self.dir)
        errori = [f"{os.path.relpath(p.file, self.dir)}:{p.riga} {p.messaggio}"
                  for m in indice.values() for p in confronta_py.controlla_modulo(m, indice)]
        self.assertEqual(errori, [])

    def test_import_come_li_risolve_python(self):
        indice = confronta_py.indicizza_cartella(self.dir)
        main = indice["uno.main"]
        risolvi = confronta_py.risolvi_modulo
        self.assertIsNone(risolvi("math", main, indice))            # libreria standard
        self.assertIsNone(risolvi("diffusers", main, indice))       # sta in un pacchetto
        self.assertIs(risolvi("libreria", main, indice), indice["uno.libreria"])
        self.assertIs(risolvi("libreria.utile", main, indice), indice["uno.libreria.utile"])
        test = indice["due.tests.test_live"]                         # sys.path aggiunto a mano
        self.assertIs(risolvi("live", test, indice), indice["due.strumenti.live"])

    def test_si_ferma_e_dice_dove_e(self):
        fasi = []

        def avanzamento(fase, fatto, totale, dettaglio):
            fasi.append((fase, fatto, totale))
            if fase == "controlli":
                raise confronta_py.Interrotto()
        with self.assertRaises(confronta_py.Interrotto):
            confronta_py.confronta_cartelle(os.path.join(self.dir, "uno"),
                                            os.path.join(self.dir, "due"), avanzamento=avanzamento)
        self.assertEqual(fasi[0][0], "lettura")
        self.assertEqual(fasi[-1][0], "controlli")

    def test_aggiornamento_veloce_uguale_a_quello_completo(self):
        vecchio = os.path.join(self.dir, "vecchio_utile.py")
        with open(vecchio, "w", encoding="utf-8") as f:
            f.write("def utile(a):\n    return a\n")
        rapporto = confronta_py.confronta_insieme([vecchio], [os.path.join(self.dir, "uno")])
        conf = rapporto.confronti[0]
        self.assertEqual(conf.nome, "vecchio_utile.py → libreria/utile.py")
        mod = conf.nuovo
        righe = confronta_py.sostituisci_entita(conf.vecchio, conf.vecchio.funzioni["utile"], mod,
                                                mod.funzioni["utile"])
        confronta_py.scrivi_modulo(mod, righe)
        veloce = confronta_py.aggiorna_rapporto(rapporto, [mod.percorso])
        completo = confronta_py.confronta_insieme([vecchio], [os.path.join(self.dir, "uno")])

        def riassunto(r):
            return (sorted((p.gravita, p.file, p.riga, p.messaggio) for p in r.problemi),
                    [(c.nome, [(v.stato, (v.nuova or v.vecchia).nome) for v in c.voci])
                     for c in r.confronti])
        self.assertEqual(riassunto(veloce), riassunto(completo))
        self.assertIn("la chiamata 'utile(...)' manca 'a'",
                      "\n".join(p.messaggio for p in veloce.problemi))

    def test_problemi_del_mio_progetto_prima(self):
        vecchio = os.path.join(self.dir, "vecchio_utile.py")
        with open(vecchio, "w", encoding="utf-8") as f:
            f.write("def utile():\n    return 2\n")
        with open(os.path.join(self.dir, "due/rotto.py"), "w", encoding="utf-8") as f:
            f.write("non_esiste()\n")
        rapporto = confronta_py.confronta_insieme(
            [vecchio], [os.path.join(self.dir, "uno/libreria/utile.py")], progetto=self.dir)
        rotto = [p for p in rapporto.problemi if p.file.endswith("rotto.py")]
        self.assertEqual(len(rotto), 1)
        self.assertFalse(rotto[0].vicino)
        posizione = rapporto.problemi.index(rotto[0])
        self.assertTrue(all(p.vicino for p in rapporto.problemi[:posizione]))
        self.assertTrue(all(not p.vicino for p in rapporto.problemi[posizione:]))


class DischiDiversiTest(unittest.TestCase):
    """Come su Windows: file vecchi e nuovi su C:, cartella del progetto su H:. Tra dischi
    diversi os.path.relpath e os.path.commonpath danno ValueError. Nel nuovo c'è anche un file
    nuovo (server.py) che usa le funzioni degli altri file scelti."""

    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        base = os.path.realpath(self.cartella.name)
        self.c = os.path.join(base, "C")
        self.h = os.path.join(base, "H")
        file = {
            "C/cens/char_sheet.py": "def scheda(nome):\n    return nome.upper()\n\n\n"
                                    "def colori():\n    return ['rosso']\n",
            "C/cens/compose_page.py": "def componi(pannelli):\n    return len(pannelli)\n",
            "C/uncens/char_sheet.py": "def scheda(nome, stile):\n    return nome.upper() + stile\n",
            "C/uncens/compose_page.py": "def componi(pannelli):\n    return len(pannelli)\n",
            "C/uncens/server.py": "from char_sheet import scheda, colori\nimport compose_page\n\n\n"
                                  "def avvia():\n    return scheda('eroe'), colori(), "
                                  "compose_page.componi([1, 2])\n\n\navvia()\n",
            "H/AI/altro/strumento.py": "import math\nprint(math.pi)\n",
            "H/AI/altro/char_sheet.py": "def scheda():\n    return 0\n",
        }
        for nome, testo in file.items():
            percorso = os.path.join(base, nome)
            os.makedirs(os.path.dirname(percorso), exist_ok=True)
            with open(percorso, "w", encoding="utf-8") as f:
                f.write(testo)
        self.vecchi = [os.path.join(self.c, "cens", n) for n in ("char_sheet.py", "compose_page.py")]
        self.nuovi = [os.path.join(self.c, "uncens", n)
                      for n in ("char_sheet.py", "compose_page.py", "server.py")]

    def tearDown(self):
        self.cartella.cleanup()

    def disco(self, percorso):
        percorso = os.path.abspath(percorso)
        for nome, radice in (("C", self.c), ("H", self.h)):
            if percorso == radice or percorso.startswith(radice + os.sep):
                return nome
        return "D"   # la cartella da cui si lancia il programma

    def come_windows(self):
        relpath, commonpath = os.path.relpath, os.path.commonpath

        def finto_relpath(percorso, inizio=None):
            if self.disco(percorso) != self.disco(inizio or os.getcwd()):
                raise ValueError("path is on mount 'C:', start on mount 'H:'")
            return relpath(percorso, inizio) if inizio else relpath(percorso)

        def finto_commonpath(percorsi):
            percorsi = list(percorsi)
            if len({self.disco(p) for p in percorsi}) > 1:
                raise ValueError("Paths don't have the same drive")
            return commonpath(percorsi)
        return mock.patch.multiple(os.path, relpath=finto_relpath, commonpath=finto_commonpath)

    def test_file_su_c_e_progetto_su_h(self):
        with self.come_windows():
            rapporto = confronta_py.confronta_insieme(self.vecchi, self.nuovi,
                                                      os.path.join(self.h, "AI"))
            testo = confronta_py.testo(rapporto)
            confronta_py.html_rapporto(rapporto)
        nomi = {c.nome: c.abbinamento for c in rapporto.confronti}
        self.assertEqual(nomi["server.py"], "file nuovo: non c'è un file vecchio corrispondente")
        self.assertEqual(nomi["char_sheet.py"], "stesso nome")
        errori = [p.messaggio for p in rapporto.problemi if p.gravita == confronta_py.ERRORE]
        self.assertTrue(any("la chiamata 'scheda(...)' manca 'stile'" in e for e in errori), errori)
        self.assertTrue(any("importa 'colori' da 'char_sheet', ma lì non esiste" in e
                            for e in errori), errori)
        self.assertEqual(rapporto.radice_nuova, os.path.join(self.c, "uncens"))
        self.assertIn("server.py", testo)
        server = [p for p in rapporto.problemi if p.file.endswith("server.py")]
        self.assertTrue(server and all(p.vicino for p in server))
        altro = [p for p in rapporto.problemi if "altro" in p.file]
        self.assertTrue(all(not p.vicino for p in altro))

    def test_collegamenti_e_rinomina_attraverso_i_file(self):
        with self.come_windows():
            rapporto = confronta_py.confronta_insieme(self.vecchi, self.nuovi,
                                                      os.path.join(self.h, "AI"))
            conf = next(c for c in rapporto.confronti if c.nome == "char_sheet.py")
            usi = confronta_py.trova_riferimenti(rapporto.indice, conf.nuovo,
                                                 conf.nuovo.funzioni["scheda"])
            self.assertEqual(sorted((os.path.basename(r.mod.percorso), r.tipo) for r in usi),
                             [("char_sheet.py", "definizione"), ("server.py", "chiamata"),
                              ("server.py", "import")])
            piano = confronta_py.piano_adatta_chiamate(
                rapporto.indice, conf.nuovo, conf.nuovo.funzioni["scheda"],
                conf.vecchio.funzioni["scheda"].parametri, {"stile": "'fumetto'"})
            confronta_py.applica_piano(piano)
        with open(self.nuovi[2], encoding="utf-8") as f:
            self.assertIn("scheda('eroe', stile='fumetto')", f.read())

    def test_esegue_il_vecchio_con_i_file_su_c(self):
        with self.come_windows():
            rapporto = confronta_py.confronta_insieme(self.vecchi, self.nuovi,
                                                      os.path.join(self.h, "AI"))
            cartella, _, mappa = confronta_py.dove_eseguire(rapporto, "vecchio", self.vecchi[0])
        try:
            self.assertTrue(os.path.exists(os.path.join(cartella, "server.py")))
            with open(os.path.join(cartella, "char_sheet.py"), encoding="utf-8") as f:
                self.assertIn("def colori", f.read())   # il vecchio al posto del nuovo
        finally:
            import shutil
            shutil.rmtree(cartella)


class CercaETogliTest(unittest.TestCase):
    FILE = {
        "config.py": textwrap.dedent("""\
            TAG_VIETATI = [
                "red_hair",
                "brown_hair",
            ]
            COLORI = {"brown_hair": "marrone", "red_hair": "rosso"}
            PROMPT = "brown_hair, 1girl, (Brown Hair:1.2), smile"
            MISTO = "1girl, light_brown_hair"
            SOLO = {"brown_hair"}
            """),
        "filtri.py": textwrap.dedent("""\
            from config import TAG_VIETATI


            def ban_brown_hair(tags):
                return "brown_hair" in tags


            def ban_red_hair(tags):
                return "red_hair" in tags


            FILTRI = [ban_red_hair, ban_brown_hair]


            def scarta(tags):
                if "BrownHair" in tags or "red_hair" in tags:
                    return True
                if "brown-hair" in tags:
                    print("marroni")
                return any(f(tags) for f in FILTRI) or any(t in TAG_VIETATI for t in tags)


            def solo_chiamata():
                ban_brown_hair([])
            """),
        "main.py": textwrap.dedent("""\
            from filtri import ban_brown_hair, scarta


            def genera(tags):
                return None if scarta(tags) else "ok"
            """),
    }

    def setUp(self):
        self.cartella = tempfile.TemporaryDirectory()
        self.dir = self.cartella.name
        for nome, testo in self.FILE.items():
            with open(os.path.join(self.dir, nome), "w", encoding="utf-8") as f:
                f.write(testo)

    def tearDown(self):
        self.cartella.cleanup()

    def leggi(self, nome):
        with open(os.path.join(self.dir, nome), encoding="utf-8") as f:
            return f.read()

    def cerca(self, parola="Brown_hair"):
        indice = confronta_py.indicizza_cartella(self.dir)
        return indice, confronta_py.cerca(indice, parola)

    def test_schema(self):
        schema = confronta_py.schema_parola("Brown_hair")
        for testo in ("brown_hair", "Brown hair", "BROWN-HAIR", "brownHair", "light_brown_hair"):
            self.assertTrue(schema.search(testo), testo)
        self.assertFalse(schema.search("brown_eyes"))

    def test_toglie_senza_rompere(self):
        indice, occorrenze = self.cerca()
        piano = confronta_py.piano_togli(occorrenze, "Brown_hair")
        confronta_py.applica_piano(piano)
        config, filtri = self.leggi("config.py"), self.leggi("filtri.py")
        self.assertIn('TAG_VIETATI = [\n    "red_hair",\n]', config)
        self.assertIn('COLORI = {"red_hair": "rosso"}', config)
        self.assertIn('PROMPT = "1girl, smile"', config)
        self.assertIn('MISTO = "1girl, light_brown_hair"', config)   # incerto: non toccato
        self.assertIn("SOLO = set()", config)
        self.assertNotIn("def ban_brown_hair", filtri)
        self.assertIn("FILTRI = [ban_red_hair]", filtri)
        self.assertIn('if "red_hair" in tags:', filtri)
        self.assertNotIn('print("marroni")', filtri)
        self.assertIn("def solo_chiamata():\n    pass", filtri)
        self.assertIn("from filtri import scarta", self.leggi("main.py"))
        indice = confronta_py.indicizza_cartella(self.dir)
        self.assertEqual([p.messaggio for m in indice.values()
                          for p in confronta_py.controlla_modulo(m, indice)], [])
        spazio = {}
        sys.path.insert(0, self.dir)
        try:
            for nome in ("config", "filtri", "main"):
                sys.modules.pop(nome, None)
            import main
            self.assertEqual(main.genera(["brown_hair"]), "ok")
            self.assertIsNone(main.genera(["red_hair"]))
        finally:
            sys.path.remove(self.dir)
            for nome in ("config", "filtri", "main"):
                sys.modules.pop(nome, None)
        del spazio
        rimasti = confronta_py.cerca(indice, "brown_hair")
        self.assertEqual([o.trovato for o in rimasti], ["light_brown_hair"])

    def test_funzione_ancora_usata_non_viene_tolta(self):
        with open(os.path.join(self.dir, "altro.py"), "w", encoding="utf-8") as f:
            f.write("from filtri import ban_brown_hair\n\nRISULTATO = ban_brown_hair(['x'])\n")
        indice, occorrenze = self.cerca()
        definizione = next(o for o in occorrenze if o.tipo == "funzione")
        self.assertEqual(definizione.certezza, confronta_py.INCERTO)
        self.assertIn("da sistemare a mano", definizione.proposta)
        uso = next(o for o in occorrenze if o.mod.nome == "altro" and o.riga == 3)
        self.assertEqual(uso.cambi, [])
        confronta_py.applica_piano(confronta_py.piano_togli(occorrenze, "Brown_hair"))
        self.assertIn("def ban_brown_hair", self.leggi("filtri.py"))
        indice = confronta_py.indicizza_cartella(self.dir)
        errori = [p.messaggio for m in indice.values() for p in confronta_py.controlla_modulo(m, indice)
                  if p.gravita == confronta_py.ERRORE]
        self.assertEqual(errori, [])

    def test_togliere_il_controllo_ma_tenere_le_funzioni(self):
        _, occorrenze = self.cerca()
        piano = confronta_py.piano_togli(occorrenze, "Brown_hair", {"tag", "elenco", "controllo"})
        confronta_py.applica_piano(piano)
        filtri, config = self.leggi("filtri.py"), self.leggi("config.py")
        self.assertIn("def ban_brown_hair(tags):", filtri)          # la funzione resta
        self.assertIn("FILTRI = [ban_red_hair]", filtri)              # ma non è più usata
        self.assertIn('if "red_hair" in tags:', filtri)
        self.assertIn("from filtri import ban_brown_hair, scarta", self.leggi("main.py"))
        self.assertIn('PROMPT = "1girl, smile"', config)
        self.assertNotIn('"brown_hair",', config)
        indice = confronta_py.indicizza_cartella(self.dir)
        self.assertEqual([p.messaggio for m in indice.values()
                          for p in confronta_py.controlla_modulo(m, indice)], [])
        sys.path.insert(0, self.dir)
        try:
            for nome in ("config", "filtri", "main"):
                sys.modules.pop(nome, None)
            import main
            self.assertEqual(main.genera(["brown_hair"]), "ok")
            self.assertIsNone(main.genera(["red_hair"]))
        finally:
            sys.path.remove(self.dir)
            for nome in ("config", "filtri", "main"):
                sys.modules.pop(nome, None)

    def test_solo_i_tag(self):
        _, occorrenze = self.cerca()
        confronta_py.applica_piano(confronta_py.piano_togli(occorrenze, "Brown_hair", {"tag"}))
        self.assertIn('PROMPT = "1girl, smile"', self.leggi("config.py"))
        self.assertIn('"brown_hair",', self.leggi("config.py"))      # l'elenco non si tocca
        self.assertEqual(self.leggi("filtri.py"), self.FILE["filtri.py"])

    def test_tag_con_peso_e_tag_simili(self):
        _, occorrenze = self.cerca()
        tag = {o.trovato: o.certezza for o in occorrenze if o.tipo == "tag"}
        self.assertEqual(tag["brown_hair, (Brown Hair:1.2)"], confronta_py.PROBABILE)
        self.assertEqual(tag["light_brown_hair"], confronta_py.INCERTO)


if __name__ == "__main__":
    unittest.main()
