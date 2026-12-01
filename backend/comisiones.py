"""Comisiones por asesor (mercaimpulsador). El backend entrega los indicadores; el pago se calcula en la página
porque depende de la meta, los montos y la calificación de activaciones que se escriben ahí.

  Sell Out   = unidades vendidas (VENTA TEÓRICA + Forms de activaciones del mismo periodo) ÷ meta mensual de unidades
  Cobertura  = visitas efectivas (EFECTIVIDAD_VISITAS) ÷ visitas programadas (suma de FRECUENCIA MES en PDVS)
  Activaciones = calificación manual
  SGI        = calificación manual (0–100 %), como Activaciones
  Pago de cada componente = monto × min(cumplimiento, 100 %)
"""
import pandas as pd

from asesores import agrupar, nombres, mismo
from forms import celdas, leer_celda
from gerencial import ventas as _ventas_base
from lectura import exigir, fecha, limpio, norm_txt, num, r
from encuestas import _maestro_pdv


def _forms_por_asesor(forms: pd.DataFrame, desde, hasta, id_nombre: dict, oficiales, cedulas: dict, corr: dict,
                      asesores_regional: dict | None = None) -> dict:
    """Unidades de Forms por asesor oficial en [desde, hasta]. Quién reporta se identifica por cédula -> ID de usuario
    (hoja FORM de VENTA TEÓRICA o histórico) -> asesor de la plataforma; si no hay ID, por similitud del nombre con la
    hoja PDVS. Las celdas en duda no se cuentan (salvo que ya estén corregidas en el histórico)."""
    c = celdas(forms)
    # Cédulas que reportan seguido en toda la base: sirven para detectar las mal escritas
    frecuentes = c.groupby("cedula").id_resp.nunique()
    frecuentes = set(frecuentes[frecuentes >= 3].index)
    reg_todas = c.groupby("cedula").regional.agg(lambda s: s.mode().iloc[0] if len(s.mode()) else "")
    if desde is not None:
        c = c[(c.fecha >= desde) & (c.fecha <= hasta)]
    filas, revision = [], 0
    for x in c.itertuples(index=False):
        if (x.id_resp, x.sku) in corr:
            q = corr[(x.id_resp, x.sku)][0]
        else:
            L = leer_celda(x.texto)
            if L["estado"] == "duda":
                revision += 1
                continue
            q = L["q"] or 0
        if q:
            filas.append((x.id_resp, x.cedula, q))
    f = pd.DataFrame(filas, columns=["id_resp", "cedula", "q"])
    of = set(oficiales)

    def directo(ced):
        """Cédula registrada (hoja FORM del libro de Sugeridos o asignada a mano en la página)."""
        nom, ida = cedulas.get(ced, ("", ""))
        if ida and ida in id_nombre:
            return id_nombre[ida]
        if nom:
            m = agrupar({**{o: 1 for o in oficiales}, nom: 1}, oficiales).get(nom)
            return m if m in of else nom  # todos cobran: si no está en la hoja PDVS, sale con su nombre
        return None

    asig = {ced: directo(ced) for ced in f.cedula.unique()}
    # Cédulas de referencia para reconocer las mal escritas: registradas y las que reportan seguido
    conocidas = {k: a for k in cedulas if (a := directo(k))}
    conocidas.update({k: directo(k) for k in frecuentes if k not in conocidas})
    # Asesores por regional: hoja PDVS + personas registradas que reportaron desde esa regional en el periodo
    por_reg = {k: set(v) for k, v in (asesores_regional or {}).items()}
    activos = set(f.cedula)
    for k, a in conocidas.items():
        if a and k in activos and k in reg_todas.index:
            por_reg.setdefault(_region(reg_todas[k]), set()).add(a)
    alertas = []
    for ced in [k for k, a in asig.items() if a is None]:
        g = f[f.cedula == ced]
        rg = limpio(reg_todas.get(ced, ""))
        cerca = None if ced in frecuentes else _parecida(ced, conocidas, cedulas)
        unico = por_reg.get(_region(rg), set())
        if cerca:
            tipo, asig[ced] = "posible_error", cerca[1]
        elif len(unico) == 1:
            tipo, asig[ced] = "por_regional", next(iter(unico))
        else:
            tipo = "no_registrada"
        alertas.append({"cedula": ced, "unidades": r(g.q.sum(), 0), "reportes": int(g.id_resp.nunique()),
                        "regional": rg, "tipo": tipo, "parecida": cerca[0] if cerca else None,
                        "sugerido": asig[ced], "sumada_a": asig[ced]})
    orden = {"posible_error": 0, "no_registrada": 1, "por_regional": 2}
    alertas.sort(key=lambda x: (orden[x["tipo"]], -x["unidades"]))
    f["asesor"] = f.cedula.map(asig) if len(f) else []
    sin = f[f.asesor.isna()]
    sin_nom = sin.assign(n=sin.cedula.map(lambda c: f"CC {c}")).groupby("n").q.sum()
    return {"unidades": f.dropna(subset=["asesor"]).groupby("asesor").q.sum(),
            "resumen": {"desde": desde.strftime("%d/%m/%Y") if desde is not None else None,
                        "hasta": hasta.strftime("%d/%m/%Y") if hasta is not None else None,
                        "respuestas": int(f.id_resp.nunique()), "unidades": r(f.q.sum(), 0),
                        "asignadas": r(f.dropna(subset=["asesor"]).q.sum(), 0), "en_revision": revision,
                        "sin_asesor": [[k, r(v, 0)] for k, v in sin_nom.sort_values(ascending=False).items()],
                        "cedulas_alerta": alertas}}


# Regional de Forms -> departamento de la hoja PDVS
_REG = {"NORTE BARRANQUILLA": "BARRANQUILLA", "ATLANTICO": "BARRANQUILLA", "BOLIVAR CARTAGENA": "BOLIVAR",
        "CENTRO": "CUNDINAMARCA", "BOGOTA": "CUNDINAMARCA", "OCCIDENTE": "VALLE DEL CAUCA", "VALLE": "VALLE DEL CAUCA",
        "MEDELLIN": "ANTIOQUIA"}


def _region(s) -> str:
    k = " ".join(norm_txt(s).split())
    return _REG.get(k, k)


def _asesores_por_regional(rutero: pd.DataFrame, maestro: pd.DataFrame) -> dict:
    """{departamento: {asesores}} según la hoja PDVS."""
    if "DEPARTAMENTO" not in rutero:
        return {}
    d = pd.DataFrame({"id": num(rutero["ID_PDV"]), "dep": rutero["DEPARTAMENTO"].map(_region)}).dropna(subset=["id"])
    d = maestro.merge(d.astype({"id": "int64"}).drop_duplicates("id"), on="id")
    return d.groupby("dep").asesor.agg(set).to_dict()


def _dist(a: str, b: str) -> int:
    """Distancia de edición (Damerau-Levenshtein simple): cambios, faltantes, sobrantes y dígitos volteados."""
    d = [[i + j if i * j == 0 else 0 for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def _parecida(ced: str, conocidas: dict, cedulas: dict):
    """(cédula conocida, asesor) si la cédula escrita parece un error de digitación de una conocida."""
    s = str(ced).strip()
    if not s.isdigit():  # escribieron el nombre en vez de la cédula
        for k, a in conocidas.items():
            nom = cedulas.get(k, ("", ""))[0]
            if s and (mismo(s, nom) or s.upper() in nom.upper().split()):
                return k, a
        return None
    mejor = None
    for k, a in conocidas.items():
        dd = _dist(s, k)
        if k == s:
            continue
        if (dd <= 2 and len(s) >= 7) or (len(s) >= 4 and k.startswith(s)):
            if mejor is None or dd < mejor[2]:
                mejor = (k, a, dd)
    return mejor[:2] if mejor else None


def analizar(ventas: pd.DataFrame, cobertura: pd.DataFrame, rutero: pd.DataFrame,
             forms: pd.DataFrame | None = None, cedulas: dict | None = None, corr: dict | None = None):
    maestro = _maestro_pdv(rutero)
    exigir(rutero, ["FRECUENCIA_MES"], "rutero (hoja PDVS)")
    exigir(ventas, ["CANTIDAD", "ID_ASESOR", "ID_SUCURSAL", "ASESOR"], "ventas")
    exigir(cobertura, ["EFECTIVIDAD", "ID_ASESOR", "ID_PV", "ASESOR"], "cobertura (efectividad de visitas)")

    # Programadas: FRECUENCIA MES de los puntos a cargo (misma fila del maestro)
    frec = rutero.assign(_id=num(rutero["ID_PDV"]), _f=num(rutero["FRECUENCIA_MES"]).fillna(0))
    frec = frec.dropna(subset=["_id"]).drop_duplicates("_id").set_index("_id")["_f"]
    prog = maestro.assign(f=maestro["id"].map(frec).fillna(0)).groupby("asesor")["f"].sum()

    # Sell Out: unidades por asesor, sin líneas atípicas (misma regla del informe gerencial)
    base = _ventas_base(ventas)
    v = ventas.loc[ventas.index.isin(base["_idx"])]
    v = v.assign(_a=nombres(maestro, v, "ID_ASESOR", "ID_SUCURSAL", "ASESOR"), _q=num(v["CANTIDAD"]).fillna(0))
    unidades = v.groupby("_a")["_q"].sum()
    u_plat = unidades.copy()
    fv0 = fecha(ventas["FECHA_CAPTURA"]) if "FECHA_CAPTURA" in ventas else pd.Series(dtype="datetime64[ns]")
    u_forms, forms_res = pd.Series(dtype=float), None
    if forms is not None:
        # Forms trae todo el histórico: se toma el mismo periodo de la venta teórica (desde el día 1 de su primer mes).
        desde = fv0.min().replace(day=1) if fv0.notna().any() else None
        hasta = fv0.max() if fv0.notna().any() else None
        id_nombre = (v.assign(_id=v["ID_ASESOR"].map(lambda s: str(s).strip().removesuffix(".0")))
                     .groupby("_id")["_a"].agg(lambda s: s.mode().iloc[0]).to_dict())
        F = _forms_por_asesor(forms, desde, hasta, id_nombre, list(maestro["asesor"].unique()), cedulas or {}, corr or {},
                              _asesores_por_regional(rutero, maestro))
        u_forms, forms_res = F["unidades"], F["resumen"]
        unidades = unidades.add(u_forms, fill_value=0)

    c = cobertura.assign(_a=nombres(maestro, cobertura, "ID_ASESOR", "ID_PV", "ASESOR"),
                         _ef=cobertura["EFECTIVIDAD"].map(norm_txt) == "EFECTIVA")
    efectivas = c.groupby("_a")["_ef"].sum()
    # Desglose del motivo (columna ESTADO) de las visitas efectivas y no efectivas, por asesor
    est = c["ESTADO"].map(limpio).replace("", "SIN ESTADO") if "ESTADO" in c else pd.Series("SIN ESTADO", index=c.index)
    desg = c.assign(_e=est).groupby(["_a", "_ef", "_e"]).size()
    motivos = {}
    for (a, ef, e), n in desg.items():
        motivos.setdefault(a, {"efectiva": [], "no_efectiva": []})["efectiva" if ef else "no_efectiva"].append([e, int(n)])
    for d in motivos.values():
        for k in d:
            d[k].sort(key=lambda x: -x[1])


    todos = sorted(set(prog.index) | set(unidades.index) | set(efectivas.index))
    filas = []
    for a in todos:
        p, e = prog.get(a, 0), efectivas.get(a, 0)
        filas.append({
            "asesor": a, "unidades": r(unidades.get(a, 0), 0),
            "unidades_plataforma": r(u_plat.get(a, 0), 0), "unidades_forms": r(u_forms.get(a, 0), 0),
            "efectivas": int(e), "programadas": r(p, 0), "pct_cobertura": r(e / p * 100) if p else None,
            "en_maestro": bool(a in prog.index),
            "motivos": motivos.get(a, {"efectiva": [], "no_efectiva": []}),
        })
    fv = fecha(ventas["FECHA_CAPTURA"]) if "FECHA_CAPTURA" in ventas else pd.Series(dtype="datetime64[ns]")
    periodo = (f"{fv.min():%d/%m/%Y} a {fv.max():%d/%m/%Y}" if fv.notna().any() else "")
    return {"asesores": filas, "periodo_ventas": periodo, "alertas": base["alertas"], "forms": forms_res}
