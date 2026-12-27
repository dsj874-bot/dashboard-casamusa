"""
Consolida el archivo mensual de ventas (data/comercial/AAMM_Vtas.xlsx)
sin necesidad de que la app Flask este corriendo.

Pensado para ejecutarse como Tarea Programada de Windows (no requiere
que iniciar.bat este abierto), todos los dias a las 19:00.

Si hay archivo nuevo, lo consolida (igual que el boton "Actualizar
datos") y despues respalda data/ en OneDrive. La fecha de corte NO se
toca aca desde 27-12-2026: la mueve el cron de Vercel a la 1:00 de Chile
(/api/cron/confirmar_fecha), siempre al dia anterior.
"""
import os
import sys
import shutil
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import data_loader
import data_loader_pg

LOG_PATH    = os.path.join(BASE_DIR, "actualizar_diario.log")
BACKUP_DIR  = r"C:\Users\Marcelo\OneDrive\CasaMusa_Dashboard_Backup"
EXCLUIR_EXT = (".log", ".procesando", ".done")


def _respaldar_datos():
    """Copia TODA la carpeta data/ (una subcarpeta por area: comercial,
    inventario, adquisiciones, finanzas, ...) a OneDrive, preservando
    la misma estructura -- para no perder nada de ninguna area si el
    PC falla, se pierde o lo roban. Corre todos los dias junto con la
    consolidacion, sin importar si esta encontro archivo o no.

    Solo copia lo nuevo o modificado (mismo tamano y fecha = ya respaldado),
    para no volver a subir a OneDrive archivos que no cambiaron."""
    origen = os.path.join(BASE_DIR, "data")
    try:
        copiados = revisados = 0
        for carpeta, _, archivos in os.walk(origen):
            destino_carpeta = os.path.join(BACKUP_DIR, os.path.relpath(carpeta, origen))
            os.makedirs(destino_carpeta, exist_ok=True)
            for nombre in archivos:
                if nombre.endswith(EXCLUIR_EXT):
                    continue
                src = os.path.join(carpeta, nombre)
                dst = os.path.join(destino_carpeta, nombre)
                revisados += 1
                try:
                    s, d = os.stat(src), os.stat(dst)
                    if s.st_size == d.st_size and int(s.st_mtime) <= int(d.st_mtime):
                        continue
                except FileNotFoundError:
                    pass
                shutil.copy2(src, dst)
                copiados += 1
        return {"ok": True, "msg": f"Respaldo OK: {copiados} archivos nuevos o modificados copiados a OneDrive ({revisados} revisados)."}
    except Exception as e:
        return {"ok": False, "msg": f"Respaldo fallo: {e}"}


def main():
    resultado = data_loader.actualizar_desde_archivo_mensual(on_nuevo=data_loader_pg.sincronizar_ventas_pg)
    lineas = [f"{datetime.now():%Y-%m-%d %H:%M:%S} - {resultado.get('msg')}"]
    if resultado.get("pg_sync_error"):
        lineas.append(f"{datetime.now():%Y-%m-%d %H:%M:%S} - Aviso: sync Postgres (ventas) fallo: {resultado['pg_sync_error']}")

    # La fecha de corte ("Datos al") YA NO se confirma aca (27-12-2026):
    # la mueve solo el cron de Vercel /api/cron/confirmar_fecha a la 1:00
    # de Chile, siempre al dia anterior. Esta tarea queda para cargar el
    # archivo del mes si hay uno nuevo y para el respaldo a OneDrive.

    respaldo = _respaldar_datos()
    lineas.append(f"{datetime.now():%Y-%m-%d %H:%M:%S} - {respaldo.get('msg')}")

    texto = "\n".join(lineas) + "\n"
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(texto)
    print(texto.strip())


if __name__ == "__main__":
    main()
