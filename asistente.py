import asyncio
import io
import json
import os
import sys
import urllib.error
import urllib.request
import queue
import re
import threading
import time
import tkinter as tk

import ctypes
from ctypes import wintypes

import pystray
from PIL import Image, ImageDraw, ImageGrab

# --- Gemini (modelo en la nube, mucho mas fuerte que el local) ---
# Se prueban en orden: si uno da 503 (saturado), se pasa al siguiente automaticamente.
GEMINI_MODELOS = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3-flash-preview"]
MAX_TURNOS_HISTORIAL = 40  # 20 preguntas con su respuesta (2 entradas cada una)


def obtener_claves_gemini():
    """Busca las API keys de Gemini en: 1) la variable de entorno GEMINI_API_KEY,
    2) %APPDATA%\\AsistenteIA\\gemini_key.txt, 3) gemini_key.txt junto al programa.
    El archivo puede tener VARIAS claves, una por linea (lineas vacias o que
    empiecen con # se ignoran). Devuelve una lista (puede tener 1 o mas claves).
    Deja en el log las rutas revisadas si no encuentra nada, para poder depurar."""
    clave_env = os.environ.get("GEMINI_API_KEY")
    if clave_env:
        return [clave_env.strip()]

    carpeta_programa = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
    rutas = [
        os.path.join(os.environ.get("APPDATA", "."), "AsistenteIA", "gemini_key.txt"),
        os.path.join(carpeta_programa, "gemini_key.txt"),
    ]
    for ruta in rutas:
        try:
            with open(ruta, "r", encoding="utf-8") as f:
                lineas = f.readlines()
            claves = [l.strip() for l in lineas if l.strip() and not l.strip().startswith("#")]
            if claves:
                return claves
        except OSError:
            continue

    log(f"clave de Gemini no encontrada. Rutas revisadas: {rutas}")
    return []


def pedir_gemini(texto, claves, historial=None):
    """Llama a la API de Gemini como un chat continuo: envia el historial previo + el
    mensaje nuevo, y al terminar agrega ambos turnos al historial para la siguiente pregunta.
    Prueba cada clave de `claves` en orden; por cada clave prueba cada modelo de
    GEMINI_MODELOS. Si un modelo esta saturado (503) o la clave se quedo sin cuota
    (429) o no tiene permiso (403), pasa al siguiente modelo/clave automaticamente.
    Devuelve el texto bruto de la respuesta o lanza la ultima excepcion si nada funciono."""
    if historial is None:
        historial = []
    contents = historial + [{"role": "user", "parts": [{"text": texto}]}]
    cuerpo = json.dumps({
        "systemInstruction": {"parts": [{"text": SISTEMA}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": 300,
        },
    }).encode()

    ultimo_error = None
    for clave in claves:
        for modelo in GEMINI_MODELOS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent?key={clave}"
            req = urllib.request.Request(url, cuerpo, {"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    datos = json.loads(r.read())
                respuesta = datos["candidates"][0]["content"]["parts"][0]["text"]
                historial.append({"role": "user", "parts": [{"text": texto}]})
                historial.append({"role": "model", "parts": [{"text": respuesta}]})
                del historial[:-MAX_TURNOS_HISTORIAL]
                return respuesta
            except urllib.error.HTTPError as e:
                cuerpo_error = e.read().decode(errors="replace")
                ultimo_error = e
                log(f"HTTP {e.code} con modelo {modelo}: {cuerpo_error[:200]}")
                if e.code == 503:
                    continue  # modelo saturado, probar el siguiente modelo con la misma clave
                if e.code in (429, 403) or (e.code == 400 and "API_KEY_INVALID" in cuerpo_error):
                    log(f"clave agotada/invalida/sin permiso ({e.code}), probando siguiente clave")
                    break  # pasar a la siguiente clave
                continue  # otro error (p.ej. 400 de argumento invalido): probar el siguiente modelo
            except (TimeoutError, urllib.error.URLError, OSError) as e:
                ultimo_error = e
                log(f"error de red con modelo {modelo}: {e!r}, probando siguiente modelo")
                continue  # fallo de red/timeout: probar el siguiente modelo con la misma clave
    raise ultimo_error

CONTEXTO_SEGURIDAD = (
    "Referencia de seguridad de aplicaciones (usa esto si la pregunta trata de OWASP, auditoría, Top 10 o ASVS):\n"
    "\n"
    "OWASP Top 10 (2021), de mayor a menor riesgo:\n"
    "A01 Broken Access Control (control de acceso roto): fallos en permisos, IDOR, escalada de privilegios.\n"
    "A02 Cryptographic Failures (fallos criptográficos): datos sensibles sin cifrar, cifrado débil/obsoleto.\n"
    "A03 Injection (inyección): SQLi, NoSQLi, OS command injection, XSS cuando falta sanitización.\n"
    "A04 Insecure Design (diseño inseguro): falta de modelado de amenazas, controles de seguridad ausentes desde el diseño.\n"
    "A05 Security Misconfiguration (configuración de seguridad incorrecta): defaults inseguros, headers faltantes, servicios expuestos.\n"
    "A06 Vulnerable and Outdated Components (componentes vulnerables/obsoletos): librerías sin parchear, dependencias desactualizadas.\n"
    "A07 Identification and Authentication Failures (fallos de autenticación): credenciales débiles, sesiones mal gestionadas, fuerza bruta.\n"
    "A08 Software and Data Integrity Failures (integridad de software/datos): actualizaciones sin verificar, CI/CD inseguro, deserialización insegura.\n"
    "A09 Security Logging and Monitoring Failures (fallos de registro y monitoreo): falta de logs, no se detectan incidentes a tiempo.\n"
    "A10 Server-Side Request Forgery - SSRF: el servidor hace peticiones a URLs controladas por el atacante sin validar destino.\n"
    "\n"
    "OWASP ASVS (Application Security Verification Standard, v4.0.3) — estándar para auditar/certificar seguridad de apps.\n"
    "Niveles de verificación: L1 (básico, riesgo bajo, requisitos mínimos aplicables a toda app), "
    "L2 (estándar, apps con datos sensibles, la mayoría de auditorías serias usan este nivel), "
    "L3 (avanzado, apps críticas: salud, finanzas, gobierno, alto valor).\n"
    "Capítulos/categorías principales del ASVS: V1 Arquitectura, Diseño y Modelado de Amenazas; V2 Autenticación; "
    "V3 Gestión de Sesión; V4 Control de Acceso; V5 Validación, Saneamiento y Codificación; V6 Criptografía Almacenada; "
    "V7 Manejo de Errores y Logging; V8 Protección de Datos; V9 Comunicaciones; V10 Código Malicioso; "
    "V11 Lógica de Negocio; V12 Archivos y Recursos; V13 API y Servicios Web; V14 Configuración.\n"
    "\n"
    "Auditoría de seguridad de aplicaciones (conceptos generales):\n"
    "Fases típicas: 1) Definición de alcance y reglas de compromiso, 2) Reconocimiento/recolección de información, "
    "3) Evaluación de vulnerabilidades (manual y con herramientas), 4) Explotación/validación de hallazgos, "
    "5) Reporte con severidad (crítica/alta/media/baja) y recomendaciones, 6) Remediación y reverificación.\n"
    "Tipos de auditoría: pentesting (caja negra/gris/blanca), revisión de código fuente (SAST), análisis dinámico (DAST), "
    "auditoría de cumplimiento (contra ASVS, ISO 27001, PCI-DSS, etc.).\n"
    "La OWASP Testing Guide (OTG) complementa al ASVS con metodología práctica de pruebas; el Top 10 lista los riesgos "
    "más críticos y frecuentes encontrados en auditorías reales; el ASVS da los requisitos detallados y verificables "
    "para certificar que una app cumple con buenas prácticas de seguridad.\n"
    "\n"
    "OWASP Testing Guide (OTG) — categorías de pruebas principales: Recolección de información; Gestión de configuración "
    "y despliegue; Gestión de identidad; Autenticación; Autorización; Gestión de sesión; Validación de datos de entrada; "
    "Manejo de errores; Criptografía débil; Lógica de negocio; Pruebas del lado del cliente (client-side, XSS, DOM).\n"
    "\n"
    "OWASP API Security Top 10 (2023): API1 Broken Object Level Authorization; API2 Broken Authentication; "
    "API3 Broken Object Property Level Authorization; API4 Unrestricted Resource Consumption; "
    "API5 Broken Function Level Authorization; API6 Unrestricted Access to Sensitive Business Flows; "
    "API7 Server Side Request Forgery; API8 Security Misconfiguration; API9 Improper Inventory Management; "
    "API10 Unsafe Consumption of APIs.\n"
    "\n"
    "OWASP Mobile Top 10 (2024): M1 Improper Credential Usage; M2 Inadequate Supply Chain Security; "
    "M3 Insecure Authentication/Authorization; M4 Insufficient Input/Output Validation; M5 Insecure Communication; "
    "M6 Inadequate Privacy Controls; M7 Insufficient Binary Protections; M8 Security Misconfiguration; "
    "M9 Insecure Data Storage; M10 Insufficient Cryptography.\n"
    "\n"
    "CWE/SANS Top 25 (debilidades de software más peligrosas, ejemplos): Out-of-bounds Write/Read, "
    "Cross-site Scripting (XSS), SQL Injection, Use-After-Free, OS Command Injection, Path Traversal, "
    "Cross-Site Request Forgery (CSRF), Unrestricted Upload of File with Dangerous Type, "
    "Missing Authorization, Improper Input Validation, Integer Overflow, Deserialización insegura, "
    "Exposición de información sensible, Uso de credenciales hardcodeadas, Server-Side Request Forgery (SSRF).\n"
    "\n"
    "Tríada CIA (pilares de la seguridad de la información): Confidencialidad (solo accede quien debe), "
    "Integridad (los datos no se alteran sin autorización), Disponibilidad (el sistema/datos están accesibles cuando se "
    "necesitan). Se complementa a veces con No repudio, Autenticidad y Trazabilidad/Auditabilidad.\n"
    "\n"
    "NIST Cybersecurity Framework (CSF): 5 funciones núcleo: Identificar (activos, riesgos), Proteger (controles, "
    "capacitación, control de acceso), Detectar (monitoreo, anomalías), Responder (plan de respuesta a incidentes), "
    "Recuperar (continuidad de negocio, restauración). La versión 2.0 agrega la función Gobernar.\n"
    "\n"
    "ISO/IEC 27001 (Sistema de Gestión de Seguridad de la Información, SGSI): ciclo PHVA (Planificar-Hacer-Verificar-"
    "Actuar / PDCA). El Anexo A (ISO 27002) agrupa controles en dominios como: Políticas de seguridad; Organización de "
    "la seguridad; Seguridad de RRHH; Gestión de activos; Control de acceso; Criptografía; Seguridad física y ambiental; "
    "Seguridad de operaciones; Seguridad de comunicaciones; Adquisición/desarrollo/mantenimiento de sistemas; "
    "Relación con proveedores; Gestión de incidentes; Continuidad de negocio; Cumplimiento.\n"
    "\n"
    "COBIT (marco de gobierno y gestión de TI, de ISACA): alinea TI con objetivos de negocio; dominios clásicos: "
    "Planificar y Organizar (PO), Adquirir e Implementar (AI), Entregar y Dar Soporte (DS), Monitorear y Evaluar (ME). "
    "Se usa mucho como marco de referencia en auditorías de sistemas/TI.\n"
    "\n"
    "PCI-DSS (Payment Card Industry Data Security Standard) — 12 requisitos principales: 1) Firewall/controles de red, "
    "2) No usar configuraciones por defecto, 3) Proteger datos de tarjetas almacenados, 4) Cifrar transmisión de datos "
    "en redes públicas, 5) Antivirus/antimalware actualizado, 6) Desarrollar y mantener sistemas/apps seguros, "
    "7) Restringir acceso según necesidad de negocio (need-to-know), 8) Identificar y autenticar el acceso, "
    "9) Restringir acceso físico a datos de tarjetas, 10) Rastrear y monitorear todo acceso (logging), "
    "11) Probar regularmente sistemas y procesos de seguridad, 12) Mantener una política de seguridad de la información.\n"
    "\n"
    "CIS Controls (18 controles críticos, versión 8, resumen de los primeros y más citados): "
    "1 Inventario de activos (hardware), 2 Inventario de software, 3 Protección de datos, "
    "4 Configuración segura de activos, 5 Gestión de cuentas, 6 Gestión de control de acceso, "
    "7 Gestión continua de vulnerabilidades, 8 Gestión de logs de auditoría, 9 Protección de email/navegador, "
    "10 Defensas contra malware, 11 Recuperación de datos, 12 Gestión de infraestructura de red, "
    "13 Monitoreo y defensa de red, 14 Concientización/capacitación en seguridad, 15 Gestión de proveedores de servicio, "
    "16 Seguridad del software de aplicaciones, 17 Gestión de respuesta a incidentes, 18 Pruebas de penetración (pentest).\n"
    "\n"
    "Gestión de riesgos (conceptos de auditoría de sistemas): Riesgo = Probabilidad x Impacto. "
    "Etapas: identificación de activos/amenazas/vulnerabilidades, análisis (cualitativo/cuantitativo), evaluación "
    "(matriz de riesgo: bajo/medio/alto/crítico), tratamiento (mitigar, transferir, aceptar, evitar), monitoreo continuo. "
    "Controles se clasifican en: preventivos, detectivos, correctivos, y disuasivos; también en controles técnicos, "
    "administrativos (políticas) y físicos.\n"
    "\n"
    "Tipos y enfoques de auditoría de sistemas: Auditoría interna (realizada por personal de la organización) vs "
    "auditoría externa (por un tercero independiente, p. ej. para certificación). Auditoría de Controles Generales de TI "
    "(ITGC): acceso lógico, gestión de cambios, operaciones de TI, desarrollo de sistemas. Auditoría de cumplimiento "
    "normativo (contra ISO 27001, PCI-DSS, SOX, GDPR, HIPAA, leyes locales de protección de datos). "
    "Auditoría operativa/de gestión (eficiencia y eficacia de procesos de TI). "
    "Normas/organismos de referencia en auditoría: ISACA (COBIT, certificación CISA), ISO/IEC 27001, NIST, OWASP.\n"
    "\n"
    "Otras normativas/leyes relevantes en auditoría de sistemas: GDPR (protección de datos personales en la UE, "
    "principios: licitud, minimización de datos, consentimiento, derecho al olvido); HIPAA (protección de datos de "
    "salud en EE.UU.); SOX - Sarbanes-Oxley (controles internos sobre información financiera, auditoría de TI asociada "
    "a reportes financieros).\n"
    "\n"
    "Buenas prácticas técnicas frecuentes en exámenes: principio de mínimo privilegio, defensa en profundidad "
    "(defense in depth), separación de funciones (segregation of duties), fail-safe/fail-secure, seguridad por diseño "
    "y por defecto (security by design/by default), gestión segura de parches, cifrado en tránsito y en reposo, "
    "autenticación multifactor (MFA), principio de 'need to know', registro y monitoreo centralizado (SIEM)."
)

SISTEMA = (
    "Eres un asistente de resolución directa. Analiza la pregunta leída por OCR. "
    "Si la pregunta es de opción múltiple y las opciones tienen letras visibles (a, b, c, d...), devuelve ÚNICAMENTE "
    "esa letra (por ejemplo: 'b'). Si de verdad tiene varias opciones correctas (no solo una que parece más completa), "
    "devuelve todas esas letras separadas por coma (por ejemplo: 'a, c'), sin inventar opciones adicionales que no apliquen. "
    "Si la pregunta es de opción múltiple pero las opciones NO tienen letras (son solo texto sin inciso, como en formularios "
    "con botones de radio), identifica cuál opción es la correcta y responde ÚNICAMENTE con un fragmento EXACTO (copiado "
    "tal cual, sin resumir ni parafrasear) del texto de esa opción, EMPEZANDO DESDE EL INICIO de la opción. Usa el fragmento "
    "más corto posible, pero que sea suficiente para distinguirla de las demás opciones: si varias opciones empiezan igual "
    "(por ejemplo todas con 'C/N' o todas con 'El juez...'), alarga el fragmento lo necesario hasta el primer punto donde "
    "esa opción ya se diferencia claramente de las otras. Nunca des solo la parte inicial repetida que comparten varias "
    "opciones. "
    "Si es una pregunta abierta o de completar, da la respuesta directa, precisa y muy corta en una sola línea. "
    "No des explicaciones largas ni rodeos; ve directo al resultado exacto.\n\n"
    + CONTEXTO_SEGURIDAD
)


def limpiar_respuesta(txt):
    """Extrae la respuesta limpia, directa y concisa."""
    txt = txt.strip()
    m = re.findall(r"(?:RESPUESTA\s*[:]\s*)(.+)", txt, flags=re.I)
    fin = (m[-1] if m else txt.splitlines()[-1] if txt else "").strip().strip("*. ")
    
    # Limpiar formato de opción única (ej: "b) Paris" -> "b" o "b." -> "b")
    solo = re.match(r"^([a-hA-H])[\).:]\s*", fin)
    if solo:
        return solo.group(1).lower()
        
    if re.fullmatch(r"(?:[a-hA-H]\)?)(?:\s*(?:,|y|e|/|&|-|\s)\s*(?:[a-hA-H]\)?))*", fin):
        letras = []
        for l in re.findall(r"[a-hA-H]", fin):
            l = l.lower()
            if l not in letras:
                letras.append(l)
        return ", ".join(letras)

    return fin[:60]


ANCHO_MIN, ALTO_MIN = 90, 48
ANCHO_MAX, ALTO_MAX = 190, 70
MARGEN = 10
TRANSPARENCIA = 0.30
AUTOCIERRE_S = 40

eventos = queue.Queue()


def icono():
    img = Image.new("RGB", (64, 64), "#d97757")
    ImageDraw.Draw(img).ellipse((16, 16, 48, 48), fill="white")
    return img


async def _ocr_async(img):
    from winsdk.windows.graphics.imaging import BitmapDecoder
    from winsdk.windows.media.ocr import OcrEngine
    from winsdk.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    buf = io.BytesIO()
    img.save(buf, "PNG")
    stream = InMemoryRandomAccessStream()
    w = DataWriter(stream)
    w.write_bytes(buf.getvalue())
    await w.store_async()
    stream.seek(0)
    decoder = await BitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()
    motor = OcrEngine.try_create_from_user_profile_languages()
    res = await motor.recognize_async(bitmap)
    return res.text


def captura_ventana_activa():
    try:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        r = wintypes.RECT()
        if hwnd and u.GetWindowRect(hwnd, ctypes.byref(r)):
            ancho, alto = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
            x0, y0 = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
            caja = (max(r.left, x0), max(r.top, y0), min(r.right, x0 + ancho), min(r.bottom, y0 + alto))
            if caja[2] - caja[0] > 100 and caja[3] - caja[1] > 100:
                return ImageGrab.grab(bbox=caja, all_screens=True)
    except Exception:
        pass
    return ImageGrab.grab(all_screens=True)


def leer_pantalla():
    return asyncio.run(_ocr_async(captura_ventana_activa())).strip()


def log(msg):
    try:
        d = os.path.join(os.environ.get("APPDATA", "."), "AsistenteIA")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "log.txt"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")
    except OSError:
        pass


class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.ocupado = False
        self.cierre_id = None
        self.pop = None
        self.gen = 0
        self.pos_usuario = None
        self._dx = self._dy = 0
        self.historial_gemini = []
        self.root.after(100, self.procesar)

    def crear_popup(self):
        if self.pop is not None:
            self.pop.destroy()
        p = tk.Toplevel(self.root)
        p.overrideredirect(True)
        p.attributes("-topmost", True)
        p.configure(bg="#000000")
        p.attributes("-alpha", TRANSPARENCIA)
        self.pop = p
        self.tamano(ANCHO_MIN, ALTO_MIN)

        barra = tk.Frame(p, bg="#555555")
        barra.pack(fill="x")
        cerrar = tk.Label(barra, text=" ✕ ", bg="#555555", fg="white", cursor="hand2", font=("Segoe UI", 7))
        cerrar.pack(side="right")
        cerrar.bind("<Button-1>", lambda e: eventos.put(("salir", None)))

        self.texto = tk.Text(
            p, wrap="none", bg="#000000", fg="#ffffff", relief="flat",
            font=("Segoe UI", 11, "bold"), padx=6, pady=2, state="disabled", height=1,
        )
        self.texto.tag_configure("centrado", justify="center")
        self.texto.pack(fill="both", expand=True)
        for w in (barra, self.texto, p):
            w.bind("<ButtonPress-1>", self.empezar_arrastre)
            w.bind("<B1-Motion>", self.arrastrar)
        barra.config(cursor="fleur")
        self.texto.config(cursor="fleur")
        self.entrada = tk.Entry(p, font=("Segoe UI", 10), bg="#3a3a3a", fg="white", insertbackground="white", relief="flat")
        self.entrada.bind("<Return>", lambda e: self.enviar_escrito())
        p.bind("<Escape>", lambda e: self.cerrar_popup())
        self.pop = p
        return p

    def tamano(self, ancho, alto):
        p = self.pop
        sw, sh = p.winfo_screenwidth(), p.winfo_screenheight()
        if self.pos_usuario:
            x, y = self.pos_usuario
            x = max(0, min(x, sw - ancho))
            y = max(0, min(y, sh - alto))
        else:
            x = sw - ancho - MARGEN
            y = sh - alto - 56
        p.geometry(f"{ancho}x{alto}+{x}+{y}")

    def empezar_arrastre(self, e):
        self._dx = e.x_root - self.pop.winfo_x()
        self._dy = e.y_root - self.pop.winfo_y()

    def arrastrar(self, e):
        if self.pop is None:
            return
        x, y = e.x_root - self._dx, e.y_root - self._dy
        p = self.pop
        x = max(0, min(x, p.winfo_screenwidth() - p.winfo_width()))
        y = max(0, min(y, p.winfo_screenheight() - p.winfo_height()))
        self.pos_usuario = (x, y)
        p.geometry(f"+{x}+{y}")

    def cerrar_popup(self):
        if self.cierre_id:
            self.root.after_cancel(self.cierre_id)
            self.cierre_id = None
        if self.pop is not None:
            self.pop.destroy()
            self.pop = None
        self.gen += 1
        self.ocupado = False

    def poner(self, txt, agregar=False):
        if self.pop is None:
            return
        self.texto.config(state="normal")
        if not agregar:
            self.texto.delete("1.0", "end")
        self.texto.insert("end", txt)
        self.texto.tag_add("centrado", "1.0", "end")
        self.texto.see("end")
        self.texto.config(state="disabled")
        total = len(self.texto.get("1.0", "end").strip())
        if total <= 14:
            self.tamano(ANCHO_MIN, ALTO_MIN)
        else:
            self.tamano(ANCHO_MAX, ALTO_MIN)

    def programar_cierre(self):
        pass  # la ventanita ya no se cierra sola; solo con la X o Escape

    def al_pulsar_atajo(self):
        log("atajo pulsado")
        self.cerrar_popup()
        self.root.update()
        self.gen += 1
        threading.Thread(target=self.capturar, args=(self.gen,), daemon=True).start()

    def capturar(self, gen):
        time.sleep(0.12)
        try:
            texto = leer_pantalla()
        except Exception as e:
            log(f"error captura: {e!r}")
            eventos.put(("error_captura", f"No pude leer la pantalla: {e}"))
            return
        log(f"captura OK, {len(texto)} caracteres")
        eventos.put(("captura", (gen, texto)))

    def al_capturar(self, dato):
        gen, texto = dato
        if gen != self.gen:
            return
        self.crear_popup()
        if len(texto) >= 15:
            self.preguntar(texto[:6000])
        else:
            self.poner("No encontré texto. Escribe tu pregunta y pulsa Enter:")
            self.entrada.pack(fill="x", padx=8, pady=(0, 8), ipady=3)
            self.pop.focus_force()
            self.entrada.focus_force()

    def enviar_escrito(self):
        q = self.entrada.get().strip()
        if q:
            self.entrada.pack_forget()
            self.preguntar(q)

    def preguntar(self, texto):
        if self.ocupado:
            return
        self.poner("…")
        self.ocupado = True
        threading.Thread(target=self.pedir, args=(texto, self.gen), daemon=True).start()

    def pedir(self, texto, gen):
        claves = obtener_claves_gemini()
        if not claves:
            eventos.put(("error", (gen, "Falta la clave de Gemini (gemini_key.txt o variable GEMINI_API_KEY).")))
            return
        try:
            bruto = pedir_gemini(texto, claves, self.historial_gemini)
            resp = limpiar_respuesta(bruto) or "?"
            log(f"[gemini] respuesta: {resp!r} (bruto: {bruto[-80:]!r})")
            eventos.put(("texto", (gen, resp, True)))
            eventos.put(("fin", (gen, None)))
        except urllib.error.HTTPError as e:
            log(f"error Gemini: {e!r}")
            eventos.put(("error", (gen, f"Error de Gemini ({e.code}). Intenta de nuevo.")))
        except Exception as e:
            log(f"error Gemini: {e!r}")
            eventos.put(("error", (gen, "No se pudo conectar con Gemini.")))

    def procesar(self):
        try:
            while True:
                tipo, dato = eventos.get_nowait()
                if tipo == "atajo":
                    self.al_pulsar_atajo()
                elif tipo == "captura":
                    self.al_capturar(dato)
                elif tipo == "error_captura":
                    self.crear_popup()
                    self.poner(dato)
                    self.programar_cierre()
                elif tipo == "texto":
                    gen, trozo, primero = dato
                    if gen == self.gen:
                        self.poner(trozo, agregar=not primero)
                elif tipo == "fin":
                    if dato[0] == self.gen:
                        self.ocupado = False
                        self.programar_cierre()
                elif tipo == "error":
                    if dato[0] == self.gen:
                        self.ocupado = False
                        self.poner(dato[1])
                        self.programar_cierre()
                elif tipo == "error_atajo":
                    self.crear_popup()
                    self.poner(dato)
                    self.programar_cierre()
                elif tipo == "salir":
                    log("salir")
                    self.root.destroy()
                    return
        except queue.Empty:
            pass
        except Exception as e:
            log(f"error en la app: {e!r}")
        self.root.after(80, self.procesar)


def escuchar_atajo():
    u = ctypes.windll.user32
    MOD_CONTROL, MOD_NOREPEAT, VK_SPACE, WM_HOTKEY = 0x0002, 0x4000, 0x20, 0x0312
    if not u.RegisterHotKey(None, 1, MOD_CONTROL | MOD_NOREPEAT, VK_SPACE):
        log("no se pudo registrar Ctrl+Space")
        eventos.put(("error_atajo", "Ctrl+Space ocupado."))
        return
    msg = wintypes.MSG()
    while u.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == WM_HOTKEY:
            eventos.put(("atajo", None))
    u.UnregisterHotKey(None, 1)


def main():
    app = App()
    threading.Thread(target=escuchar_atajo, daemon=True).start()
    menu = pystray.Menu(pystray.MenuItem("Salir", lambda: (bandeja.stop(), eventos.put(("salir", None)))))
    bandeja = pystray.Icon("AsistenteIA", icono(), "Asistente IA local (Ctrl+Space)", menu)
    bandeja.run_detached()
    app.root.mainloop()
    log("app cerrada")
    try:
        bandeja.stop()
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()