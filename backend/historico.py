"""Histórico de ventas guardado en este PC (SQLite), para no subir la base cada vez.

Dos fuentes que se suman (las ventas de Forms son adicionales a las de la plataforma):
- PLATAFORMA: VENTA TEÓRICA (hoja de pedidos). Cada carga agrega líneas; una línea repetida no se cuenta dos veces.
- FORMS: base cruda del link de activaciones. Cada carga reemplaza la anterior (la base trae todo el histórico).
  Las cantidades se leen del texto (forms.py); las celdas dudosas se corrigen a mano y la corrección se conserva.
La carpeta se puede cambiar con la variable de entorno NEXGARD_DATOS (p. ej. una carpeta de OneDrive).
"""
import hashlib
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import pandas as pd

from forms import celdas, leer_celda, sku_canon
from lectura import ErrorArchivo, fecha, limpio, num, r

RAIZ = Path(__file__).resolve().parent.parent
CARPETA = Path(os.environ.get("NEXGARD_DATOS") or RAIZ / "datos")
BD = CARPETA / "historico.sqlite"
FUENTES = {"plataforma": ("PLATAFORMA",), "forms": ("FORMS",), "ambas": ("PLATAFORMA", "FORMS")}

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS plataforma(clave TEXT PRIMARY KEY, fecha TEXT, asesor TEXT, id_asesor TEXT, regional TEXT,
  ciudad TEXT, pdv TEXT, id_pdv REAL, pedido TEXT, sku TEXT, unidades REAL, valor REAL, archivo TEXT, cargado TEXT);
CREATE TABLE IF NOT EXISTS forms(id_resp INTEGER, sku TEXT, fecha TEXT, cedula TEXT, regional TEXT, pdv TEXT, texto TEXT,
  PRIMARY KEY(id_resp, sku));
CREATE TABLE IF NOT EXISTS forms_corr(id_resp INTEGER, sku TEXT, unidades REAL, precio REAL, PRIMARY KEY(id_resp, sku));
CREATE TABLE IF NOT EXISTS cedulas(cedula TEXT PRIMARY KEY, nombre TEXT, id_asesor TEXT);
CREATE TABLE IF NOT EXISTS cargas(cuando TEXT, fuente TEXT, archivo TEXT, filas INTEGER, nuevas INTEGER);
"""


def _con():
    CARPETA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(BD)
    c.executescript(_ESQUEMA)
    return c


def _ced(v) -> str:
    return re.sub(r"\.0$", "", limpio(v))


# ---------- Lectura de VENTA TEÓRICA (también la usan Gerencial y Comisiones) ----------
def hoja_pedidos(hojas: dict, archivo: str) -> pd.DataFrame:
    """La hoja de pedidos de un archivo de VENTA TEÓRICA. Se ignoran 'VENTAS FIN DE SEMANA' (repite pedidos),
    'HISTORICO' (es de otro año) y las hojas de tablas dinámicas."""
    req = {"CANTIDAD", "PRECIO_TOTAL", "DESCRIPCION_PRODUCTO", "FECHA_CAPTURA"}
    cand = {k: v for k, v in hojas.items() if req <= set(v.columns)
            and not re.search(r"FIN\s*DE\s*SEMANA|HISTORICO", k.upper())}
    if not cand:
        raise ErrorArchivo(f"'{archivo}' no tiene una hoja de pedidos de VENTA TEÓRICA "
                           "(CANTIDAD, PRECIO_TOTAL, DESCRIPCION_PRODUCTO, FECHA_CAPTURA).")
    return max(cand.values(), key=len)


def mapa_cedulas(hojas: dict) -> list:
    """[(cédula, nombre, ID de usuario)] de la hoja FORM del libro de VENTA TEÓRICA, si la trae."""
    fm = next((v for v in hojas.values() if {"CEDULA", "NOMBRE_COMPLETO"} <= set(v.columns)), None)
    if fm is None:
        return []
    m = fm.dropna(subset=["CEDULA"])
    return [(_ced(x["CEDULA"]), limpio(x["NOMBRE_COMPLETO"]), _ced(x.get("ID_ASESOR", ""))) for _, x in m.iterrows()]


def asignar_cedula(cedula: str, asesor: str) -> None:
    """Asigna a mano una cédula de Forms a un asesor (queda guardado; lo usan Comisiones y Ventas)."""
    cedula, asesor = _ced(cedula), limpio(asesor)
    if not cedula or not asesor:
        raise ErrorArchivo("Falta la cédula o el asesor.")
    with _con() as c:
        c.execute("INSERT OR REPLACE INTO cedulas VALUES(?,?,?)", (cedula, asesor, ""))


def guardado_forms() -> tuple[dict, dict]:
    """Correcciones de celdas de Forms y cédulas conocidas que ya están en el histórico (si existe)."""
    if not BD.exists():
        return {}, {}
    with _con() as c:
        corr = {(int(a), b): (q, p) for a, b, q, p in c.execute("SELECT id_resp, sku, unidades, precio FROM forms_corr")}
        ced = {a: (b, i) for a, b, i in c.execute("SELECT cedula, nombre, id_asesor FROM cedulas")}
    return corr, ced


# ---------- Carga ----------
def _tabla_plataforma(df: pd.DataFrame) -> pd.DataFrame:
    """Hoja de pedidos de Sugeridos (VENTA TEÓRICA) en el formato de la tabla `plataforma`."""
    return pd.DataFrame({
        "fecha": fecha(df["FECHA_CAPTURA"]).dt.strftime("%Y-%m-%d"),
        "asesor": df["ASESOR"].map(limpio) if "ASESOR" in df else "",
        "id_asesor": df["ID_ASESOR"].map(_ced) if "ID_ASESOR" in df else "",
        "regional": df["REGIONAL"].map(lambda v: limpio(v).upper()) if "REGIONAL" in df else "",
        "ciudad": df["CIUDAD"].map(limpio) if "CIUDAD" in df else "",
        "pdv": df["SUCURSAL"].map(limpio) if "SUCURSAL" in df else "",
        "id_pdv": num(df["ID_SUCURSAL"]) if "ID_SUCURSAL" in df else None,
        "pedido": df["ID_PEDIDO"].map(_ced) if "ID_PEDIDO" in df else df.index.astype(str),
        "sku": df["DESCRIPCION_PRODUCTO"].map(lambda v: sku_canon(v) or limpio(v)),
        "unidades": num(df["CANTIDAD"]).fillna(0), "valor": num(df["PRECIO_TOTAL"]).fillna(0),
    }).dropna(subset=["fecha"])


def cargar_plataforma(hojas: dict, archivo: str) -> dict:
    """hojas: {nombre: DataFrame} de un archivo de VENTA TEÓRICA: guarda la hoja de pedidos y, si existe, la hoja FORM
    para nombrar las cédulas."""
    df = hoja_pedidos(hojas, archivo)
    if "ID_PEDIDO" not in df:
        raise ErrorArchivo(f"'{archivo}' no trae ID_PEDIDO: no se puede guardar sin duplicar ventas.")
    t = _tabla_plataforma(df)
    # Clave de la línea: pedido + producto + cantidad + valor (la misma línea en dos archivos no se duplica).
    prod = df.loc[t.index, "ID_PRODUCTO"].map(_ced) if "ID_PRODUCTO" in df else t.sku
    t["clave"] = [hashlib.md5(f"{a}|{b}|{c}|{d}".encode()).hexdigest() for a, b, c, d in
                  zip(t.pedido, prod, t.unidades, t.valor)]
    t = t.drop_duplicates("clave").assign(archivo=archivo, cargado=datetime.now().isoformat(timespec="seconds"))
    with _con() as c:
        antes = c.execute("SELECT COUNT(*) FROM plataforma").fetchone()[0]
        c.executemany(f"INSERT OR IGNORE INTO plataforma({','.join(t.columns)}) VALUES({','.join('?' * len(t.columns))})",
                      t.astype(object).where(t.notna(), None).values.tolist())
        nuevas = c.execute("SELECT COUNT(*) FROM plataforma").fetchone()[0] - antes
        # Cédula -> nombre e ID de usuario (hoja FORM del mismo libro), para nombrar a quien reporta en Forms.
        c.executemany("INSERT OR REPLACE INTO cedulas VALUES(?,?,?)", mapa_cedulas(hojas))
        c.execute("INSERT INTO cargas VALUES(?,?,?,?,?)", (datetime.now().isoformat(timespec="seconds"), "PLATAFORMA",
                                                           archivo, len(t), nuevas))
    return {"archivo": archivo, "filas": len(t), "nuevas": nuevas, "repetidas": len(t) - nuevas}


def cargar_forms(df: pd.DataFrame, archivo: str) -> dict:
    """Reemplaza la base de Forms por la nueva (la base cruda trae todas las respuestas)."""
    t = celdas(df)
    t["fecha"] = t.fecha.dt.strftime("%Y-%m-%d")
    with _con() as c:
        c.execute("DELETE FROM forms")
        c.executemany("INSERT OR REPLACE INTO forms VALUES(?,?,?,?,?,?,?)",
                      t[["id_resp", "sku", "fecha", "cedula", "regional", "pdv", "texto"]].values.tolist())
        c.execute("INSERT INTO cargas VALUES(?,?,?,?,?)", (datetime.now().isoformat(timespec="seconds"), "FORMS",
                                                           archivo, int(t.id_resp.nunique()), int(t.id_resp.nunique())))
    return {"archivo": archivo, "respuestas": int(t.id_resp.nunique())}


def borrar(fuente: str, mes: str | None = None):
    with _con() as c:
        if fuente == "PLATAFORMA":
            c.execute("DELETE FROM plataforma" + (" WHERE substr(fecha,1,7)=?" if mes else ""), (mes,) if mes else ())
        elif fuente == "FORMS":
            c.execute("DELETE FROM forms")


def corregir(id_resp: int, sku: str, unidades, precio):
    with _con() as c:
        if unidades in (None, ""):
            c.execute("DELETE FROM forms_corr WHERE id_resp=? AND sku=?", (id_resp, sku))
        else:
            c.execute("INSERT OR REPLACE INTO forms_corr VALUES(?,?,?,?)",
                      (id_resp, sku, float(unidades), float(precio) if precio not in (None, "") else None))


# ---------- Lectura ----------
def _plataforma(c) -> pd.DataFrame:
    return pd.read_sql("SELECT * FROM plataforma", c)


def _precio_ref(p: pd.DataFrame) -> tuple[dict, dict]:
    """Precio unitario mediano de cada SKU en la plataforma, por mes y en todo el histórico."""
    p = p[(p.unidades > 0) & (p.valor > 0)].assign(pu=lambda d: d.valor / d.unidades, mes=lambda d: d.fecha.str[:7])
    return p.groupby(["sku", "mes"]).pu.median().to_dict(), p.groupby("sku").pu.median().to_dict()


def _forms(c, plat: pd.DataFrame) -> pd.DataFrame:
    f = pd.read_sql("SELECT * FROM forms", c)
    if f.empty:
        return f
    corr = pd.read_sql("SELECT * FROM forms_corr", c).set_index(["id_resp", "sku"])
    ced = pd.read_sql("SELECT * FROM cedulas", c).set_index("cedula")
    return _filas_forms(f, corr, ced, plat)


def _filas_forms(f: pd.DataFrame, corr: pd.DataFrame, ced: pd.DataFrame, plat: pd.DataFrame) -> pd.DataFrame:
    """Celdas de Forms -> líneas con unidades y precio (corrección manual, texto leído o precio de referencia)."""
    por_mes, global_ = _precio_ref(plat)
    filas = []
    for x in f.itertuples(index=False):
        k = (x.id_resp, x.sku)
        if k in corr.index:
            q, p0 = corr.loc[k, "unidades"], corr.loc[k, "precio"]
            L = {"q": q, "p": None if pd.isna(p0) else p0, "estado": "corregida", "motivo": ""}
        else:
            L = leer_celda(x.texto)
        if L["estado"] == "cero" or (L["q"] == 0 and L["estado"] != "duda"):
            continue
        p, est = L["p"], L["estado"]
        if p is None and est != "duda":
            p = por_mes.get((x.sku, x.fecha[:7]), global_.get(x.sku))
            est = "precio_ref" if p is not None else "sin_precio"
        nom = ced.loc[x.cedula] if x.cedula in ced.index else None
        filas.append({"id_resp": x.id_resp, "sku": x.sku, "fecha": x.fecha, "cedula": x.cedula,
                      "asesor": nom["nombre"] if nom is not None else (f"CC {x.cedula}" if x.cedula.isdigit() else x.cedula),
                      "id_asesor": (nom["id_asesor"] or f"CC{x.cedula}") if nom is not None else f"CC{x.cedula}",
                      "regional": x.regional, "pdv": x.pdv, "texto": x.texto, "unidades": L["q"],
                      "precio": p, "estado": est, "motivo": L["motivo"]})
    return pd.DataFrame(filas)


def ventas_df(fuente: str = "ambas", mes: str | None = None) -> pd.DataFrame:
    """Ventas del histórico en el formato de VENTA TEÓRICA (lo que usa el informe gerencial), con columna FUENTE.
    Las celdas de Forms en duda no se cuentan hasta que se corrijan."""
    if fuente not in FUENTES:
        raise ErrorArchivo("Fuente de ventas no válida.")
    with _con() as c:
        plat = _plataforma(c)
        fo = _forms(c, plat) if "FORMS" in FUENTES[fuente] else pd.DataFrame()
    v = _formato_ventas(plat if "PLATAFORMA" in FUENTES[fuente] else plat.iloc[0:0], fo)
    if v is None:
        raise ErrorArchivo("El histórico no tiene ventas de esa fuente. Cárgalas en Ventas e histórico.")
    if mes:
        v = v[v.FECHA_CAPTURA.str[:7] == mes]
        if v.empty:
            raise ErrorArchivo(f"No hay ventas guardadas de {mes} en esa fuente.")
    return v


def _formato_ventas(plat: pd.DataFrame, fo: pd.DataFrame):
    """Plataforma + Forms en el formato de VENTA TEÓRICA, con columna FUENTE (None si no hay ventas)."""
    partes = []
    if len(plat):
        partes.append(pd.DataFrame({
            "FECHA_CAPTURA": plat.fecha, "ASESOR": plat.asesor, "ID_ASESOR": plat.id_asesor, "REGIONAL": plat.regional,
            "CIUDAD": plat.ciudad, "SUCURSAL": plat.pdv, "ID_SUCURSAL": plat.id_pdv, "ID_PEDIDO": "P" + plat.pedido,
            "DESCRIPCION_PRODUCTO": plat.sku, "CANTIDAD": plat.unidades, "PRECIO_TOTAL": plat.valor,
            "FUENTE": "Plataforma", "PRECIO_ESTIMADO": False}))
    if len(fo):
        fo = fo[fo.estado != "duda"]
        partes.append(pd.DataFrame({
            "FECHA_CAPTURA": fo.fecha, "ASESOR": fo.asesor, "ID_ASESOR": fo.id_asesor, "REGIONAL": fo.regional,
            "CIUDAD": "", "SUCURSAL": fo.pdv, "ID_SUCURSAL": None, "ID_PEDIDO": "F" + fo.id_resp.astype(str),
            "DESCRIPCION_PRODUCTO": fo.sku, "CANTIDAD": fo.unidades, "PRECIO_TOTAL": fo.unidades * fo.precio.astype(float),
            "FUENTE": "Forms", "PRECIO_ESTIMADO": fo.estado.eq("precio_ref")}))
    return pd.concat(partes, ignore_index=True) if partes else None


def ventas_subidas(sugeridos: pd.DataFrame | None, forms: pd.DataFrame | None, ced_libro: list) -> pd.DataFrame:
    """Gerencial con los archivos del mes: Sugeridos (plataforma) + base cruda de Microsoft Forms.
    Forms trae todo el histórico: se toma el periodo de Sugeridos (desde el día 1 de su primer mes hasta su última
    fecha). Se usan las correcciones y cédulas guardadas en el histórico; el precio de referencia sale de Sugeridos
    y, si falta, del histórico."""
    plat = _tabla_plataforma(sugeridos) if sugeridos is not None else pd.DataFrame(columns=["fecha", "sku", "unidades", "valor"])
    fo = pd.DataFrame()
    if forms is not None:
        f = celdas(forms)
        f["fecha"] = f.fecha.dt.strftime("%Y-%m-%d")
        if len(plat):
            desde, hasta = plat.fecha.min()[:8] + "01", plat.fecha.max()
            f = f[(f.fecha >= desde) & (f.fecha <= hasta)]
        ref = plat
        corr = pd.DataFrame(columns=["id_resp", "sku", "unidades", "precio"]).set_index(["id_resp", "sku"])
        ced = pd.DataFrame(columns=["cedula", "nombre", "id_asesor"]).set_index("cedula")
        if BD.exists():
            with _con() as c:
                corr = pd.read_sql("SELECT * FROM forms_corr", c).set_index(["id_resp", "sku"])
                ced = pd.read_sql("SELECT * FROM cedulas", c).set_index("cedula")
                ref = pd.concat([plat, _plataforma(c)], ignore_index=True)
        if ced_libro:
            libro = pd.DataFrame(ced_libro, columns=["cedula", "nombre", "id_asesor"]).set_index("cedula")
            ced = pd.concat([ced[~ced.index.isin(libro.index)], libro])
        fo = _filas_forms(f, corr, ced, ref) if len(f) else pd.DataFrame()
    v = _formato_ventas(plat, fo)
    if v is None:
        raise ErrorArchivo("No hay ventas en el periodo: revisa los archivos de Sugeridos y Microsoft Forms.")
    return v


def resumen() -> dict:
    with _con() as c:
        plat = _plataforma(c)
        fo = _forms(c, plat)
        cargas = pd.read_sql("SELECT * FROM cargas ORDER BY cuando DESC LIMIT 10", c)
    meses = {}
    for nom, d, val in (("Plataforma", plat, "valor"), ("Forms", fo, None)):
        if d is None or d.empty:
            continue
        d = d.assign(mes=d.fecha.str[:7])
        if val is None:
            ok = d[d.estado != "duda"]
            g = ok.assign(v=ok.unidades * ok.precio.astype(float)).groupby("mes").agg(
                lineas=("sku", "size"), unidades=("unidades", "sum"), valor=("v", "sum"))
            g["dudas"] = d[d.estado == "duda"].groupby("mes").size()
            g["estimadas"] = d[d.estado == "precio_ref"].groupby("mes").size()
        else:
            g = d.groupby("mes").agg(lineas=("sku", "size"), unidades=("unidades", "sum"), valor=("valor", "sum"))
        g = g.fillna(0)
        for m, x in g.iterrows():
            meses.setdefault(m, {})[nom] = {"lineas": int(x.lineas), "unidades": r(x.unidades, 0), "valor": r(x.valor, 0),
                                            "dudas": int(x.get("dudas", 0)), "estimadas": int(x.get("estimadas", 0))}
    duda = fo[fo.estado == "duda"] if len(fo) else fo
    return {"meses": [{"mes": m, **meses[m]} for m in sorted(meses)],
            "revision": [] if duda is None or duda.empty else duda.sort_values(["fecha", "id_resp"])[
                ["id_resp", "fecha", "asesor", "pdv", "sku", "texto", "motivo", "unidades", "precio"]].astype(object)
            .where(lambda d: d.notna(), None).values.tolist(),
            "registro": cargas.values.tolist(), "carpeta": str(CARPETA)}


def serie_diaria(fuente: str = "ambas") -> pd.Series:
    """Venta diaria en millones. Con dos fuentes se usa solo el periodo en que ambas tienen datos."""
    v = ventas_df(fuente)
    # Misma regla de atípicos del informe gerencial: línea con >= 100 unidades y >= 20 veces la mediana del SKU.
    q = v.CANTIDAD.astype(float)
    v = v[~((q >= 100) & (q >= 20 * q.groupby(v.DESCRIPCION_PRODUCTO).transform("median")))]
    v = v.assign(f=pd.to_datetime(v.FECHA_CAPTURA), m=v.PRECIO_TOTAL.astype(float) / 1e6)
    ini, fin = v.f.min(), v.f.max()
    if fuente == "ambas":
        rangos = v.groupby("FUENTE").f.agg(["min", "max"])
        if len(rangos) == 2:
            ini, fin = rangos["min"].max(), rangos["max"].min()
    s = v[(v.f >= ini) & (v.f <= fin)].groupby("f").m.sum()
    return s.reindex(pd.date_range(ini, fin, freq="D"), fill_value=0.0)
