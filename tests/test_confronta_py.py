import io
import os
import sys
import tempfile
import textwrap
import unittest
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


if __name__ == "__main__":
    unittest.main()
