import os
import sys
import json
import sqlite3
import datetime
import urllib.request
import csv
import ssl
from io import StringIO

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "XM_Data.db")
BASE_URL = "https://api-portalxm.xm.com.co/administracion-archivos/ficheros/descarga-archivo?ruta=M:/InformacionAgentes/Usuarios/Publico/PredespachoIdeal/{year_month}/{filename}&nombreBlobContainer=storageportalxm"
OFEI_URL = "https://api-portalxm.xm.com.co/administracion-archivos/ficheros/descarga-archivo?ruta=M:/InformacionAgentes/Usuarios/Publico/OFERTAS/INICIAL/{year_month}/{filename}&nombreBlobContainer=storageportalxm"
HEADERS = {'User-Agent': 'Mozilla/5.0'}
MAESTRO_PATH = os.path.join(BASE_DIR, "maestro_recursos.csv")
# Archivos diarios (iMAR, Marginal, PrId, OFEI) en una carpeta aparte; solo se guardan los últimos días
DATA_DIR = os.path.join(BASE_DIR, "datos")

# --sin-envio: calcula y genera la imagen pero no hace git push ni envía el WhatsApp (para pruebas)
# --fecha AAAA-MM-DD: procesa ese día en vez de mañana
SIN_ENVIO = "--sin-envio" in sys.argv or os.getenv("SIN_ENVIO") == "1"
FECHA_ARG = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--fecha=")), None)

# URL del webhook de Make: viene del secreto MAKE_WEBHOOK_URL (el repo es público; no va en el código)
WEBHOOK_URL = os.getenv("MAKE_WEBHOOK_URL", "").strip()

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS PrId_Data (
            Fecha TEXT,
            Recurso TEXT,
            Hora INTEGER,
            Valor REAL,
            UNIQUE(Fecha, Recurso, Hora)
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS iMAR_Data (
            Fecha TEXT,
            Variable TEXT,
            Hora INTEGER,
            Valor REAL,
            UNIQUE(Fecha, Variable, Hora)
        )
    ''')
    conn.commit()
    return conn

RETENTION_DAYS = 30

def purge_old_data(conn, retention_days=RETENTION_DAYS):
    """Elimina registros mas antiguos que retention_days para mantener XM_Data.db
    bajo el limite de 100MB que impone GitHub para archivos versionados en git."""
    cutoff = (datetime.date.today() - datetime.timedelta(days=retention_days)).strftime("%Y-%m-%d")
    cursor = conn.cursor()
    cursor.execute("DELETE FROM PrId_Data WHERE Fecha < ?", (cutoff,))
    cursor.execute("DELETE FROM iMAR_Data WHERE Fecha < ?", (cutoff,))
    conn.commit()
    conn.execute("VACUUM")

def purge_old_files(retention_days=RETENTION_DAYS):
    """Borra de datos/ los iMAR, Marginal, PrId y OFEI fuera de la ventana [hoy - retention_days, mañana].
    Los nombres solo llevan MMDD, así que un archivo de hace un año también bloquearía el envío
    de ese día (la idempotencia mira si existe iMARMMDD.txt)."""
    import re
    hoy = datetime.date.today()
    vigentes = {(hoy + datetime.timedelta(days=d)).strftime("%m%d") for d in range(-retention_days, 2)}
    rx = re.compile(r"^(?:iMAR|Marginal|PrId|OFEI)(\d{4})(?:_NAL)?\.(?:txt|csv)$")
    if not os.path.isdir(DATA_DIR):
        return
    for nombre in os.listdir(DATA_DIR):
        m = rx.match(nombre)
        if m and m.group(1) not in vigentes:
            os.remove(os.path.join(DATA_DIR, nombre))

def download_file(year_month, filename, url_tpl=BASE_URL, intentos=4):
    """Descarga un archivo del portal XM. Reintenta ante fallos momentáneos del portal o de la red,
    para no enviar una alerta de 'no publicado' por una intermitencia."""
    import time
    url = url_tpl.format(year_month=year_month, filename=filename)
    for i in range(1, intentos + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, context=ctx, timeout=60) as response:
                texto = response.read().decode('utf-8')
                if texto.strip():
                    return texto
                motivo = "respuesta vacía"
        except urllib.error.HTTPError as e:
            if e.code == 404:
                print(f"  {filename}: no publicado (404)")
                return None
            motivo = f"HTTP {e.code}"
        except Exception as e:
            motivo = str(e) or repr(e)
        print(f"  {filename}: intento {i}/{intentos} falló ({motivo})")
        if i < intentos:
            time.sleep(10 * i)
    return None

def process_and_save(conn, file_type, text_content, target_date):
    cursor = conn.cursor()
    f = StringIO(text_content)
    reader = csv.reader(f, delimiter=',')
    
    if file_type == 'PrId':
        data_to_insert = []
        for row in reader:
            if not row or not row[0].strip():
                continue
            recurso = row[0].strip()
            for obj_hr in range(1, 25):
                if len(row) > obj_hr:
                    try:
                        val = float(row[obj_hr].strip())
                    except ValueError:
                        val = 0.0
                    data_to_insert.append((target_date, recurso, obj_hr, val))
        cursor.executemany("INSERT OR REPLACE INTO PrId_Data (Fecha, Recurso, Hora, Valor) VALUES (?, ?, ?, ?)", data_to_insert)
    elif file_type == 'iMAR':
        data_to_insert = []
        for row in reader:
            if not row or not row[0].strip():
                continue
            variable = row[0].strip()
            for obj_hr in range(1, 25):
                if len(row) > obj_hr:
                    try:
                        val = float(row[obj_hr].strip())
                    except ValueError:
                        val = 0.0
                    data_to_insert.append((target_date, variable, obj_hr, val))
        cursor.executemany("INSERT OR REPLACE INTO iMAR_Data (Fecha, Variable, Hora, Valor) VALUES (?, ?, ?, ?)", data_to_insert)
    
    conn.commit()

def generar_dashboard(records, target_date_str, avg_str):
    import matplotlib.pyplot as plt
    try:
        horas = [f"{str(h-1).zfill(2)}-{str(h).zfill(2)}h" for h, _ in records]
        valores = [v for _, v in records]
        
        plt.style.use('dark_background')
        fig = plt.figure(figsize=(16, 8), facecolor='#1a1b26')
        gs = fig.add_gridspec(1, 2, width_ratios=[2.5, 1])
        
        ax1 = fig.add_subplot(gs[0, 0], facecolor='#1a1b26')
        ax1.plot(horas, valores, color='#7aa2f7', linewidth=3, marker='o', markersize=8)
        ax1.fill_between(horas, valores, color='#7aa2f7', alpha=0.2)
        ax1.set_title(f'Predespacho XM - {target_date_str} (Promedio: $ {avg_str}/kWh)', fontsize=18, color='#c0caf5', pad=20)
        ax1.set_ylabel('Costo Marginal (COP/kWh)', fontsize=14, color='#c0caf5')
        ax1.tick_params(axis='x', rotation=45, colors='#c0caf5')
        ax1.tick_params(axis='y', colors='#c0caf5')
        ax1.grid(color='#414868', linestyle='--', alpha=0.5)
        ax1.spines['top'].set_visible(False)
        ax1.spines['right'].set_visible(False)
        ax1.spines['bottom'].set_color('#414868')
        ax1.spines['left'].set_color('#414868')
        
        ax2 = fig.add_subplot(gs[0, 1], facecolor='#1a1b26')
        ax2.axis('off')
        table_data = [[h, f"$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")] for h, v in zip(horas, valores)]
        col_labels = ['Periodo', 'COP/kWh']
        table = ax2.table(cellText=table_data, colLabels=col_labels, loc='center', cellLoc='center')
        table.auto_set_font_size(False)
        table.set_fontsize(12)
        table.scale(1, 1.8)
        for (i, j), cell in table.get_celld().items():
            cell.set_edgecolor('#414868')
            if i == 0:
                cell.set_facecolor('#24283b')
                cell.set_text_props(weight='bold', color='#7aa2f7')
            else:
                cell.set_facecolor('#1a1b26')
                cell.set_text_props(color='#c0caf5')
                
        plt.tight_layout()
        img_path = os.path.join(BASE_DIR, "Dashboard_Predespacho.png")
        plt.savefig(img_path, dpi=150, bbox_inches='tight', facecolor='#1a1b26')
        plt.close()
        
        import time
        ts = int(time.time())
        return f"https://raw.githubusercontent.com/enerconsult/Despacho-XM-Auto/main/Dashboard_Predespacho.png?v={ts}"
    except Exception as e:
        print(f"Error generating dashboard: {e}")
        return ""

def obtener_escasez_sup():
    """Último Precio de Escasez Superior (COP/kWh) publicado por XM, o None si no se puede consultar."""
    hoy = datetime.date.today()
    # El endpoint diario rechaza rangos de más de 30 días
    body = json.dumps({"MetricId": "PrecEscaSup", "Entity": "Sistema",
                       "StartDate": (hoy - datetime.timedelta(days=25)).isoformat(),
                       "EndDate": hoy.isoformat()}).encode("utf-8")
    req = urllib.request.Request("https://servapibi.xm.com.co/daily", data=body,
                                 headers={"Content-Type": "application/json", **HEADERS})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=60) as resp:
            items = json.loads(resp.read().decode("utf-8")).get("Items", [])
        valores = [float(e["Value"]) for it in items for e in it.get("DailyEntities", []) if e.get("Value")]
        return valores[-1] if valores else None
    except Exception as e:
        print(f"No se pudo consultar PrecEscaSup: {e}")
        return None


def calcular_marginal(target_date_str, f_imar, f_prid, f_ofei):
    """Planta marginal horaria con marginal_mem.py. Guarda MarginalMMDD.csv (lo lee el dashboard
    IndicadoresMEM) y actualiza maestro_recursos.csv. Devuelve el DataFrame horario o None."""
    try:
        import pandas as pd
        import marginal_mem as mm
        maestro = (pd.read_csv(MAESTRO_PATH, dtype={"codigo_sic": str})
                   if os.path.exists(MAESTRO_PATH) else None)
        _, horario, _, maestro, sin_mapa, nuevos = mm.procesar_dia(f_imar, f_prid, f_ofei, None, maestro)
        horario["fecha"] = target_date_str
        mmdd = target_date_str[5:7] + target_date_str[8:10]
        horario.to_csv(os.path.join(DATA_DIR, f"Marginal{mmdd}.csv"), index=False, encoding="utf-8")
        maestro.to_csv(MAESTRO_PATH, index=False, encoding="utf-8-sig")
        if nuevos:
            print(f"[nuevo] recursos que no estaban en el maestro: {', '.join(nuevos)}")
        if sin_mapa:
            print(f"[i] unidades OFEI sin recurso asociado: {', '.join(sin_mapa)}")
        print(f"Planta marginal: {horario['planta_marginal'].notna().sum()}/24 horas")
        return horario
    except Exception as e:
        print(f"No se pudo calcular la planta marginal (se envía el reporte sin ella): {e}")
        return None


def url_imagen():
    import time
    return f"https://raw.githubusercontent.com/enerconsult/Despacho-XM-Auto/main/Dashboard_Predespacho.png?v={int(time.time())}"


def send_whatsapp_report(conn, target_date_str, horario=None):
    cursor = conn.cursor()
    cursor.execute('''
        SELECT Hora, Valor FROM iMAR_Data 
        WHERE Fecha = ? AND Variable = 'Costo Marginal'
        ORDER BY Hora
    ''', (target_date_str,))
    
    records = cursor.fetchall()
    if not records:
        print("No Costo Marginal data found to send.")
        return

    converted_records = [(hora, float(valor) / 1000.0) for hora, valor in records]
    avg_val = sum(v for h, v in converted_records) / len(converted_records) if converted_records else 0
    avg_str = f"{avg_val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

    # Imagen: gráfico con la planta marginal si se pudo calcular; si no, el gráfico simple anterior
    plantas = {}
    img_url = ""
    if horario is not None:
        try:
            from imagen_marginal import generar_imagen
            generar_imagen(horario, target_date_str, os.path.join(BASE_DIR, "Dashboard_Predespacho.png"),
                           escasez_sup=obtener_escasez_sup())
            img_url = url_imagen()
            plantas = dict(zip(horario["hora"].astype(int), horario["planta_marginal"].fillna("")))
        except Exception as e:
            print(f"Error generando la imagen con planta marginal: {e}")
    if not img_url:
        img_url = generar_dashboard(converted_records, target_date_str, avg_str)

    if SIN_ENVIO:
        print("[sin envío] Imagen generada en Dashboard_Predespacho.png; no se hace git push.")
    else:
        # Ahora sí, subir a GitHub porque la nueva imagen ya se generó
        try:
            print("Commiting and pushing changes to GitHub to host the new image...")
            os.system('git config --local user.email "action@github.com"')
            os.system('git config --local user.name "GitHub Action"')
            os.system('git add -A')
            os.system('git commit -m "✅ Actualizacion + Dashboard visual"')
            # Traer lo que se haya subido mientras corría (otra ejecución o un cambio de código) antes de
            # subir; en un conflicto (p. ej. XM_Data.db) prevalece lo de esta ejecución, que es lo más nuevo.
            os.system('git pull --rebase -X theirs')
            if os.system('git push') != 0:
                print("ADVERTENCIA: no se pudo subir la imagen; el WhatsApp puede llevar la imagen anterior.")
            import time
            time.sleep(5)  # Dar margen a que los CDNs de GitHub indexen el nuevo archivo
        except Exception as e:
            print("Git push error:", e)

    msg = f"🟢 *Enerconsult - Predespacho XM*\n"
    msg += f"📅 {target_date_str} - Promedio: $ {avg_str}/kWh\n\n"

    for hora, valor in converted_records:
        start_hour = str(hora - 1).zfill(2)
        end_hour = str(hora).zfill(2)
        val_str = f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        planta = plantas.get(int(hora))
        msg += f"🕒 {start_hour}-{end_hour}h: $ {val_str}" + (f" · {planta}" if planta else "") + "\n"

    if SIN_ENVIO:
        print("[sin envío] Mensaje que se enviaría:\n" + msg)
        return

    if not WEBHOOK_URL:
        sys.exit("ERROR: falta el secreto MAKE_WEBHOOK_URL; no se envió el WhatsApp.")
    webhook_url = WEBHOOK_URL

    payload = {
        "texto": msg,
        "image_url": img_url
    }
        
    data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(webhook_url, data=data, headers={'Content-Type': 'application/json'})
    
    try:
        with urllib.request.urlopen(req) as response:
            print("WhatsApp Webhook sent successfully. Make.com response:", response.read().decode('utf-8'))
    except Exception as e:
        # Marcar la corrida en rojo en GitHub para que el fallo no pase inadvertido
        sys.exit(f"Error sending webhook: {e}")

def run_daily_job():
    conn = init_db()
    
    today = datetime.date.today()
    tomorrow = today + datetime.timedelta(days=1)

    dt = datetime.date.fromisoformat(FECHA_ARG) if FECHA_ARG else tomorrow
    year_month = dt.strftime("%Y-%m")
    mmdd = dt.strftime("%m%d")

    target_date_str = dt.strftime("%Y-%m-%d")

    prid_name = f"PrId{mmdd}_NAL.txt"
    imar_name = f"iMAR{mmdd}.txt"
    ofei_name = f"OFEI{mmdd}.txt"

    # Idempotencia: el reporte puede dispararse desde la VPS (apenas XM publica) y también por el
    # cron de GitHub (respaldo). Si el iMAR de ese día ya está en el repo, el reporte ya se envió.
    if not FECHA_ARG and not SIN_ENVIO and os.path.exists(os.path.join(DATA_DIR, imar_name)):
        print(f"El reporte de {target_date_str} ya se envió ({imar_name} está en el repositorio). Nada que hacer.")
        conn.close()
        return

    print(f"Trying to download data for schedule {target_date_str}...")

    # Los tres archivos del predespacho se descargan en la misma ejecución
    prid_txt = download_file(year_month, prid_name)
    imar_txt = download_file(year_month, imar_name)
    ofei_txt = download_file(year_month, ofei_name, OFEI_URL)

    # Sin OFEI no se puede calcular la planta marginal: se trata como "aún no publicado"
    # para no enviar un reporte incompleto (la VPS lo envía apenas XM publique los 3).
    if prid_txt and imar_txt and ofei_txt:
        print(f"Successfully downloaded iMAR, PrId and OFEI for {target_date_str}!")
        process_and_save(conn, 'PrId', prid_txt, target_date_str)
        process_and_save(conn, 'iMAR', imar_txt, target_date_str)
        purge_old_data(conn)
        os.makedirs(DATA_DIR, exist_ok=True)
        purge_old_files()

        with open(os.path.join(DATA_DIR, prid_name), 'w', encoding='utf-8') as f1:
            f1.write(prid_txt)
        with open(os.path.join(DATA_DIR, imar_name), 'w', encoding='utf-8') as f2:
            f2.write(imar_txt)
        if ofei_txt:
            with open(os.path.join(DATA_DIR, ofei_name), 'w', encoding='utf-8') as f3:
                f3.write(ofei_txt)

        print("Data saved to SQLite successfully.")

        from pathlib import Path
        horario = (calcular_marginal(target_date_str, Path(DATA_DIR) / imar_name, Path(DATA_DIR) / prid_name,
                                     Path(DATA_DIR) / ofei_name) if ofei_txt else None)

        print("Sending WhatsApp report to Make.com...")
        send_whatsapp_report(conn, target_date_str, horario)
    elif SIN_ENVIO:
        print(f"[sin envío] Archivos no disponibles para {target_date_str}.")
    else:
        print(f"Files not available for {target_date_str}. Sending error hook...")
        import json
        msg = f"⚠️ *Alerta Enerconsult*\nEl portal XM aún no ha publicado los archivos completos de Predespacho Ideal para mañana ({target_date_str}) o sus servidores están temporalmente caídos."
        if not WEBHOOK_URL:
            sys.exit("ERROR: falta el secreto MAKE_WEBHOOK_URL; no se envió la alerta.")
        webhook_url = WEBHOOK_URL

        # Enviamos un icono de alerta público de Wikipedia para engañar a GreenAPI
        # ya que exige estrictamente la existencia de urlFile cuando usamos el módulo "Send File by URL".
        payload = {
            "texto": msg,
            "image_url": "https://upload.wikimedia.org/wikipedia/commons/thumb/1/17/Warning.svg/512px-Warning.svg.png"
        }
            
        data = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(webhook_url, data=data, headers={'Content-Type': 'application/json'})
        try:
            urllib.request.urlopen(req)
            print("Error notification sent.")
        except Exception as e:
            print(f"Error sending error webhook: {e}")

    # Verification query
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM PrId_Data")
    prid_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM iMAR_Data")
    imar_count = cursor.fetchone()[0]
    print(f"\nFinal Database Stats -> PrId_Data records: {prid_count} | iMAR_Data records: {imar_count}")
    
    conn.close()

if __name__ == '__main__':
    run_daily_job()
