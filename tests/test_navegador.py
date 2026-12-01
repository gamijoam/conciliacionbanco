import queue
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class BancoFalso:
    def __init__(self, ocultar=None):
        self.ocultar = ocultar
        self.detenido = False

    def logueado(self):
        return False

    def detener(self):
        self.detenido = True


class PruebasNavegador(unittest.TestCase):
    def setUp(self):
        self.temporal = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporal.cleanup)
        self.base = Path(self.temporal.name)
        shutil.copytree(Path(app.__file__).parent / "templates", self.base / "templates")
        for nombre, valor in (("BASE", self.base), ("DB", self.base / "prueba.db"),
                              ("SECRETO", self.base / ".secreto"), ("OCULTAR", False)):
            parche = patch.object(app, nombre, valor)
            parche.start()
            self.addCleanup(parche.stop)
        self.trabajador = app.Trabajador()

    def test_cambio_guarda_preferencia_y_conserva_otros_campos(self):
        env = self.base / ".env"
        env.write_text("BDV_CUENTA=1234\nBDV_OCULTAR_NAVEGADOR=no\n", encoding="utf-8")
        anterior = BancoFalso(False)
        self.trabajador.solicitar_visibilidad(True)
        with patch.object(app, "Banco", BancoFalso):
            nuevo = self.trabajador._cambiar_navegador(anterior, True)
        self.assertTrue(anterior.detenido)
        self.assertTrue(nuevo.ocultar)
        self.assertIn("BDV_OCULTAR_NAVEGADOR=si", env.read_text(encoding="utf-8"))
        self.assertIn("BDV_CUENTA=1234", env.read_text(encoding="utf-8"))
        self.assertEqual(self.trabajador.estado_navegador(),
                         dict(ocultar=True, pendiente=False, disponible=True, error=None))

    def test_no_encola_cambios_duplicados(self):
        self.trabajador.solicitar_visibilidad(True)
        self.trabajador.solicitar_visibilidad(False)
        self.assertEqual(self.trabajador.cola.qsize(), 1)

    def test_modo_actual_no_reinicia(self):
        self.trabajador._estado["disponible"] = True
        self.trabajador.solicitar_visibilidad(False)
        self.assertTrue(self.trabajador.cola.empty())

    def test_fallo_apertura_recupera_modo_anterior_sin_guardarlo(self):
        anterior = BancoFalso(False)
        recuperado = BancoFalso(False)
        with patch.object(app, "Banco", side_effect=[RuntimeError("fallo"), recuperado]), \
                patch.object(app, "set_key") as guardar:
            resultado = self.trabajador._cambiar_navegador(anterior, True)
        guardar.assert_not_called()
        self.assertIs(resultado, recuperado)
        estado = self.trabajador.estado_navegador()
        self.assertFalse(estado["ocultar"])
        self.assertTrue(estado["disponible"])
        self.assertFalse(estado["pendiente"])
        self.assertIsNotNone(estado["error"])

    def test_fallo_guardado_cierra_nuevo_y_recupera_anterior(self):
        nuevo, recuperado = BancoFalso(True), BancoFalso(False)
        with patch.object(app, "Banco", side_effect=[nuevo, recuperado]), \
                patch.object(app, "set_key", side_effect=OSError("sin permiso")):
            resultado = self.trabajador._cambiar_navegador(BancoFalso(False), True)
        self.assertTrue(nuevo.detenido)
        self.assertIs(resultado, recuperado)
        self.assertFalse(self.trabajador.estado_navegador()["ocultar"])

    def test_fallo_recuperacion_informa_indisponibilidad_y_permite_reintento(self):
        with patch.object(app, "Banco", side_effect=RuntimeError("fallo")):
            self.assertIsNone(self.trabajador._cambiar_navegador(BancoFalso(), True))
        self.assertFalse(self.trabajador.estado_navegador()["disponible"])
        self.trabajador.solicitar_visibilidad(False)
        self.assertTrue(self.trabajador.estado_navegador()["pendiente"])

    def test_espera_a_que_termine_consulta_y_atiende_siguiente(self):
        entrada, liberar = threading.Event(), threading.Event()
        primero, segundo = queue.Queue(), queue.Queue()
        resultado = ("NO_ENCONTRADO", "prueba", None, None)
        bancos = []

        def fabrica(ocultar=None):
            banco = BancoFalso(ocultar)
            bancos.append(banco)
            return banco

        def verificar(banco, ref, monto):
            if ref == "123456":
                entrada.set()
                if not liberar.wait(3):
                    raise RuntimeError("Prueba bloqueada")
                self.assertFalse(banco.detenido)
            else:
                self.assertTrue(banco.ocultar)
            return resultado

        with patch.object(app, "Banco", side_effect=fabrica), \
                patch.object(app, "verificar", side_effect=verificar):
            self.trabajador.cola.put(("123456", None, primero))
            self.trabajador.start()
            try:
                self.assertTrue(entrada.wait(2))
                self.trabajador.solicitar_visibilidad(True)
                self.trabajador.cola.put(("654321", None, segundo))
                self.assertFalse(bancos[0].detenido)
                liberar.set()
                self.assertEqual(primero.get(timeout=3), (True, resultado))
                self.assertEqual(segundo.get(timeout=3), (True, resultado))
                self.assertTrue(bancos[0].detenido)
                self.assertEqual(len(bancos), 2)
            finally:
                liberar.set()
                self.trabajador.detener()
        self.assertFalse(self.trabajador.is_alive())

    def preparar_web(self, rol):
        con = app.db()
        app.crear_usuario(con, "prueba", "Prueba", "clave-prueba", rol)
        con.close()
        web = app.crear_app(self.trabajador)
        web.config["TESTING"] = True
        cliente = web.test_client()
        with cliente.session_transaction() as sesion:
            sesion["usuario"] = "prueba"
            sesion["csrf"] = "token-prueba"
        return cliente

    def test_solo_admin_ve_y_puede_cambiar_el_modo(self):
        cliente = self.preparar_web("cajera")
        self.assertNotIn(b'id="form-navegador"', cliente.get("/").data)
        self.assertEqual(cliente.get("/navegador/estado").status_code, 403)
        self.assertEqual(cliente.post("/navegador", data={
            "csrf": "token-prueba", "modo": "oculto"}).status_code, 403)
        self.assertTrue(self.trabajador.cola.empty())

    def test_admin_configura_consulta_estado_y_valida_csrf_y_modo(self):
        cliente = self.preparar_web("admin")
        self.assertIn(b'id="form-navegador"', cliente.get("/").data)
        self.assertEqual(cliente.post("/navegador", data={"modo": "oculto"}).status_code, 400)
        self.assertEqual(cliente.post("/navegador", data={
            "csrf": "token-prueba", "modo": "invalido"}).status_code, 400)
        self.assertTrue(self.trabajador.cola.empty())
        self.assertEqual(cliente.post("/navegador", data={
            "csrf": "token-prueba", "modo": "oculto"}).status_code, 302)
        respuesta = cliente.get("/navegador/estado")
        self.assertTrue(respuesta.json["pendiente"])
        self.assertEqual(respuesta.headers["Cache-Control"], "no-store")

    def test_visitante_debe_iniciar_sesion(self):
        cliente = app.crear_app(self.trabajador).test_client()
        self.assertEqual(cliente.get("/navegador/estado").status_code, 302)
        with cliente.session_transaction() as sesion:
            sesion["csrf"] = "token-prueba"
        self.assertEqual(cliente.post("/navegador", data={
            "csrf": "token-prueba", "modo": "oculto"}).status_code, 302)
        self.assertTrue(self.trabajador.cola.empty())


if __name__ == "__main__":
    unittest.main()
