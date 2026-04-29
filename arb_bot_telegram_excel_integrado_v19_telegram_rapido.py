"""
BOT MULTICASA DE ARBITRAJE — LÓGICA ESTRICTA

Versión final:
- Busca oportunidades en varias casas al mismo tiempo.
- Envía Telegram de forma automática, salvo que uses --no-telegram.
- Calcula cada 30 segundos por defecto.
- No muestra ejemplos de monto ni sugerencias de cantidad a apostar.
- Solo reporta evento, mercado, selección, cuota, margen y si se gana o se pierde.
- Corrige lectura de Playdoit/Altenar usando la línea real del mercado (sv/sn) y evitando mercados alternativos por defecto.
- Revalida las cuotas de Playdoit con GetEventsById antes de imprimir/enviar Telegram, para evitar momios de listado/cache que no coinciden con la página.
- No apuesta automáticamente.
- No intenta evadir Cloudflare ni protecciones antibot.

USO NORMAL:
    python arb_bot_telegram_final.py

PROBAR UNA SOLA VUELTA SIN TELEGRAM:
    python arb_bot_telegram_final.py --once --no-telegram

PROBAR UNA SOLA VUELTA CON TELEGRAM:
    python arb_bot_telegram_final.py --once

CASAS:
    python arb_bot_telegram_final.py --providers playdoit,winpot,1xbet,rushbet,betway,caliente
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import time
import unicodedata
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests


# ═══════════════════════════════════════════════════════════════
# CONFIGURACIÓN
# ═══════════════════════════════════════════════════════════════

BASE_DIR = Path(__file__).resolve().parent
ESTADO_FILE = BASE_DIR / "estado_apuestas_multicasa.json"

MONTO_TOTAL = float(os.getenv("MONTO_TOTAL", "200"))       # bankroll usado para calcular sugerencia
MAX_LOSS_PCT = float(os.getenv("MAX_LOSS_PCT", "2.0"))     # avisa si margen <= este valor
MIN_SIMILITUD = float(os.getenv("MIN_SIMILITUD", "0.72"))
INTERVALO_SEG_DEFAULT = int(os.getenv("INTERVALO_SEG", "90"))
COUNT_1XBET_DEFAULT = int(os.getenv("COUNT_1XBET", "220"))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
)

NOMBRE_MERCADO = {
    "total": "Total / Más-Menos",
    "ambos_marcan": "Ambos equipos marcan",
    "ganador_2vias": "Ganador 2 vías",
}


# ═══════════════════════════════════════════════════════════════
# CARGA DE TOKEN / COOKIES DESDE arb_bot.py ORIGINAL
# ═══════════════════════════════════════════════════════════════

def _cargar_constantes_de_arb_bot() -> dict[str, str]:
    path = BASE_DIR / "arb_bot.py"
    if not path.exists():
        return {}
    try:
        spec = importlib.util.spec_from_file_location("arb_bot_original", str(path))
        if spec is None or spec.loader is None:
            return {}
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return {
            "TELEGRAM_TOKEN": str(getattr(mod, "TELEGRAM_TOKEN", "") or ""),
            "TELEGRAM_CHAT_ID": str(getattr(mod, "TELEGRAM_CHAT_ID", "") or ""),
            "COOKIE_PLAYDOIT": str(getattr(mod, "COOKIE_PLAYDOIT", "") or ""),
        }
    except Exception:
        return {}


_ORIG = _cargar_constantes_de_arb_bot()

# Telegram ya queda configurado con tus datos.
# Puedes sobreescribirlos con variables de entorno si algún día cambias de bot.
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", '8598444162:AAFH3nMQqrZi7S1At0i8hqUTSCjwS5-9TqY').strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", '@arbitrajeparapros').strip()

# Playdoit se sigue tomando de arb_bot.py o de variable de entorno.
COOKIE_PLAYDOIT = os.getenv("COOKIE_PLAYDOIT", _ORIG.get("COOKIE_PLAYDOIT", "")).strip()


# ═══════════════════════════════════════════════════════════════
# UTILIDADES
# ═══════════════════════════════════════════════════════════════

_RE_LINEA = re.compile(r"(-?\d+(?:[.,]\d+)?)")
_RE_ESPACIOS = re.compile(r"\s+")

PALABRAS_RUIDO_EQUIPOS = {
    "fc", "cf", "sc", "club", "de", "del", "the", "afc", "ac", "cd", "sd",
    "u19", "u20", "u21", "sub19", "sub", "women", "woman", "f", "femenil",
    "femenino", "femenina", "reserves", "reserve", "ii", "b", "team",
}

SPORT_ALIASES = {
    "futbol": "futbol", "football": "futbol", "soccer": "futbol",
    "baloncesto": "basquetbol", "basketball": "basquetbol", "basquetbol": "basquetbol",
    "beisbol": "beisbol", "baseball": "beisbol",
    "tenis": "tenis", "tennis": "tenis",
    "hockey sobre hielo": "hockey hielo", "ice hockey": "hockey hielo",
    "hockey": "hockey", "hockey hielo": "hockey hielo",
    "voleibol": "voleibol", "volleyball": "voleibol",
    "futbol americano": "futbol americano", "american football": "futbol americano",
    "tenis de mesa": "tenis mesa", "table tennis": "tenis mesa",
    "criquet": "cricket", "cricket": "cricket",
    "boxeo": "boxeo", "boxing": "boxeo",
    "balonmano": "balonmano", "handball": "balonmano",
    "rugby": "rugby", "rugby union": "rugby", "rugby league": "rugby league",
    "esports": "esports", "e sports": "esports", "e-sports": "esports",
    "counter strike": "esports", "cs2": "esports",
}


def sin_acentos(s: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", str(s or "")) if not unicodedata.combining(ch))


def norm_text(s: str) -> str:
    s = sin_acentos(str(s or "")).lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return _RE_ESPACIOS.sub(" ", s).strip()


def norm_sport(s: str) -> str:
    n = norm_text(s)
    return SPORT_ALIASES.get(n, n)


def norm_equipo(s: str) -> str:
    toks = [t for t in norm_text(s).split() if t not in PALABRAS_RUIDO_EQUIPOS]
    return " ".join(toks)


def similitud(a: str, b: str) -> float:
    return SequenceMatcher(None, norm_equipo(a), norm_equipo(b)).ratio()


def sports_compatibles(a: dict, b: dict) -> bool:
    sa = norm_sport(a.get("deporte", ""))
    sb = norm_sport(b.get("deporte", ""))
    if not sa or not sb:
        return True
    if sa == sb:
        return True
    return SequenceMatcher(None, sa, sb).ratio() >= 0.82


def equipos_compatibles(a: dict, b: dict) -> bool:
    if not sports_compatibles(a, b):
        return False

    genericos = {"locales", "visitantes", "home", "away", "local", "visitante"}
    if norm_equipo(a.get("eq1", "")) in genericos or norm_equipo(a.get("eq2", "")) in genericos:
        return False
    if norm_equipo(b.get("eq1", "")) in genericos or norm_equipo(b.get("eq2", "")) in genericos:
        return False

    s1 = (similitud(a.get("eq1", ""), b.get("eq1", "")) + similitud(a.get("eq2", ""), b.get("eq2", ""))) / 2
    s2 = (similitud(a.get("eq1", ""), b.get("eq2", "")) + similitud(a.get("eq2", ""), b.get("eq1", ""))) / 2
    return max(s1, s2) >= MIN_SIMILITUD


def calcular_margen(precios: list[float]) -> float:
    if not precios or any((not isinstance(p, (int, float))) or p <= 1 for p in precios):
        return 999.0
    return round((sum(1 / float(p) for p in precios) - 1) * 100, 2)


def calcular_stakes(precios: list[float], total: float = MONTO_TOTAL) -> tuple[list[float], float, float, float]:
    invs = [1 / float(p) for p in precios]
    s = sum(invs)
    stakes = [round(total * inv / s, 2) for inv in invs]
    retorno = round(total / s, 2)
    ganancia = round(retorno - total, 2)
    roi = round((retorno / total - 1) * 100, 2)
    return stakes, retorno, ganancia, roi


def calcular_resultado_pct(precios: list[float]) -> float:
    """
    Resultado porcentual matemático sobre el total apostado,
    sin asumir un monto específico.
    Positivo = arbitraje real. Negativo = pérdida estimada.
    """
    try:
        invs = [1 / float(p) for p in precios if float(p) > 1]
        if len(invs) != len(precios) or not invs:
            return -999.0
        return round((1 / sum(invs) - 1) * 100, 2)
    except Exception:
        return -999.0


def _fmt_cuota(c: Any, american: Any = None) -> str:
    try:
        dec = f"{float(c):.3f}".rstrip("0").rstrip(".")
    except Exception:
        dec = str(c)
    if american not in (None, ""):
        return f"{dec} ({american})"
    return dec


def _parsear_total_label(label: str):
    s = norm_text(label)
    es_over = any(k in s for k in ["mas", "over", "sobre", "mayor"])
    es_under = any(k in s for k in ["menos", "under", "bajo", "menor"])
    if es_over == es_under:
        return None
    m = _RE_LINEA.search(str(label or "").replace(",", "."))
    if not m:
        return None
    try:
        return ("over" if es_over else "under", float(m.group(1)))
    except ValueError:
        return None


def _parsear_yesno(label: str):
    s = norm_text(label)
    if s in ("si", "yes", "gg", "ambos marcan", "ambos equipos marcan"):
        return "YES"
    if s in ("no", "ng"):
        return "NO"
    return None


def _label_es_empate(label: str) -> bool:
    return norm_text(label) in {"x", "empate", "draw", "tie"}


def _http_get_json(session: requests.Session, url: str, headers: dict, nombre: str, args) -> Any | None:
    try:
        r = session.get(url, headers=headers, timeout=22)
    except Exception as ex:
        print(f"  [{nombre}] ERROR conexión: {type(ex).__name__}: {ex}")
        return None

    ctype = r.headers.get("content-type", "")
    print(f"  [{nombre}] status={r.status_code} type={ctype} bytes={len(r.text)}")
    if args.debug_body:
        print(f"  [{nombre}] BODY: {r.text[:500]}")
    if r.status_code != 200:
        return None
    if "json" not in ctype.lower():
        if "just a moment" in r.text.lower() or "cloudflare" in r.text.lower():
            print(f"  [{nombre}] BLOQUEO: devolvió HTML de verificación, no JSON.")
        return None
    try:
        return r.json()
    except Exception as ex:
        print(f"  [{nombre}] ERROR parseando JSON: {ex}")
        return None


def _http_post_json(session: requests.Session, url: str, headers: dict, payload: dict, nombre: str, args) -> Any | None:
    try:
        r = session.post(url, headers=headers, json=payload, timeout=24)
    except Exception as ex:
        print(f"  [{nombre}] ERROR conexión: {type(ex).__name__}: {ex}")
        return None

    ctype = r.headers.get("content-type", "")
    print(f"  [{nombre}] status={r.status_code} type={ctype} bytes={len(r.text)}")
    if args.debug_body:
        print(f"  [{nombre}] BODY: {r.text[:500]}")
    if r.status_code != 200 or "json" not in ctype.lower():
        return None
    try:
        return r.json()
    except Exception as ex:
        print(f"  [{nombre}] ERROR parseando JSON: {ex}")
        return None


def cargar_estado() -> set[str]:
    try:
        return set(json.loads(ESTADO_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def guardar_estado(estado: set[str]) -> None:
    try:
        ESTADO_FILE.write_text(json.dumps(sorted(estado), ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as ex:
        print(f"  [ESTADO] Error guardando: {ex}")


def _bet(casa: str, label: str, price: float, **kw) -> dict:
    out = {
        "casa": casa,
        "label": str(label),
        "price": float(price),
    }
    out.update(kw)
    return out


# ═══════════════════════════════════════════════════════════════
# PARSER ALTENAR: Playdoit / Winpot
# ═══════════════════════════════════════════════════════════════

MERCADOS_ALTENAR_TIPO_ID = {
    18: "total",
    29: "ambos_marcan",
}

def _headers_altenar(referer: str, cookie: str = "") -> dict:
    h = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": USER_AGENT,
        "Referer": referer,
        "Content-Type": "application/json",
    }
    if cookie:
        h["Cookie"] = cookie
    return h


ALTENAR_CFG = {
    "Playdoit": {"integration": "playdoit2", "referer": "https://www.playdoit.mx/", "cookie_name": "COOKIE_PLAYDOIT"},
    "Winpot": {"integration": "winpot.mx", "referer": "https://www.winpot.mx/", "cookie_name": ""},
}

_ALTENAR_DETAIL_CACHE: dict[tuple[str, Any], dict] = {}


def _url_altenar_event_detail(casa: str, event_id: Any) -> tuple[str, dict] | tuple[None, None]:
    """URL de detalle Altenar. Esta suele coincidir mejor con la página del evento que GetUpcoming/GetLivenow."""
    cfg = ALTENAR_CFG.get(str(casa))
    if not cfg or not event_id:
        return None, None
    cookie = COOKIE_PLAYDOIT if casa == "Playdoit" else ""
    headers = _headers_altenar(cfg["referer"], cookie)
    base = "https://sb2frontend-altenar2.biahosted.com/api/widget/GetEventsById"
    qs = urlencode({
        "culture": "es-ES",
        "timezoneOffset": 360,
        "integration": cfg["integration"],
        "deviceType": 1,
        "numFormat": "es-ES",
        "countryCode": "MX",
        "eventIds": event_id,
    })
    return f"{base}?{qs}", headers


def _fetch_altenar_event_detail(casa: str, event_id: Any, args) -> dict | None:
    key = (str(casa), event_id)
    if key in _ALTENAR_DETAIL_CACHE:
        return _ALTENAR_DETAIL_CACHE[key]
    url, headers = _url_altenar_event_detail(str(casa), event_id)
    if not url:
        return None
    session = requests.Session()
    data = _http_get_json(session, url, headers, f"{str(casa).upper()} DETAIL {event_id}", args)
    if isinstance(data, dict):
        _ALTENAR_DETAIL_CACHE[key] = data
        return data
    return None


def _revalidar_cuota_altenar_detalle(apuesta: dict, args) -> bool:
    """
    Revalida una apuesta Altenar con GetEventsById.

    Motivo: GetUpcoming/GetLivenow puede traer una cuota que existe en el feed,
    pero no coincide con la cuota principal visible en la página. Con esta
    validación, si Playdoit cambia de 1.90 a 1.50 en el detalle, se reemplaza
    y se recalcula el margen antes de imprimir o enviar Telegram.
    """
    casa = str(apuesta.get("casa", ""))
    if casa not in ALTENAR_CFG:
        return True

    event_id = apuesta.get("event_id")
    odd_id = apuesta.get("oddId")
    market_id = apuesta.get("marketId")
    if not event_id or odd_id is None:
        return False

    data = _fetch_altenar_event_detail(casa, event_id, args)
    if not isinstance(data, dict):
        return False

    markets_map = {m.get("id"): m for m in data.get("markets", []) or [] if isinstance(m, dict)}
    odds_map = {o.get("id"): o for o in data.get("odds", []) or [] if isinstance(o, dict)}

    odd = odds_map.get(odd_id)
    market = markets_map.get(market_id, {})

    # Si no aparece el oddId exacto, se descarta en modo estricto: es señal de que el listado
    # y el detalle no están alineados. Es mejor perder una oportunidad que mandar una falsa.
    if not isinstance(odd, dict):
        return False

    status_ok = odd.get("oddStatus") == 0
    price = odd.get("price")
    if not status_ok or not isinstance(price, (int, float)) or float(price) <= 1:
        return False

    old_price = float(apuesta.get("price", 0) or 0)
    new_price = float(price)

    apuesta["price_original_listado"] = old_price
    apuesta["price"] = new_price
    apuesta["revalidada"] = "GetEventsById"

    # Actualiza nombre visible si el detalle trae uno más preciso.
    new_label = odd.get("name") or odd.get("caption") or odd.get("title")
    if new_label:
        # Para total conservamos Más/Menos + línea porque es más claro.
        if apuesta.get("side") in ("over", "under") and apuesta.get("line") is not None:
            apuesta["label"] = f"{'Más' if apuesta.get('side') == 'over' else 'Menos'} {_fmt_linea_altenar(apuesta.get('line'))}"
        else:
            apuesta["label"] = str(new_label)

    if market:
        apuesta["marketName_detalle"] = market.get("name") or market.get("caption") or market.get("title")
        apuesta["marketLine_detalle"] = market.get("sv") or market.get("sn")
        apuesta["isAlt_detalle"] = bool(market.get("isAlt"))

    if abs(old_price - new_price) >= 0.01:
        print(f"  [REVALIDACIÓN] {casa} {event_id} oddId={odd_id}: cuota listado {old_price} -> detalle {new_price}")

    return True


def revalidar_oportunidades_playdoit(oportunidades: list[dict], args) -> list[dict]:
    """
    Revalida Playdoit antes de mostrar/enviar.
    Si la cuota real del detalle cambia y ya no queda dentro del umbral, se descarta.
    """
    if getattr(args, "no_revalidar_playdoit", False):
        return oportunidades

    salida: list[dict] = []
    descartadas = 0
    revalidadas = 0

    for op in oportunidades:
        ok = True
        toca_playdoit = any(str(a.get("casa")) == "Playdoit" for a in op.get("apuestas", []))
        if toca_playdoit:
            revalidadas += 1
            for a in op.get("apuestas", []):
                if str(a.get("casa")) == "Playdoit":
                    if not _revalidar_cuota_altenar_detalle(a, args):
                        ok = False
                        print(f"  [DESCARTADA] No pude revalidar cuota Playdoit event_id={a.get('event_id')} marketId={a.get('marketId')} oddId={a.get('oddId')}")
                        break

        if not ok:
            descartadas += 1
            continue

        precios = [float(a.get("price", 0)) for a in op.get("apuestas", [])]
        if len(precios) != 2 or any(p <= 1 for p in precios):
            descartadas += 1
            continue

        margen_nuevo = calcular_margen(precios)
        if margen_nuevo <= MAX_LOSS_PCT:
            op["margen"] = margen_nuevo
            salida.append(op)
        else:
            descartadas += 1
            if toca_playdoit:
                print(f"  [DESCARTADA] Tras revalidar Playdoit, margen subió a {margen_nuevo:.2f}% (> {MAX_LOSS_PCT:.2f}%).")

    salida.sort(key=lambda x: x.get("margen", 999))
    if revalidadas or descartadas:
        print(f"  [REVALIDACIÓN PLAYDOIT] revisadas={revalidadas} | descartadas={descartadas} | finales={len(salida)}")
    return salida


def _fmt_linea_altenar(linea: float) -> str:
    try:
        x = float(linea)
        if x.is_integer():
            return str(int(x))
        return f"{x:.2f}".rstrip("0").rstrip(".")
    except Exception:
        return str(linea)


def _linea_altenar_market(market: dict) -> float | None:
    """
    En Altenar/Playdoit la línea del Total casi siempre viene en el mercado:
    m['sv'] o m['sn'], por ejemplo 2.5 / 2,5.
    Antes se intentaba leer desde el nombre de la cuota y eso podía tomar mercados raros
    o líneas secundarias que no coinciden con la página.
    """
    for key in ("sv", "sn", "specialValue", "specialOddValue"):
        raw = market.get(key)
        if raw in (None, ""):
            continue
        txt = str(raw).replace(",", ".")
        m = _RE_LINEA.search(txt)
        if m:
            try:
                return float(m.group(1))
            except Exception:
                pass
    # Fallback: intenta leer del nombre del mercado.
    txt = f"{market.get('name','')} {market.get('caption','')} {market.get('title','')}".replace(",", ".")
    m = _RE_LINEA.search(txt)
    if m:
        try:
            return float(m.group(1))
        except Exception:
            return None
    return None


def _side_altenar_total(cuota: dict) -> str | None:
    """Detecta Over/Under en Altenar usando odd typeId y, como respaldo, el texto."""
    odd_type = cuota.get("oddTypeId")
    raw = norm_text(f"{cuota.get('oddRawName','')} {cuota.get('label','')}")
    # Altenar suele usar 12 = Over y 13 = Under para Totales.
    if odd_type == 12 or any(k in raw for k in ("over", "mas", "mayor", "sobre")):
        return "over"
    if odd_type == 13 or any(k in raw for k in ("under", "menos", "menor", "bajo")):
        return "under"
    return None


def _es_mercado_altenar_aceptable(market: dict, tipo_std: str | None, args) -> bool:
    """
    Evita cuotas que existen en el JSON pero no suelen ser la cuota principal visible:
    mercados alternativos, de equipo, por periodo, mitades, corners, tarjetas, etc.
    """
    if market.get("isAlt") and not getattr(args, "include_altenar_alt_markets", False):
        return False

    name = norm_text(f"{market.get('name','')} {market.get('sn','')} {market.get('sv','')}")
    ruido = [
        "equipo", "team", "local", "visitante", "home", "away",
        "primer tiempo", "segundo tiempo", "1st half", "2nd half", "mitad",
        "periodo", "period", "cuarto", "quarter", "set", "sets", "game", "games",
        "corner", "corners", "tiro de esquina", "tarjeta", "tarjetas",
        "faltas", "fouls", "jugador", "player", "mapa", "map",
        "inning", "entrada",
    ]
    # Para Totales principales aceptamos nombres simples como Total / Over Under.
    # Si el nombre trae ruido, suele ser otra línea visible en una pestaña secundaria.
    if tipo_std == "total" and any(x in name for x in ruido):
        return False
    return True


def _extraer_sports_map_altenar(data: dict) -> dict[Any, str]:
    sports_map: dict[Any, str] = {}
    for key in ("sports", "topSports"):
        for s in data.get(key, []) or []:
            if isinstance(s, dict):
                sid = s.get("id")
                name = s.get("name") or s.get("caption") or s.get("title")
                if sid is not None and name:
                    sports_map[sid] = name
    for h in data.get("headers", []) or []:
        if isinstance(h, dict):
            sid = h.get("sportId") or h.get("id")
            name = h.get("sportName") or h.get("name")
            if sid is not None and name:
                sports_map.setdefault(sid, name)
    return sports_map


def _mercado_moneyline_altenar(casa: str, cuotas: list[dict], eq1: str, eq2: str, market_name: str) -> list[dict]:
    if len(cuotas) != 2:
        return []
    labels = [c.get("label", "") for c in cuotas]
    market_norm = norm_text(market_name)
    if any(_label_es_empate(x) for x in labels):
        return []
    if any(_parsear_total_label(x) for x in labels):
        return []
    if any(k in market_norm for k in ["handicap", "total", "mas menos", "over under", "ambos", "marcan"]):
        return []

    nombre_sugiere = any(k in market_norm for k in ["ganador", "winner", "money", "linea de dinero", "partido", "match"])
    labels_son_equipos = max(similitud(labels[0], eq1), similitud(labels[1], eq1)) >= 0.55 and max(similitud(labels[0], eq2), similitud(labels[1], eq2)) >= 0.55
    labels_12 = {norm_text(x) for x in labels} <= {"1", "2", "local", "visitante", "home", "away"}

    if not (nombre_sugiere or labels_son_equipos or labels_12):
        return []

    salida = []
    for c in cuotas:
        lab = norm_text(c.get("label", ""))
        if lab in {"1", "local", "home"}:
            side = "home"
        elif lab in {"2", "visitante", "away"}:
            side = "away"
        elif similitud(c.get("label", ""), eq1) >= similitud(c.get("label", ""), eq2):
            side = "home"
        else:
            side = "away"
        nc = dict(c)
        nc["side"] = side
        nc["market_std"] = "ganador_2vias"
        salida.append(nc)
    return salida


def obtener_altenar(casa: str, integration: str, referer: str, cookie: str, args) -> list[dict]:
    session = requests.Session()
    headers = _headers_altenar(referer, cookie)

    base = "https://sb2frontend-altenar2.biahosted.com/api/widget"
    common = f"culture=es-ES&timezoneOffset=360&integration={integration}&deviceType=1&numFormat=es-ES&countryCode=MX"
    endpoints = [
        f"{base}/GetLivenow?{common}",
        f"{base}/GetUpcoming?{common}",
    ]

    partidos: list[dict] = []
    vistos: set[Any] = set()

    for idx, url in enumerate(endpoints, start=1):
        data = _http_get_json(session, url, headers, f"{casa.upper()} {idx}", args)
        if not isinstance(data, dict):
            continue

        sports_map = _extraer_sports_map_altenar(data)
        markets_map = {m.get("id"): m for m in data.get("markets", []) or [] if isinstance(m, dict)}
        odds_map = {o.get("id"): o for o in data.get("odds", []) or [] if isinstance(o, dict)}
        comps_map = {c.get("id"): c.get("name", "") for c in data.get("competitors", []) or [] if isinstance(c, dict)}
        champs_map = {c.get("id"): c.get("name", "") for c in data.get("champs", []) or [] if isinstance(c, dict)}

        crudos = len(data.get("events", []) or [])
        utiles = 0

        for evento in data.get("events", []) or []:
            if not isinstance(evento, dict):
                continue
            event_id = evento.get("id")
            key_visto = (casa, event_id)
            if key_visto in vistos:
                continue
            vistos.add(key_visto)

            comp_ids = evento.get("competitorIds", []) or []
            eq1 = comps_map.get(comp_ids[0], "") if len(comp_ids) > 0 else ""
            eq2 = comps_map.get(comp_ids[1], "") if len(comp_ids) > 1 else ""
            if not eq1 or not eq2:
                continue

            sport_id = evento.get("sportId")
            deporte = sports_map.get(sport_id, str(sport_id or ""))
            liga = champs_map.get(evento.get("champId"), "")
            es_live = str(evento.get("status", "")).lower() == "live"
            mercados: dict[str, list[dict]] = defaultdict(list)

            for mid in evento.get("marketIds", []) or []:
                m = markets_map.get(mid, {})
                if not isinstance(m, dict):
                    continue

                type_id = m.get("typeId")
                market_name = str(m.get("name") or m.get("caption") or m.get("title") or m.get("typeName") or "")
                tipo_std = MERCADOS_ALTENAR_TIPO_ID.get(type_id)

                if not _es_mercado_altenar_aceptable(m, tipo_std, args):
                    continue

                cuotas = []
                for oid in m.get("oddIds", []) or []:
                    o = odds_map.get(oid, {})
                    if not isinstance(o, dict):
                        continue
                    price = o.get("price", 0)
                    raw_odd_name = o.get("name") or o.get("caption") or o.get("title") or o.get("shortName") or ""
                    if o.get("oddStatus") == 0 and isinstance(price, (int, float)) and price > 1:
                        cuotas.append(_bet(
                            casa, raw_odd_name,
                            float(price),
                            source=casa, event_id=event_id, marketId=mid, marketTypeId=type_id, oddId=oid,
                            marketName=market_name, oddTypeId=o.get("typeId"), oddRawName=raw_odd_name,
                            marketLine=m.get("sv") or m.get("sn"),
                            isAlt=bool(m.get("isAlt")), isMB=bool(m.get("isMB")),
                        ))

                if not cuotas:
                    continue

                if not tipo_std:
                    parsed_totals = [c for c in cuotas if _parsear_total_label(c.get("label", ""))]
                    if len(parsed_totals) >= 2 and any(k in norm_text(market_name) for k in ["total", "mas menos", "over under"]):
                        tipo_std = "total"
                        cuotas = parsed_totals

                if tipo_std == "total":
                    linea_mercado = _linea_altenar_market(m)
                    for c in cuotas:
                        side = _side_altenar_total(c)
                        line = linea_mercado

                        # Respaldo para feeds donde la línea sí venga pegada al texto de la cuota.
                        if side is None or line is None:
                            parsed = _parsear_total_label(c.get("label", ""))
                            if parsed:
                                side, line = parsed

                        if side in ("over", "under") and isinstance(line, (int, float)):
                            c["side"] = side
                            c["line"] = float(line)
                            c["label"] = f"{'Más' if side == 'over' else 'Menos'} {_fmt_linea_altenar(line)}"
                            mercados["total"].append(c)
                elif tipo_std == "ambos_marcan":
                    for c in cuotas:
                        yn = _parsear_yesno(c.get("label", ""))
                        if yn:
                            c["yesno"] = yn
                            mercados["ambos_marcan"].append(c)
                else:
                    ml = _mercado_moneyline_altenar(casa, cuotas, eq1, eq2, market_name)
                    if ml:
                        mercados["ganador_2vias"].extend(ml)

            mercados = {k: v for k, v in mercados.items() if v}
            if mercados:
                utiles += 1
                partidos.append({
                    "nombre": f"{eq1} vs {eq2}",
                    "eq1": eq1, "eq2": eq2,
                    "liga": liga, "deporte": deporte, "sport_id": sport_id,
                    "es_live": es_live, "casa": casa, "mercados": mercados,
                    "event_id": event_id,
                })
        print(f"  [{casa.upper()} {idx}] eventos crudos={crudos} útiles={utiles}")

    print(f"  [{casa.upper()}] partidos parseados={len(partidos)}")
    return partidos




# ═══════════════════════════════════════════════════════════════
# PARSER CALIENTE — HTML público de sports.caliente.mx
# ═══════════════════════════════════════════════════════════════

CALIENTE_BASE = "https://sports.caliente.mx"
CALIENTE_DEFAULT_PAGES = "Tenis,Futbol,Basquetbol,Beisbol,Futbol-Americano,Hockey,Voleibol,Box,UFC,Tenis-de-Mesa"

CALIENTE_SPORT_CODE_MAP = {
    "FOOT": "Fútbol",
    "TENN": "Tenis",
    "BASK": "Basquetbol",
    "BASE": "Béisbol",
    "AMFO": "Fútbol americano",
    "ICEH": "Hockey",
    "VOLL": "Voleibol",
    "TABL": "Tenis de mesa",
    "BOXI": "Boxeo",
    "MMA": "MMA",
    "DART": "Dardos",
    "HAND": "Balonmano",
}

CALIENTE_PAGE_SPORT_MAP = {
    "futbol": "Fútbol",
    "tenis": "Tenis",
    "basquetbol": "Basquetbol",
    "beisbol": "Béisbol",
    "futbol-americano": "Fútbol americano",
    "hockey": "Hockey",
    "voleibol": "Voleibol",
    "box": "Boxeo",
    "ufc": "MMA",
    "tenis-de-mesa": "Tenis de mesa",
}


def _headers_caliente(referer: str = "https://sports.caliente.mx/es_MX/Tenis") -> dict:
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "User-Agent": USER_AGENT,
        "Referer": referer,
        "Connection": "keep-alive",
    }


def _html_text_caliente(x: str) -> str:
    import html as _html
    x = _html.unescape(str(x or ""))
    x = re.sub(r"<[^>]+>", " ", x, flags=re.S)
    return _RE_ESPACIOS.sub(" ", x).strip()


def _extraer_botones_caliente(chunk: str) -> list[dict]:
    botones: list[dict] = []
    for m in re.finditer(r"<button\b(?P<attrs>[^>]*)>(?P<body>.*?)</button>", chunk, re.S | re.I):
        attrs = m.group("attrs") or ""
        body = m.group("body") or ""
        if "add-to-slip" not in attrs:
            continue

        dec_m = re.search(r'class="price dec"[^>]*>(.*?)</span>', body, re.S | re.I)
        if not dec_m:
            continue
        try:
            price = float(_html_text_caliente(dec_m.group(1)).replace(",", "."))
        except Exception:
            continue
        if price <= 1:
            continue

        label_m = re.search(r'<span class="seln-name">(.*?)</span>', body, re.S | re.I)
        title_m = re.search(r'title="([^"]*)"', attrs, re.I)
        label = _html_text_caliente(label_m.group(1) if label_m else (title_m.group(1) if title_m else ""))
        if not label:
            continue

        us_m = re.search(r'class="price us"[^>]*>(.*?)</span>', body, re.S | re.I)
        seln_m = re.search(r"seln-(\d+)", attrs)
        mkt_m = re.search(r"mkt-(\d+)", attrs)
        ev_m = re.search(r"ev-(\d+)", attrs)

        botones.append(_bet(
            "Caliente",
            label,
            price,
            american=_html_text_caliente(us_m.group(1)) if us_m else "",
            selectionId=seln_m.group(1) if seln_m else "",
            marketId=mkt_m.group(1) if mkt_m else "",
            event_id=ev_m.group(1) if ev_m else "",
            source="Caliente",
        ))
    return botones


def _titulo_evento_caliente(chunk: str) -> tuple[str, str]:
    """Devuelve (event_id, nombre_evento) desde bloque HTML de Caliente."""
    h6 = re.search(r'<h6[^>]*title="([^"]+)"', chunk, re.S | re.I)
    if h6:
        nombre = _html_text_caliente(h6.group(1))
        ev_m = re.search(r"data-ev_id=\"(\d+)\"", chunk) or re.search(r"/es_MX/e/(\d+)/", chunk)
        return (ev_m.group(1) if ev_m else "", nombre)

    # En tablas upcoming hay varios links al mismo evento; elegimos el texto que contiene "vs".
    candidatos = []
    for a in re.finditer(r'href="/es_MX/e/(\d+)/[^"]*"[^>]*>(.*?)</a>', chunk, re.S | re.I):
        ev_id = a.group(1)
        txt = _html_text_caliente(a.group(2))
        if txt:
            candidatos.append((ev_id, txt))
    for ev_id, txt in candidatos:
        if " vs " in f" {txt.lower()} ":
            return ev_id, txt
    return candidatos[-1] if candidatos else ("", "")


def _parsear_eventos_caliente_html(html: str, page_name: str) -> list[dict]:
    page_key = norm_text(page_name).replace(" ", "-")
    page_sport = CALIENTE_PAGE_SPORT_MAP.get(page_key, page_name)

    starts: list[tuple[int, str, str, str]] = []
    for m in re.finditer(r'<div class="expander event sport-([A-Z0-9]+).*?data-mkt_id="(\d+)"', html, re.S | re.I):
        starts.append((m.start(), "div", m.group(1).upper(), m.group(2)))
    for m in re.finditer(r'<tr class="mkt mkt_content mkt-(\d+)[^>]*?data-mkt_id="(\d+)"', html, re.S | re.I):
        # Las tablas upcoming pertenecen normalmente al deporte de la página.
        starts.append((m.start(), "tr", "", m.group(2)))
    starts.sort(key=lambda x: x[0])

    eventos: list[dict] = []
    vistos: set[tuple[str, str]] = set()

    for idx, (pos, kind, sport_code, market_id) in enumerate(starts):
        end = starts[idx + 1][0] if idx + 1 < len(starts) else len(html)
        chunk = html[pos:end]
        if kind == "tr":
            close = chunk.find("</tr>")
            if close >= 0:
                chunk = chunk[:close]

        event_id, nombre = _titulo_evento_caliente(chunk)
        if not event_id or not nombre or " vs " not in f" {nombre.lower()} ":
            continue

        botones = _extraer_botones_caliente(chunk)
        if not botones:
            continue

        key = (event_id, market_id)
        if key in vistos:
            continue
        vistos.add(key)

        partes = re.split(r"\s+vs\s+", nombre, maxsplit=1, flags=re.I)
        if len(partes) != 2:
            continue
        eq1, eq2 = partes[0].strip(), partes[1].strip()
        deporte = CALIENTE_SPORT_CODE_MAP.get(sport_code, page_sport)
        es_live = " inplay" in chunk.lower() or "ticking" in chunk.lower()

        mercados: dict[str, list[dict]] = defaultdict(list)

        # 1) Total si hay Más/Menos con misma línea.
        totals = []
        for b in botones:
            parsed = _parsear_total_label(b.get("label", ""))
            if parsed:
                side, line = parsed
                bb = dict(b)
                bb["side"] = side
                bb["line"] = float(line)
                bb["market_std"] = "total"
                totals.append(bb)
        if len(totals) >= 2:
            mercados["total"].extend(totals)

        # 2) Ambos marcan, si aparecen Sí/No.
        yesno = []
        for b in botones:
            yn = _parsear_yesno(b.get("label", ""))
            if yn:
                bb = dict(b)
                bb["yesno"] = yn
                bb["market_std"] = "ambos_marcan"
                yesno.append(bb)
        if len({b.get("yesno") for b in yesno}) == 2:
            mercados["ambos_marcan"].extend(yesno)

        # 3) Ganador 2 vías: solo si son exactamente dos botones y no hay empate.
        labels_norm = [norm_text(b.get("label", "")) for b in botones]
        if len(botones) == 2 and not any(_label_es_empate(x) for x in labels_norm):
            ml = []
            for b in botones:
                lab = b.get("label", "")
                side = "home" if similitud(lab, eq1) >= similitud(lab, eq2) else "away"
                bb = dict(b)
                bb["side"] = side
                bb["market_std"] = "ganador_2vias"
                ml.append(bb)
            mercados["ganador_2vias"].extend(ml)

        mercados = {k: v for k, v in mercados.items() if v}
        if not mercados:
            continue

        eventos.append({
            "nombre": f"{eq1} vs {eq2}",
            "eq1": eq1,
            "eq2": eq2,
            "liga": "Caliente",
            "deporte": deporte,
            "sport_id": sport_code or page_key,
            "es_live": es_live,
            "casa": "Caliente",
            "mercados": mercados,
            "event_id": event_id,
        })

    return eventos


def obtener_caliente(args) -> list[dict]:
    session = requests.Session()
    pages_raw = getattr(args, "caliente_pages", CALIENTE_DEFAULT_PAGES) or CALIENTE_DEFAULT_PAGES
    pages = [p.strip().strip("/") for p in pages_raw.split(",") if p.strip()]
    max_pages = int(getattr(args, "max_caliente_pages", 0) or 0)
    if max_pages > 0:
        pages = pages[:max_pages]

    todos: list[dict] = []
    vistos_eventos: set[tuple[str, str, str]] = set()

    for page in pages:
        if page.startswith("http"):
            url = page
            page_name = page.rstrip("/").split("/")[-1]
        else:
            page_name = page
            url = f"{CALIENTE_BASE}/es_MX/{page}"

        try:
            r = session.get(url, headers=_headers_caliente(url), timeout=24)
        except Exception as ex:
            print(f"  [CALIENTE {page_name}] ERROR conexión: {type(ex).__name__}: {ex}")
            continue

        ctype = r.headers.get("content-type", "")
        print(f"  [CALIENTE {page_name}] status={r.status_code} type={ctype} bytes={len(r.text)}")
        if getattr(args, "debug_body", False):
            print(f"  [CALIENTE {page_name}] BODY: {r.text[:500]}")
        if r.status_code != 200 or "html" not in ctype.lower():
            continue
        if "just a moment" in r.text.lower() or "cloudflare" in r.text.lower() and "challenge-platform" in r.text.lower() and "price dec" not in r.text.lower():
            print(f"  [CALIENTE {page_name}] Posible verificación Cloudflare; no se parsea.")
            continue

        eventos = _parsear_eventos_caliente_html(r.text, page_name)
        nuevos = []
        for ev in eventos:
            key = (str(ev.get("event_id")), norm_text(ev.get("nombre", "")), ",".join(sorted(ev.get("mercados", {}).keys())))
            if key in vistos_eventos:
                continue
            vistos_eventos.add(key)
            nuevos.append(ev)
        todos.extend(nuevos)
        print(f"  [CALIENTE {page_name}] eventos útiles={len(nuevos)}")
        time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))

    print(f"  [CALIENTE] partidos parseados={len(todos)}")
    return todos


# ═══════════════════════════════════════════════════════════════
# PARSER 1XBET
# ═══════════════════════════════════════════════════════════════

SESSION_1XBET = requests.Session()
BASE_1XBET = "https://1xbet.com.mx/service-api"

HEADERS_1XBET = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    "User-Agent": USER_AGENT,
    "Referer": "https://1xbet.com.mx/es/line",
    "x-requested-with": "XMLHttpRequest",
}


def _url_1xbet(path: str, params: dict[str, Any]) -> str:
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    return f"{BASE_1XBET}{path}?{urlencode(clean)}"


def _parsear_sports_arg(s: str | None) -> set[int] | None:
    if not s or norm_text(s) == "all":
        return None
    out = set()
    for part in re.split(r"[,;\s]+", s.strip()):
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            pass
    return out or None


def obtener_sports_1xbet(args) -> dict[int, str]:
    url = _url_1xbet("/LineFeed/GetSportsShortZip", {
        "lng": "es", "country": 120, "partner": 235, "virtualSports": "true",
        "gr": 669, "groupChamps": "true",
    })
    data = _http_get_json(SESSION_1XBET, url, HEADERS_1XBET, "1XBET Sports", args)

    sports: dict[int, str] = {}
    if isinstance(data, dict) and isinstance(data.get("Value"), list):
        for item in data["Value"]:
            if not isinstance(item, dict):
                continue
            sid = item.get("I")
            name = item.get("N") or item.get("E") or ""
            if isinstance(sid, int) and name:
                sports.setdefault(sid, str(name))

    if not sports:
        sports = {
            1: "Fútbol", 2: "Hockey sobre hielo", 3: "Baloncesto", 4: "Tenis", 5: "Béisbol",
            6: "Voleibol", 10: "Tenis de mesa", 13: "Fútbol americano", 16: "Bádminton",
            40: "eSports", 66: "Críquet", 85: "Rugby", 103: "Balonmano", 189: "UFC",
        }

    filtro = _parsear_sports_arg(args.sports)
    if filtro is not None:
        sports = {sid: name for sid, name in sports.items() if sid in filtro}

    if args.max_sports and args.max_sports > 0:
        sports = dict(list(sports.items())[:args.max_sports])

    print(f"  [1XBET] deportes a consultar: {len(sports)}")
    return sports


def _items_1xbet(evento: dict, include_alt_lines: bool) -> list[dict]:
    items: list[dict] = []
    for item in evento.get("E") or []:
        if isinstance(item, dict):
            it = dict(item)
            it["_src"] = "E"
            items.append(it)
    if include_alt_lines:
        for grupo in evento.get("AE") or []:
            if not isinstance(grupo, dict):
                continue
            for item in grupo.get("ME") or []:
                if isinstance(item, dict):
                    it = dict(item)
                    it["_src"] = "AE"
                    items.append(it)

    dedup: dict[tuple, dict] = {}
    priority = {"E": 0, "AE": 1}
    for it in items:
        key = (it.get("G"), it.get("T"), it.get("P"))
        old = dedup.get(key)
        if old is None or priority.get(it.get("_src"), 9) < priority.get(old.get("_src"), 9):
            dedup[key] = it
    return list(dedup.values())


def _parsear_mercados_1xbet(evento: dict, include_alt_lines: bool) -> dict[str, list[dict]]:
    mercados: dict[str, list[dict]] = defaultdict(list)
    items = _items_1xbet(evento, include_alt_lines)

    # Ganador 2 vías: G=1 con T=1 y T=3 sin empate T=2.
    g1_items = [it for it in items if it.get("G") == 1 and it.get("T") in (1, 2, 3)]
    hay_empate = any(it.get("T") == 2 for it in g1_items)
    if not hay_empate:
        by_t = {
            it.get("T"): it for it in g1_items
            if isinstance(it.get("C"), (int, float)) and it.get("C") > 1 and not it.get("B")
        }
        if 1 in by_t and 3 in by_t:
            home, away = by_t[1], by_t[3]
            mercados["ganador_2vias"].append(_bet("1xBet", evento.get("O1", "Local"), home["C"], american=home.get("CV"), side="home", source=f"1xBet:{home.get('_src')}", raw={"G":1,"T":1}, event_id=evento.get("I")))
            mercados["ganador_2vias"].append(_bet("1xBet", evento.get("O2", "Visitante"), away["C"], american=away.get("CV"), side="away", source=f"1xBet:{away.get('_src')}", raw={"G":1,"T":3}, event_id=evento.get("I")))

    for it in items:
        price = it.get("C")
        if not isinstance(price, (int, float)) or price <= 1 or it.get("B"):
            continue
        grupo = it.get("G")
        tipo = it.get("T")
        linea = it.get("P")
        src = it.get("_src", "E")

        if grupo == 17 and tipo in (9, 10) and isinstance(linea, (int, float)):
            lado = "over" if tipo == 9 else "under"
            mercados["total"].append(_bet(
                "1xBet", f"Más de {linea}" if lado == "over" else f"Menos de {linea}",
                price, american=it.get("CV"), side=lado, line=float(linea),
                source=f"1xBet:{src}", raw={"G":grupo,"T":tipo,"P":linea}, event_id=evento.get("I")
            ))
        elif grupo == 19 and tipo in (180, 181):
            yn = "YES" if tipo == 180 else "NO"
            mercados["ambos_marcan"].append(_bet(
                "1xBet", "Sí" if yn == "YES" else "No", price, american=it.get("CV"),
                yesno=yn, source=f"1xBet:{src}", raw={"G":grupo,"T":tipo}, event_id=evento.get("I")
            ))

    return {k: v for k, v in mercados.items() if v}


def obtener_1xbet(args) -> list[dict]:
    partidos: list[dict] = []
    vistos: set[Any] = set()
    sports = obtener_sports_1xbet(args)

    live_url = _url_1xbet("/LiveFeed/Get1x2_VZip", {
        "count": args.count_1xbet, "lng": "es", "gr": 669, "cfview": 2, "mode": 4,
        "country": 120, "partner": 235, "virtualSports": "true", "noFilterBlockEvent": "true",
    })
    endpoints = [("1XBET Live all", live_url, True, None)]

    for sid, sname in sports.items():
        url = _url_1xbet("/LineFeed/Get1x2_VZip", {
            "sports": sid, "count": args.count_1xbet, "lng": "es", "cfview": 2, "mode": 4,
            "country": 120, "partner": 235, "getEmpty": "true", "virtualSports": "true",
        })
        endpoints.append((f"1XBET Line {sid}:{sname}", url, False, sid))

    for nombre, url, es_live_endpoint, sid_endpoint in endpoints:
        data = _http_get_json(SESSION_1XBET, url, HEADERS_1XBET, nombre, args)
        if not isinstance(data, dict):
            continue
        if data.get("Success") is False:
            print(f"  [{nombre}] Success=false Error={data.get('Error')!r}")
            continue
        eventos = data.get("Value") or []
        if not isinstance(eventos, list):
            continue

        crudos = len(eventos)
        utiles = 0
        filtro_sports = set(sports.keys())

        for ev in eventos:
            if not isinstance(ev, dict):
                continue
            sid = ev.get("SI")
            if sid_endpoint is not None and sid != sid_endpoint:
                continue
            if sid_endpoint is None and filtro_sports and sid not in filtro_sports:
                continue

            event_id = ev.get("I") or (ev.get("O1"), ev.get("O2"), ev.get("S"), ev.get("L"))
            key_visto = ("live" if es_live_endpoint else "line", event_id)
            if key_visto in vistos:
                continue
            vistos.add(key_visto)

            eq1, eq2 = ev.get("O1") or "", ev.get("O2") or ""
            if not eq1 or not eq2:
                continue

            mercados = _parsear_mercados_1xbet(ev, args.include_alt_lines)
            if not mercados:
                continue

            utiles += 1
            partidos.append({
                "nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2,
                "liga": ev.get("L", ""), "deporte": ev.get("SN") or sports.get(sid, str(sid or "")),
                "sport_id": sid, "es_live": bool(es_live_endpoint), "casa": "1xBet",
                "mercados": mercados, "event_id": event_id, "start_ts": ev.get("S"),
            })

        print(f"  [{nombre}] eventos crudos={crudos} útiles={utiles}")
        if not es_live_endpoint:
            time.sleep(max(0.04, args.sleep_between_requests))

    print(f"  [1XBET] partidos parseados={len(partidos)}")
    return partidos


# ═══════════════════════════════════════════════════════════════
# PARSER RUSHBET / KAMBI
# ═══════════════════════════════════════════════════════════════

SESSION_RUSHBET = requests.Session()
HEADERS_RUSHBET = {
    "Accept": "application/json, text/plain, */*",
    "User-Agent": USER_AGENT,
    "Referer": "https://www.rushbet.mx/",
}

def _rushbet_url(path: str) -> str:
    params = {
        "lang": "es_MX", "market": "MX", "client_id": 200, "channel_id": 1,
        "ncid": int(time.time() * 1000), "useCombined": "true",
    }
    return f"https://us.offering-api.kambicdn.com/offering/v2018/rsimx/{path}?{urlencode(params)}"


def _kambi_decimal(odds: Any) -> float | None:
    if not isinstance(odds, (int, float)) or odds <= 1000:
        return None
    return float(odds) / 1000.0


def _line_kambi(line: Any) -> float | None:
    if isinstance(line, (int, float)):
        # Kambi normalmente manda 2500 = 2.5
        return float(line) / 1000.0 if abs(float(line)) > 100 else float(line)
    return None


def _parsear_mercados_kambi(casa: str, ev: dict, betoffers: list[dict]) -> dict[str, list[dict]]:
    mercados: dict[str, list[dict]] = defaultdict(list)
    home = ev.get("homeName") or ""
    away = ev.get("awayName") or ""

    for bo in betoffers or []:
        if not isinstance(bo, dict):
            continue
        outcomes = [o for o in bo.get("outcomes", []) or [] if isinstance(o, dict) and o.get("status") == "OPEN"]
        if not outcomes:
            continue
        crit = bo.get("criterion", {}) or {}
        bettype = bo.get("betOfferType", {}) or {}
        crit_label = f"{crit.get('label','')} {crit.get('englishLabel','')}".strip()
        botype = f"{bettype.get('name','')} {bettype.get('englishName','')}".strip()
        crit_norm = norm_text(crit_label)
        botype_norm = norm_text(botype)

        # Ganador 2 vías: dos outcomes, sin empate, participantes local/visitante.
        if len(outcomes) == 2 and not any(o.get("type") == "OT_CROSS" or _label_es_empate(o.get("label","")) for o in outcomes):
            is_match = any(k in crit_norm + " " + botype_norm for k in ["partido", "match", "ganador", "winner", "money"])
            if is_match:
                for o in outcomes:
                    dec = _kambi_decimal(o.get("odds"))
                    if not dec:
                        continue
                    typ = o.get("type")
                    label = o.get("participant") or o.get("label") or ""
                    if typ == "OT_ONE" or similitud(label, home) >= similitud(label, away):
                        side = "home"
                        label2 = home or label
                    else:
                        side = "away"
                        label2 = away or label
                    mercados["ganador_2vias"].append(_bet(
                        casa, label2, dec, american=o.get("oddsAmerican"), side=side,
                        source=f"{casa}:Kambi", raw={"bo": bo.get("id"), "outcome": o.get("id")},
                        event_id=ev.get("id"),
                    ))

        # Total principal / Over Under.
        if "over under" in botype_norm or "mas menos" in botype_norm or "total" in crit_norm:
            for o in outcomes:
                dec = _kambi_decimal(o.get("odds"))
                if not dec:
                    continue
                typ = o.get("type")
                line = _line_kambi(o.get("line"))
                if typ not in ("OT_OVER", "OT_UNDER") or line is None:
                    continue
                lado = "over" if typ == "OT_OVER" else "under"
                mercados["total"].append(_bet(
                    casa, f"Más de {line}" if lado == "over" else f"Menos de {line}",
                    dec, american=o.get("oddsAmerican"), side=lado, line=float(line),
                    source=f"{casa}:Kambi", raw={"bo": bo.get("id"), "outcome": o.get("id")},
                    event_id=ev.get("id"),
                ))

        # Ambos marcan si aparece claro.
        if "both teams to score" in crit_norm or "ambos" in crit_norm and "marc" in crit_norm:
            for o in outcomes:
                dec = _kambi_decimal(o.get("odds"))
                yn = _parsear_yesno(o.get("label") or o.get("englishLabel") or "")
                if dec and yn:
                    mercados["ambos_marcan"].append(_bet(
                        casa, "Sí" if yn == "YES" else "No", dec, american=o.get("oddsAmerican"),
                        yesno=yn, source=f"{casa}:Kambi", raw={"bo": bo.get("id"), "outcome": o.get("id")},
                        event_id=ev.get("id"),
                    ))

    return {k: v for k, v in mercados.items() if v}


def obtener_rushbet(args) -> list[dict]:
    url = _rushbet_url("listView/all.json")
    data = _http_get_json(SESSION_RUSHBET, url, HEADERS_RUSHBET, "RUSHBET Kambi all", args)
    partidos: list[dict] = []
    if not isinstance(data, dict):
        return partidos

    eventos = data.get("events") or []
    crudos = len(eventos)
    utiles = 0

    for wrapper in eventos:
        if not isinstance(wrapper, dict):
            continue
        ev = wrapper.get("event") or {}
        if not isinstance(ev, dict):
            continue
        eq1, eq2 = ev.get("homeName") or "", ev.get("awayName") or ""
        if not eq1 or not eq2:
            continue
        mercados = _parsear_mercados_kambi("Rushbet", ev, wrapper.get("betOffers") or [])
        if not mercados:
            continue
        path = ev.get("path") or []
        deporte = path[0].get("name") if path and isinstance(path[0], dict) else ev.get("sport", "")
        liga = ev.get("group", "")
        state = norm_text(ev.get("state", ""))
        utiles += 1
        partidos.append({
            "nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2,
            "liga": liga, "deporte": deporte, "sport_id": ev.get("sport"),
            "es_live": state == "started", "casa": "Rushbet", "mercados": mercados,
            "event_id": ev.get("id"), "start": ev.get("start"),
        })

    print(f"  [RUSHBET] eventos crudos={crudos} útiles={utiles} | partidos parseados={len(partidos)}")
    return partidos


# ═══════════════════════════════════════════════════════════════
# PARSER BETWAY
# ═══════════════════════════════════════════════════════════════

SESSION_BETWAY = requests.Session()
HEADERS_BETWAY = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "User-Agent": USER_AGENT,
    "Referer": "https://betway.mx/mx/es-mx/sports",
    "Origin": "https://betway.mx",
}

BETWAY_API = "https://betway.mx/mx/services/api/events/v2"

BETWAY_MARKET_CNAMES = [
    # 2 vías
    "match-winner", "money-line", "basketball-match-winner", "match-winner--ot-and-so-incl-",
    # fútbol 3 vías se usa solo para NO crear 2 vías, pero puede servir para totales si aparece
    "win-draw-win",
    # totales principales
    "total-points", "basketball-total-points", "baseball-total-runs",
    "ice-hockey-total-goals", "total-goals", "total-goals---0", "-total-goals---1-5",
    "-total-points---0",
    # ambos marcan
    "both-teams-to-score",
]

DEFAULT_BETWAY_CATEGORIES = [
    "soccer", "basketball", "tennis", "baseball", "ice-hockey", "american-football",
    "volleyball", "table-tennis", "handball", "cricket", "rugby-union", "rugby-league",
    "darts", "badminton", "futsal", "esports", "boxing",
]


def _betway_base_payload() -> dict:
    return {
        "BrandId": 3, "LanguageId": 26, "TerritoryId": 143, "TerritoryCode": "MX",
        "ClientTypeId": 1, "JurisdictionId": 7, "ClientIntegratorId": 1,
        "CorrelationId": str(uuid.uuid4()),
    }


def _betway_post(endpoint: str, payload: dict, nombre: str, args) -> Any | None:
    full = _betway_base_payload()
    full.update(payload)
    return _http_post_json(SESSION_BETWAY, f"{BETWAY_API}/{endpoint}", HEADERS_BETWAY, full, nombre, args)


def _betway_categories(args) -> list[str]:
    if args.betway_categories and norm_text(args.betway_categories) != "all":
        return [x.strip() for x in re.split(r"[,;\s]+", args.betway_categories) if x.strip()]
    return DEFAULT_BETWAY_CATEGORIES


def _parsear_mercados_betway(casa: str, event: dict, markets: list[dict], outcomes_by_market: dict[Any, list[dict]]) -> dict[str, list[dict]]:
    mercados: dict[str, list[dict]] = defaultdict(list)
    eq1 = event.get("HomeTeamName") or ""
    eq2 = event.get("AwayTeamName") or ""

    for m in markets:
        if not isinstance(m, dict) or m.get("IsSuspended"):
            continue
        mid = m.get("Id")
        market_cname = norm_text(m.get("MarketCName") or m.get("TypeCName") or m.get("Title") or "")
        title = str(m.get("Title") or m.get("MarketCName") or "")
        outs = [o for o in outcomes_by_market.get(mid, []) if o.get("IsDisplay") and o.get("IsActive") and isinstance(o.get("OddsDecimal"), (int, float)) and o.get("OddsDecimal") > 1]
        if not outs:
            continue

        # Ganador 2 vías conservador: dos outcomes, mercado de ganador, sin empate.
        if len(outs) == 2 and any(k in market_cname for k in ["match winner", "money line", "basketball match winner", "to win"]):
            if not any(_label_es_empate(o.get("BetName","")) or _label_es_empate(o.get("CouponName","")) for o in outs):
                for o in outs:
                    lab = o.get("BetName") or o.get("CouponName") or ""
                    if norm_text(o.get("CouponName")) in {"local", "home"} or similitud(lab, eq1) >= similitud(lab, eq2):
                        side = "home"
                        label = eq1 or lab
                    else:
                        side = "away"
                        label = eq2 or lab
                    mercados["ganador_2vias"].append(_bet(
                        casa, label, float(o["OddsDecimal"]), side=side, source=f"{casa}:events/v2",
                        raw={"market": mid, "outcome": o.get("Id"), "MarketCName": m.get("MarketCName")},
                        event_id=event.get("Id"), marketId=mid, outcomeId=o.get("Id"),
                    ))

        # Total: outcomes Más de / Menos de con Handicap.
        if any(k in market_cname for k in ["total", "goals", "points", "runs"]):
            for o in outs:
                label_raw = str(o.get("BetName") or o.get("CouponName") or "")
                line = o.get("Handicap")
                if not isinstance(line, (int, float)):
                    # Betway a veces solo lo pone en HandicapDisplay
                    parsed = _RE_LINEA.search(str(o.get("HandicapDisplay") or "").replace(",", "."))
                    line = float(parsed.group(1)) if parsed else None
                if line is None:
                    continue
                s = norm_text(label_raw + " " + str(o.get("CouponName") or ""))
                if any(k in s for k in ["mas", "mayor", "over"]):
                    lado = "over"
                elif any(k in s for k in ["menos", "menor", "under"]):
                    lado = "under"
                else:
                    continue
                mercados["total"].append(_bet(
                    casa, f"Más de {line}" if lado == "over" else f"Menos de {line}",
                    float(o["OddsDecimal"]), side=lado, line=float(line), source=f"{casa}:events/v2",
                    raw={"market": mid, "outcome": o.get("Id"), "MarketCName": m.get("MarketCName")},
                    event_id=event.get("Id"), marketId=mid, outcomeId=o.get("Id"),
                ))

        # Ambos marcan.
        if "both teams to score" in market_cname or ("ambos" in market_cname and "marc" in market_cname):
            for o in outs:
                yn = _parsear_yesno(o.get("BetName") or o.get("CouponName") or "")
                if yn:
                    mercados["ambos_marcan"].append(_bet(
                        casa, "Sí" if yn == "YES" else "No", float(o["OddsDecimal"]), yesno=yn,
                        source=f"{casa}:events/v2", raw={"market": mid, "outcome": o.get("Id"), "MarketCName": m.get("MarketCName")},
                        event_id=event.get("Id"), marketId=mid, outcomeId=o.get("Id"),
                    ))

    return {k: v for k, v in mercados.items() if v}


def obtener_betway(args) -> list[dict]:
    cats = _betway_categories(args)
    if args.max_betway_categories and args.max_betway_categories > 0:
        cats = cats[:args.max_betway_categories]

    print(f"  [BETWAY] categorías a consultar: {len(cats)}")
    event_ids: dict[int, dict] = {}
    group_count = 0

    # 1) Top groups por categoría
    for cat in cats:
        data = _betway_post("GetTopGroups", {
            "GroupLimit": args.max_betway_groups,
            "CategoryCName": cat,
            "SportsOrderingAreaId": 3,
        }, f"BETWAY TopGroups {cat}", args)
        if not isinstance(data, dict) or not data.get("Success"):
            continue

        for g in data.get("Groups", []) or []:
            if group_count >= args.max_betway_total_groups:
                break
            group_count += 1
            gname = g.get("GroupCName")
            sub = g.get("SubCategoryCName")
            if not gname or not sub:
                continue
            gd = _betway_post("GetGroup", {
                "GroupCName": gname, "CategoryCName": cat, "SubCategoryCName": sub,
                "PremiumOnly": False,
            }, f"BETWAY Group {cat}/{gname}", args)
            if not isinstance(gd, dict) or not gd.get("Success"):
                continue
            for es in gd.get("EventSummaries", []) or []:
                eid = es.get("EventId")
                if isinstance(eid, int) and not es.get("IsOutright"):
                    event_ids.setdefault(eid, {"cat": cat})
            time.sleep(max(0.03, args.sleep_between_requests))
        if group_count >= args.max_betway_total_groups:
            break

    ids = list(event_ids.keys())
    print(f"  [BETWAY] eventos a pedir mercados={len(ids)}")
    if not ids:
        return []

    partidos: list[dict] = []
    for i in range(0, len(ids), args.betway_batch_size):
        batch = ids[i:i + args.betway_batch_size]
        data = _betway_post("GetEventsWithMultipleMarkets", {
            "EventMarketSets": [{"EventIds": batch, "MarketCNames": BETWAY_MARKET_CNAMES}],
            "ScoreboardRequest": {"IncidentRequest": {}, "ScoreboardType": 3},
        }, f"BETWAY Events {i//args.betway_batch_size+1}", args)
        if not isinstance(data, dict) or not data.get("Success"):
            continue

        events = data.get("Events", []) or []
        markets = data.get("Markets", []) or []
        outcomes = data.get("Outcomes", []) or []
        markets_by_event: dict[Any, list[dict]] = defaultdict(list)
        outcomes_by_market: dict[Any, list[dict]] = defaultdict(list)

        for m in markets:
            if isinstance(m, dict):
                markets_by_event[m.get("EventId")].append(m)
        for o in outcomes:
            if isinstance(o, dict):
                outcomes_by_market[o.get("MarketId")].append(o)

        utiles = 0
        for ev in events:
            if not isinstance(ev, dict):
                continue
            eq1, eq2 = ev.get("HomeTeamName") or "", ev.get("AwayTeamName") or ""
            if not eq1 or not eq2:
                continue
            mercados = _parsear_mercados_betway("Betway", ev, markets_by_event.get(ev.get("Id"), []), outcomes_by_market)
            if not mercados:
                continue
            utiles += 1
            partidos.append({
                "nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2,
                "liga": ev.get("GroupName") or "", "deporte": ev.get("CategoryName") or ev.get("CategoryCName") or "",
                "sport_id": ev.get("CategoryCName"), "es_live": bool(ev.get("IsLive")),
                "casa": "Betway", "mercados": mercados, "event_id": ev.get("Id"),
                "start": ev.get("Milliseconds"),
            })
        print(f"  [BETWAY batch {i//args.betway_batch_size+1}] eventos={len(events)} útiles={utiles}")
        time.sleep(max(0.05, args.sleep_between_requests))

    print(f"  [BETWAY] partidos parseados={len(partidos)}")
    return partidos


# ═══════════════════════════════════════════════════════════════
# ARBITRAJE MULTICASA
# ═══════════════════════════════════════════════════════════════

def _clusterizar_eventos(eventos: list[dict]) -> list[list[dict]]:
    clusters: list[list[dict]] = []
    for ev in eventos:
        metido = False
        for cl in clusters:
            # Compara contra hasta 3 representantes para reducir falsos empates.
            reps = cl[:3]
            if any(equipos_compatibles(ev, rep) for rep in reps):
                cl.append(ev)
                metido = True
                break
        if not metido:
            clusters.append([ev])
    return [c for c in clusters if len({x.get("casa") for x in c}) >= 2]


def _mejor_par(cands_a: list[dict], cands_b: list[dict]) -> tuple[dict, dict, float] | None:
    a_sorted = sorted(cands_a, key=lambda x: float(x.get("price", 0)), reverse=True)
    b_sorted = sorted(cands_b, key=lambda x: float(x.get("price", 0)), reverse=True)
    best = None
    for a in a_sorted:
        for b in b_sorted:
            if a.get("casa") == b.get("casa"):
                continue
            margen = calcular_margen([float(a["price"]), float(b["price"])])
            cand = (a, b, margen)
            if best is None or margen < best[2]:
                best = cand
    return best


def _representante_cluster(cluster: list[dict]) -> dict:
    # Usa el evento con nombre más largo/explicativo como representante.
    return sorted(cluster, key=lambda x: len(x.get("nombre", "")), reverse=True)[0]


# ──────────────────────────────────────────────
# VALIDACIÓN FINAL DE EXCLUSIVIDAD
# ──────────────────────────────────────────────

def _norm_txt(x: Any) -> str:
    """Normaliza texto para comparar selecciones sin acentos ni signos."""
    import unicodedata
    s = str(x or '').strip().lower()
    s = unicodedata.normalize('NFKD', s)
    s = ''.join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r'[^a-z0-9]+', ' ', s).strip()
    return re.sub(r'\s+', ' ', s)


def _op_es_excluyente(op: dict) -> tuple[bool, str]:
    """
    Verificación de seguridad antes de avisar.
    En arbitraje de 2 vías, las dos selecciones deben ser opuestas.
    Si el texto visible de ambas selecciones es el mismo, se descarta.
    """
    apuestas = op.get('apuestas') or []
    tipo = op.get('tipo_std')
    if len(apuestas) != 2:
        return False, f"requiere exactamente 2 apuestas y tiene {len(apuestas)}"

    a, b = apuestas
    if a.get('casa') == b.get('casa'):
        return False, "ambas cuotas vienen de la misma casa"

    label_a = _norm_txt(a.get('label') or a.get('name') or a.get('selection') or '')
    label_b = _norm_txt(b.get('label') or b.get('name') or b.get('selection') or '')
    if label_a and label_b and label_a == label_b:
        return False, f"misma selección visible: {a.get('label')}"

    if tipo == 'total':
        side_a, side_b = a.get('side'), b.get('side')
        if {side_a, side_b} != {'over', 'under'}:
            return False, f"total no tiene lados opuestos: {side_a} vs {side_b}"
        line_a, line_b = a.get('line'), b.get('line')
        if not isinstance(line_a, (int, float)) or not isinstance(line_b, (int, float)):
            return False, "total sin línea numérica clara"
        if abs(float(line_a) - float(line_b)) > 1e-9:
            return False, f"líneas distintas: {line_a} vs {line_b}"
        return True, "ok"

    if tipo == 'ambos_marcan':
        ya, yb = a.get('yesno'), b.get('yesno')
        if {ya, yb} != {'YES', 'NO'}:
            return False, f"ambos marcan no tiene SI/NO opuestos: {ya} vs {yb}"
        return True, "ok"

    if tipo == 'ganador_2vias':
        side_a, side_b = a.get('side'), b.get('side')
        if {side_a, side_b} != {'home', 'away'}:
            return False, f"ganador 2 vías no tiene home/away opuestos: {side_a} vs {side_b}"
        if label_a and label_b and label_a == label_b:
            return False, f"mismo competidor visible: {a.get('label')}"
        return True, "ok"

    return False, f"tipo de mercado no validado como 2 vías: {tipo}"


def _filtrar_oportunidades_excluyentes(oportunidades: list[dict]) -> list[dict]:
    buenas = []
    descartadas = 0
    for op in oportunidades:
        ok, razon = _op_es_excluyente(op)
        if ok:
            buenas.append(op)
        else:
            descartadas += 1
            apuestas = op.get('apuestas') or []
            desc = ' | '.join(
                f"{x.get('casa')}:{x.get('label')}@{x.get('price')} side={x.get('side')} yesno={x.get('yesno')} line={x.get('line')}"
                for x in apuestas
            )
            print(f"  [DESCARTADA NO EXCLUYENTE] {op.get('tipo_std')} — {razon} — {desc}")
    if descartadas:
        print(f"  [VALIDACIÓN] {descartadas} oportunidad(es) descartada(s) por no ser excluyentes.")
    return buenas


def buscar_arbitraje_multicasa(eventos: list[dict]) -> list[dict]:
    oportunidades: list[dict] = []
    clusters = _clusterizar_eventos(eventos)
    print(f"  [MATCHING] clusters con 2+ casas: {len(clusters)}")

    for cl in clusters:
        rep = _representante_cluster(cl)
        casas = sorted({x.get("casa") for x in cl})

        mercados_presentes = set()
        for ev in cl:
            mercados_presentes.update(ev.get("mercados", {}).keys())

        for tipo in mercados_presentes:
            apuestas = []
            for ev in cl:
                for b in ev.get("mercados", {}).get(tipo, []) or []:
                    bb = dict(b)
                    bb.setdefault("evento_nombre", ev.get("nombre"))
                    bb.setdefault("liga", ev.get("liga"))
                    bb.setdefault("deporte", ev.get("deporte"))
                    bb.setdefault("event_id", ev.get("event_id"))
                    apuestas.append(bb)

            if tipo == "total":
                by_line: dict[float, dict[str, list[dict]]] = defaultdict(lambda: {"over": [], "under": []})
                for b in apuestas:
                    side = b.get("side")
                    line = b.get("line")
                    if side in ("over", "under") and isinstance(line, (int, float)):
                        by_line[float(line)][side].append(b)

                for line, sides in by_line.items():
                    par = _mejor_par(sides["over"], sides["under"])
                    if not par:
                        continue
                    over, under, margen = par
                    if margen <= MAX_LOSS_PCT:
                        op = {
                            "cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo,
                            "etiqueta": f"Total {line}", "linea": line, "margen": margen,
                            "apuestas": [over, under], "outcomes": ["Más", "Menos"],
                        }
                        oportunidades.append(op)

            elif tipo == "ambos_marcan":
                yes = [b for b in apuestas if b.get("yesno") == "YES"]
                no = [b for b in apuestas if b.get("yesno") == "NO"]
                par = _mejor_par(yes, no)
                if par:
                    a, b, margen = par
                    if margen <= MAX_LOSS_PCT:
                        oportunidades.append({
                            "cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo,
                            "etiqueta": "Ambos marcan", "linea": None, "margen": margen,
                            "apuestas": [a, b], "outcomes": ["Sí", "No"],
                        })

            elif tipo == "ganador_2vias":
                home = [b for b in apuestas if b.get("side") == "home"]
                away = [b for b in apuestas if b.get("side") == "away"]
                par = _mejor_par(home, away)
                if par:
                    a, b, margen = par
                    if margen <= MAX_LOSS_PCT:
                        oportunidades.append({
                            "cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo,
                            "etiqueta": "Ganador 2 vías", "linea": None, "margen": margen,
                            "apuestas": [a, b], "outcomes": [rep.get("eq1", "Local"), rep.get("eq2", "Visitante")],
                        })

    oportunidades = _filtrar_oportunidades_excluyentes(oportunidades)
    oportunidades.sort(key=lambda op: op["margen"])
    return oportunidades


# ═══════════════════════════════════════════════════════════════
# MENSAJES / TELEGRAM FINAL
# ═══════════════════════════════════════════════════════════════

def _html_escape(x: Any) -> str:
    import html
    return html.escape(str(x or ''), quote=False)


def _signo_dinero(x: float) -> str:
    return f"+${x:.2f}" if x >= 0 else f"-${abs(x):.2f}"


def msg_oportunidad_simple(op: dict, args) -> str:
    """Mensaje compacto e intuitivo para Telegram, sin ejemplo de apuesta."""
    margen = float(op["margen"])
    rep = op["rep"]
    apuestas = op["apuestas"]
    precios = [float(a["price"]) for a in apuestas]
    resultado_pct = calcular_resultado_pct(precios)

    mercado = NOMBRE_MERCADO.get(op["tipo_std"], op["tipo_std"])
    live = "🔴 En vivo" if any(e.get("es_live") for e in op["cluster"]) else "⏰ Prematch"

    if resultado_pct > 0:
        titulo = "🚨 <b>ARBITRAJE REAL</b>"
        resumen = f"✅ Se gana aprox.: <b>{resultado_pct:.2f}%</b>"
        margen_txt = f"Ventaja matemática: <b>{abs(margen):.2f}%</b>"
    else:
        titulo = "⚠️ <b>CASI ARBITRAJE</b>"
        resumen = f"⚠️ Se pierde aprox.: <b>{abs(resultado_pct):.2f}%</b>"
        margen_txt = f"Margen de pérdida: <b>{abs(margen):.2f}%</b>"

    lineas = []
    for i, a in enumerate(apuestas, start=1):
        casa = _html_escape(a.get("casa", ""))
        label = _html_escape(a.get("label", ""))
        cuota = _html_escape(_fmt_cuota(a.get("price"), a.get("american")))
        lineas.append(
            f"{i}) <b>{casa}</b>\n"
            f"   Selección: <b>{label}</b>\n"
            f"   Cuota: <b>{cuota}</b>"
        )

    casas = ", ".join(sorted({_html_escape(a.get("casa", "")) for a in apuestas if a.get("casa")}))

    return (
        f"{titulo}\n"
        f"{resumen}\n"
        f"📉 {margen_txt}\n\n"
        f"🏟️ <b>{_html_escape(rep.get('deporte',''))}</b> | {live}\n"
        f"⚔️ <b>{_html_escape(rep.get('nombre',''))}</b>\n"
        f"🏆 {_html_escape(rep.get('liga',''))}\n"
        f"🏠 Casas: {_html_escape(casas)}\n\n"
        f"📊 Mercado: <b>{_html_escape(mercado)}</b>\n"
        f"📌 Línea: <b>{_html_escape(op.get('etiqueta',''))}</b>\n\n"
        f"✅ <b>Cuotas encontradas</b>\n"
        + "\n\n".join(lineas)
        + "\n\n⚠️ Confirma manualmente que sea el mismo evento, la misma línea y que las cuotas sigan vigentes."
    )


def enviar_telegram(msg: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("  [TELEGRAM] Token o chat_id no configurado; no se envía.")
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=12,
        )
        if r.status_code != 200:
            print(f"  [TELEGRAM ERROR] {r.status_code}: {r.text[:250]}")
            return False
        return True
    except Exception as ex:
        print(f"  [TELEGRAM ERROR] {ex}")
        return False


def mostrar_muestra(nombre: str, partidos: list[dict], n: int = 8) -> None:
    print(f"\n  [{nombre}] muestra:")
    if not partidos:
        print("    - sin partidos")
        return
    for p in partidos[:n]:
        mercados = ", ".join(sorted(p.get("mercados", {}).keys()))
        print(f"    - [{p.get('deporte','')}] {p['nombre']} | mercados: {mercados}")
    if len(partidos) > n:
        print(f"    ... y {len(partidos) - n} más")


# ═══════════════════════════════════════════════════════════════
# MAIN — TELEGRAM + CMD
# ═══════════════════════════════════════════════════════════════

def obtener_eventos_por_provider(provider: str, args) -> list[dict]:
    p = provider.lower().strip()
    if p == "playdoit":
        return obtener_altenar("Playdoit", "playdoit2", "https://www.playdoit.mx/", COOKIE_PLAYDOIT, args)
    if p == "winpot":
        return obtener_altenar("Winpot", "winpot.mx", "https://www.winpot.mx/", "", args)
    if p in ("1xbet", "xbet"):
        return obtener_1xbet(args)
    if p == "rushbet":
        return obtener_rushbet(args)
    if p == "betway":
        return obtener_betway(args)
    if p == "caliente":
        return obtener_caliente(args)
    print(f"  [WARN] proveedor desconocido: {provider}")
    return []


def _texto_resultado_margen(margen: float, resultado_pct: float | None = None) -> str:
    if resultado_pct is None:
        resultado_pct = -margen
    if resultado_pct > 0:
        return f"ARBITRAJE REAL | se gana aprox. {resultado_pct:.2f}%"
    return f"CASI ARBITRAJE | se pierde aprox. {abs(resultado_pct):.2f}%"


def _clave_oportunidad(op: dict) -> str:
    rep = op.get("rep", {})
    partes = [
        norm_text(rep.get("deporte", "")),
        norm_text(rep.get("nombre", "")),
        norm_text(op.get("tipo_std", "")),
        norm_text(op.get("etiqueta", "")),
    ]
    # Incluye casas, selecciones y cuotas para reenviar si la oportunidad cambia realmente.
    for a in op.get("apuestas", []):
        partes.extend([
            norm_text(a.get("casa", "")),
            norm_text(a.get("label", "")),
            str(round(float(a.get("price", 0)), 3)),
        ])
    return "__".join(partes)


def imprimir_oportunidad_resumida(op: dict, idx: int, args) -> None:
    rep = op["rep"]
    margen = float(op["margen"])
    precios = [float(a["price"]) for a in op["apuestas"]]
    resultado_pct = calcular_resultado_pct(precios)
    mercado = NOMBRE_MERCADO.get(op["tipo_std"], op["tipo_std"])
    estado = "EN VIVO" if any(e.get("es_live") for e in op["cluster"]) else "Prematch"

    print("\n" + "-" * 90)
    print(f"#{idx} | {_texto_resultado_margen(margen, resultado_pct)}")
    print(f"{rep.get('deporte','')} | {estado} | {rep.get('nombre','')}")
    print(f"Liga: {rep.get('liga','')}")
    margen_txt = f"ventaja {abs(margen):.2f}%" if resultado_pct > 0 else f"pérdida {abs(margen):.2f}%"
    print(f"Mercado: {mercado} | Línea: {op.get('etiqueta','')} | {margen_txt}")
    for i, a in enumerate(op["apuestas"], start=1):
        print(f"  {i}) {a.get('casa','')} | {a.get('label','')} | cuota {_fmt_cuota(a.get('price'), a.get('american'))}")


def imprimir_resumen_casas(conteo: dict[str, int], todos: list[dict]) -> None:
    print("\n" + "=" * 90)
    print("RESUMEN")
    print("=" * 90)
    for p, n in conteo.items():
        print(f"  - {p}: {n} eventos útiles")
    print(f"  TOTAL eventos útiles: {len(todos)}")

    por_casa: dict[str, Counter] = defaultdict(Counter)
    for ev in todos:
        casa = ev.get("casa", "")
        for m in ev.get("mercados", {}).keys():
            por_casa[casa][m] += 1
    print("\nMercados leídos:")
    for casa, counter in sorted(por_casa.items()):
        detalles = ", ".join(f"{k}={v}" for k, v in sorted(counter.items()))
        print(f"  - {casa}: {detalles}")


def una_vuelta(args, enviados: set[str]) -> None:
    ahora = datetime.now().strftime("%H:%M:%S")
    print(f"\n[{ahora}] Escaneando cuotas | umbral <= {MAX_LOSS_PCT:.2f}% | Telegram: {'sí' if not args.no_telegram else 'no'}")

    providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    todos: list[dict] = []
    conteo: dict[str, int] = {}

    for p in providers:
        print(f"\n{'='*22} {p.upper()} {'='*22}")
        try:
            eventos = obtener_eventos_por_provider(p, args)
        except Exception as ex:
            print(f"  [{p.upper()}] ERROR no controlado: {type(ex).__name__}: {ex}")
            eventos = []
        conteo[p] = len(eventos)
        todos.extend(eventos)
        if args.show_samples:
            mostrar_muestra(p.upper(), eventos)
        time.sleep(max(0.03, args.sleep_between_providers))

    imprimir_resumen_casas(conteo, todos)

    oportunidades = buscar_arbitraje_multicasa(todos)
    print(f"\nMercados encontrados antes de revalidar Playdoit: {len(oportunidades)}")
    oportunidades = revalidar_oportunidades_playdoit(oportunidades, args)
    print(f"Mercados encontrados dentro del rango: {len(oportunidades)}")

    if not oportunidades:
        print("Sin oportunidades dentro del rango configurado.")
        return

    nuevas_enviadas = 0
    for idx, op in enumerate(oportunidades[:args.max_results], start=1):
        imprimir_oportunidad_resumida(op, idx, args)

        if args.no_telegram:
            continue

        clave = _clave_oportunidad(op)
        if clave in enviados:
            continue
        if nuevas_enviadas >= args.max_telegram_per_round:
            continue

        msg = msg_oportunidad_simple(op, args)
        if enviar_telegram(msg):
            enviados.add(clave)
            guardar_estado(enviados)
            nuevas_enviadas += 1
            print("  ✅ Notificación enviada a Telegram")

    if not args.no_telegram:
        if nuevas_enviadas == 0:
            print("\nTelegram: no hubo oportunidades nuevas para enviar.")
        else:
            print(f"\nTelegram: {nuevas_enviadas} oportunidad(es) nueva(s) enviada(s).")


def main() -> None:
    global MAX_LOSS_PCT
    parser = argparse.ArgumentParser(description="Bot multicasa con notificación simple a Telegram cada 30 segundos")
    parser.add_argument("--once", action="store_true", help="Ejecutar una sola vuelta y salir")
    parser.add_argument("--intervalo", type=int, default=30, help="Segundos entre cálculos de cuotas. Default: 30")
    parser.add_argument("--providers", default="winpot,teammexico,1xbet,22bet,rushbet,betway,caliente,betcris,betsson,888sport,sportium,ggbet,codere,novibet", help="Casas: playdoit,winpot,teammexico,1xbet,22bet,rushbet,betway,caliente,betcris,betsson,888sport,sportium,ggbet,codere,novibet. Playdoit sigue fuera por defecto.")
    parser.add_argument("--debug", action="store_true", help="Imprimir más detalle")
    parser.add_argument("--debug-body", action="store_true", help="Imprimir primeros caracteres de respuestas")
    parser.add_argument("--max-results", type=int, default=20, help="Máximo de oportunidades a mostrar en CMD por vuelta")
    parser.add_argument("--max-telegram-per-round", type=int, default=8, help="Máximo de notificaciones nuevas por vuelta")
    parser.add_argument("--max-loss", type=float, default=2.0, help="Margen máximo permitido. Ej: 2.0")
    parser.add_argument("--show-samples", action="store_true", help="Mostrar muestra de eventos por casa")
    parser.add_argument("--no-telegram", action="store_true", help="No enviar Telegram; solo mostrar en CMD")
    parser.add_argument("--clear-state", action="store_true", help="Borrar historial de oportunidades ya enviadas")

    # 1xBet
    parser.add_argument("--include-alt-lines", action="store_true", help="Incluir líneas alternativas AE/ME de 1xBet")
    parser.add_argument("--include-altenar-alt-markets", action="store_true", help="Incluir mercados alternativos isAlt de Playdoit/Winpot. Por defecto se excluyen para evitar cuotas que no aparecen en la vista principal.")
    parser.add_argument("--no-revalidar-playdoit", action="store_true", help="Desactiva la revalidación de Playdoit con GetEventsById. No recomendado si Playdoit muestra momios diferentes.")
    parser.add_argument("--allow-playdoit-alerts", action="store_true", help="Permitir que Playdoit entre en alertas. Por defecto se bloquea para evitar momios que no coinciden con la página.")
    parser.add_argument("--sports", default="all", help="Deportes 1xBet: all o IDs separados por coma. Ej: 1,3,4,5")
    parser.add_argument("--max-sports", type=int, default=0, help="Limitar cantidad de deportes 1xBet. 0 = sin límite")
    parser.add_argument("--count-1xbet", type=int, default=COUNT_1XBET_DEFAULT, help="Eventos por deporte en 1xBet")

    # Caliente
    parser.add_argument("--caliente-pages", default=CALIENTE_DEFAULT_PAGES, help="Páginas/deportes de Caliente separados por coma. Ej: Tenis,Futbol,Basquetbol")
    parser.add_argument("--max-caliente-pages", type=int, default=0, help="Limitar páginas de Caliente. 0 = sin límite")

    # Betway
    parser.add_argument("--betway-categories", default="all", help="Categorías Betway: all o lista separada por coma")
    parser.add_argument("--max-betway-categories", type=int, default=0, help="Limitar categorías Betway. 0 = sin límite")
    parser.add_argument("--max-betway-groups", type=int, default=8, help="Top groups por categoría Betway")
    parser.add_argument("--max-betway-total-groups", type=int, default=45, help="Límite total de ligas Betway por vuelta")
    parser.add_argument("--betway-batch-size", type=int, default=60, help="Eventos por batch en Betway")

    parser.add_argument("--sleep-between-requests", type=float, default=0.12, help="Pausa entre requests internos")
    parser.add_argument("--sleep-between-providers", type=float, default=0.25, help="Pausa entre casas")
    args = parser.parse_args()

    MAX_LOSS_PCT = float(args.max_loss)

    if args.intervalo < 30:
        print("Intervalo menor a 30s no recomendado; se ajusta a 30s.")
        args.intervalo = 30

    if args.clear_state:
        guardar_estado(set())
        print("Historial de oportunidades enviadas borrado.")

    enviados = cargar_estado()

    print("=" * 90)
    print("BOT MULTICASA — TELEGRAM FINAL")
    print(f"Proveedores: {args.providers}")
    print(f"Umbral: margen <= {MAX_LOSS_PCT:.2f}%")
    print(f"Modo: {'una sola vuelta' if args.once else 'continuo'} | Intervalo: {args.intervalo}s")
    print(f"Telegram: {'desactivado' if args.no_telegram else 'activado'}")
    print(f"Token Telegram detectado: {'sí' if TELEGRAM_TOKEN else 'no'} | Chat ID detectado: {'sí' if TELEGRAM_CHAT_ID else 'no'}")
    print(f"Cookie Playdoit detectada: {'sí' if COOKIE_PLAYDOIT else 'no'}")
    print(f"Oportunidades ya registradas: {len(enviados)}")
    print("=" * 90)

    while True:
        una_vuelta(args, enviados)
        if args.once:
            break
        time.sleep(args.intervalo)

# ═══════════════════════════════════════════════════════════════
# OVERRIDES V6 — LÓGICA ESTRICTA DE MERCADO / PARTICIPANTE
# ═══════════════════════════════════════════════════════════════

def _v6_texto_limpio(x: Any) -> str:
    return norm_equipo(str(x or ""))


def _v6_tokens(x: Any) -> set[str]:
    return {t for t in _v6_texto_limpio(x).split() if len(t) >= 2}


def _v6_score_nombre(a: Any, b: Any) -> float:
    """Score más duro que SequenceMatcher: combina ratio y coincidencia de tokens."""
    na, nb = _v6_texto_limpio(a), _v6_texto_limpio(b)
    if not na or not nb:
        return 0.0
    ratio = SequenceMatcher(None, na, nb).ratio()
    ta, tb = _v6_tokens(na), _v6_tokens(nb)
    if not ta or not tb:
        return ratio
    inter = len(ta & tb)
    union = len(ta | tb)
    jacc = inter / union if union else 0.0
    subset = inter / min(len(ta), len(tb)) if min(len(ta), len(tb)) else 0.0
    return max(ratio, jacc, subset)


def _v6_mapear_apuesta_a_rep(apuesta: dict, rep: dict) -> tuple[str | None, float, str]:
    """
    Mapea la selección visible de una apuesta contra los dos participantes del evento representante.
    Regresa ('home'/'away'/None, score, razón). Esto evita el error de home/away invertido.
    """
    candidatos = [
        apuesta.get("label"),
        apuesta.get("selection"),
        apuesta.get("participant"),
        apuesta.get("runnerName"),
        apuesta.get("oddRawName"),
    ]
    eq1 = rep.get("eq1", "")
    eq2 = rep.get("eq2", "")

    score_home = max((_v6_score_nombre(c, eq1) for c in candidatos if c), default=0.0)
    score_away = max((_v6_score_nombre(c, eq2) for c in candidatos if c), default=0.0)

    if max(score_home, score_away) < 0.78:
        return None, max(score_home, score_away), f"selección no mapea con seguridad al evento: {apuesta.get('label')} vs {eq1}/{eq2}"
    if abs(score_home - score_away) < 0.08:
        return None, max(score_home, score_away), f"selección ambigua: {apuesta.get('label')}"

    return ("home", score_home, "ok") if score_home > score_away else ("away", score_away, "ok")


def _v6_eventos_mismo_partido(a: dict, b: dict) -> bool:
    """Matching más estricto: mismo deporte y ambos participantes deben coincidir, aunque estén invertidos."""
    if not sports_compatibles(a, b):
        return False
    ae1, ae2 = a.get("eq1", ""), a.get("eq2", "")
    be1, be2 = b.get("eq1", ""), b.get("eq2", "")
    if not all(_v6_texto_limpio(x) for x in [ae1, ae2, be1, be2]):
        return False

    directo = (_v6_score_nombre(ae1, be1) + _v6_score_nombre(ae2, be2)) / 2
    invertido = (_v6_score_nombre(ae1, be2) + _v6_score_nombre(ae2, be1)) / 2
    return max(directo, invertido) >= 0.82


def _clusterizar_eventos(eventos: list[dict]) -> list[list[dict]]:
    """Override V6: reduce falsos empates de eventos entre deportes/ligas/jugadores parecidos."""
    clusters: list[list[dict]] = []
    for ev in eventos:
        metido = False
        for cl in clusters:
            reps = cl[:4]
            if any(_v6_eventos_mismo_partido(ev, rep) for rep in reps):
                cl.append(ev)
                metido = True
                break
        if not metido:
            clusters.append([ev])
    return [c for c in clusters if len({x.get("casa") for x in c}) >= 2]


def _op_es_excluyente(op: dict) -> tuple[bool, str]:
    """Override V6: valida mercado, línea y participante real, no solo side home/away."""
    apuestas = op.get("apuestas") or []
    tipo = op.get("tipo_std")
    rep = op.get("rep") or {}
    if len(apuestas) != 2:
        return False, f"requiere exactamente 2 apuestas y tiene {len(apuestas)}"
    a, b = apuestas
    if a.get("casa") == b.get("casa"):
        return False, "ambas cuotas vienen de la misma casa"

    label_a = _v6_texto_limpio(a.get("label"))
    label_b = _v6_texto_limpio(b.get("label"))
    if label_a and label_b and label_a == label_b:
        return False, f"misma selección visible: {a.get('label')}"

    if tipo == "total":
        if {a.get("side"), b.get("side")} != {"over", "under"}:
            return False, f"total no tiene Más/Menos opuestos: {a.get('side')} vs {b.get('side')}"
        la, lb = a.get("line"), b.get("line")
        if not isinstance(la, (int, float)) or not isinstance(lb, (int, float)):
            return False, "total sin línea numérica clara"
        if abs(float(la) - float(lb)) > 1e-9:
            return False, f"líneas distintas: {la} vs {lb}"
        return True, "ok"

    if tipo == "ambos_marcan":
        if {a.get("yesno"), b.get("yesno")} != {"YES", "NO"}:
            return False, f"ambos marcan no tiene Sí/No opuestos: {a.get('yesno')} vs {b.get('yesno')}"
        return True, "ok"

    if tipo == "ganador_2vias":
        ca, sa, ra = _v6_mapear_apuesta_a_rep(a, rep)
        cb, sb, rb = _v6_mapear_apuesta_a_rep(b, rep)
        if not ca or not cb:
            return False, f"participante no verificado: {ra}; {rb}"
        if ca == cb:
            return False, f"ambas apuestas apuntan al mismo participante real ({ca}): {a.get('label')} / {b.get('label')}"
        a["canonical_side"] = ca
        b["canonical_side"] = cb
        a["canonical_score"] = round(sa, 3)
        b["canonical_score"] = round(sb, 3)
        return True, "ok"

    return False, f"tipo de mercado no validado como 2 vías: {tipo}"


def buscar_arbitraje_multicasa(eventos: list[dict]) -> list[dict]:
    """Override V6: en ganador 2 vías agrupa por participante real, no por home/away del proveedor."""
    oportunidades: list[dict] = []
    clusters = _clusterizar_eventos(eventos)
    print(f"  [MATCHING V6] clusters estrictos con 2+ casas: {len(clusters)}")

    for cl in clusters:
        rep = _representante_cluster(cl)
        casas = sorted({x.get("casa") for x in cl})
        mercados_presentes = set()
        for ev in cl:
            mercados_presentes.update(ev.get("mercados", {}).keys())

        for tipo in mercados_presentes:
            apuestas = []
            for ev in cl:
                for b in ev.get("mercados", {}).get(tipo, []) or []:
                    bb = dict(b)
                    bb.setdefault("evento_nombre", ev.get("nombre"))
                    bb.setdefault("liga", ev.get("liga"))
                    bb.setdefault("deporte", ev.get("deporte"))
                    bb.setdefault("event_id", ev.get("event_id"))
                    apuestas.append(bb)

            if tipo == "total":
                by_line: dict[float, dict[str, list[dict]]] = defaultdict(lambda: {"over": [], "under": []})
                for b in apuestas:
                    side, line = b.get("side"), b.get("line")
                    if side in ("over", "under") and isinstance(line, (int, float)):
                        by_line[float(line)][side].append(b)
                for line, sides in by_line.items():
                    par = _mejor_par(sides["over"], sides["under"])
                    if par:
                        over, under, margen = par
                        if margen <= MAX_LOSS_PCT:
                            oportunidades.append({"cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo, "etiqueta": f"Total {line}", "linea": line, "margen": margen, "apuestas": [over, under], "outcomes": ["Más", "Menos"]})

            elif tipo == "ambos_marcan":
                yes = [b for b in apuestas if b.get("yesno") == "YES"]
                no = [b for b in apuestas if b.get("yesno") == "NO"]
                par = _mejor_par(yes, no)
                if par:
                    a, b, margen = par
                    if margen <= MAX_LOSS_PCT:
                        oportunidades.append({"cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo, "etiqueta": "Ambos marcan", "linea": None, "margen": margen, "apuestas": [a, b], "outcomes": ["Sí", "No"]})

            elif tipo == "ganador_2vias":
                por_canon: dict[str, list[dict]] = {"home": [], "away": []}
                for b in apuestas:
                    canon, score, razon = _v6_mapear_apuesta_a_rep(b, rep)
                    if canon in ("home", "away"):
                        bb = dict(b)
                        bb["canonical_side"] = canon
                        bb["canonical_score"] = round(score, 3)
                        por_canon[canon].append(bb)

                par = _mejor_par(por_canon["home"], por_canon["away"])
                if par:
                    a, b, margen = par
                    if margen <= MAX_LOSS_PCT:
                        oportunidades.append({"cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo, "etiqueta": "Ganador 2 vías", "linea": None, "margen": margen, "apuestas": [a, b], "outcomes": [rep.get("eq1", "Local"), rep.get("eq2", "Visitante")]})

    oportunidades = _filtrar_oportunidades_excluyentes(oportunidades)
    oportunidades.sort(key=lambda op: op["margen"])
    return oportunidades


def _filtrar_playdoit_inestable(oportunidades: list[dict], args) -> list[dict]:
    """Bloquea Playdoit en alertas por defecto porque su feed/listado puede diferir de la cuota visible."""
    if getattr(args, "allow_playdoit_alerts", False):
        return oportunidades
    buenas = []
    bloqueadas = 0
    for op in oportunidades:
        if any(str(a.get("casa", "")).lower() == "playdoit" for a in (op.get("apuestas") or [])):
            bloqueadas += 1
            desc = " | ".join(f"{a.get('casa')}:{a.get('label')}@{a.get('price')}" for a in op.get("apuestas", []))
            print(f"  [BLOQUEADA PLAYDOIT] No se envía por momio inestable en Playdoit — {desc}")
            continue
        buenas.append(op)
    if bloqueadas:
        print(f"  [PLAYDOIT] {bloqueadas} oportunidad(es) bloqueada(s). Para forzar: --allow-playdoit-alerts")
    return buenas


def una_vuelta(args, enviados: set[str]) -> None:
    """Override V6 del flujo: mismo proceso, pero con filtro final de Playdoit antes de imprimir/enviar."""
    ahora = datetime.now().strftime("%H:%M:%S")
    print(f"\n[{ahora}] Escaneando cuotas | umbral <= {MAX_LOSS_PCT:.2f}% | Telegram: {'sí' if not args.no_telegram else 'no'}")

    providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    todos: list[dict] = []
    conteo: dict[str, int] = {}

    for p in providers:
        print(f"\n{'='*22} {p.upper()} {'='*22}")
        try:
            eventos = obtener_eventos_por_provider(p, args)
        except Exception as ex:
            print(f"  [{p.upper()}] ERROR no controlado: {type(ex).__name__}: {ex}")
            eventos = []
        conteo[p] = len(eventos)
        todos.extend(eventos)
        if args.show_samples:
            mostrar_muestra(p.upper(), eventos)
        time.sleep(max(0.03, args.sleep_between_providers))

    imprimir_resumen_casas(conteo, todos)

    oportunidades = buscar_arbitraje_multicasa(todos)
    print(f"\nMercados encontrados antes de revalidar Playdoit: {len(oportunidades)}")
    oportunidades = revalidar_oportunidades_playdoit(oportunidades, args)
    oportunidades = _filtrar_playdoit_inestable(oportunidades, args)
    print(f"Mercados encontrados dentro del rango seguro: {len(oportunidades)}")

    if not oportunidades:
        print("Sin oportunidades seguras dentro del rango configurado.")
        return

    nuevas_enviadas = 0
    for idx, op in enumerate(oportunidades[:args.max_results], start=1):
        imprimir_oportunidad_resumida(op, idx, args)

        if args.no_telegram:
            continue

        clave = _clave_oportunidad(op)
        if clave in enviados:
            continue
        if nuevas_enviadas >= args.max_telegram_per_round:
            continue

        msg = msg_oportunidad_simple(op, args)
        if enviar_telegram(msg):
            enviados.add(clave)
            guardar_estado(enviados)
            nuevas_enviadas += 1
            print("  ✅ Notificación enviada a Telegram")

    if not args.no_telegram:
        if nuevas_enviadas == 0:
            print("\nTelegram: no hubo oportunidades nuevas para enviar.")
        else:
            print(f"\nTelegram: {nuevas_enviadas} oportunidad(es) nueva(s) enviada(s).")

# ═══════════════════════════════════════════════════════════════
# OVERRIDES V7 — BETCRIS + BETSSON
# ═══════════════════════════════════════════════════════════════

BETCRIS_ENDPOINT = "https://be.betcris.mx/gateway/BetslipProxy.aspx/scheduleGetCategoryContent"

# Categorías observadas en tu HAR. Son hojas de contenido, no categorías padre.
# Se usan mercados principales para reducir falsos positivos.
BETCRIS_DEFAULT_CATEGORIES = ",".join([
    "075736F8-58E9-4D39-8D88-5E2A13599C2C",  # Fútbol: En Vivo y Próximo
    "05AAF7C7-0E71-4DDD-8013-8ABB472E6275",  # Béisbol: En Vivo y Próximo
    "116C6701-5DC8-4747-B982-3C975A68504F",  # MLB: Partidos
    "5FA88634-7E14-44B1-9401-086EE8A1CC29",  # Básquetbol: En Vivo y Próximo
    "CE368DF6-A802-49FC-90F6-1BF9F8267CCA",  # Tenis: En Vivo y Próximo
    "2576EC54-2716-4179-90C3-A65F16306C98",  # UFC
    "B741FFFA-588C-4E32-A5E7-CD1C659225FF",  # Boxeo: Peleas
])

BETSSON_DEFAULT_CATEGORIES = "1,4,19,11,119"  # Fútbol, Básquetbol, Béisbol, Tenis aprox, Esports
BETSSON_DEFAULT_PHASES = "Live,Prematch"


def _headers_betcris() -> dict:
    h = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json; charset=UTF-8",
        "User-Agent": USER_AGENT,
        "Origin": "https://be.betcris.mx",
        "Referer": "https://be.betcris.mx/es/sportsbook",
    }
    cookie = os.getenv("COOKIE_BETCRIS", "").strip()
    if cookie:
        h["Cookie"] = cookie
    return h


def _payload_betcris_category(category_uuid: str) -> dict:
    return {
        "o": {
            "BORequestData": {
                "BOParameters": {
                    "BORt": {},
                    "Category": str(category_uuid).strip(),
                }
            }
        }
    }


def _betcris_decimal(x: Any) -> float | None:
    try:
        v = float(x)
        return v if v > 1 else None
    except Exception:
        return None


def _betcris_get_main_drv(lines: dict) -> dict | None:
    """Toma solo la línea principal de Betcris. Normalmente viene en drvs['0']."""
    drvs = lines.get("drvs") or {}
    if isinstance(drvs, dict):
        if isinstance(drvs.get("0"), dict):
            return drvs.get("0")
        # fallback: primera línea marcada como principal/cospg.
        for _, d in drvs.items():
            if not isinstance(d, dict):
                continue
            sp = d.get("sp") or {}
            tot = d.get("tot") or {}
            if sp.get("cospg") or tot.get("cospg"):
                return d
    return None


def _parsear_betcris_game(game: dict) -> dict | None:
    contenders = game.get("contenders") or []
    if len(contenders) < 2:
        return None

    eq1 = str(contenders[0].get("name") or "").strip()
    eq2 = str(contenders[1].get("name") or "").strip()
    if not eq1 or not eq2:
        return None

    mercados: dict[str, list[dict]] = defaultdict(list)
    casa = "Betcris"
    event_id = game.get("gameUUID")
    lines = game.get("lines") or {}

    # Ganador 2 vías: solo si el evento realmente es de 2 vías. Fútbol 1X2 se omite.
    ml = lines.get("ml") or {}
    if str(game.get("type", "")).lower() == "2way" and isinstance(ml, dict):
        p1 = _betcris_decimal(ml.get("vd"))  # contender 1 / visitante
        p2 = _betcris_decimal(ml.get("hd"))  # contender 2 / local
        if p1 and p2:
            mercados["ganador_2vias"].append(_bet(
                casa, eq1, p1,
                side="away", participant=eq1, selection=eq1,
                market="Moneyline", marketId=f"{event_id}:ml:v", event_id=event_id,
                provider_raw="betcris.ml.v",
            ))
            mercados["ganador_2vias"].append(_bet(
                casa, eq2, p2,
                side="home", participant=eq2, selection=eq2,
                market="Moneyline", marketId=f"{event_id}:ml:h", event_id=event_id,
                provider_raw="betcris.ml.h",
            ))

    # Total principal: usa únicamente drvs['0'] o línea marcada como principal.
    drv0 = _betcris_get_main_drv(lines)
    if isinstance(drv0, dict):
        tot = drv0.get("tot") or {}
        if isinstance(tot, dict):
            line = tot.get("vp") if tot.get("vp") not in (None, "") else tot.get("hp")
            try:
                line_f = float(line)
            except Exception:
                line_f = None
            over_price = _betcris_decimal(tot.get("vd"))  # v = over en el feed Betcris
            under_price = _betcris_decimal(tot.get("hd")) # h = under
            if line_f is not None and over_price and under_price:
                mercados["total"].append(_bet(
                    casa, f"Más de {line_f}", over_price,
                    side="over", line=line_f, selection=f"Más de {line_f}",
                    market="Total principal", marketId=f"{event_id}:tot:over", event_id=event_id,
                    provider_raw="betcris.tot.v",
                ))
                mercados["total"].append(_bet(
                    casa, f"Menos de {line_f}", under_price,
                    side="under", line=line_f, selection=f"Menos de {line_f}",
                    market="Total principal", marketId=f"{event_id}:tot:under", event_id=event_id,
                    provider_raw="betcris.tot.h",
                ))

    mercados = {k: v for k, v in mercados.items() if v}
    if not mercados:
        return None

    return {
        "nombre": f"{eq1} vs {eq2}",
        "eq1": eq1,
        "eq2": eq2,
        "liga": game.get("leagueName") or "",
        "deporte": game.get("realSportName") or game.get("idSport") or "",
        "sport_id": game.get("idSport"),
        "es_live": bool(game.get("liveGame")),
        "casa": casa,
        "mercados": mercados,
        "event_id": event_id,
        "start": game.get("startTime"),
    }


def obtener_betcris(args) -> list[dict]:
    session = requests.Session()
    headers = _headers_betcris()
    cats_raw = getattr(args, "betcris_categories", BETCRIS_DEFAULT_CATEGORIES) or BETCRIS_DEFAULT_CATEGORIES
    cats = [c.strip() for c in str(cats_raw).split(",") if c.strip()]
    max_cats = int(getattr(args, "max_betcris_categories", 0) or 0)
    if max_cats > 0:
        cats = cats[:max_cats]

    partidos: list[dict] = []
    seen: set[str] = set()

    for idx, cat in enumerate(cats, start=1):
        data = _http_post_json(session, BETCRIS_ENDPOINT, headers, _payload_betcris_category(cat), f"BETCRIS {idx}/{len(cats)}", args)
        utiles = 0
        crudos = 0
        if isinstance(data, dict):
            for group in data.get("groups", []) or []:
                for game in group.get("games", []) or []:
                    crudos += 1
                    ev = _parsear_betcris_game(game)
                    if not ev:
                        continue
                    key = str(ev.get("event_id") or ev.get("nombre"))
                    if key in seen:
                        continue
                    seen.add(key)
                    partidos.append(ev)
                    utiles += 1
        print(f"  [BETCRIS {idx}/{len(cats)}] eventos crudos={crudos} útiles={utiles}")
        time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))

    print(f"  [BETCRIS] partidos parseados={len(partidos)}")
    return partidos


def _headers_betsson() -> dict:
    h = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": USER_AGENT,
        "Referer": "https://www.betsson.mx/apuestas-deportivas",
        "Origin": "https://www.betsson.mx",
    }
    cookie = os.getenv("COOKIE_BETSSON", "").strip()
    if cookie:
        h["Cookie"] = cookie
    return h


def _url_betsson_events_table(category_id: str, phase: str, max_events: int) -> str:
    params = {
        "categoryIds": str(category_id).strip(),
        "eventPhase": str(phase).strip(),
        "excludeSubcategoryIds": "",
        "includeSkeleton": "true",
        "maxEventCount": int(max_events),
        "maxMarketCount": 2,
        "pageNumber": 1,
        "priceFormats": "2,1",
        "eventSortBy": "StartDate",
    }
    return "https://www.betsson.mx/api/sb/v1/widgets/events-table/v2?" + urlencode(params)


def _betsson_participantes(ev: dict) -> tuple[str, str]:
    parts = ev.get("participants") or []
    parts = sorted([p for p in parts if isinstance(p, dict)], key=lambda p: p.get("sortOrder", 999))
    if len(parts) >= 2:
        eq1 = str(parts[0].get("label") or "").strip()
        eq2 = str(parts[1].get("label") or "").strip()
        if eq1 and eq2:
            return eq1, eq2

    label = str(ev.get("label") or "")
    if " @ " in label:
        a, b = label.split(" @ ", 1)
        return a.strip(), b.strip()
    if " - " in label:
        a, b = label.split(" - ", 1)
        return a.strip(), b.strip()
    return "", ""


BETSSON_ML_TEMPLATES = {"ML", "MW2W"}
BETSSON_TOTAL_TEMPLATES = {
    "TR", "PTSOUROLMID", "MTG2WIO", "RUNOUROLMID", "ROU", "TGOUROLMID", "TOUROLMID"
}


def _betsson_side_selection(sel: dict) -> str | None:
    tid = norm_text(sel.get("selectionTemplateId", ""))
    label = norm_text(f"{sel.get('label','')} {sel.get('alternateLabel','')} {sel.get('shortLabel','')}")
    if tid in ("over",) or "mas" in label or "over" in label:
        return "over"
    if tid in ("under",) or "menos" in label or "under" in label:
        return "under"
    return None


def _parsear_betsson_data(data: dict) -> list[dict]:
    d = data.get("data") or {}
    events = d.get("events") or []
    markets = d.get("markets") or []
    selections = d.get("selections") or []

    markets_by_event: dict[str, list[dict]] = defaultdict(list)
    for m in markets:
        if isinstance(m, dict) and m.get("eventId"):
            markets_by_event[str(m.get("eventId"))].append(m)

    sels_by_market: dict[str, list[dict]] = defaultdict(list)
    for s in selections:
        if isinstance(s, dict) and s.get("marketId"):
            sels_by_market[str(s.get("marketId"))].append(s)

    partidos: list[dict] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        event_id = str(ev.get("id") or "")
        eq1, eq2 = _betsson_participantes(ev)
        if not event_id or not eq1 or not eq2:
            continue

        mercados: dict[str, list[dict]] = defaultdict(list)

        for m in markets_by_event.get(event_id, []):
            if str(m.get("status", "")).lower() != "open":
                continue
            mid = str(m.get("id") or "")
            tmpl = str(m.get("marketTemplateId") or "")
            msels = [s for s in sels_by_market.get(mid, []) if str(s.get("status", "")).lower() == "open" and _safe_float(s.get("odds")) and _safe_float(s.get("odds")) > 1]

            # Ganador 2 vías: solo ML/MW2W con exactamente dos selecciones.
            if tmpl in BETSSON_ML_TEMPLATES and len(msels) == 2:
                for s in msels:
                    label = str(s.get("participant") or s.get("participantLabel") or s.get("label") or "").strip()
                    if not label:
                        continue
                    side = "home" if str(s.get("selectionTemplateId", "")).upper() == "HOME" or bool(s.get("isHomeTeam")) else "away"
                    mercados["ganador_2vias"].append(_bet(
                        "Betsson", label, float(s.get("odds")),
                        side=side, participant=label, selection=label,
                        market=m.get("label") or m.get("marketFriendlyName") or tmpl,
                        marketId=mid, selectionId=s.get("id"), event_id=event_id,
                        provider_raw=f"betsson.{tmpl}",
                    ))

            # Totales: solo templates de total y dos selecciones Over/Under.
            elif tmpl in BETSSON_TOTAL_TEMPLATES and len(msels) == 2:
                try:
                    line = float(m.get("lineValueRaw"))
                except Exception:
                    line = None
                if line is None:
                    continue
                for s in msels:
                    side = _betsson_side_selection(s)
                    if side not in ("over", "under"):
                        continue
                    label = str(s.get("label") or s.get("alternateLabel") or ("Más" if side == "over" else "Menos")).strip()
                    mercados["total"].append(_bet(
                        "Betsson", label, float(s.get("odds")),
                        side=side, line=line, selection=label,
                        market=m.get("label") or m.get("marketFriendlyName") or tmpl,
                        marketId=mid, selectionId=s.get("id"), event_id=event_id,
                        provider_raw=f"betsson.{tmpl}",
                    ))

        mercados = {k: v for k, v in mercados.items() if v}
        if not mercados:
            continue

        partidos.append({
            "nombre": f"{eq1} vs {eq2}",
            "eq1": eq1,
            "eq2": eq2,
            "liga": ev.get("competitionName") or ev.get("regionName") or "",
            "deporte": ev.get("categoryName") or ev.get("categoryTrackingLabel") or "",
            "sport_id": ev.get("categoryId"),
            "es_live": str(ev.get("phase", "")).lower() == "live",
            "casa": "Betsson",
            "mercados": mercados,
            "event_id": event_id,
            "start": ev.get("startDate"),
        })

    return partidos


def _safe_float(x: Any) -> float | None:
    try:
        return float(x)
    except Exception:
        return None


def obtener_betsson(args) -> list[dict]:
    session = requests.Session()
    headers = _headers_betsson()
    cats_raw = getattr(args, "betsson_categories", BETSSON_DEFAULT_CATEGORIES) or BETSSON_DEFAULT_CATEGORIES
    phases_raw = getattr(args, "betsson_phases", BETSSON_DEFAULT_PHASES) or BETSSON_DEFAULT_PHASES
    cats = [c.strip() for c in str(cats_raw).split(",") if c.strip()]
    phases = [p.strip() for p in str(phases_raw).split(",") if p.strip()]
    max_events = int(getattr(args, "betsson_max_events", 75) or 75)

    partidos: list[dict] = []
    seen: set[str] = set()

    for cat in cats:
        for phase in phases:
            url = _url_betsson_events_table(cat, phase, max_events)
            data = _http_get_json(session, url, headers, f"BETSSON cat={cat} {phase}", args)
            utiles = 0
            if isinstance(data, dict):
                parsed = _parsear_betsson_data(data)
                for ev in parsed:
                    key = str(ev.get("event_id") or ev.get("nombre"))
                    # Mismo evento puede venir en Live/Prematch si la página cambia; evita duplicar.
                    if key in seen:
                        continue
                    seen.add(key)
                    partidos.append(ev)
                    utiles += 1
            print(f"  [BETSSON cat={cat} {phase}] útiles={utiles}")
            time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))

    print(f"  [BETSSON] partidos parseados={len(partidos)}")
    return partidos


# Override del router de proveedores para incluir Betcris y Betsson.
def obtener_eventos_por_provider(provider: str, args) -> list[dict]:
    p = provider.lower().strip()
    if p == "playdoit":
        return obtener_altenar("Playdoit", "playdoit2", "https://www.playdoit.mx/", COOKIE_PLAYDOIT, args)
    if p == "winpot":
        return obtener_altenar("Winpot", "winpot.mx", "https://www.winpot.mx/", "", args)
    if p in ("1xbet", "xbet"):
        return obtener_1xbet(args)
    if p == "rushbet":
        return obtener_rushbet(args)
    if p == "betway":
        return obtener_betway(args)
    if p == "caliente":
        return obtener_caliente(args)
    if p == "betcris":
        return obtener_betcris(args)
    if p == "betsson":
        return obtener_betsson(args)
    print(f"  [WARN] proveedor desconocido: {provider}")
    return []


# Override del main para agregar opciones y default de proveedores.
def main() -> None:
    global MAX_LOSS_PCT
    parser = argparse.ArgumentParser(description="Bot multicasa con notificación simple a Telegram cada 30 segundos")
    parser.add_argument("--once", action="store_true", help="Ejecutar una sola vuelta y salir")
    parser.add_argument("--intervalo", type=int, default=30, help="Segundos entre cálculos de cuotas. Default: 30")
    parser.add_argument("--providers", default="winpot,1xbet,22bet,rushbet,betway,caliente,betcris,betsson,teammexico,888sport,sportium,ggbet", help="Casas: playdoit,winpot,1xbet,22bet,rushbet,betway,caliente,betcris,betsson,teammexico,888sport,sportium,ggbet. Por seguridad Playdoit queda fuera por defecto.")
    parser.add_argument("--debug", action="store_true", help="Imprimir más detalle")
    parser.add_argument("--debug-body", action="store_true", help="Imprimir primeros caracteres de respuestas")
    parser.add_argument("--max-results", type=int, default=20, help="Máximo de oportunidades a mostrar en CMD por vuelta")
    parser.add_argument("--max-telegram-per-round", type=int, default=8, help="Máximo de notificaciones nuevas por vuelta")
    parser.add_argument("--max-loss", type=float, default=2.0, help="Margen máximo permitido. Ej: 2.0")
    parser.add_argument("--show-samples", action="store_true", help="Mostrar muestra de eventos por casa")
    parser.add_argument("--no-telegram", action="store_true", help="No enviar Telegram; solo mostrar en CMD")
    parser.add_argument("--clear-state", action="store_true", help="Borrar historial de oportunidades ya enviadas")

    # 1xBet / Altenar
    parser.add_argument("--include-alt-lines", action="store_true", help="Incluir líneas alternativas AE/ME de 1xBet")
    parser.add_argument("--include-altenar-alt-markets", action="store_true", help="Incluir mercados alternativos isAlt de Playdoit/Winpot.")
    parser.add_argument("--no-revalidar-playdoit", action="store_true", help="Desactiva la revalidación de Playdoit con GetEventsById.")
    parser.add_argument("--allow-playdoit-alerts", action="store_true", help="Permitir que Playdoit entre en alertas.")
    parser.add_argument("--sports", default="all", help="Deportes 1xBet: all o IDs separados por coma. Ej: 1,3,4,5")
    parser.add_argument("--max-sports", type=int, default=0, help="Limitar cantidad de deportes 1xBet. 0 = sin límite")
    parser.add_argument("--count-1xbet", type=int, default=COUNT_1XBET_DEFAULT, help="Eventos por deporte en 1xBet")

    # Caliente
    parser.add_argument("--caliente-pages", default=CALIENTE_DEFAULT_PAGES, help="Páginas/deportes de Caliente separados por coma.")
    parser.add_argument("--max-caliente-pages", type=int, default=0, help="Limitar páginas de Caliente. 0 = sin límite")

    # Betway
    parser.add_argument("--betway-categories", default="all", help="Categorías Betway: all o lista separada por coma")
    parser.add_argument("--max-betway-categories", type=int, default=0, help="Limitar categorías Betway. 0 = sin límite")
    parser.add_argument("--max-betway-groups", type=int, default=8, help="Top groups por categoría Betway")
    parser.add_argument("--max-betway-total-groups", type=int, default=45, help="Límite total de ligas Betway por vuelta")
    parser.add_argument("--betway-batch-size", type=int, default=60, help="Eventos por batch en Betway")

    # Betcris
    parser.add_argument("--betcris-categories", default=BETCRIS_DEFAULT_CATEGORIES, help="UUIDs de categorías Betcris separados por coma")
    parser.add_argument("--max-betcris-categories", type=int, default=0, help="Limitar categorías Betcris. 0 = sin límite")

    # Betsson
    parser.add_argument("--betsson-categories", default=BETSSON_DEFAULT_CATEGORIES, help="IDs de categorías Betsson separados por coma. Ej: 1,4,19")
    parser.add_argument("--betsson-phases", default=BETSSON_DEFAULT_PHASES, help="Fases Betsson separadas por coma: Live,Prematch")
    parser.add_argument("--betsson-max-events", type=int, default=75, help="Máximo de eventos por categoría/fase en Betsson")

    parser.add_argument("--sleep-between-requests", type=float, default=0.12, help="Pausa entre requests internos")
    parser.add_argument("--sleep-between-providers", type=float, default=0.25, help="Pausa entre casas")
    args = parser.parse_args()

    MAX_LOSS_PCT = float(args.max_loss)

    if args.intervalo < 30:
        print("Intervalo menor a 30s no recomendado; se ajusta a 30s.")
        args.intervalo = 30

    if args.clear_state:
        guardar_estado(set())
        print("Historial de oportunidades enviadas borrado.")

    enviados = cargar_estado()

    print("=" * 90)
    print("BOT MULTICASA — TELEGRAM FINAL V7")
    print(f"Proveedores: {args.providers}")
    print(f"Umbral: margen <= {MAX_LOSS_PCT:.2f}%")
    print(f"Modo: {'una sola vuelta' if args.once else 'continuo'} | Intervalo: {args.intervalo}s")
    print(f"Telegram: {'desactivado' if args.no_telegram else 'activado'}")
    print(f"Token Telegram detectado: {'sí' if TELEGRAM_TOKEN else 'no'} | Chat ID detectado: {'sí' if TELEGRAM_CHAT_ID else 'no'}")
    print(f"Cookie Playdoit detectada: {'sí' if COOKIE_PLAYDOIT else 'no'}")
    print(f"Oportunidades ya registradas: {len(enviados)}")
    print("=" * 90)

    while True:
        una_vuelta(args, enviados)
        if args.once:
            break
        time.sleep(args.intervalo)


# ═══════════════════════════════════════════════════════════════
# OVERRIDES V8 — REENVIAR SOLO SI LA OPORTUNIDAD MEJORA
# ═══════════════════════════════════════════════════════════════

ESTADO_FILE = BASE_DIR / "estado_apuestas_multicasa_v8_mejoras.json"


def _estado_vacio() -> dict[str, dict]:
    return {}


def cargar_estado() -> dict[str, dict]:
    """
    V8: el estado ya no es una simple lista de claves enviadas.
    Ahora guarda el mejor resultado visto por oportunidad.
    """
    try:
        raw = json.loads(ESTADO_FILE.read_text(encoding="utf-8"))
    except Exception:
        return _estado_vacio()

    if isinstance(raw, dict):
        out: dict[str, dict] = {}
        for k, v in raw.items():
            if isinstance(v, dict):
                out[str(k)] = v
            else:
                out[str(k)] = {"best_score": -999999.0, "legacy": True}
        return out

    if isinstance(raw, list):
        return {str(k): {"best_score": -999999.0, "legacy": True} for k in raw}

    return _estado_vacio()


def guardar_estado(estado) -> None:
    try:
        if isinstance(estado, set):
            data = {}
        elif isinstance(estado, dict):
            data = estado
        else:
            data = {}
        ESTADO_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    except Exception as ex:
        print(f"  [ESTADO] Error guardando: {ex}")


def _clave_oportunidad_estable(op: dict) -> str:
    """
    Clave estable para NO repetir la misma oportunidad.
    Importante: NO incluye cuotas, porque queremos reenviar si la misma oportunidad mejora.
    """
    rep = op.get("rep", {}) or {}
    partes = [
        norm_text(rep.get("deporte", "")),
        norm_text(rep.get("nombre", "")),
        norm_text(rep.get("liga", "")),
        norm_text(op.get("tipo_std", "")),
        norm_text(op.get("etiqueta", "")),
    ]

    apuestas_key = []
    for a in op.get("apuestas", []) or []:
        apuestas_key.append("|".join([
            norm_text(a.get("casa", "")),
            norm_text(a.get("label", "")),
            norm_text(a.get("side", "")),
            str(a.get("line", "") or ""),
            norm_text(a.get("market", "")),
        ]))
    partes.extend(sorted(apuestas_key))
    return "__".join(partes)


def _score_oportunidad(op: dict) -> float:
    """
    Score comparable: más alto = mejor.
    +1.20 significa se gana 1.20%; -1.20 significa se pierde 1.20%.
    """
    try:
        precios = [float(a["price"]) for a in op.get("apuestas", [])]
        score = calcular_resultado_pct(precios)
        if score is None:
            raise ValueError("resultado None")
        return float(score)
    except Exception:
        return -float(op.get("margen", 999.0))


def _score_texto(score: float, pasado: bool = False) -> str:
    if score > 0:
        return ("se ganaba" if pasado else "se gana") + f" {score:.2f}%"
    return ("se perdía" if pasado else "se pierde") + f" {abs(score):.2f}%"


def _desc_oportunidad_estable(op: dict) -> str:
    rep = op.get("rep", {}) or {}
    mercado = NOMBRE_MERCADO.get(op.get("tipo_std"), op.get("tipo_std", ""))
    apuestas = " / ".join(
        f"{a.get('casa','')}:{a.get('label','')}"
        for a in op.get("apuestas", []) or []
    )
    return f"{rep.get('nombre','')} | {mercado} | {op.get('etiqueta','')} | {apuestas}"


def _debe_enviar_por_mejora(op: dict, estado: dict[str, dict], args) -> tuple[bool, str, str, float, float | None]:
    """
    Reenvía solo si:
    - nunca se ha enviado; o
    - el score actual es mayor que el mejor score anterior.

    Ejemplo:
    antes -2.00, ahora -1.00 => mejora, se reenvía.
    antes -1.00, ahora -2.00 => peor, no se envía.
    antes +0.50, ahora +1.20 => mejora, se reenvía.
    """
    clave = _clave_oportunidad_estable(op)
    score = _score_oportunidad(op)
    prev = estado.get(clave)
    if not prev:
        return True, clave, "nueva", score, None

    try:
        best = float(prev.get("best_score", -999999.0))
    except Exception:
        best = -999999.0

    min_delta = float(getattr(args, "resend_improvement_min", 0.01) or 0.01)
    if score > best + min_delta:
        return True, clave, "mejora", score, best

    return False, clave, "igual_o_peor", score, best


def _actualizar_estado_oportunidad(estado: dict[str, dict], clave: str, op: dict, score: float) -> None:
    estado[clave] = {
        "best_score": round(float(score), 6),
        "best_margen": round(float(op.get("margen", 0.0)), 6),
        "last_sent_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "desc": _desc_oportunidad_estable(op),
    }
    guardar_estado(estado)


def _prefijo_mejora(motivo: str, score_actual: float, score_anterior: float | None) -> str:
    if motivo == "mejora" and score_anterior is not None:
        return (
            "🔁 <b>MEJORÓ LA OPORTUNIDAD</b>\n"
            f"Antes: {_score_texto(score_anterior, pasado=True)}\n"
            f"Ahora: {_score_texto(score_actual, pasado=False)}\n\n"
        )
    return ""


def una_vuelta(args, enviados: dict[str, dict]) -> None:
    """V8: mismo flujo estricto, pero reenvía si la misma oportunidad mejora."""
    ahora = datetime.now().strftime("%H:%M:%S")
    print(f"\n[{ahora}] Escaneando cuotas | umbral <= {MAX_LOSS_PCT:.2f}% | Telegram: {'sí' if not args.no_telegram else 'no'}")

    providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    todos: list[dict] = []
    conteo: dict[str, int] = {}

    for p in providers:
        print(f"\n{'='*22} {p.upper()} {'='*22}")
        try:
            eventos = obtener_eventos_por_provider(p, args)
        except Exception as ex:
            print(f"  [{p.upper()}] ERROR no controlado: {type(ex).__name__}: {ex}")
            eventos = []
        conteo[p] = len(eventos)
        todos.extend(eventos)
        if args.show_samples:
            mostrar_muestra(p.upper(), eventos)
        time.sleep(max(0.03, args.sleep_between_providers))

    imprimir_resumen_casas(conteo, todos)

    oportunidades = buscar_arbitraje_multicasa(todos)
    print(f"\nMercados encontrados antes de revalidar Playdoit: {len(oportunidades)}")
    oportunidades = revalidar_oportunidades_playdoit(oportunidades, args)
    oportunidades = _filtrar_playdoit_inestable(oportunidades, args)
    print(f"Mercados encontrados dentro del rango seguro: {len(oportunidades)}")

    if not oportunidades:
        print("Sin oportunidades seguras dentro del rango configurado.")
        return

    nuevas_enviadas = 0
    repetidas_ignoradas = 0
    mejoradas = 0

    for idx, op in enumerate(oportunidades[:args.max_results], start=1):
        imprimir_oportunidad_resumida(op, idx, args)

        if args.no_telegram:
            continue

        debe, clave, motivo, score_actual, score_anterior = _debe_enviar_por_mejora(op, enviados, args)
        if not debe:
            repetidas_ignoradas += 1
            if getattr(args, "debug", False):
                print(f"  ⏸️ No se envía: ya estaba registrada mejor o igual. Mejor anterior: {_score_texto(score_anterior or 0)} | ahora: {_score_texto(score_actual)}")
            continue

        if nuevas_enviadas >= args.max_telegram_per_round:
            continue

        msg = _prefijo_mejora(motivo, score_actual, score_anterior) + msg_oportunidad_simple(op, args)
        if enviar_telegram(msg):
            _actualizar_estado_oportunidad(enviados, clave, op, score_actual)
            nuevas_enviadas += 1
            if motivo == "mejora":
                mejoradas += 1
                print(f"  🔁 Notificación reenviada porque mejoró: antes {_score_texto(score_anterior or 0)}, ahora {_score_texto(score_actual)}")
            else:
                print("  ✅ Notificación nueva enviada a Telegram")

    if not args.no_telegram:
        if nuevas_enviadas == 0:
            print(f"\nTelegram: no hubo oportunidades nuevas o mejores para enviar. Repetidas ignoradas: {repetidas_ignoradas}.")
        else:
            print(f"\nTelegram: {nuevas_enviadas} notificación(es) enviada(s). Mejoradas reenviadas: {mejoradas}. Repetidas ignoradas: {repetidas_ignoradas}.")


# ═══════════════════════════════════════════════════════════════
# OVERRIDES V9 — TELEGRAM + EXCEL FIJO EN EL MISMO BOT
# ═══════════════════════════════════════════════════════════════

EXCEL_DEFAULT_PATH = BASE_DIR / "arbitrajes_prematch_ganancia.xlsx"

EXCEL_HEADERS = [
    "Actualizado", "Inicio evento", "Deporte", "Evento", "Liga", "Mercado", "Línea",
    "Casa 1", "Selección 1", "Cuota 1", "Casa 2", "Selección 2", "Cuota 2",
    "Monto total", "Monto 1", "Monto 2", "Retorno si gana 1", "Retorno si gana 2",
    "Retorno garantizado", "Ganancia neta", "Ganancia %", "Resultado", "Casas detectadas", "IDs/Fuente"
]


def _excel_importar_openpyxl():
    try:
        import openpyxl
        return openpyxl
    except Exception:
        print("[EXCEL] Falta openpyxl. Instálalo con:")
        print("        python -m pip install openpyxl")
        raise


def _excel_score_pct(op: dict) -> float:
    precios = []
    for a in op.get("apuestas", []):
        try:
            precios.append(float(a.get("price")))
        except Exception:
            return -999999.0
    if len(precios) != 2 or any(p <= 1 for p in precios):
        return -999999.0
    try:
        return float(calcular_resultado_pct(precios))
    except Exception:
        inv = sum(1 / p for p in precios)
        return (1 / inv - 1) * 100


def _excel_es_prematch(op: dict) -> bool:
    cluster = op.get("cluster", []) or []
    if not cluster:
        return not bool((op.get("rep") or {}).get("es_live"))
    return not any(bool(ev.get("es_live")) for ev in cluster)


def _excel_fmt_inicio(rep: dict, cluster: list[dict]) -> str:
    raw = rep.get("start") or rep.get("start_ts") or rep.get("startDate") or ""
    if not raw:
        for ev in cluster:
            raw = ev.get("start") or ev.get("start_ts") or ev.get("startDate") or ""
            if raw:
                break
    if raw in (None, ""):
        return ""
    try:
        if isinstance(raw, (int, float)):
            n = float(raw)
            if n > 10_000_000_000:
                n = n / 1000
            return datetime.fromtimestamp(n).strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    return str(raw)


def _excel_ids(a1: dict, a2: dict) -> str:
    return (
        f"{a1.get('event_id','')}/{a1.get('marketId','')}/{a1.get('oddId','')} | "
        f"{a2.get('event_id','')}/{a2.get('marketId','')}/{a2.get('oddId','')}"
    )


def _excel_filas_desde_oportunidades(oportunidades: list[dict], max_rows: int) -> list[dict]:
    filas = []
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for op in oportunidades:
        pct = _excel_score_pct(op)
        if pct <= 0:
            continue
        if not _excel_es_prematch(op):
            continue
        apuestas = op.get("apuestas", []) or []
        if len(apuestas) != 2:
            continue
        a1, a2 = apuestas
        try:
            cuota1 = float(a1.get("price"))
            cuota2 = float(a2.get("price"))
        except Exception:
            continue
        if cuota1 <= 1 or cuota2 <= 1:
            continue
        rep = op.get("rep", {}) or {}
        cluster = op.get("cluster", []) or []
        mercado = NOMBRE_MERCADO.get(op.get("tipo_std"), op.get("tipo_std", ""))
        filas.append({
            "actualizado": ahora,
            "inicio": _excel_fmt_inicio(rep, cluster),
            "deporte": rep.get("deporte", ""),
            "evento": rep.get("nombre", ""),
            "liga": rep.get("liga", ""),
            "mercado": mercado,
            "linea": op.get("etiqueta", ""),
            "casa1": a1.get("casa", ""),
            "sel1": a1.get("label", ""),
            "cuota1": cuota1,
            "casa2": a2.get("casa", ""),
            "sel2": a2.get("label", ""),
            "cuota2": cuota2,
            "roi_detectado": pct / 100.0,
            "casas_cluster": ", ".join(sorted({str(x.get("casa", "")) for x in cluster if x.get("casa")})),
            "ids": _excel_ids(a1, a2),
        })
    filas.sort(key=lambda x: x["roi_detectado"], reverse=True)
    return filas[:max_rows]


def _excel_formulas(row: int):
    return {
        14: "=Config!$B$3",
        15: f'=IFERROR($N{row}*(1/$J{row})/((1/$J{row})+(1/$M{row})),0)',
        16: f'=IFERROR($N{row}*(1/$M{row})/((1/$J{row})+(1/$M{row})),0)',
        17: f'=IFERROR($O{row}*$J{row},0)',
        18: f'=IFERROR($P{row}*$M{row},0)',
        19: f'=IFERROR(MIN($Q{row},$R{row}),0)',
        20: f'=IFERROR($S{row}-$N{row},0)',
        21: f'=IFERROR($T{row}/$N{row},0)',
        22: f'=IF($T{row}>0,"Se gana "&TEXT($U{row},"0.00%"),"Se pierde "&TEXT(ABS($U{row}),"0.00%"))',
    }


def _excel_asegurar_libro(path: Path):
    _excel_importar_openpyxl()
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Font, PatternFill, Border, Side, Alignment

    if path.exists():
        wb = load_workbook(path)
    else:
        wb = Workbook()

    if "Sheet" in wb.sheetnames and len(wb.sheetnames) == 1:
        wb["Sheet"].title = "Config"

    cfg = wb["Config"] if "Config" in wb.sheetnames else wb.create_sheet("Config", 0)
    ws = wb["Oportunidades"] if "Oportunidades" in wb.sheetnames else wb.create_sheet("Oportunidades")
    ins = wb["Instrucciones"] if "Instrucciones" in wb.sheetnames else wb.create_sheet("Instrucciones")

    cfg["A1"] = "Plantilla de arbitraje prematch"
    cfg["A3"] = "Monto total a apostar"
    if cfg["B3"].value in (None, ""):
        cfg["B3"] = 200
    cfg["A5"] = "Cómo usar"
    cfg["B5"] = "Edita solo B3. El bot actualiza Oportunidades; Excel calcula Monto 1 y Monto 2 automáticamente."
    cfg["A7"] = "Archivo fijo"
    cfg["B7"] = str(path)
    cfg["A9"] = "Última actualización"
    if cfg["B9"].value is None:
        cfg["B9"] = ""
    cfg["A1"].font = Font(bold=True, size=14, color="1F2937")
    for c in ("A3", "A5", "A7", "A9"):
        cfg[c].font = Font(bold=True)
    cfg["B3"].number_format = '$#,##0.00'
    cfg["B3"].fill = PatternFill("solid", fgColor="FFF2CC")
    cfg["B3"].font = Font(bold=True, color="111827")
    cfg.column_dimensions["A"].width = 24
    cfg.column_dimensions["B"].width = 95
    cfg.freeze_panes = "A3"

    ins["A1"] = "Instrucciones"
    ins["A3"] = "1. Cambia Config!B3 para elegir el monto total que quieres apostar."
    ins["A4"] = "2. El bot actualiza la hoja Oportunidades en cada ciclo."
    ins["A5"] = "3. Las columnas Monto 1 y Monto 2 se calculan automáticamente."
    ins["A6"] = "4. Solo se exportan eventos prematch con ganancia real."
    ins["A7"] = "5. Si tienes Excel abierto, instala pywin32 para permitir actualización en vivo; si no, cierra el archivo."
    ins["A1"].font = Font(bold=True, size=14)
    ins.column_dimensions["A"].width = 125

    ws.delete_rows(1, max(ws.max_row, 1))
    ws.append(EXCEL_HEADERS)
    header_fill = PatternFill("solid", fgColor="D9EAF7")
    thin = Side(style="thin", color="D9E2EC")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="1F2937")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=thin)
    widths = {
        "A": 20, "B": 18, "C": 16, "D": 36, "E": 26, "F": 19, "G": 18,
        "H": 16, "I": 26, "J": 10, "K": 16, "L": 26, "M": 10,
        "N": 13, "O": 13, "P": 13, "Q": 16, "R": 16, "S": 17,
        "T": 14, "U": 12, "V": 20, "W": 30, "X": 34,
    }
    for col, width in widths.items():
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = "A1:X1"
    wb.save(path)


def _excel_actualizar_openpyxl(path: Path, filas: list[dict]):
    _excel_importar_openpyxl()
    from openpyxl import load_workbook
    from openpyxl.styles import Alignment

    _excel_asegurar_libro(path)
    wb = load_workbook(path)
    cfg = wb["Config"]
    ws = wb["Oportunidades"]
    if ws.max_row > 1:
        ws.delete_rows(2, ws.max_row - 1)
    for idx, f in enumerate(filas, start=2):
        ws.append([
            f["actualizado"], f["inicio"], f["deporte"], f["evento"], f["liga"], f["mercado"], f["linea"],
            f["casa1"], f["sel1"], f["cuota1"], f["casa2"], f["sel2"], f["cuota2"],
            None, None, None, None, None, None, None, None, None,
            f["casas_cluster"], f["ids"],
        ])
        for col, formula in _excel_formulas(idx).items():
            ws.cell(idx, col).value = formula
    cfg["B9"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for row in range(2, ws.max_row + 1):
        for col in (10, 13):
            ws.cell(row, col).number_format = '0.00'
        for col in (14, 15, 16, 17, 18, 19, 20):
            ws.cell(row, col).number_format = '$#,##0.00'
        ws.cell(row, 21).number_format = '0.00%'
        for col in range(1, 25):
            ws.cell(row, col).alignment = Alignment(vertical="center", wrap_text=True)
    ws.auto_filter.ref = f"A1:X{max(ws.max_row, 1)}"
    wb.save(path)


def _excel_actualizar_abierto(path: Path, filas: list[dict]) -> bool:
    try:
        import win32com.client as win32
    except Exception:
        return False
    try:
        excel = win32.GetActiveObject("Excel.Application")
    except Exception:
        return False
    full = str(path.resolve()).lower()
    wb = None
    for book in excel.Workbooks:
        try:
            if str(book.FullName).lower() == full:
                wb = book
                break
        except Exception:
            pass
    if wb is None:
        return False
    try:
        cfg = wb.Worksheets("Config")
        ws = wb.Worksheets("Oportunidades")
        cfg.Range("B9").Value = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        last_row = max(ws.UsedRange.Rows.Count, 2)
        ws.Range(f"A2:X{max(last_row + 20, 500)}").ClearContents()
        for r_index, f in enumerate(filas, start=2):
            values = [
                f["actualizado"], f["inicio"], f["deporte"], f["evento"], f["liga"], f["mercado"], f["linea"],
                f["casa1"], f["sel1"], f["cuota1"], f["casa2"], f["sel2"], f["cuota2"],
                "", "", "", "", "", "", "", "", "",
                f["casas_cluster"], f["ids"],
            ]
            for c_index, value in enumerate(values, start=1):
                ws.Cells(r_index, c_index).Value = value
            for col, formula in _excel_formulas(r_index).items():
                ws.Cells(r_index, col).Formula = formula
        wb.Save()
        return True
    except Exception as ex:
        print(f"[EXCEL ABIERTO] No pude actualizarlo abierto: {type(ex).__name__}: {ex}")
        return False


def actualizar_excel_integrado(path: Path, oportunidades: list[dict], max_rows: int) -> int:
    filas = _excel_filas_desde_oportunidades(oportunidades, max_rows)
    if not path.exists():
        _excel_asegurar_libro(path)
    if _excel_actualizar_abierto(path, filas):
        print(f"[EXCEL] Actualizado en libro abierto: {path} | filas: {len(filas)}")
        return len(filas)
    try:
        _excel_actualizar_openpyxl(path, filas)
        print(f"[EXCEL] Actualizado archivo fijo: {path} | filas: {len(filas)}")
    except PermissionError:
        print("[EXCEL] El archivo está abierto y Windows no deja guardarlo.")
        print("        Instala pywin32 con: python -m pip install pywin32")
        print("        O cierra el Excel y el bot lo actualizará en la siguiente vuelta.")
    return len(filas)


def una_vuelta(args, enviados: dict[str, dict]) -> None:
    """V9: Telegram v8 + actualización del Excel fijo dentro del mismo ciclo."""
    ahora = datetime.now().strftime("%H:%M:%S")
    print(f"\n[{ahora}] Escaneando cuotas | umbral <= {MAX_LOSS_PCT:.2f}% | Telegram: {'sí' if not args.no_telegram else 'no'} | Excel: {'sí' if not args.no_excel else 'no'}")

    providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    todos: list[dict] = []
    conteo: dict[str, int] = {}

    for p in providers:
        print(f"\n{'='*22} {p.upper()} {'='*22}")
        try:
            eventos = obtener_eventos_por_provider(p, args)
        except Exception as ex:
            print(f"  [{p.upper()}] ERROR no controlado: {type(ex).__name__}: {ex}")
            eventos = []
        conteo[p] = len(eventos)
        todos.extend(eventos)
        if args.show_samples:
            mostrar_muestra(p.upper(), eventos)
        time.sleep(max(0.03, args.sleep_between_providers))

    imprimir_resumen_casas(conteo, todos)

    oportunidades = buscar_arbitraje_multicasa(todos)
    print(f"\nMercados encontrados antes de revalidar Playdoit: {len(oportunidades)}")
    oportunidades = revalidar_oportunidades_playdoit(oportunidades, args)
    oportunidades = _filtrar_playdoit_inestable(oportunidades, args)
    print(f"Mercados encontrados dentro del rango seguro: {len(oportunidades)}")

    if not args.no_excel:
        excel_path = Path(args.excel)
        if not excel_path.is_absolute():
            excel_path = BASE_DIR / excel_path
        actualizar_excel_integrado(excel_path, oportunidades, args.excel_max_rows)

    if not oportunidades:
        print("Sin oportunidades seguras dentro del rango configurado.")
        return

    nuevas_enviadas = 0
    repetidas_ignoradas = 0
    mejoradas = 0

    for idx, op in enumerate(oportunidades[:args.max_results], start=1):
        imprimir_oportunidad_resumida(op, idx, args)

        if args.no_telegram:
            continue

        debe, clave, motivo, score_actual, score_anterior = _debe_enviar_por_mejora(op, enviados, args)
        if not debe:
            repetidas_ignoradas += 1
            if getattr(args, "debug", False):
                print(f"  ⏸️ No se envía: ya estaba registrada mejor o igual. Mejor anterior: {_score_texto(score_anterior or 0)} | ahora: {_score_texto(score_actual)}")
            continue

        if nuevas_enviadas >= args.max_telegram_per_round:
            continue

        msg = _prefijo_mejora(motivo, score_actual, score_anterior) + msg_oportunidad_simple(op, args)
        if enviar_telegram(msg):
            _actualizar_estado_oportunidad(enviados, clave, op, score_actual)
            nuevas_enviadas += 1
            if motivo == "mejora":
                mejoradas += 1
                print(f"  🔁 Notificación reenviada porque mejoró: antes {_score_texto(score_anterior or 0)}, ahora {_score_texto(score_actual)}")
            else:
                print("  ✅ Notificación nueva enviada a Telegram")

    if not args.no_telegram:
        if nuevas_enviadas == 0:
            print(f"\nTelegram: no hubo oportunidades nuevas o mejores para enviar. Repetidas ignoradas: {repetidas_ignoradas}.")
        else:
            print(f"\nTelegram: {nuevas_enviadas} notificación(es) enviada(s). Mejoradas reenviadas: {mejoradas}. Repetidas ignoradas: {repetidas_ignoradas}.")


def main() -> None:
    global MAX_LOSS_PCT
    parser = argparse.ArgumentParser(description="Bot multicasa: Telegram + Excel fijo prematch con ganancia real")
    parser.add_argument("--once", action="store_true", help="Ejecutar una sola vuelta y salir")
    parser.add_argument("--intervalo", type=int, default=20, help="Segundos entre cálculos de cuotas. Default: 20")
    parser.add_argument("--providers", default="winpot,1xbet,22bet,rushbet,betway,caliente,betcris,betsson,teammexico,888sport,sportium,ggbet", help="Casas: playdoit,winpot,1xbet,22bet,rushbet,betway,caliente,betcris,betsson,teammexico,888sport,sportium,ggbet. Playdoit queda fuera por defecto.")
    parser.add_argument("--debug", action="store_true", help="Imprimir más detalle")
    parser.add_argument("--debug-body", action="store_true", help="Imprimir primeros caracteres de respuestas")
    parser.add_argument("--max-results", type=int, default=20, help="Máximo de oportunidades a mostrar en CMD por vuelta")
    parser.add_argument("--max-telegram-per-round", type=int, default=8, help="Máximo de notificaciones nuevas por vuelta")
    parser.add_argument("--max-loss", type=float, default=2.0, help="Margen máximo permitido. Ej: 2.0")
    parser.add_argument("--show-samples", action="store_true", help="Mostrar muestra de eventos por casa")
    parser.add_argument("--no-telegram", action="store_true", help="No enviar Telegram; solo mostrar en CMD y actualizar Excel")
    parser.add_argument("--clear-state", action="store_true", help="Borrar historial de oportunidades ya enviadas")

    parser.add_argument("--excel", default=str(EXCEL_DEFAULT_PATH), help="Ruta del Excel fijo que se actualizará")
    parser.add_argument("--no-excel", action="store_true", help="Desactivar actualización del Excel")
    parser.add_argument("--excel-max-rows", type=int, default=150, help="Máximo de oportunidades a escribir en Excel")

    parser.add_argument("--include-alt-lines", action="store_true", help="Incluir líneas alternativas AE/ME de 1xBet")
    parser.add_argument("--include-altenar-alt-markets", action="store_true", help="Incluir mercados alternativos isAlt de Playdoit/Winpot.")
    parser.add_argument("--no-revalidar-playdoit", action="store_true", help="Desactiva la revalidación de Playdoit con GetEventsById.")
    parser.add_argument("--allow-playdoit-alerts", action="store_true", help="Permitir que Playdoit entre en alertas.")
    parser.add_argument("--sports", default="all", help="Deportes 1xBet: all o IDs separados por coma. Ej: 1,3,4,5")
    parser.add_argument("--max-sports", type=int, default=0, help="Limitar cantidad de deportes 1xBet. 0 = sin límite")
    parser.add_argument("--count-1xbet", type=int, default=COUNT_1XBET_DEFAULT, help="Eventos por deporte en 1xBet")
    parser.add_argument("--caliente-pages", default=CALIENTE_DEFAULT_PAGES, help="Páginas/deportes de Caliente separados por coma.")
    parser.add_argument("--max-caliente-pages", type=int, default=0, help="Limitar páginas de Caliente. 0 = sin límite")
    parser.add_argument("--betway-categories", default="all", help="Categorías Betway: all o lista separada por coma")
    parser.add_argument("--max-betway-categories", type=int, default=0, help="Limitar categorías Betway. 0 = sin límite")
    parser.add_argument("--max-betway-groups", type=int, default=8, help="Top groups por categoría Betway")
    parser.add_argument("--max-betway-total-groups", type=int, default=45, help="Límite total de ligas Betway por vuelta")
    parser.add_argument("--betway-batch-size", type=int, default=60, help="Eventos por batch en Betway")
    parser.add_argument("--betcris-categories", default=BETCRIS_DEFAULT_CATEGORIES, help="UUIDs de categorías Betcris separados por coma")
    parser.add_argument("--max-betcris-categories", type=int, default=0, help="Limitar categorías Betcris. 0 = sin límite")
    parser.add_argument("--betsson-categories", default=BETSSON_DEFAULT_CATEGORIES, help="IDs de categorías Betsson separados por coma. Ej: 1,4,19")
    parser.add_argument("--betsson-phases", default=BETSSON_DEFAULT_PHASES, help="Fases Betsson separadas por coma: Live,Prematch")
    parser.add_argument("--betsson-max-events", type=int, default=75, help="Máximo de eventos por categoría/fase en Betsson")
    parser.add_argument("--sleep-between-requests", type=float, default=0.12, help="Pausa entre requests internos")
    parser.add_argument("--sleep-between-providers", type=float, default=0.25, help="Pausa entre casas")
    parser.add_argument("--resend-improvement-min", type=float, default=0.01, help="Mejora mínima en puntos porcentuales para reenviar la misma oportunidad")
    args = parser.parse_args()

    MAX_LOSS_PCT = float(args.max_loss)

    if args.intervalo < 20:
        print("Intervalo menor a 20s no recomendado; se ajusta a 20s.")
        args.intervalo = 20

    if args.clear_state:
        guardar_estado({})
        print("Historial de oportunidades enviadas borrado.")

    if not args.no_excel:
        excel_path = Path(args.excel)
        if not excel_path.is_absolute():
            excel_path = BASE_DIR / excel_path
        try:
            _excel_asegurar_libro(excel_path)
        except Exception as ex:
            print(f"[EXCEL] No pude preparar el archivo: {type(ex).__name__}: {ex}")
            print("        El bot seguirá con Telegram; usa --no-excel si quieres desactivar esta parte.")

    enviados = cargar_estado()

    print("=" * 90)
    print("BOT MULTICASA — TELEGRAM + EXCEL INTEGRADO V9")
    print(f"Proveedores: {args.providers}")
    print(f"Umbral Telegram: margen <= {MAX_LOSS_PCT:.2f}%")
    print(f"Excel: {'desactivado' if args.no_excel else args.excel}")
    print("Excel exporta SOLO prematch con ganancia real; edita Config!B3 para cambiar el monto total.")
    print(f"Modo: {'una sola vuelta' if args.once else 'continuo'} | Intervalo: {args.intervalo}s")
    print(f"Telegram: {'desactivado' if args.no_telegram else 'activado'}")
    print(f"Token Telegram detectado: {'sí' if TELEGRAM_TOKEN else 'no'} | Chat ID detectado: {'sí' if TELEGRAM_CHAT_ID else 'no'}")
    print(f"Cookie Playdoit detectada: {'sí' if COOKIE_PLAYDOIT else 'no'}")
    print(f"Oportunidades ya registradas: {len(enviados)}")
    print("=" * 90)

    while True:
        una_vuelta(args, enviados)
        if args.once:
            break
        time.sleep(args.intervalo)


# ═══════════════════════════════════════════════════════════════
# PATCH V12 — MATCHING ESTRICTO POR PARTIDO REAL
# Evita cruzar cuotas cuando un jugador/equipo aparece en varios partidos el mismo día.
# ═══════════════════════════════════════════════════════════════

from datetime import timezone

_DEPORTES_MATCH_ULTRA_ESTRICTO = {
    "tenis", "tenis mesa", "esports", "badminton", "dardos", "boxeo", "mma", "ufc"
}


def _v12_is_individual_sport(ev: dict | None = None, deporte: str | None = None) -> bool:
    s = norm_sport((ev or {}).get("deporte", "") if deporte is None else deporte)
    return any(k in s for k in _DEPORTES_MATCH_ULTRA_ESTRICTO)


def _v12_parse_start_ts(raw: Any) -> float | None:
    """Convierte fechas de distintos proveedores a segundos epoch cuando se puede."""
    if raw in (None, "", 0, "0"):
        return None
    try:
        if isinstance(raw, (int, float)):
            x = float(raw)
            if x > 10_000_000_000:
                return x / 1000.0
            if x > 1_000_000_000:
                return x
            return None
        s = str(raw).strip()
        if not s:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", s):
            return _v12_parse_start_ts(float(s))
        s2 = s.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s2)
            return dt.timestamp()
        except Exception:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
            try:
                return datetime.strptime(s, fmt).timestamp()
            except Exception:
                continue
    except Exception:
        return None
    return None


def _v12_event_start(ev: dict) -> float | None:
    for key in ("start", "start_ts", "startDate", "start_time", "startTime", "Milliseconds", "S"):
        ts = _v12_parse_start_ts(ev.get(key))
        if ts is not None:
            return ts
    return None


def _v12_start_compatible(a: dict, b: dict) -> tuple[bool, str]:
    ta, tb = _v12_event_start(a), _v12_event_start(b)
    if ta is None or tb is None:
        return True, "sin hora en una casa"
    diff_min = abs(ta - tb) / 60.0
    strict = _v12_is_individual_sport(a) or _v12_is_individual_sport(b)
    limite = 90 if strict else 240
    if diff_min > limite:
        return False, f"horarios distintos: {diff_min:.0f} min"
    return True, f"horarios compatibles: {diff_min:.0f} min"


def _v12_pair_scores(a: dict, b: dict) -> tuple[str, float, float, float]:
    ae1, ae2 = a.get("eq1", ""), a.get("eq2", "")
    be1, be2 = b.get("eq1", ""), b.get("eq2", "")
    d1 = _v6_score_nombre(ae1, be1)
    d2 = _v6_score_nombre(ae2, be2)
    i1 = _v6_score_nombre(ae1, be2)
    i2 = _v6_score_nombre(ae2, be1)
    avg_d = (d1 + d2) / 2.0
    avg_i = (i1 + i2) / 2.0
    if avg_d >= avg_i:
        return "directo", d1, d2, avg_d
    return "invertido", i1, i2, avg_i


def _v12_liga_compatible(a: dict, b: dict) -> tuple[bool, str]:
    la = norm_text(a.get("liga", ""))
    lb = norm_text(b.get("liga", ""))
    if not la or not lb:
        return True, "sin liga en una casa"
    score = SequenceMatcher(None, la, lb).ratio()
    if score >= 0.45:
        return True, f"liga compatible {score:.2f}"
    if _v12_is_individual_sport(a) or _v12_is_individual_sport(b):
        return False, f"liga/torneo distinto {a.get('liga')} vs {b.get('liga')}"
    return True, f"liga distinta tolerada {score:.2f}"


def _v12_eventos_mismo_partido(a: dict, b: dict) -> tuple[bool, str]:
    """
    Matching de evento real.
    Antes se aceptaba el promedio de similitud; eso podía cruzar partidos donde se repetía un jugador.
    Ahora deben coincidir AMBOS participantes, no solo uno.
    """
    if not sports_compatibles(a, b):
        return False, "deporte distinto"
    if not all(_v6_texto_limpio(x) for x in [a.get("eq1"), a.get("eq2"), b.get("eq1"), b.get("eq2")]):
        return False, "participantes incompletos"

    orient, s1, s2, avg = _v12_pair_scores(a, b)
    strict = _v12_is_individual_sport(a) or _v12_is_individual_sport(b)
    min_pair = 0.86 if strict else 0.78
    avg_min = 0.90 if strict else 0.86
    if min(s1, s2) < min_pair or avg < avg_min:
        return False, (
            f"participantes no coinciden como partido real: orient={orient}, "
            f"scores={s1:.2f}/{s2:.2f}, avg={avg:.2f}"
        )

    ok_liga, razon_liga = _v12_liga_compatible(a, b)
    if not ok_liga:
        return False, razon_liga

    ok_time, razon_time = _v12_start_compatible(a, b)
    if not ok_time:
        return False, razon_time

    return True, f"ok {orient} scores={s1:.2f}/{s2:.2f} avg={avg:.2f}; {razon_time}"


def _v6_eventos_mismo_partido(a: dict, b: dict) -> bool:
    """Override V12: usa coincidencia estricta por ambos participantes y hora cuando exista."""
    ok, _ = _v12_eventos_mismo_partido(a, b)
    return ok


def _clusterizar_eventos(eventos: list[dict]) -> list[list[dict]]:
    """Override V12: evita clusters por 'mismo jugador' cuando el rival o la hora no coinciden."""
    clusters: list[list[dict]] = []
    for ev in eventos:
        metido = False
        for cl in clusters:
            if any(_v12_eventos_mismo_partido(ev, rep)[0] for rep in cl):
                cl.append(ev)
                metido = True
                break
        if not metido:
            clusters.append([ev])

    salida = [c for c in clusters if len({x.get("casa") for x in c}) >= 2]
    print(f"  [MATCHING V12] clusters con 2+ casas: {len(salida)} | filtro anti-cruce activo")
    return salida


def _v12_apuesta_evento_dict(apuesta: dict, rep_fallback: dict | None = None) -> dict:
    """Reconstruye el evento fuente guardado en cada apuesta."""
    rep_fallback = rep_fallback or {}
    ev_nombre = apuesta.get("evento_nombre") or apuesta.get("eventName") or rep_fallback.get("nombre") or ""
    eq1 = apuesta.get("event_eq1") or rep_fallback.get("eq1") or ""
    eq2 = apuesta.get("event_eq2") or rep_fallback.get("eq2") or ""
    if (not eq1 or not eq2) and " vs " in f" {ev_nombre} ":
        partes = re.split(r"\s+vs\.?\s+", str(ev_nombre), maxsplit=1, flags=re.I)
        if len(partes) == 2:
            eq1, eq2 = partes[0].strip(), partes[1].strip()
    return {
        "nombre": ev_nombre,
        "eq1": eq1,
        "eq2": eq2,
        "deporte": apuesta.get("deporte") or rep_fallback.get("deporte") or "",
        "liga": apuesta.get("liga") or rep_fallback.get("liga") or "",
        "start": apuesta.get("event_start") or apuesta.get("start") or apuesta.get("start_ts") or rep_fallback.get("start") or rep_fallback.get("start_ts"),
        "event_id": apuesta.get("event_id"),
        "casa": apuesta.get("casa"),
    }


def _op_es_excluyente(op: dict) -> tuple[bool, str]:
    """Override V12: además de lados opuestos, verifica que cada cuota venga del mismo match real."""
    apuestas = op.get("apuestas") or []
    tipo = op.get("tipo_std")
    rep = op.get("rep") or {}
    if len(apuestas) != 2:
        return False, f"requiere exactamente 2 apuestas y tiene {len(apuestas)}"
    a, b = apuestas
    if a.get("casa") == b.get("casa"):
        return False, "ambas cuotas vienen de la misma casa"

    ev_a = _v12_apuesta_evento_dict(a, rep)
    ev_b = _v12_apuesta_evento_dict(b, rep)
    ok_ab, razon_ab = _v12_eventos_mismo_partido(ev_a, ev_b)
    if not ok_ab:
        return False, f"las cuotas no son del mismo partido: {razon_ab}; {ev_a.get('nombre')} vs {ev_b.get('nombre')}"

    label_a = _v6_texto_limpio(a.get("label"))
    label_b = _v6_texto_limpio(b.get("label"))
    if label_a and label_b and label_a == label_b:
        return False, f"misma selección visible: {a.get('label')}"

    if tipo == "total":
        if {a.get("side"), b.get("side")} != {"over", "under"}:
            return False, f"total no tiene Más/Menos opuestos: {a.get('side')} vs {b.get('side')}"
        la, lb = a.get("line"), b.get("line")
        if not isinstance(la, (int, float)) or not isinstance(lb, (int, float)):
            return False, "total sin línea numérica clara"
        if abs(float(la) - float(lb)) > 1e-9:
            return False, f"líneas distintas: {la} vs {lb}"
        return True, "ok"

    if tipo == "ambos_marcan":
        if {a.get("yesno"), b.get("yesno")} != {"YES", "NO"}:
            return False, f"ambos marcan no tiene Sí/No opuestos: {a.get('yesno')} vs {b.get('yesno')}"
        return True, "ok"

    if tipo == "ganador_2vias":
        ca, sa, ra = _v6_mapear_apuesta_a_rep(a, ev_a)
        cb, sb, rb = _v6_mapear_apuesta_a_rep(b, ev_b)
        if not ca or not cb:
            return False, f"participante no verificado en evento fuente: {ra}; {rb}"
        if ca == cb:
            return False, f"ambas apuestas apuntan al mismo participante real ({ca}): {a.get('label')} / {b.get('label')}"
        a["canonical_side"] = ca
        b["canonical_side"] = cb
        a["canonical_score"] = round(sa, 3)
        b["canonical_score"] = round(sb, 3)
        return True, "ok"

    return False, f"tipo de mercado no validado como 2 vías: {tipo}"


def buscar_arbitraje_multicasa(eventos: list[dict]) -> list[dict]:
    """Override V12: propaga eq1/eq2/hora de cada evento a cada cuota y evita cruces por jugador repetido."""
    oportunidades: list[dict] = []
    clusters = _clusterizar_eventos(eventos)

    for cl in clusters:
        rep = _representante_cluster(cl)
        casas = sorted({x.get("casa") for x in cl})
        mercados_presentes = set()
        for ev in cl:
            mercados_presentes.update(ev.get("mercados", {}).keys())

        for tipo in mercados_presentes:
            apuestas = []
            for ev in cl:
                for b in ev.get("mercados", {}).get(tipo, []) or []:
                    bb = dict(b)
                    bb.setdefault("evento_nombre", ev.get("nombre"))
                    bb.setdefault("event_eq1", ev.get("eq1"))
                    bb.setdefault("event_eq2", ev.get("eq2"))
                    bb.setdefault("event_start", ev.get("start") or ev.get("start_ts") or ev.get("startDate"))
                    bb.setdefault("liga", ev.get("liga"))
                    bb.setdefault("deporte", ev.get("deporte"))
                    bb.setdefault("event_id", ev.get("event_id"))
                    apuestas.append(bb)

            if tipo == "total":
                by_line: dict[float, dict[str, list[dict]]] = defaultdict(lambda: {"over": [], "under": []})
                for b in apuestas:
                    side, line = b.get("side"), b.get("line")
                    if side in ("over", "under") and isinstance(line, (int, float)):
                        by_line[float(line)][side].append(b)
                for line, sides in by_line.items():
                    par = _mejor_par(sides["over"], sides["under"])
                    if par:
                        over, under, margen = par
                        if margen <= MAX_LOSS_PCT:
                            oportunidades.append({"cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo, "etiqueta": f"Total {line}", "linea": line, "margen": margen, "apuestas": [over, under], "outcomes": ["Más", "Menos"]})

            elif tipo == "ambos_marcan":
                yes = [b for b in apuestas if b.get("yesno") == "YES"]
                no = [b for b in apuestas if b.get("yesno") == "NO"]
                par = _mejor_par(yes, no)
                if par:
                    a, b, margen = par
                    if margen <= MAX_LOSS_PCT:
                        oportunidades.append({"cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo, "etiqueta": "Ambos marcan", "linea": None, "margen": margen, "apuestas": [a, b], "outcomes": ["Sí", "No"]})

            elif tipo == "ganador_2vias":
                por_canon: dict[str, list[dict]] = {"home": [], "away": []}
                for b in apuestas:
                    ev_src = _v12_apuesta_evento_dict(b, rep)
                    canon, score, razon = _v6_mapear_apuesta_a_rep(b, ev_src)
                    if canon in ("home", "away"):
                        bb = dict(b)
                        bb["canonical_side"] = canon
                        bb["canonical_score"] = round(score, 3)
                        por_canon[canon].append(bb)

                par = _mejor_par(por_canon["home"], por_canon["away"])
                if par:
                    a, b, margen = par
                    if margen <= MAX_LOSS_PCT:
                        oportunidades.append({"cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo, "etiqueta": "Ganador 2 vías", "linea": None, "margen": margen, "apuestas": [a, b], "outcomes": [rep.get("eq1", "Local"), rep.get("eq2", "Visitante")]})

    oportunidades = _filtrar_oportunidades_excluyentes(oportunidades)
    oportunidades.sort(key=lambda op: op["margen"])
    return oportunidades


def _clave_oportunidad_estable(op: dict) -> str:
    """Override V12: incluye fecha/hora aproximada para no mezclar rematches del mismo día."""
    rep = op.get("rep", {}) or {}
    start = _v12_event_start(rep)
    if start is None:
        for ev in op.get("cluster", []) or []:
            start = _v12_event_start(ev)
            if start is not None:
                break
    start_bucket = ""
    if start is not None:
        start_bucket = str(int(start // 1800))

    partes = [
        norm_text(rep.get("deporte", "")),
        norm_text(rep.get("eq1", "")),
        norm_text(rep.get("eq2", "")),
        start_bucket,
        norm_text(rep.get("liga", "")),
        norm_text(op.get("tipo_std", "")),
        norm_text(op.get("etiqueta", "")),
    ]

    apuestas_key = []
    for a in op.get("apuestas", []) or []:
        apuestas_key.append("|".join([
            norm_text(a.get("casa", "")),
            norm_text(a.get("label", "")),
            norm_text(a.get("side", "")),
            norm_text(a.get("canonical_side", "")),
            str(a.get("line", "") or ""),
            norm_text(a.get("marketName", "") or a.get("market", "")),
        ]))
    partes.extend(sorted(apuestas_key))
    return "__".join(partes)



# ═══════════════════════════════════════════════════════════════
# PATCH V13 — RUSHBET/KAMBI REVALIDADO + EXCEL PREMATCH CON UMBRAL
# Evita cuotas de Rushbet tomadas del listado que no coinciden con el detalle del evento.
# Antes de imprimir/enviar/exportar, confirma el outcome exacto con /betoffer/event/{event_id}.json.
# ═══════════════════════════════════════════════════════════════

_RUSHBET_DETAIL_CACHE: dict[Any, dict] = {}
_RUIDO_KAMBI_PRINCIPAL = [
    "jugador", "player", "equipo", "team", "local", "visitante", "home", "away",
    "primer tiempo", "segundo tiempo", "1st half", "2nd half", "mitad", "half",
    "periodo", "period", "cuarto", "quarter", "set", "sets", "game", "games",
    "mapa", "map", "corner", "corners", "tiro de esquina", "tarjeta", "tarjetas",
    "faltas", "fouls", "inning", "entrada", "team total",
]


def _v13_kambi_es_prematch_betoffer(bo: dict) -> bool:
    if bo.get("live") is True:
        return False
    if bo.get("prematch") is False:
        return False
    tags = [norm_text(x) for x in (bo.get("tags") or [])]
    if "offered live" in tags and "offered prematch" not in tags:
        return False
    return True


def _v13_kambi_market_text(bo: dict) -> str:
    crit = bo.get("criterion", {}) or {}
    bettype = bo.get("betOfferType", {}) or {}
    return norm_text(" ".join(str(x or "") for x in [
        crit.get("label"), crit.get("englishLabel"), crit.get("occurrenceType"), crit.get("lifetime"),
        bettype.get("name"), bettype.get("englishName"), bo.get("categoryName"), bo.get("description"),
    ]))


def _v13_kambi_mercado_principal(bo: dict, tipo: str) -> tuple[bool, str]:
    txt = _v13_kambi_market_text(bo)
    if any(r in txt for r in _RUIDO_KAMBI_PRINCIPAL):
        return False, f"mercado secundario/no principal: {txt[:80]}"
    tags = [norm_text(x) for x in (bo.get("tags") or [])]
    main = bool(bo.get("main")) or "main" in tags
    main_line = bool(bo.get("mainLine")) or "main line" in tags or "main_line" in tags

    if tipo == "ganador_2vias":
        ok_nombre = any(k in txt for k in ["partido", "match", "ganador", "winner", "moneyline", "money line"])
        return (ok_nombre, "ok" if ok_nombre else f"nombre de moneyline no claro: {txt[:80]}")
    if tipo == "total":
        ok_nombre = any(k in txt for k in ["total", "over under", "mas menos", "goals", "points", "runs"])
        if not ok_nombre:
            return False, f"nombre de total no claro: {txt[:80]}"
        if ("main line" in tags or "main_line" in tags or "main" in tags or bo.get("mainLine") is not None) and not (main_line or main):
            return False, "total no marcado como línea principal"
        return True, "ok"
    if tipo == "ambos_marcan":
        ok_nombre = "both teams to score" in txt or ("ambos" in txt and "marc" in txt)
        return (ok_nombre, "ok" if ok_nombre else f"ambos marcan no claro: {txt[:80]}")
    return False, f"tipo no soportado {tipo}"


def _parsear_mercados_kambi(casa: str, ev: dict, betoffers: list[dict]) -> dict[str, list[dict]]:
    """Override V13: Rushbet/Kambi más conservador y con IDs exactos para revalidación."""
    mercados: dict[str, list[dict]] = defaultdict(list)
    home = ev.get("homeName") or ""
    away = ev.get("awayName") or ""
    for bo in betoffers or []:
        if not isinstance(bo, dict) or not _v13_kambi_es_prematch_betoffer(bo):
            continue
        outcomes = [o for o in bo.get("outcomes", []) or [] if isinstance(o, dict) and o.get("status") == "OPEN"]
        if not outcomes:
            continue
        crit = bo.get("criterion", {}) or {}
        bettype = bo.get("betOfferType", {}) or {}
        crit_label = f"{crit.get('label','')} {crit.get('englishLabel','')}".strip()
        botype = f"{bettype.get('name','')} {bettype.get('englishName','')}".strip()
        crit_norm = norm_text(crit_label)
        botype_norm = norm_text(botype)

        if len(outcomes) == 2 and not any(o.get("type") == "OT_CROSS" or _label_es_empate(o.get("label", "")) for o in outcomes):
            ok, _ = _v13_kambi_mercado_principal(bo, "ganador_2vias")
            if ok:
                for o in outcomes:
                    dec = _kambi_decimal(o.get("odds"))
                    if not dec:
                        continue
                    typ = o.get("type")
                    label = o.get("participant") or o.get("label") or ""
                    if typ == "OT_ONE" or similitud(label, home) >= similitud(label, away):
                        side, label2 = "home", home or label
                    else:
                        side, label2 = "away", away or label
                    mercados["ganador_2vias"].append(_bet(
                        casa, label2, dec, american=o.get("oddsAmerican"), side=side,
                        source=f"{casa}:Kambi-listado", raw={"bo": bo.get("id"), "outcome": o.get("id")},
                        event_id=ev.get("id"), marketId=bo.get("id"), outcomeId=o.get("id"),
                        marketName=crit_label or botype, kambiBetOfferType=botype, kambiCriterion=crit_label,
                        market_std="ganador_2vias",
                    ))

        if "over under" in botype_norm or "mas menos" in botype_norm or "total" in crit_norm or "total" in botype_norm:
            ok, _ = _v13_kambi_mercado_principal(bo, "total")
            if ok:
                for o in outcomes:
                    dec = _kambi_decimal(o.get("odds"))
                    typ = o.get("type")
                    line = _line_kambi(o.get("line"))
                    if not dec or typ not in ("OT_OVER", "OT_UNDER") or line is None:
                        continue
                    lado = "over" if typ == "OT_OVER" else "under"
                    mercados["total"].append(_bet(
                        casa, f"Más de {line}" if lado == "over" else f"Menos de {line}",
                        dec, american=o.get("oddsAmerican"), side=lado, line=float(line),
                        source=f"{casa}:Kambi-listado", raw={"bo": bo.get("id"), "outcome": o.get("id")},
                        event_id=ev.get("id"), marketId=bo.get("id"), outcomeId=o.get("id"),
                        marketName=crit_label or botype, kambiBetOfferType=botype, kambiCriterion=crit_label,
                        market_std="total",
                    ))

        if "both teams to score" in crit_norm or ("ambos" in crit_norm and "marc" in crit_norm):
            ok, _ = _v13_kambi_mercado_principal(bo, "ambos_marcan")
            if ok:
                for o in outcomes:
                    dec = _kambi_decimal(o.get("odds"))
                    yn = _parsear_yesno(o.get("label") or o.get("englishLabel") or "")
                    if dec and yn:
                        mercados["ambos_marcan"].append(_bet(
                            casa, "Sí" if yn == "YES" else "No", dec, american=o.get("oddsAmerican"),
                            yesno=yn, source=f"{casa}:Kambi-listado", raw={"bo": bo.get("id"), "outcome": o.get("id")},
                            event_id=ev.get("id"), marketId=bo.get("id"), outcomeId=o.get("id"),
                            marketName=crit_label or botype, kambiBetOfferType=botype, kambiCriterion=crit_label,
                            market_std="ambos_marcan",
                        ))
    return {k: v for k, v in mercados.items() if v}


def _rushbet_betoffer_event_url(event_id: Any) -> str:
    params = {"channel_id": 1, "client_id": 200, "lang": "es_MX", "market": "MX", "ncid": int(time.time() * 1000)}
    return f"https://us.offering-api.kambicdn.com/offering/v2018/rsimx/betoffer/event/{event_id}.json?{urlencode(params)}"


def _v13_find_betoffers_kambi(data: Any) -> list[dict]:
    if isinstance(data, dict):
        if isinstance(data.get("betOffers"), list):
            return data.get("betOffers") or []
        if isinstance(data.get("events"), list):
            out: list[dict] = []
            for w in data.get("events") or []:
                if isinstance(w, dict):
                    out.extend(w.get("betOffers") or [])
                    ev = w.get("event") or {}
                    if isinstance(ev, dict):
                        out.extend(ev.get("betOffers") or ev.get("betoffers") or [])
            return out
        if isinstance(data.get("event"), dict):
            ev = data.get("event") or {}
            return ev.get("betOffers") or ev.get("betoffers") or []
    if isinstance(data, list):
        out: list[dict] = []
        for x in data:
            out.extend(_v13_find_betoffers_kambi(x))
        return out
    return []


def _fetch_rushbet_betoffers_detalle(event_id: Any, args) -> list[dict] | None:
    if not event_id:
        return None
    if event_id in _RUSHBET_DETAIL_CACHE:
        return _RUSHBET_DETAIL_CACHE[event_id].get("betOffers", [])
    data = _http_get_json(SESSION_RUSHBET, _rushbet_betoffer_event_url(event_id), HEADERS_RUSHBET, f"RUSHBET DETAIL {event_id}", args)
    if not isinstance(data, (dict, list)):
        return None
    betoffers = _v13_find_betoffers_kambi(data)
    _RUSHBET_DETAIL_CACHE[event_id] = {"betOffers": betoffers}
    return betoffers


def _revalidar_cuota_rushbet_detalle(apuesta: dict, args) -> bool:
    if str(apuesta.get("casa", "")).lower() != "rushbet":
        return True
    event_id = apuesta.get("event_id")
    raw = apuesta.get("raw") or {}
    bo_id = apuesta.get("marketId") or raw.get("bo")
    outcome_id = apuesta.get("outcomeId") or raw.get("outcome")
    if not event_id or bo_id in (None, "") or outcome_id in (None, ""):
        return False
    betoffers = _fetch_rushbet_betoffers_detalle(event_id, args)
    if not betoffers:
        return False
    bo = outcome = None
    for cand_bo in betoffers:
        if not isinstance(cand_bo, dict) or str(cand_bo.get("id")) != str(bo_id):
            continue
        bo = cand_bo
        for cand_o in cand_bo.get("outcomes", []) or []:
            if isinstance(cand_o, dict) and str(cand_o.get("id")) == str(outcome_id):
                outcome = cand_o
                break
        break
    if not isinstance(bo, dict) or not isinstance(outcome, dict):
        return False
    if not _v13_kambi_es_prematch_betoffer(bo):
        return False
    if str(outcome.get("status", "")).upper() != "OPEN":
        return False
    tipo = apuesta.get("market_std")
    if not tipo:
        if apuesta.get("side") in ("home", "away"):
            tipo = "ganador_2vias"
        elif apuesta.get("side") in ("over", "under"):
            tipo = "total"
        elif apuesta.get("yesno") in ("YES", "NO"):
            tipo = "ambos_marcan"
    ok_market, razon = _v13_kambi_mercado_principal(bo, str(tipo or ""))
    if not ok_market:
        print(f"  [DESCARTADA RUSHBET] Mercado no principal en detalle event_id={event_id} bo={bo_id}: {razon}")
        return False
    dec = _kambi_decimal(outcome.get("odds"))
    if not dec or dec <= 1:
        return False
    old = float(apuesta.get("price", 0) or 0)
    apuesta["price_original_listado"] = old
    apuesta["price"] = float(dec)
    apuesta["american"] = outcome.get("oddsAmerican") or apuesta.get("american")
    apuesta["revalidada"] = "Rushbet betoffer/event"
    apuesta["source"] = "Rushbet:Kambi-detalle"
    label = outcome.get("participant") or outcome.get("label") or outcome.get("englishLabel")
    if label and apuesta.get("side") not in ("over", "under"):
        apuesta["label"] = str(label)
    if abs(old - float(dec)) >= 0.01:
        print(f"  [REVALIDACIÓN] Rushbet {event_id} bo={bo_id} outcome={outcome_id}: cuota listado {old} -> detalle {float(dec)}")
    return True


def revalidar_oportunidades_rushbet(oportunidades: list[dict], args) -> list[dict]:
    salida: list[dict] = []
    revisadas = descartadas = 0
    for op in oportunidades:
        toca = any(str(a.get("casa", "")).lower() == "rushbet" for a in op.get("apuestas", []) or [])
        if not toca:
            salida.append(op)
            continue
        revisadas += 1
        ok = True
        for a in op.get("apuestas", []) or []:
            if str(a.get("casa", "")).lower() == "rushbet" and not _revalidar_cuota_rushbet_detalle(a, args):
                ok = False
                print(f"  [DESCARTADA RUSHBET] No se pudo revalidar exacto: event_id={a.get('event_id')} marketId={a.get('marketId')} outcomeId={a.get('outcomeId')} label={a.get('label')} price={a.get('price')}")
                break
        if not ok:
            descartadas += 1
            continue
        precios = [float(a.get("price", 0)) for a in op.get("apuestas", [])]
        margen = calcular_margen(precios)
        if margen <= MAX_LOSS_PCT:
            op["margen"] = margen
            salida.append(op)
        else:
            descartadas += 1
            print(f"  [DESCARTADA RUSHBET] Tras revalidar, margen subió a {margen:.2f}% (> {MAX_LOSS_PCT:.2f}%).")
    if revisadas or descartadas:
        print(f"  [REVALIDACIÓN RUSHBET] revisadas={revisadas} | descartadas={descartadas} | finales={len(salida)}")
    salida.sort(key=lambda op: op.get("margen", 999))
    return salida


def _excel_filas_desde_oportunidades(oportunidades: list[dict], max_rows: int) -> list[dict]:
    """Override V13: Excel solo prematch, dentro del umbral; no exige ganancia real."""
    filas = []
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for op in oportunidades:
        if not _excel_es_prematch(op):
            continue
        try:
            margen = float(op.get("margen", 999))
        except Exception:
            margen = 999
        if margen > MAX_LOSS_PCT:
            continue
        pct = _excel_score_pct(op)
        apuestas = op.get("apuestas", []) or []
        if len(apuestas) != 2:
            continue
        a1, a2 = apuestas
        try:
            cuota1 = float(a1.get("price")); cuota2 = float(a2.get("price"))
        except Exception:
            continue
        if cuota1 <= 1 or cuota2 <= 1:
            continue
        rep = op.get("rep", {}) or {}; cluster = op.get("cluster", []) or []
        mercado = NOMBRE_MERCADO.get(op.get("tipo_std"), op.get("tipo_std", ""))
        filas.append({
            "actualizado": ahora, "inicio": _excel_fmt_inicio(rep, cluster), "deporte": rep.get("deporte", ""),
            "evento": rep.get("nombre", ""), "liga": rep.get("liga", ""), "mercado": mercado,
            "linea": op.get("etiqueta", ""), "casa1": a1.get("casa", ""), "sel1": a1.get("label", ""),
            "cuota1": cuota1, "casa2": a2.get("casa", ""), "sel2": a2.get("label", ""), "cuota2": cuota2,
            "roi_detectado": pct / 100.0,
            "casas_cluster": ", ".join(sorted({str(x.get("casa", "")) for x in cluster if x.get("casa")})),
            "ids": _excel_ids(a1, a2),
        })
    filas.sort(key=lambda x: x["roi_detectado"], reverse=True)
    return filas[:max_rows]


def una_vuelta(args, enviados: dict[str, dict]) -> None:
    """Override V13: añade revalidación Rushbet antes de Telegram y Excel."""
    ahora = datetime.now().strftime("%H:%M:%S")
    print(f"\n[{ahora}] Escaneando cuotas | umbral <= {MAX_LOSS_PCT:.2f}% | Telegram: {'sí' if not args.no_telegram else 'no'} | Excel: {'sí' if not args.no_excel else 'no'}")
    providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    todos: list[dict] = []; conteo: dict[str, int] = {}
    for p in providers:
        print(f"\n{'='*22} {p.upper()} {'='*22}")
        try:
            eventos = obtener_eventos_por_provider(p, args)
        except Exception as ex:
            print(f"  [{p.upper()}] ERROR no controlado: {type(ex).__name__}: {ex}"); eventos = []
        conteo[p] = len(eventos); todos.extend(eventos)
        if args.show_samples:
            mostrar_muestra(p.upper(), eventos)
        time.sleep(max(0.03, args.sleep_between_providers))
    imprimir_resumen_casas(conteo, todos)
    oportunidades = buscar_arbitraje_multicasa(todos)
    print(f"\nMercados encontrados antes de revalidaciones: {len(oportunidades)}")
    oportunidades = revalidar_oportunidades_playdoit(oportunidades, args)
    oportunidades = revalidar_oportunidades_rushbet(oportunidades, args)
    oportunidades = _filtrar_playdoit_inestable(oportunidades, args)
    print(f"Mercados encontrados dentro del rango seguro: {len(oportunidades)}")
    if not args.no_excel:
        excel_path = Path(args.excel)
        if not excel_path.is_absolute():
            excel_path = BASE_DIR / excel_path
        actualizar_excel_integrado(excel_path, oportunidades, args.excel_max_rows)
    if not oportunidades:
        print("Sin oportunidades seguras dentro del rango configurado."); return
    nuevas_enviadas = repetidas_ignoradas = mejoradas = 0
    for idx, op in enumerate(oportunidades[:args.max_results], start=1):
        imprimir_oportunidad_resumida(op, idx, args)
        if args.no_telegram:
            continue
        debe, clave, motivo, score_actual, score_anterior = _debe_enviar_por_mejora(op, enviados, args)
        if not debe:
            repetidas_ignoradas += 1
            if getattr(args, "debug", False):
                print(f"  ⏸️ No se envía: ya estaba registrada mejor o igual. Mejor anterior: {_score_texto(score_anterior or 0)} | ahora: {_score_texto(score_actual)}")
            continue
        if nuevas_enviadas >= args.max_telegram_per_round:
            continue
        msg = _prefijo_mejora(motivo, score_actual, score_anterior) + msg_oportunidad_simple(op, args)
        if enviar_telegram(msg):
            _actualizar_estado_oportunidad(enviados, clave, op, score_actual)
            nuevas_enviadas += 1
            if motivo == "mejora":
                mejoradas += 1; print(f"  🔁 Notificación reenviada porque mejoró: antes {_score_texto(score_anterior or 0)}, ahora {_score_texto(score_actual)}")
            else:
                print("  ✅ Notificación nueva enviada a Telegram")
    if not args.no_telegram:
        if nuevas_enviadas == 0:
            print(f"\nTelegram: no hubo oportunidades nuevas o mejores para enviar. Repetidas ignoradas: {repetidas_ignoradas}.")
        else:
            print(f"\nTelegram: {nuevas_enviadas} notificación(es) enviada(s). Mejoradas reenviadas: {mejoradas}. Repetidas ignoradas: {repetidas_ignoradas}.")



# ═══════════════════════════════════════════════════════════════
# PATCH V15 — NUEVAS CASAS EXPERIMENTALES
# Agrega: 22bet, TeamMéxico, 888sport, Sportium y GG.bet.
# 22bet y TeamMéxico son los más viables; 888/Sportium/GG.bet van en modo
# conservador/experimental y pueden devolver 0 si el feed no coincide.
# ═══════════════════════════════════════════════════════════════

try:
    ALTENAR_CFG.setdefault("TeamMexico", {
        "integration": "teammexicobets_dark",
        "referer": "https://www.teammexico.mx/sports",
        "cookie_name": "",
    })
except Exception:
    pass


def obtener_teammexico(args) -> list[dict]:
    return obtener_altenar("TeamMexico", "teammexicobets_dark", "https://www.teammexico.mx/sports", "", args)


# ──────────────────────────────────────────────
# 22bet — feed tipo 1xBet
# ──────────────────────────────────────────────
SESSION_22BET = requests.Session()
BASE_22BET = "https://22bet.com/service-api"
HEADERS_22BET = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    "User-Agent": USER_AGENT,
    "Referer": "https://22bet.com/es/line",
    "x-requested-with": "XMLHttpRequest",
}


def _url_22bet(path: str, params: dict[str, Any]) -> str:
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    return f"{BASE_22BET}{path}?{urlencode(clean)}"


def obtener_sports_22bet(args) -> dict[int, str]:
    url = _url_22bet("/LineFeed/GetSportsShortZip", {
        "lng": "es", "country": 120, "partner": 151, "virtualSports": "true", "gr": 151,
        "groupChamps": "true",
    })
    data = _http_get_json(SESSION_22BET, url, HEADERS_22BET, "22BET Sports", args)
    sports: dict[int, str] = {}
    if isinstance(data, dict) and isinstance(data.get("Value"), list):
        for item in data["Value"]:
            if isinstance(item, dict):
                sid = item.get("I")
                name = item.get("N") or item.get("E") or ""
                if isinstance(sid, int) and name:
                    sports.setdefault(sid, str(name))
    if not sports:
        sports = {1: "Fútbol", 3: "Baloncesto", 4: "Tenis", 5: "Béisbol", 6: "Voleibol", 10: "Tenis de mesa", 13: "Fútbol americano", 40: "eSports"}
    filtro = _parsear_sports_arg(getattr(args, "sports", "all"))
    if filtro is not None:
        sports = {sid: name for sid, name in sports.items() if sid in filtro}
    if getattr(args, "max_sports", 0) and args.max_sports > 0:
        sports = dict(list(sports.items())[:args.max_sports])
    print(f"  [22BET] deportes a consultar: {len(sports)}")
    return sports


def _items_xbet_like(evento: dict, include_alt_lines: bool) -> list[dict]:
    items = []
    for item in evento.get("E") or []:
        if isinstance(item, dict):
            it = dict(item); it["_src"] = "E"; items.append(it)
    if include_alt_lines:
        for grupo in evento.get("AE") or []:
            if not isinstance(grupo, dict):
                continue
            for item in grupo.get("ME") or []:
                if isinstance(item, dict):
                    it = dict(item); it["_src"] = "AE"; items.append(it)
    dedup = {}
    for it in items:
        key = (it.get("G"), it.get("T"), it.get("P"))
        if key not in dedup or (dedup[key].get("_src") == "AE" and it.get("_src") == "E"):
            dedup[key] = it
    return list(dedup.values())


def _parsear_mercados_xbet_like(evento: dict, include_alt_lines: bool, casa: str) -> dict[str, list[dict]]:
    mercados: dict[str, list[dict]] = defaultdict(list)
    items = _items_xbet_like(evento, include_alt_lines)

    g1_items = [it for it in items if it.get("G") == 1 and it.get("T") in (1, 2, 3)]
    if not any(it.get("T") == 2 for it in g1_items):
        by_t = {it.get("T"): it for it in g1_items if isinstance(it.get("C"), (int, float)) and it.get("C") > 1 and not it.get("B")}
        if 1 in by_t and 3 in by_t:
            h, a = by_t[1], by_t[3]
            mercados["ganador_2vias"].append(_bet(casa, evento.get("O1", "Local"), h["C"], american=h.get("CV"), side="home", source=f"{casa}:{h.get('_src')}", raw={"G":1,"T":1}, event_id=evento.get("I"), market_std="ganador_2vias"))
            mercados["ganador_2vias"].append(_bet(casa, evento.get("O2", "Visitante"), a["C"], american=a.get("CV"), side="away", source=f"{casa}:{a.get('_src')}", raw={"G":1,"T":3}, event_id=evento.get("I"), market_std="ganador_2vias"))

    for it in items:
        price = it.get("C")
        if not isinstance(price, (int, float)) or price <= 1 or it.get("B"):
            continue
        grupo, tipo, linea, src = it.get("G"), it.get("T"), it.get("P"), it.get("_src", "E")
        if grupo == 17 and tipo in (9, 10) and isinstance(linea, (int, float)):
            lado = "over" if tipo == 9 else "under"
            mercados["total"].append(_bet(casa, f"Más de {linea}" if lado == "over" else f"Menos de {linea}", price, american=it.get("CV"), side=lado, line=float(linea), source=f"{casa}:{src}", raw={"G":grupo,"T":tipo,"P":linea}, event_id=evento.get("I"), market_std="total"))
        elif grupo == 19 and tipo in (180, 181):
            yn = "YES" if tipo == 180 else "NO"
            mercados["ambos_marcan"].append(_bet(casa, "Sí" if yn == "YES" else "No", price, american=it.get("CV"), yesno=yn, source=f"{casa}:{src}", raw={"G":grupo,"T":tipo}, event_id=evento.get("I"), market_std="ambos_marcan"))
    return {k: v for k, v in mercados.items() if v}


def obtener_22bet(args) -> list[dict]:
    partidos: list[dict] = []
    vistos: set[Any] = set()
    sports = obtener_sports_22bet(args)
    endpoints = [
        ("22BET Live all", _url_22bet("/LiveFeed/Get1x2_VZip", {
            "count": getattr(args, "count_1xbet", COUNT_1XBET_DEFAULT), "lng": "es", "gr": 151, "cfview": 2,
            "mode": 4, "country": 120, "partner": 151, "virtualSports": "true", "noFilterBlockEvent": "true",
        }), True, None)
    ]
    for sid, sname in sports.items():
        endpoints.append((f"22BET Line {sid}:{sname}", _url_22bet("/LineFeed/Get1x2_VZip", {
            "sports": sid, "count": getattr(args, "count_1xbet", COUNT_1XBET_DEFAULT), "lng": "es", "cfview": 2,
            "mode": 4, "country": 120, "partner": 151, "getEmpty": "true", "virtualSports": "true",
        }), False, sid))
    for nombre, url, es_live_endpoint, sid_endpoint in endpoints:
        data = _http_get_json(SESSION_22BET, url, HEADERS_22BET, nombre, args)
        if not isinstance(data, dict) or data.get("Success") is False:
            continue
        eventos = data.get("Value") or []
        if not isinstance(eventos, list):
            continue
        crudos = len(eventos); utiles = 0; filtro_sports = set(sports.keys())
        for ev in eventos:
            if not isinstance(ev, dict):
                continue
            sid = ev.get("SI")
            if sid_endpoint is not None and sid != sid_endpoint:
                continue
            if sid_endpoint is None and filtro_sports and sid not in filtro_sports:
                continue
            event_id = ev.get("I") or (ev.get("O1"), ev.get("O2"), ev.get("S"), ev.get("L"))
            key_visto = ("live" if es_live_endpoint else "line", event_id)
            if key_visto in vistos:
                continue
            vistos.add(key_visto)
            eq1, eq2 = ev.get("O1") or "", ev.get("O2") or ""
            if not eq1 or not eq2:
                continue
            mercados = _parsear_mercados_xbet_like(ev, getattr(args, "include_alt_lines", False), "22bet")
            if not mercados:
                continue
            utiles += 1
            partidos.append({
                "nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2, "liga": ev.get("L", ""),
                "deporte": ev.get("SN") or sports.get(sid, str(sid or "")), "sport_id": sid,
                "es_live": bool(es_live_endpoint), "casa": "22bet", "mercados": mercados,
                "event_id": event_id, "start_ts": ev.get("S"), "start": ev.get("S"),
            })
        print(f"  [{nombre}] eventos crudos={crudos} útiles={utiles}")
        if not es_live_endpoint:
            time.sleep(max(0.04, getattr(args, "sleep_between_requests", 0.12)))
    print(f"  [22BET] partidos parseados={len(partidos)}")
    return partidos


# ──────────────────────────────────────────────
# Parsers experimentales genéricos para 888/Sportium/GG.bet
# ──────────────────────────────────────────────

def _gen_price(x: Any) -> float | None:
    try:
        v = float(str(x).replace(",", "."))
    except Exception:
        return None
    if 1 < v < 1000:
        return v
    if 1000 < v < 1000000:
        return round(v / 1000.0, 4)
    return None


def _gen_walk(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _gen_walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _gen_walk(v)


def _gen_get(d: dict, keys: list[str], default=""):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d.get(k)
    return default


def _gen_names(ev: dict) -> tuple[str, str]:
    eq1 = _gen_get(ev, ["homeName", "HomeTeamName", "homeTeamName", "O1", "team1Name", "competitor1Name", "home"])
    eq2 = _gen_get(ev, ["awayName", "AwayTeamName", "awayTeamName", "O2", "team2Name", "competitor2Name", "away"])
    if isinstance(eq1, dict): eq1 = _gen_get(eq1, ["name", "label", "title"])
    if isinstance(eq2, dict): eq2 = _gen_get(eq2, ["name", "label", "title"])
    if eq1 and eq2:
        return str(eq1), str(eq2)
    for key in ("competitors", "participants", "teams", "runners"):
        arr = ev.get(key)
        if isinstance(arr, list) and len(arr) >= 2:
            n1 = _gen_get(arr[0], ["name", "label", "title", "shortName"])
            n2 = _gen_get(arr[1], ["name", "label", "title", "shortName"])
            if n1 and n2:
                return str(n1), str(n2)
    name = _gen_get(ev, ["name", "eventName", "title", "label", "displayName"])
    if isinstance(name, str):
        parts = re.split(r"\s+(?:vs\.?|v)\s+", name, maxsplit=1, flags=re.I)
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip()
    return "", ""


def _gen_outs(m: Any) -> list[dict]:
    if not isinstance(m, dict):
        return []
    out = []
    for k in ("outcomes", "selections", "bets", "prices", "runners", "odds", "items"):
        v = m.get(k)
        if isinstance(v, list):
            for x in v:
                if isinstance(x, dict):
                    price = _gen_price(_gen_get(x, ["odds", "price", "decimal", "decimalOdds", "OddsDecimal", "oddsDecimal", "value", "currentPrice"]))
                    name = _gen_get(x, ["name", "label", "title", "displayName", "betName", "BetName", "CouponName", "selectionName", "runnerName", "participant"])
                    if price and name:
                        out.append(x)
    return out


def _gen_label(o: dict) -> str:
    return str(_gen_get(o, ["name", "label", "title", "displayName", "betName", "BetName", "CouponName", "selectionName", "runnerName", "participant"], ""))


def _gen_parse_json_provider(casa: str, data: Any, deporte_default: str = "") -> list[dict]:
    partidos = []
    seen = set()
    for ev in _gen_walk(data):
        if not isinstance(ev, dict):
            continue
        eq1, eq2 = _gen_names(ev)
        if not eq1 or not eq2:
            continue
        mercados: dict[str, list[dict]] = defaultdict(list)
        for m in _gen_walk(ev):
            outs = _gen_outs(m)
            if len(outs) < 2 or len(outs) > 4:
                continue
            mname = str(_gen_get(m, ["name", "marketName", "title", "label", "displayName", "type", "templateName"], ""))
            mnorm = norm_text(mname)
            # Moneyline 2 vías, muy conservador.
            if len(outs) == 2 and (not mnorm or any(w in mnorm for w in ["match", "money", "winner", "ganador", "partido", "win"])):
                labels = [_gen_label(outs[0]), _gen_label(outs[1])]
                if not any(_label_es_empate(x) for x in labels):
                    ok1 = max(similitud(labels[0], eq1), similitud(labels[1], eq1)) >= 0.58
                    ok2 = max(similitud(labels[0], eq2), similitud(labels[1], eq2)) >= 0.58
                    if ok1 and ok2:
                        for o in outs:
                            lab = _gen_label(o); price = _gen_price(_gen_get(o, ["odds", "price", "decimal", "decimalOdds", "OddsDecimal", "oddsDecimal", "value", "currentPrice"]))
                            side = "home" if similitud(lab, eq1) >= similitud(lab, eq2) else "away"
                            mercados["ganador_2vias"].append(_bet(casa, lab, price, side=side, source=f"{casa}:experimental", raw={"market": mname}, event_id=_gen_get(ev, ["id", "eventId", "event_id", "matchId"]), market_std="ganador_2vias"))
            # Totales si la línea viene en la etiqueta.
            total_items = []
            for o in outs:
                parsed = _parsear_total_label(_gen_label(o))
                if parsed:
                    side, line = parsed
                    price = _gen_price(_gen_get(o, ["odds", "price", "decimal", "decimalOdds", "OddsDecimal", "oddsDecimal", "value", "currentPrice"]))
                    total_items.append((o, side, line, price))
            if len(total_items) >= 2 and any(w in mnorm for w in ["total", "over", "under", "mas", "menos", "goals", "points"]):
                for o, side, line, price in total_items:
                    mercados["total"].append(_bet(casa, _gen_label(o), price, side=side, line=float(line), source=f"{casa}:experimental", raw={"market": mname}, event_id=_gen_get(ev, ["id", "eventId", "event_id", "matchId"]), market_std="total"))
        if not mercados:
            continue
        event_id = _gen_get(ev, ["id", "eventId", "event_id", "matchId"], f"{eq1}-{eq2}")
        key = (str(event_id), norm_text(eq1), norm_text(eq2), tuple(sorted(mercados.keys())))
        if key in seen:
            continue
        seen.add(key)
        liga = str(_gen_get(ev, ["leagueName", "competitionName", "tournamentName", "regionName", "categoryName", "groupName"], ""))
        deporte = str(_gen_get(ev, ["sportName", "categoryName", "sport", "sportType"], deporte_default))
        status = norm_text(str(_gen_get(ev, ["status", "phase", "state", "eventStatus"], "")))
        partidos.append({"nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2, "liga": liga, "deporte": deporte, "sport_id": deporte_default, "es_live": any(x in status for x in ["live", "started", "inplay"]), "casa": casa, "mercados": mercados, "event_id": event_id, "start": _gen_get(ev, ["start", "startTime", "startDate", "scheduledStart"])})
    return partidos


SESSION_888 = requests.Session()
HEADERS_888 = {"Accept": "application/json, text/plain, */*", "User-Agent": USER_AGENT, "Referer": "https://www.888sport.com/es/"}


def obtener_888sport(args) -> list[dict]:
    cats = [x.strip() for x in "football,tennis,baseball,basketball,ice-hockey,american-football,volleyball,table-tennis".split(",")]
    partidos = []
    for cat in cats:
        for url in [f"https://spectate-web.888sport.com/spectate/sportsbook-req/getUpcomingEvents/{cat}/today", f"https://spectate-web.888sport.com/spectate/eventsrequest/getEventsDigest/{cat}"]:
            data = _http_get_json(SESSION_888, url, HEADERS_888, f"888SPORT {cat}", args)
            if data is not None:
                parsed = _gen_parse_json_provider("888sport", data, cat)
                print(f"  [888SPORT {cat}] útiles={len(parsed)}")
                partidos.extend(parsed)
            time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))
    out=[]; seen=set()
    for ev in partidos:
        k=(str(ev.get('event_id')),norm_text(ev.get('nombre','')),','.join(sorted(ev.get('mercados',{}).keys())))
        if k not in seen:
            seen.add(k); out.append(ev)
    print(f"  [888SPORT] partidos parseados={len(out)}")
    return out


SESSION_SPORTIUM = requests.Session()
HEADERS_SPORTIUM = {"Accept": "application/json, text/plain, */*", "User-Agent": USER_AGENT, "Referer": "https://www.sportiumbet.mx/apuestas/sports"}


def obtener_sportium(args) -> list[dict]:
    partidos = []
    base = "1776862385_1_es"
    max_slices = 12
    for sid in range(707023, 707041):
        if max_slices <= 0:
            break
        max_slices -= 1
        url = f"https://sportswidget-cdn.sportiumbet.mx/v2/getslice/{base}_{sid}_0"
        data = _http_get_json(SESSION_SPORTIUM, url, HEADERS_SPORTIUM, f"SPORTIUM slice={sid}", args)
        if data is not None:
            parsed = _gen_parse_json_provider("Sportium", data, "sportium")
            print(f"  [SPORTIUM slice={sid}] útiles={len(parsed)}")
            partidos.extend(parsed)
        time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))
    print(f"  [SPORTIUM] partidos parseados={len(partidos)}")
    return partidos


SESSION_GGBET = requests.Session()
HEADERS_GGBET = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT, "Referer": "https://gg.bet/es"}


def obtener_ggbet(args) -> list[dict]:
    query = """
    query GetSportEventListByFilters($offset:Int!, $limit:Int!, $matchStatuses:[SportEventStatus!], $marketLimit:Int) {
      sportEventListByFilters(offset:$offset, limit:$limit, matchStatuses:$matchStatuses, marketLimit:$marketLimit) {
        items { id name slug status startAt startDate sport { id name } tournament { id name } competitors { id name } markets { id name status selections { id name odds status } } }
      }
    }
    """
    payload = {"operationName": "GetSportEventListByFilters", "variables": {"offset": 0, "limit": 80, "matchStatuses": ["PREMATCH"], "marketLimit": 6}, "query": query}
    data = _http_post_json(SESSION_GGBET, "https://gg.bet/graphql", HEADERS_GGBET, payload, "GGBET GraphQL", args)
    if not isinstance(data, dict) or data.get("errors"):
        print("  [GGBET] no devolvió eventos útiles con el query experimental")
        return []
    parsed = _gen_parse_json_provider("GG.bet", data, "ggbet")
    print(f"  [GGBET] partidos parseados={len(parsed)}")
    return parsed


# Revalidación Altenar general para Playdoit/Winpot/TeamMéxico cuando haya detalle.
def revalidar_oportunidades_playdoit(oportunidades: list[dict], args) -> list[dict]:
    if getattr(args, "no_revalidar_playdoit", False):
        return oportunidades
    casas_altenar = {"Playdoit", "Winpot", "TeamMexico"}
    salida=[]; revisadas=descartadas=0
    for op in oportunidades:
        toca = any(str(a.get("casa")) in casas_altenar for a in op.get("apuestas", []) or [])
        if not toca:
            salida.append(op); continue
        revisadas += 1
        ok = True
        for a in op.get("apuestas", []) or []:
            if str(a.get("casa")) in casas_altenar:
                if not _revalidar_cuota_altenar_detalle(a, args):
                    ok = False
                    print(f"  [DESCARTADA ALTENAR] No pude revalidar {a.get('casa')} event_id={a.get('event_id')} marketId={a.get('marketId')} oddId={a.get('oddId')}")
                    break
        if not ok:
            descartadas += 1; continue
        precios=[float(a.get('price',0)) for a in op.get('apuestas',[]) or []]
        margen=calcular_margen(precios)
        if margen <= MAX_LOSS_PCT:
            op['margen']=margen; salida.append(op)
        else:
            descartadas += 1
            print(f"  [DESCARTADA ALTENAR] Tras revalidar, margen subió a {margen:.2f}% (> {MAX_LOSS_PCT:.2f}%).")
    if revisadas or descartadas:
        print(f"  [REVALIDACIÓN ALTENAR] revisadas={revisadas} | descartadas={descartadas} | finales={len(salida)}")
    salida.sort(key=lambda op: op.get('margen',999))
    return salida


# Router con todos los proveedores.
def obtener_eventos_por_provider(provider: str, args) -> list[dict]:
    p = provider.lower().strip().replace("-", "").replace("_", "")
    if p == "playdoit":
        return obtener_altenar("Playdoit", "playdoit2", "https://www.playdoit.mx/", COOKIE_PLAYDOIT, args)
    if p == "winpot":
        return obtener_altenar("Winpot", "winpot.mx", "https://www.winpot.mx/", "", args)
    if p in ("teammexico", "team", "teammexicobets"):
        return obtener_teammexico(args)
    if p in ("1xbet", "xbet"):
        return obtener_1xbet(args)
    if p == "22bet":
        return obtener_22bet(args)
    if p == "rushbet":
        return obtener_rushbet(args)
    if p == "betway":
        return obtener_betway(args)
    if p == "caliente":
        return obtener_caliente(args)
    if p == "betcris":
        return obtener_betcris(args)
    if p == "betsson":
        return obtener_betsson(args)
    if p in ("888sport", "888"):
        return obtener_888sport(args)
    if p == "sportium":
        return obtener_sportium(args)
    if p in ("ggbet", "gg"):
        return obtener_ggbet(args)
    print(f"  [WARN] proveedor desconocido: {provider}")
    return []



# ═══════════════════════════════════════════════════════════════
# PATCH V16 — HAR NUEVOS: Novibet, 888sport, Betsson, Betcris, Betway, Codere, Caliente
# Esta sección sobreescribe algunos parsers experimentales anteriores.
# ═══════════════════════════════════════════════════════════════

def _safe_float_v16(x):
    try:
        if x is None or x == "":
            return None
        return float(str(x).replace(",", "."))
    except Exception:
        return None


# ──────────────────────────────────────────────
# 888sport — parser específico según HAR getUpcomingEvents
# ──────────────────────────────────────────────

SESSION_888 = requests.Session()
HEADERS_888 = {
    "Accept": "application/json, text/plain, */*",
    "User-Agent": USER_AGENT,
    "Referer": "https://www.888sport.com/es/",
}

_888_CATS = "football,tennis,baseball,basketball,ice-hockey,american-football,volleyball,table-tennis,esports,handball".split(",")

def _888_participantes(ev: dict) -> tuple[str, str]:
    name = str(ev.get("name") or ev.get("event_name") or "").strip()
    if " @ " in name:
        a, b = name.split(" @ ", 1)
        # 888 en béisbol usa Away @ Home, pero para comparar solo necesitamos ambos nombres.
        return b.strip(), a.strip()
    if " vs " in name.lower():
        a, b = re.split(r"\s+vs\s+", name, maxsplit=1, flags=re.I)
        return a.strip(), b.strip()
    if " - " in name:
        a, b = name.split(" - ", 1)
        return a.strip(), b.strip()
    comps = ev.get("competitors") or ev.get("participants") or []
    if isinstance(comps, list) and len(comps) >= 2:
        a = str(comps[0].get("name") or comps[0].get("label") or "")
        b = str(comps[1].get("name") or comps[1].get("label") or "")
        return a.strip(), b.strip()
    return "", ""


def _parsear_888_data(data: dict, cat: str) -> list[dict]:
    eventos = data.get("events") or {}
    if isinstance(eventos, list):
        eventos_iter = eventos
    elif isinstance(eventos, dict):
        eventos_iter = list(eventos.values())
    else:
        eventos_iter = []

    partidos = []
    for ev in eventos_iter:
        if not isinstance(ev, dict):
            continue
        if not (ev.get("betable", True) and ev.get("active", True)):
            continue
        eq1, eq2 = _888_participantes(ev)
        if not eq1 or not eq2:
            continue

        mercados: dict[str, list[dict]] = defaultdict(list)
        markets = ev.get("markets") or {}
        if isinstance(markets, list):
            markets_iter = markets
        elif isinstance(markets, dict):
            markets_iter = list(markets.values())
        else:
            markets_iter = []

        for m in markets_iter:
            if not isinstance(m, dict) or not (m.get("betable", True) and m.get("active", True)):
                continue
            mid = m.get("id")
            mname = str(m.get("name") or m.get("label") or "")
            mn = norm_text(mname)
            sels = m.get("selections") or {}
            if isinstance(sels, dict):
                sels_iter = list(sels.values())
            else:
                sels_iter = sels if isinstance(sels, list) else []
            sels_ok = []
            for s in sels_iter:
                if not isinstance(s, dict) or not (s.get("betable", True) and s.get("active", True)):
                    continue
                price = _safe_float_v16(s.get("decimal_price") or s.get("decimalPrice") or s.get("price"))
                if not price or price <= 1:
                    continue
                label = str(s.get("name") or s.get("label") or "").strip()
                sels_ok.append((s, label, price))
            if not sels_ok:
                continue

            # Moneyline / ganador 2 vías.
            if len(sels_ok) == 2 and any(k in mn for k in ["ganador", "perdedor", "moneyline", "money line", "winner", "match winner"]):
                if not any(_label_es_empate(label) for _, label, _ in sels_ok):
                    for s, label, price in sels_ok:
                        side = "home" if similitud(label, eq1) >= similitud(label, eq2) else "away"
                        mercados["ganador_2vias"].append(_bet(
                            "888sport", label or (eq1 if side == "home" else eq2), price,
                            side=side, participant=label, selection=label,
                            market=mname, marketId=mid, outcomeId=s.get("id"),
                            event_id=ev.get("id"), source="888sport:getUpcomingEvents",
                            start=ev.get("start_time") or ev.get("scheduled_date"),
                        ))

            # Totales principales.
            if any(k in mn for k in ["total", "mas de", "menos de", "over under", "carreras", "puntos", "goles"]):
                for s, label, price in sels_ok:
                    parsed = _parsear_total_label(label)
                    line = _safe_float_v16(s.get("special_odds_value") or s.get("line"))
                    if parsed:
                        side, line2 = parsed
                        line = line if line is not None else line2
                    else:
                        labn = norm_text(label)
                        if "mas" in labn or "over" in labn:
                            side = "over"
                        elif "menos" in labn or "under" in labn:
                            side = "under"
                        else:
                            continue
                    if line is None:
                        continue
                    mercados["total"].append(_bet(
                        "888sport", f"{'Más' if side == 'over' else 'Menos'} {line}", price,
                        side=side, line=float(line), selection=label,
                        market=mname, marketId=mid, outcomeId=s.get("id"),
                        event_id=ev.get("id"), source="888sport:getUpcomingEvents",
                        start=ev.get("start_time") or ev.get("scheduled_date"),
                    ))

            # Ambos marcan.
            if "ambos" in mn and ("anotan" in mn or "marcan" in mn):
                for s, label, price in sels_ok:
                    yn = _parsear_yesno(label)
                    if yn:
                        mercados["ambos_marcan"].append(_bet(
                            "888sport", "Sí" if yn == "YES" else "No", price,
                            yesno=yn, selection=label, market=mname, marketId=mid,
                            outcomeId=s.get("id"), event_id=ev.get("id"),
                            source="888sport:getUpcomingEvents",
                            start=ev.get("start_time") or ev.get("scheduled_date"),
                        ))

        mercados = {k: v for k, v in mercados.items() if v}
        if mercados:
            partidos.append({
                "nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2,
                "liga": ev.get("tournament_display_name") or ev.get("tournament_name") or "",
                "deporte": ev.get("sport_name") or cat,
                "sport_id": ev.get("sport_slug") or cat,
                "es_live": bool(ev.get("inplay") or str(ev.get("event_status","")).upper() == "LIVE"),
                "casa": "888sport", "mercados": mercados, "event_id": ev.get("id"),
                "start": ev.get("start_time"),
            })
    return partidos


def obtener_888sport(args) -> list[dict]:
    partidos = []
    cats = [x.strip() for x in getattr(args, "sport888_categories", ",".join(_888_CATS)).split(",") if x.strip()] if hasattr(args, "sport888_categories") else _888_CATS
    for cat in cats:
        urls = [
            f"https://spectate-web.888sport.com/spectate/sportsbook-req/getUpcomingEvents/{cat}/today",
            f"https://spectate-web.888sport.com/spectate/sportsbook-req/getUpcomingEvents/{cat}/tomorrow",
        ]
        for url in urls:
            data = _http_get_json(SESSION_888, url, HEADERS_888, f"888SPORT {cat}", args)
            utiles = 0
            if isinstance(data, dict):
                parsed = _parsear_888_data(data, cat)
                utiles = len(parsed)
                partidos.extend(parsed)
            print(f"  [888SPORT {cat}] útiles={utiles}")
            time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))

    out=[]; seen=set()
    for ev in partidos:
        k=(str(ev.get('event_id')), norm_text(ev.get('nombre','')), ','.join(sorted(ev.get('mercados',{}).keys())))
        if k not in seen:
            seen.add(k); out.append(ev)
    print(f"  [888SPORT] partidos parseados={len(out)}")
    return out


# ──────────────────────────────────────────────
# BETSSON — parser ajustado a widgets/events-table/v2 y widget/event/v2
# ──────────────────────────────────────────────

BETSSON_ML_TEMPLATES = {"ML", "MW2W", "ESNMOWINNER2W"}
BETSSON_TOTAL_TEMPLATES = {"TR", "PTSOUROLMID", "MTG2WIO", "RUNOUROLMID", "ROU", "TGOUROLMID", "TOUROLMID", "ESNMOTOTAL"}
BETSSON_BOTH_TEMPLATES = {"BTTS", "ESFMBTS"}

def _parsear_betsson_data(data: dict) -> list[dict]:
    d = data.get("data") or {}
    events = d.get("events") or []
    markets = d.get("markets") or []
    selections = d.get("selections") or []

    markets_by_event: dict[str, list[dict]] = defaultdict(list)
    for m in markets:
        if isinstance(m, dict) and m.get("eventId"):
            markets_by_event[str(m.get("eventId"))].append(m)

    sels_by_market: dict[str, list[dict]] = defaultdict(list)
    for s in selections:
        if isinstance(s, dict) and s.get("marketId"):
            sels_by_market[str(s.get("marketId"))].append(s)

    partidos = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        event_id = str(ev.get("id") or "")
        eq1, eq2 = _betsson_participantes(ev)
        if not event_id or not eq1 or not eq2:
            continue

        mercados: dict[str, list[dict]] = defaultdict(list)
        for m in markets_by_event.get(event_id, []):
            if str(m.get("status", "")).lower() != "open":
                continue
            mid = str(m.get("id") or "")
            tmpl = str(m.get("marketTemplateId") or "")
            mlabel = str(m.get("label") or m.get("marketFriendlyName") or tmpl)
            msels = [s for s in sels_by_market.get(mid, []) if str(s.get("status", "")).lower() == "open" and _safe_float_v16(s.get("odds")) and _safe_float_v16(s.get("odds")) > 1]

            # Ganador 2 vías únicamente con 2 selecciones; se omite MW3W de fútbol.
            if tmpl in BETSSON_ML_TEMPLATES and len(msels) == 2:
                for s in msels:
                    label = str(s.get("participant") or s.get("participantLabel") or s.get("label") or "").strip()
                    side = "home" if str(s.get("selectionTemplateId","")).upper() == "HOME" or bool(s.get("isHomeTeam")) or similitud(label, eq1) >= similitud(label, eq2) else "away"
                    mercados["ganador_2vias"].append(_bet(
                        "Betsson", label or (eq1 if side=="home" else eq2), float(s.get("odds")),
                        side=side, participant=label, selection=label, market=mlabel,
                        marketId=mid, outcomeId=s.get("id"), event_id=event_id,
                        source="Betsson:events-table", start=ev.get("startTime") or ev.get("deadline"),
                    ))

            if tmpl in BETSSON_TOTAL_TEMPLATES or any(k in norm_text(mlabel) for k in ["total", "goles", "puntos", "carreras"]):
                for s in msels:
                    label = str(s.get("label") or s.get("alternateLabel") or s.get("shortLabel") or "")
                    side = _betsson_side_selection(s)
                    line = _safe_float_v16(m.get("lineValue") or m.get("lineValueRaw"))
                    if side is None:
                        parsed = _parsear_total_label(label)
                        if parsed:
                            side, line2 = parsed
                            line = line if line not in (None, 0.0) else line2
                    if side in ("over", "under") and line not in (None, ""):
                        mercados["total"].append(_bet(
                            "Betsson", f"{'Más' if side=='over' else 'Menos'} {line}", float(s.get("odds")),
                            side=side, line=float(line), selection=label, market=mlabel,
                            marketId=mid, outcomeId=s.get("id"), event_id=event_id,
                            source="Betsson:events-table", start=ev.get("startTime") or ev.get("deadline"),
                        ))

            if tmpl in BETSSON_BOTH_TEMPLATES or ("ambos" in norm_text(mlabel) and ("anotan" in norm_text(mlabel) or "marcan" in norm_text(mlabel))):
                for s in msels:
                    label = str(s.get("label") or s.get("alternateLabel") or "")
                    yn = _parsear_yesno(label)
                    if yn:
                        mercados["ambos_marcan"].append(_bet(
                            "Betsson", "Sí" if yn=="YES" else "No", float(s.get("odds")),
                            yesno=yn, selection=label, market=mlabel, marketId=mid,
                            outcomeId=s.get("id"), event_id=event_id, source="Betsson:events-table",
                            start=ev.get("startTime") or ev.get("deadline"),
                        ))

        mercados = {k:v for k,v in mercados.items() if v}
        if mercados:
            partidos.append({
                "nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2,
                "liga": ev.get("competitionName") or "", "deporte": ev.get("categoryName") or "",
                "sport_id": ev.get("categoryId"), "es_live": bool(ev.get("isLive")),
                "casa": "Betsson", "mercados": mercados, "event_id": event_id,
                "start": ev.get("startTime") or ev.get("deadline"),
            })
    return partidos


# ──────────────────────────────────────────────
# BETCRIS — incluye ParentUUID nuevo del HAR
# ──────────────────────────────────────────────

BETCRIS_DEFAULT_CATEGORIES_V16 = "E4AA39B1-3AB8-4F4E-95B9-17CD4A234CC0," + str(globals().get("BETCRIS_DEFAULT_CATEGORIES", ""))

def obtener_betcris(args) -> list[dict]:
    session = requests.Session()
    headers = _headers_betcris()
    cats_raw = getattr(args, "betcris_categories", BETCRIS_DEFAULT_CATEGORIES_V16) or BETCRIS_DEFAULT_CATEGORIES_V16
    cats = []
    for c in str(cats_raw).split(","):
        c = c.strip()
        if c and c not in cats:
            cats.append(c)
    max_cats = int(getattr(args, "max_betcris_categories", 0) or 0)
    if max_cats > 0:
        cats = cats[:max_cats]
    partidos = []
    seen = set()
    for idx, cat in enumerate(cats, start=1):
        data = _http_post_json(session, BETCRIS_ENDPOINT, headers, _payload_betcris_category(cat), f"BETCRIS {idx}/{len(cats)}", args)
        utiles = 0; crudos = 0
        if isinstance(data, dict):
            for group in data.get("groups", []) or []:
                for game in group.get("games", []) or []:
                    crudos += 1
                    ev = _parsear_betcris_game(game)
                    if not ev:
                        continue
                    key = str(ev.get("event_id") or ev.get("nombre"))
                    if key in seen:
                        continue
                    seen.add(key); partidos.append(ev); utiles += 1
            # Algunos responses vienen como {"games":[...]} sin groups.
            for game in data.get("games", []) or []:
                crudos += 1
                ev = _parsear_betcris_game(game)
                if ev:
                    key = str(ev.get("event_id") or ev.get("nombre"))
                    if key not in seen:
                        seen.add(key); partidos.append(ev); utiles += 1
        print(f"  [BETCRIS {idx}/{len(cats)}] crudos={crudos} útiles={utiles}")
        time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))
    print(f"  [BETCRIS] partidos parseados={len(partidos)}")
    return partidos


# ──────────────────────────────────────────────
# NOVIBET — feed del HAR, solo mercados seguros de 2 vías
# ──────────────────────────────────────────────

SESSION_NOVIBET_V16 = requests.Session()
NOVIBET_ENDPOINTS_V16 = [
    "https://www.novibet.mx/spt/feed/marketviews/location/v2/4324/6051393/?lang=es-MX&timeZ=Central%20Standard%20Time%20(Mexico)&oddsR=1&usrGrp=MX",
]

def _cookie_novibet_v16() -> str:
    val = os.getenv("COOKIE_NOVIBET", "").strip()
    if val:
        return val
    try:
        path = BASE_DIR / "arb_bot.py"
        if path.exists():
            spec = importlib.util.spec_from_file_location("arb_bot_original_for_novibet", str(path))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)  # type: ignore
            return str(getattr(mod, "COOKIE_NOVIBET", "") or "")
    except Exception:
        pass
    return ""

def _headers_novibet_v16() -> dict:
    h = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
        "User-Agent": USER_AGENT,
        "Referer": "https://www.novibet.mx/apuestas-deportivas",
        "Origin": "https://www.novibet.mx",
        "x-gw-application-name": "NoviMX",
        "x-gw-channel": "WebPC",
        "x-gw-client-timezone": "America/Mexico_City",
        "x-gw-country-sysname": "MX",
        "x-gw-currency-sysname": "MXN",
        "x-gw-domain-key": "_MX",
        "x-gw-language-sysname": "es-MX",
        "x-gw-odds-representation": "Decimal",
        "x-gw-state-sysname": "CD",
        "x-gw-cms-key": "NoviMX",
    }
    ck = _cookie_novibet_v16()
    if ck:
        h["Cookie"] = ck
    return h

def _parsear_evento_novibet_v16(evento: dict, liga: str, deporte: str) -> dict | None:
    caps = evento.get("additionalCaptions") or {}
    eq1 = caps.get("competitor1") or evento.get("competitor1Caption") or ""
    eq2 = caps.get("competitor2") or evento.get("competitor2Caption") or ""
    if not eq1 or not eq2:
        name = str(evento.get("caption") or evento.get("eventCaption") or "")
        if " - " in name:
            eq1, eq2 = [x.strip() for x in name.split(" - ", 1)]
        elif " vs " in name.lower():
            eq1, eq2 = re.split(r"\s+vs\s+", name, 1, flags=re.I)
    if not eq1 or not eq2:
        return None
    mercados = defaultdict(list)
    for market in evento.get("markets", []) or []:
        if not isinstance(market, dict):
            continue
        bt = str(market.get("betTypeSysname") or "")
        mcap = str(market.get("caption") or market.get("marketCaption") or bt)
        items = market.get("betItems") or market.get("items") or []
        # Total fútbol y otros totales.
        if "UNDER_OVER" in bt or "TOTAL" in bt or any(k in norm_text(mcap) for k in ["total", "mas menos"]):
            for it in items:
                price = _safe_float_v16(it.get("price") or it.get("odd"))
                lab = str(it.get("caption") or it.get("name") or "")
                parsed = _parsear_total_label(lab)
                if price and parsed:
                    side, line = parsed
                    mercados["total"].append(_bet("Novibet", f"{'Más' if side=='over' else 'Menos'} {line}", price, side=side, line=float(line), market=mcap, event_id=evento.get("id") or evento.get("betContextId"), source="Novibet:location", selection=lab))
        if "BOTH_TEAMS_TO_SCORE" in bt or ("ambos" in norm_text(mcap) and "marc" in norm_text(mcap)):
            for it in items:
                price = _safe_float_v16(it.get("price") or it.get("odd"))
                lab = str(it.get("caption") or it.get("name") or "")
                yn = _parsear_yesno(lab)
                if price and yn:
                    mercados["ambos_marcan"].append(_bet("Novibet", "Sí" if yn=="YES" else "No", price, yesno=yn, market=mcap, event_id=evento.get("id") or evento.get("betContextId"), source="Novibet:location", selection=lab))
        # Ganador 2 vías, solo si no hay empate y hay dos selecciones.
        if ("MATCH_RESULT" in bt or "WINNER" in bt or "MONEY" in bt) and len(items) == 2:
            qs = []
            for it in items:
                price = _safe_float_v16(it.get("price") or it.get("odd"))
                lab = str(it.get("caption") or it.get("name") or "")
                if price and not _label_es_empate(lab):
                    side = "home" if similitud(lab, eq1) >= similitud(lab, eq2) else "away"
                    qs.append(_bet("Novibet", lab or (eq1 if side=="home" else eq2), price, side=side, participant=lab, selection=lab, market=mcap, event_id=evento.get("id") or evento.get("betContextId"), source="Novibet:location"))
            if len(qs) == 2:
                mercados["ganador_2vias"].extend(qs)
    mercados = {k:v for k,v in mercados.items() if v}
    if not mercados:
        return None
    return {"nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2, "liga": liga, "deporte": deporte, "es_live": bool((evento.get("liveData") or {}).get("isLive")), "casa": "Novibet", "mercados": mercados, "event_id": evento.get("id") or evento.get("betContextId")}

def obtener_novibet(args) -> list[dict]:
    headers = _headers_novibet_v16()
    partidos = []
    for base_url in NOVIBET_ENDPOINTS_V16:
        url = base_url + ("&" if "?" in base_url else "?") + f"timestamp={int(time.time()*1000)}"
        data = _http_get_json(SESSION_NOVIBET_V16, url, headers, "NOVIBET location", args)
        utiles = 0
        if isinstance(data, list):
            for bloque in data:
                for bv in (bloque.get("betViews") or []):
                    deporte = str(bv.get("competitionContextCaption") or "")
                    liga_bv = str(bv.get("competitionContextCaption") or deporte)
                    for ev in bv.get("events", []) or []:
                        p = _parsear_evento_novibet_v16(ev, liga_bv, deporte)
                        if p:
                            partidos.append(p); utiles += 1
                    for comp in bv.get("competitions", []) or []:
                        liga = str(comp.get("caption") or liga_bv)
                        for ev in comp.get("events", []) or []:
                            p = _parsear_evento_novibet_v16(ev, liga, deporte)
                            if p:
                                partidos.append(p); utiles += 1
        print(f"  [NOVIBET] útiles={utiles}")
        time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))
    print(f"  [NOVIBET] partidos parseados={len(partidos)}")
    return partidos


# ──────────────────────────────────────────────
# CODERE — misma familia Playtech/HTML que Caliente, modo exploratorio
# ──────────────────────────────────────────────

SESSION_CODERE = requests.Session()
CODERE_DEFAULT_PAGES = "https://apuestas.codere.mx/es_MX/t/45349/Liga-MX"

def _headers_codere(referer: str = "https://apuestas.codere.mx/") -> dict:
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
        "User-Agent": USER_AGENT,
        "Referer": referer,
        "Connection": "keep-alive",
    }

def _relabel_playtech_provider(ev: dict, casa: str) -> dict:
    ev = dict(ev)
    ev["casa"] = casa
    ev["liga"] = ev.get("liga") if ev.get("liga") not in ("Caliente", "") else casa
    for arr in ev.get("mercados", {}).values():
        for b in arr:
            b["casa"] = casa
            b["source"] = casa
    return ev

def obtener_codere(args) -> list[dict]:
    pages_raw = getattr(args, "codere_pages", CODERE_DEFAULT_PAGES) if hasattr(args, "codere_pages") else CODERE_DEFAULT_PAGES
    pages = [p.strip() for p in str(pages_raw).split(",") if p.strip()]
    todos = []
    for page in pages:
        url = page if page.startswith("http") else f"https://apuestas.codere.mx/es_MX/{page.strip('/')}"
        try:
            r = SESSION_CODERE.get(url, headers=_headers_codere(url), timeout=24)
        except Exception as ex:
            print(f"  [CODERE] ERROR conexión: {type(ex).__name__}: {ex}")
            continue
        ctype = r.headers.get("content-type","")
        print(f"  [CODERE] status={r.status_code} type={ctype} bytes={len(r.text)} url={url[:90]}")
        if r.status_code != 200 or "html" not in ctype.lower():
            continue
        eventos = _parsear_eventos_caliente_html(r.text, "Codere")
        eventos = [_relabel_playtech_provider(ev, "Codere") for ev in eventos]
        print(f"  [CODERE] eventos útiles página={len(eventos)}")
        todos.extend(eventos)
        time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))
    print(f"  [CODERE] partidos parseados={len(todos)}")
    return todos


# Caliente v16: agrega posibilidad de páginas de evento completas además de las páginas por deporte.
_CALIENTE_OLD_OBTENER = obtener_caliente

def obtener_caliente(args) -> list[dict]:
    todos = _CALIENTE_OLD_OBTENER(args)
    extra_raw = getattr(args, "caliente_event_urls", "") if hasattr(args, "caliente_event_urls") else ""
    # URL capturada en el HAR, solo como fallback de prueba; si ya caducó no aportará eventos.
    if not extra_raw:
        extra_raw = "https://sports.caliente.mx/es_MX/e/31078744/Los-Angeles-Angels%28Y.-Kikuchi%29-%40-Chicago-White-Sox%28E.-Fedde%29"
    for url in [u.strip() for u in str(extra_raw).split(",") if u.strip()]:
        try:
            r = requests.get(url, headers=_headers_caliente(url), timeout=24)
        except Exception as ex:
            print(f"  [CALIENTE EVENT] ERROR conexión: {type(ex).__name__}: {ex}")
            continue
        ctype = r.headers.get("content-type","")
        print(f"  [CALIENTE EVENT] status={r.status_code} type={ctype} bytes={len(r.text)}")
        if r.status_code == 200 and "html" in ctype.lower():
            eventos = _parsear_eventos_caliente_html(r.text, "Caliente")
            todos.extend(eventos)
            print(f"  [CALIENTE EVENT] eventos útiles={len(eventos)}")
    # dedupe
    out=[]; seen=set()
    for ev in todos:
        k=(str(ev.get("event_id")), norm_text(ev.get("nombre","")), ",".join(sorted(ev.get("mercados",{}).keys())))
        if k not in seen:
            seen.add(k); out.append(ev)
    print(f"  [CALIENTE V16] partidos parseados={len(out)}")
    return out


# SPORTIUM v16: se mantiene experimental. El HAR trae slices octet-stream, se reporta sin romper la corrida.
def obtener_sportium(args) -> list[dict]:
    print("  [SPORTIUM] Experimental: el HAR trae /v2/getslice en application/octet-stream. Se intenta pedir, pero si no es JSON no se parsea.")
    partidos = []
    # IDs observados en el HAR nuevo. Si la casa cambia el snapshot, pueden no servir.
    slice_ids = [709777,709778,709779,709780,709781,709782,709783,709784,709785,709786,709787,709788]
    base = "1776862385_1_es"
    for sid in slice_ids[:8]:
        url = f"https://sportswidget-cdn.sportiumbet.mx/v2/getslice/{base}_{sid}_0"
        try:
            r = SESSION_SPORTIUM.get(url, headers=HEADERS_SPORTIUM, timeout=20)
        except Exception as ex:
            print(f"  [SPORTIUM slice={sid}] ERROR {type(ex).__name__}: {ex}")
            continue
        ctype = r.headers.get("content-type","")
        print(f"  [SPORTIUM slice={sid}] status={r.status_code} type={ctype} bytes={len(r.content)}")
        if "json" in ctype.lower():
            try:
                data = r.json()
                parsed = _gen_parse_json_provider("Sportium", data, "sportium")
                partidos.extend(parsed)
                print(f"  [SPORTIUM slice={sid}] útiles={len(parsed)}")
            except Exception as ex:
                print(f"  [SPORTIUM slice={sid}] JSON error: {ex}")
        time.sleep(max(0.05, getattr(args, "sleep_between_requests", 0.12)))
    print(f"  [SPORTIUM] partidos parseados={len(partidos)}")
    return partidos


# Router V16 con nuevas casas.
def obtener_eventos_por_provider(provider: str, args) -> list[dict]:
    p = provider.lower().strip().replace("-", "").replace("_", "")
    if p == "playdoit":
        return obtener_altenar("Playdoit", "playdoit2", "https://www.playdoit.mx/", COOKIE_PLAYDOIT, args)
    if p == "winpot":
        return obtener_altenar("Winpot", "winpot.mx", "https://www.winpot.mx/", "", args)
    if p in ("teammexico", "team", "teammexicobets"):
        return obtener_teammexico(args)
    if p in ("1xbet", "xbet"):
        return obtener_1xbet(args)
    if p == "22bet":
        return obtener_22bet(args)
    if p == "rushbet":
        return obtener_rushbet(args)
    if p == "betway":
        return obtener_betway(args)
    if p == "caliente":
        return obtener_caliente(args)
    if p == "betcris":
        return obtener_betcris(args)
    if p == "betsson":
        return obtener_betsson(args)
    if p in ("888sport", "888"):
        return obtener_888sport(args)
    if p == "sportium":
        return obtener_sportium(args)
    if p in ("ggbet", "gg"):
        return obtener_ggbet(args)
    if p == "codere":
        return obtener_codere(args)
    if p == "novibet":
        return obtener_novibet(args)
    print(f"  [WARN] proveedor desconocido: {provider}")
    return []


# ═══════════════════════════════════════════════════════════════
# OVERRIDES V17 — MÁS MERCADOS CONTRADICTORIOS SIN MEZCLAR EVENTOS
# ═══════════════════════════════════════════════════════════════
# Se mantienen solo mercados de 2 vías realmente opuestos:
#   - ganador 2 vías
#   - Sí / No
#   - Más / Menos con la MISMA línea
# Ahora se agregan mercados secundarios seguros: corners, tarjetas, tiros, faltas,
# aces, mapas, sets, games, etc., siempre que el mercado sea del mismo evento.

NOMBRE_MERCADO.update({
    "ou__corners_total": "Total de corners / tiros de esquina",
    "ou__cards_total": "Total de tarjetas",
    "ou__shots_total": "Total de tiros / disparos",
    "ou__shots_on_target_total": "Total de tiros a puerta",
    "ou__fouls_total": "Total de faltas",
    "ou__aces_total": "Total de aces",
    "ou__saves_total": "Total de atajadas",
    "ou__offsides_total": "Total de fueras de juego",
    "ou__maps_total": "Total de mapas",
    "ou__sets_total": "Total de sets",
    "ou__games_total": "Total de games/juegos",
    "ou__generic_total": "Total Over/Under",
})

_V17_NOISE_MARKETS = [
    "jugador", "player", "equipo individual", "team individual", "local total", "visitante total",
    "home team", "away team", "locales", "visitantes",
    "primer tiempo", "segundo tiempo", "1st half", "2nd half", "mitad",
    "primer cuarto", "segundo cuarto", "tercer cuarto", "cuarto cuarto", "quarter",
    "periodo", "period", "handicap", "spread", "asian", "asiatico", "hándicap",
    "resultado exacto", "correct score", "marcador correcto", "primer gol", "siguiente gol", "next goal",
]

def _v17_slug(txt: str, limit: int = 48) -> str:
    s = norm_text(txt)
    s = re.sub(r"\b(de|del|la|el|los|las|the|a|an|to|for|en|of)\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip().replace(" ", "_")
    return s[:limit].strip("_") or "generic"

def _v17_es_ruido_mercado(nombre_norm: str) -> bool:
    return any(k in nombre_norm for k in _V17_NOISE_MARKETS)

def _v17_ou_key_from_market_name(nombre: str):
    n = norm_text(nombre)
    if not n or _v17_es_ruido_mercado(n):
        return None, ""
    if not any(k in n for k in ["total", "over", "under", "mas menos", "mas de", "menos de", "mayor menor", "mayor que", "menor que"]):
        return None, ""
    if any(k in n for k in ["corner", "corners", "esquina", "esquinas", "tiros de esquina"]):
        return "ou__corners_total", "Total de corners / tiros de esquina"
    if any(k in n for k in ["tarjeta", "tarjetas", "card", "cards", "bookings", "amonest"]):
        return "ou__cards_total", "Total de tarjetas"
    if any(k in n for k in ["tiros a puerta", "remates a puerta", "shots on target", "disparos a puerta"]):
        return "ou__shots_on_target_total", "Total de tiros a puerta"
    if any(k in n for k in ["tiros", "remates", "disparos", "shots"]):
        return "ou__shots_total", "Total de tiros / disparos"
    if any(k in n for k in ["faltas", "fouls"]):
        return "ou__fouls_total", "Total de faltas"
    if any(k in n for k in ["aces", "saques directos", "ace"]):
        return "ou__aces_total", "Total de aces"
    if any(k in n for k in ["atajadas", "salvadas", "saves"]):
        return "ou__saves_total", "Total de atajadas"
    if any(k in n for k in ["fuera de juego", "fueras de juego", "offsides", "offside"]):
        return "ou__offsides_total", "Total de fueras de juego"
    if any(k in n for k in ["mapas", "maps"]):
        return "ou__maps_total", "Total de mapas"
    if any(k in n for k in ["sets", "set"]):
        return "ou__sets_total", "Total de sets"
    if any(k in n for k in ["games", "juegos", "gems"]):
        return "ou__games_total", "Total de games/juegos"
    if any(k in n for k in ["goles", "goals", "puntos", "points", "runs", "carreras"]):
        return "total", "Total / Más-Menos"
    slug = _v17_slug(n)
    return f"ou__{slug}", f"Total Over/Under: {str(nombre).strip()[:60]}"

def _v17_yn_key_from_market_name(nombre: str):
    n = norm_text(nombre)
    if not n or _v17_es_ruido_mercado(n):
        return None, ""
    if ("ambos" in n and "marc" in n) or "both teams to score" in n:
        return "ambos_marcan", "Ambos equipos marcan"
    if any(k in n for k in ["si no", "yes no", "habra", "will there", "overtime", "prorroga", "tiempo extra"]):
        slug = _v17_slug(n)
        return f"yn__{slug}", f"Sí/No: {str(nombre).strip()[:60]}"
    return None, ""

def _v17_is_ou_tipo(tipo) -> bool:
    return tipo == "total" or str(tipo or "").startswith("ou__")

def _v17_is_yn_tipo(tipo) -> bool:
    return tipo == "ambos_marcan" or str(tipo or "").startswith("yn__")

def _v17_nombre_mercado(tipo, op=None) -> str:
    if op and op.get("market_display"):
        return str(op.get("market_display"))
    tipo_s = str(tipo or "")
    if tipo_s in NOMBRE_MERCADO:
        return NOMBRE_MERCADO[tipo_s]
    if tipo_s.startswith("ou__"):
        return "Total Over/Under: " + tipo_s[4:].replace("_", " ")
    if tipo_s.startswith("yn__"):
        return "Sí/No: " + tipo_s[4:].replace("_", " ")
    return tipo_s

def _v17_altenar_market_name(m: dict) -> str:
    return str(m.get("name") or m.get("caption") or m.get("title") or m.get("typeName") or m.get("marketName") or "")

def _v17_altenar_side_total(cuota: dict):
    side = _side_altenar_total(cuota)
    if side:
        return side
    txt = norm_text(f"{cuota.get('label','')} {cuota.get('oddRawName','')}")
    if any(k in txt for k in ["over", "mas", "mayor", "arriba"]): return "over"
    if any(k in txt for k in ["under", "menos", "menor", "abajo"]): return "under"
    return None

def _v17_agregar_mercado_altenar_generico(mercados, tipo_std, display, cuotas, m):
    if _v17_is_ou_tipo(tipo_std):
        linea_mercado = _linea_altenar_market(m)
        for c in cuotas:
            side = _v17_altenar_side_total(c); line = linea_mercado
            if side is None or line is None:
                parsed = _parsear_total_label(c.get("label", ""))
                if parsed: side, line = parsed
            if side in ("over", "under") and isinstance(line, (int, float)):
                cc = dict(c); cc["side"] = side; cc["line"] = float(line); cc["market_std"] = tipo_std
                cc["market_display"] = display; cc["label"] = f"{'Más' if side == 'over' else 'Menos'} {_fmt_linea_altenar(line)}"
                mercados[tipo_std].append(cc)
    elif _v17_is_yn_tipo(tipo_std):
        for c in cuotas:
            yn = _parsear_yesno(c.get("label", ""))
            if yn:
                cc = dict(c); cc["yesno"] = yn; cc["market_std"] = tipo_std; cc["market_display"] = display
                mercados[tipo_std].append(cc)

def _es_mercado_altenar_aceptable(market: dict, tipo_std: str | None, args) -> bool:
    if market.get("isAlt") and not getattr(args, "include_altenar_alt_markets", False):
        return False
    name = norm_text(f"{market.get('name','')} {market.get('caption','')} {market.get('title','')} {market.get('sn','')} {market.get('sv','')}")
    if _v17_es_ruido_mercado(name):
        return False
    return True

def obtener_altenar(casa: str, integration: str, referer: str, cookie: str, args) -> list[dict]:
    session = requests.Session(); headers = _headers_altenar(referer, cookie)
    base = "https://sb2frontend-altenar2.biahosted.com/api/widget"
    common = f"culture=es-ES&timezoneOffset=360&integration={integration}&deviceType=1&numFormat=es-ES&countryCode=MX"
    endpoints = [f"{base}/GetLivenow?{common}", f"{base}/GetUpcoming?{common}"]
    partidos=[]; vistos=set()
    for idx, url in enumerate(endpoints, start=1):
        data = _http_get_json(session, url, headers, f"{casa.upper()} {idx}", args)
        if not isinstance(data, dict): continue
        sports_map = _extraer_sports_map_altenar(data)
        markets_map = {m.get("id"): m for m in data.get("markets", []) or [] if isinstance(m, dict)}
        odds_map = {o.get("id"): o for o in data.get("odds", []) or [] if isinstance(o, dict)}
        comps_map = {c.get("id"): c.get("name", "") for c in data.get("competitors", []) or [] if isinstance(c, dict)}
        champs_map = {c.get("id"): c.get("name", "") for c in data.get("champs", []) or [] if isinstance(c, dict)}
        crudos = len(data.get("events", []) or []); utiles = 0
        for evento in data.get("events", []) or []:
            if not isinstance(evento, dict): continue
            event_id = evento.get("id"); key_visto = (casa, event_id)
            if key_visto in vistos: continue
            vistos.add(key_visto)
            comp_ids = evento.get("competitorIds", []) or []
            eq1 = comps_map.get(comp_ids[0], "") if len(comp_ids)>0 else ""
            eq2 = comps_map.get(comp_ids[1], "") if len(comp_ids)>1 else ""
            if not eq1 or not eq2: continue
            sport_id = evento.get("sportId"); deporte = sports_map.get(sport_id, str(sport_id or "")); liga = champs_map.get(evento.get("champId"), "")
            es_live = str(evento.get("status", "")).lower() == "live"; mercados=defaultdict(list)
            for mid in evento.get("marketIds", []) or []:
                m = markets_map.get(mid, {})
                if not isinstance(m, dict): continue
                type_id = m.get("typeId"); market_name = _v17_altenar_market_name(m)
                tipo_std = MERCADOS_ALTENAR_TIPO_ID.get(type_id); display = NOMBRE_MERCADO.get(tipo_std, "") if tipo_std else ""
                if not _es_mercado_altenar_aceptable(m, tipo_std, args): continue
                cuotas=[]
                for oid in m.get("oddIds", []) or []:
                    o = odds_map.get(oid, {})
                    if not isinstance(o, dict): continue
                    price = o.get("price", 0); raw_odd_name = o.get("name") or o.get("caption") or o.get("title") or o.get("shortName") or ""
                    if o.get("oddStatus") == 0 and isinstance(price,(int,float)) and price > 1:
                        cuotas.append(_bet(casa, raw_odd_name, float(price), source=casa, event_id=event_id, marketId=mid, marketTypeId=type_id, oddId=oid, marketName=market_name, oddTypeId=o.get("typeId"), oddRawName=raw_odd_name, marketLine=m.get("sv") or m.get("sn"), isAlt=bool(m.get("isAlt")), isMB=bool(m.get("isMB"))))
                if not cuotas: continue
                if not tipo_std:
                    tipo_std, display = _v17_ou_key_from_market_name(market_name)
                    if not tipo_std: tipo_std, display = _v17_yn_key_from_market_name(market_name)
                if tipo_std:
                    _v17_agregar_mercado_altenar_generico(mercados, tipo_std, display or _v17_nombre_mercado(tipo_std), cuotas, m)
                    continue
                ml = _mercado_moneyline_altenar(casa, cuotas, eq1, eq2, market_name)
                if ml:
                    for b in ml: b["market_display"] = NOMBRE_MERCADO.get("ganador_2vias")
                    mercados["ganador_2vias"].extend(ml)
            mercados={k:v for k,v in mercados.items() if v}
            if mercados:
                utiles += 1
                partidos.append({"nombre": f"{eq1} vs {eq2}", "eq1": eq1, "eq2": eq2, "liga": liga, "deporte": deporte, "sport_id": sport_id, "es_live": es_live, "casa": casa, "mercados": mercados, "event_id": event_id, "start": evento.get("startDate") or evento.get("startTime") or evento.get("startTimestamp")})
        print(f"  [{casa.upper()} {idx}] eventos crudos={crudos} útiles={utiles}")
    print(f"  [{casa.upper()}] partidos parseados={len(partidos)}")
    return partidos

def _parsear_mercados_kambi(casa: str, ev: dict, betoffers: list[dict]) -> dict[str, list[dict]]:
    mercados=defaultdict(list); home=ev.get("homeName") or ""; away=ev.get("awayName") or ""
    for bo in betoffers or []:
        if not isinstance(bo, dict) or not _v13_kambi_es_prematch_betoffer(bo): continue
        outcomes=[o for o in bo.get("outcomes", []) or [] if isinstance(o, dict) and o.get("status") == "OPEN"]
        if not outcomes: continue
        crit=bo.get("criterion", {}) or {}; bettype=bo.get("betOfferType", {}) or {}
        crit_label=f"{crit.get('label','')} {crit.get('englishLabel','')}".strip(); botype=f"{bettype.get('name','')} {bettype.get('englishName','')}".strip()
        market_name=(crit_label or botype).strip(); market_norm=norm_text(f"{crit_label} {botype}")
        if _v17_es_ruido_mercado(market_norm): continue
        if len(outcomes)==2 and not any(o.get("type") == "OT_CROSS" or _label_es_empate(o.get("label", "")) for o in outcomes):
            ok,_ = _v13_kambi_mercado_principal(bo, "ganador_2vias")
            if ok:
                for o in outcomes:
                    dec=_kambi_decimal(o.get("odds"))
                    if not dec: continue
                    typ=o.get("type"); label=o.get("participant") or o.get("label") or ""
                    if typ == "OT_ONE" or similitud(label, home) >= similitud(label, away): side,label2="home",home or label
                    else: side,label2="away",away or label
                    mercados["ganador_2vias"].append(_bet(casa,label2,dec,american=o.get("oddsAmerican"),side=side,source=f"{casa}:Kambi-listado",raw={"bo":bo.get("id"),"outcome":o.get("id")},event_id=ev.get("id"),marketId=bo.get("id"),outcomeId=o.get("id"),marketName=market_name,kambiBetOfferType=botype,kambiCriterion=crit_label,market_std="ganador_2vias",market_display=NOMBRE_MERCADO.get("ganador_2vias")))
        ou_key,ou_display = _v17_ou_key_from_market_name(f"{crit_label} {botype}")
        if ou_key:
            for o in outcomes:
                dec=_kambi_decimal(o.get("odds")); typ=o.get("type"); line=_line_kambi(o.get("line"))
                if not dec or typ not in ("OT_OVER", "OT_UNDER") or line is None: continue
                lado="over" if typ=="OT_OVER" else "under"
                mercados[ou_key].append(_bet(casa, f"Más de {line}" if lado=="over" else f"Menos de {line}", dec, american=o.get("oddsAmerican"), side=lado, line=float(line), source=f"{casa}:Kambi-listado", raw={"bo":bo.get("id"),"outcome":o.get("id")}, event_id=ev.get("id"), marketId=bo.get("id"), outcomeId=o.get("id"), marketName=market_name, kambiBetOfferType=botype, kambiCriterion=crit_label, market_std=ou_key, market_display=ou_display))
        yn_key,yn_display = _v17_yn_key_from_market_name(f"{crit_label} {botype}")
        if yn_key:
            for o in outcomes:
                dec=_kambi_decimal(o.get("odds")); yn=_parsear_yesno(o.get("label") or o.get("englishLabel") or "")
                if dec and yn:
                    mercados[yn_key].append(_bet(casa, "Sí" if yn=="YES" else "No", dec, american=o.get("oddsAmerican"), yesno=yn, source=f"{casa}:Kambi-listado", raw={"bo":bo.get("id"),"outcome":o.get("id")}, event_id=ev.get("id"), marketId=bo.get("id"), outcomeId=o.get("id"), marketName=market_name, kambiBetOfferType=botype, kambiCriterion=crit_label, market_std=yn_key, market_display=yn_display))
    return {k:v for k,v in mercados.items() if v}

def _op_es_excluyente(op: dict):
    apuestas=op.get("apuestas") or []; tipo=op.get("tipo_std")
    if len(apuestas)!=2: return False, f"requiere exactamente 2 apuestas y tiene {len(apuestas)}"
    a,b=apuestas
    if a.get("casa") == b.get("casa"): return False, "ambas cuotas vienen de la misma casa"
    label_a = _v6_texto_limpio(a.get("label")) if "_v6_texto_limpio" in globals() else _norm_txt(a.get("label"))
    label_b = _v6_texto_limpio(b.get("label")) if "_v6_texto_limpio" in globals() else _norm_txt(b.get("label"))
    if label_a and label_b and label_a == label_b: return False, f"misma selección visible: {a.get('label')}"
    if _v17_is_ou_tipo(tipo):
        if {a.get("side"), b.get("side")} != {"over", "under"}: return False, f"Over/Under no tiene lados opuestos: {a.get('side')} vs {b.get('side')}"
        la,lb=a.get("line"),b.get("line")
        if not isinstance(la,(int,float)) or not isinstance(lb,(int,float)): return False, "Over/Under sin línea numérica clara"
        if abs(float(la)-float(lb)) > 1e-9: return False, f"líneas distintas: {la} vs {lb}"
        return True,"ok"
    if _v17_is_yn_tipo(tipo):
        if {a.get("yesno"), b.get("yesno")} != {"YES", "NO"}: return False, f"Sí/No no tiene lados opuestos: {a.get('yesno')} vs {b.get('yesno')}"
        return True,"ok"
    if tipo == "ganador_2vias":
        ev_a = _v12_apuesta_evento_dict(a, op.get("rep") or {}) if "_v12_apuesta_evento_dict" in globals() else (op.get("rep") or {})
        ev_b = _v12_apuesta_evento_dict(b, op.get("rep") or {}) if "_v12_apuesta_evento_dict" in globals() else (op.get("rep") or {})
        ca,sa,ra=_v6_mapear_apuesta_a_rep(a, ev_a); cb,sb,rb=_v6_mapear_apuesta_a_rep(b, ev_b)
        if not ca or not cb: return False, f"participante no verificado en evento fuente: {ra}; {rb}"
        if ca == cb: return False, f"ambas apuestas apuntan al mismo participante real ({ca}): {a.get('label')} / {b.get('label')}"
        a["canonical_side"]=ca; b["canonical_side"]=cb; a["canonical_score"]=round(sa,3); b["canonical_score"]=round(sb,3)
        return True,"ok"
    return False, f"tipo de mercado no validado como 2 vías: {tipo}"

def buscar_arbitraje_multicasa(eventos: list[dict]) -> list[dict]:
    oportunidades=[]; clusters=_clusterizar_eventos(eventos)
    print(f"  [MATCHING V17] clusters estrictos con 2+ casas: {len(clusters)}")
    for cl in clusters:
        rep=_representante_cluster(cl); casas=sorted({x.get("casa") for x in cl}); mercados_presentes=set()
        for ev in cl: mercados_presentes.update(ev.get("mercados", {}).keys())
        for tipo in mercados_presentes:
            apuestas=[]; market_display=None
            for ev in cl:
                for b in ev.get("mercados", {}).get(tipo, []) or []:
                    bb=dict(b); bb.setdefault("evento_nombre", ev.get("nombre")); bb.setdefault("event_eq1", ev.get("eq1")); bb.setdefault("event_eq2", ev.get("eq2")); bb.setdefault("event_start", ev.get("start") or ev.get("start_ts") or ev.get("startDate")); bb.setdefault("liga", ev.get("liga")); bb.setdefault("deporte", ev.get("deporte")); bb.setdefault("event_id", ev.get("event_id"))
                    if bb.get("market_display"): market_display=bb.get("market_display")
                    apuestas.append(bb)
            if _v17_is_ou_tipo(tipo):
                by_line=defaultdict(lambda:{"over":[],"under":[]})
                for b in apuestas:
                    side,line=b.get("side"),b.get("line")
                    if side in ("over","under") and isinstance(line,(int,float)): by_line[float(line)][side].append(b)
                for line,sides in by_line.items():
                    par=_mejor_par(sides["over"],sides["under"])
                    if par:
                        over,under,margen=par
                        if margen <= MAX_LOSS_PCT:
                            display=market_display or _v17_nombre_mercado(tipo)
                            oportunidades.append({"cluster":cl,"rep":rep,"casas":casas,"tipo_std":tipo,"market_display":display,"etiqueta":f"{display} {line}","linea":line,"margen":margen,"apuestas":[over,under],"outcomes":["Más","Menos"]})
            elif _v17_is_yn_tipo(tipo):
                yes=[b for b in apuestas if b.get("yesno") == "YES"]; no=[b for b in apuestas if b.get("yesno") == "NO"]
                par=_mejor_par(yes,no)
                if par:
                    a,b,margen=par
                    if margen <= MAX_LOSS_PCT:
                        display=market_display or _v17_nombre_mercado(tipo)
                        oportunidades.append({"cluster":cl,"rep":rep,"casas":casas,"tipo_std":tipo,"market_display":display,"etiqueta":display,"linea":None,"margen":margen,"apuestas":[a,b],"outcomes":["Sí","No"]})
            elif tipo == "ganador_2vias":
                por_canon={"home":[],"away":[]}
                for b in apuestas:
                    ev_src = _v12_apuesta_evento_dict(b, rep) if "_v12_apuesta_evento_dict" in globals() else rep
                    canon,score,razon = _v6_mapear_apuesta_a_rep(b, ev_src)
                    if canon in ("home","away"):
                        bb=dict(b); bb["canonical_side"]=canon; bb["canonical_score"]=round(score,3); por_canon[canon].append(bb)
                par=_mejor_par(por_canon["home"],por_canon["away"])
                if par:
                    a,b,margen=par
                    if margen <= MAX_LOSS_PCT:
                        oportunidades.append({"cluster":cl,"rep":rep,"casas":casas,"tipo_std":tipo,"market_display":NOMBRE_MERCADO.get("ganador_2vias"),"etiqueta":"Ganador 2 vías","linea":None,"margen":margen,"apuestas":[a,b],"outcomes":[rep.get("eq1","Local"),rep.get("eq2","Visitante")]})
    oportunidades=_filtrar_oportunidades_excluyentes(oportunidades); oportunidades.sort(key=lambda x:x.get("margen",999)); return oportunidades

def msg_oportunidad_simple(op: dict, args) -> str:
    margen=float(op["margen"]); rep=op["rep"]; apuestas=op["apuestas"]; precios=[float(a["price"]) for a in apuestas]; resultado_pct=calcular_resultado_pct(precios)
    mercado=_v17_nombre_mercado(op.get("tipo_std"), op); live="🔴 En vivo" if any(e.get("es_live") for e in op["cluster"]) else "⏰ Prematch"
    if resultado_pct > 0:
        titulo="🚨 <b>ARBITRAJE REAL</b>"; resumen=f"✅ Se gana aprox.: <b>{resultado_pct:.2f}%</b>"; margen_txt=f"Ventaja matemática: <b>{abs(margen):.2f}%</b>"
    else:
        titulo="⚠️ <b>CASI ARBITRAJE</b>"; resumen=f"⚠️ Se pierde aprox.: <b>{abs(resultado_pct):.2f}%</b>"; margen_txt=f"Margen de pérdida: <b>{abs(margen):.2f}%</b>"
    lineas=[]
    for i,a in enumerate(apuestas,start=1):
        lineas.append(f"{i}) <b>{_html_escape(a.get('casa',''))}</b>\n   Selección: <b>{_html_escape(a.get('label',''))}</b>\n   Cuota: <b>{_html_escape(_fmt_cuota(a.get('price'), a.get('american')))}</b>")
    casas=", ".join(sorted({_html_escape(a.get("casa", "")) for a in apuestas if a.get("casa")}))
    return (f"{titulo}\n{resumen}\n📉 {margen_txt}\n\n🏟️ <b>{_html_escape(rep.get('deporte',''))}</b> | {live}\n⚔️ <b>{_html_escape(rep.get('nombre',''))}</b>\n🏆 {_html_escape(rep.get('liga',''))}\n🏠 Casas: {_html_escape(casas)}\n\n📊 Mercado: <b>{_html_escape(mercado)}</b>\n📌 Línea: <b>{_html_escape(op.get('etiqueta',''))}</b>\n\n✅ <b>Cuotas encontradas</b>\n" + "\n\n".join(lineas) + "\n\n⚠️ Confirma manualmente que sea el mismo evento, el mismo mercado, la misma línea y que las cuotas sigan vigentes.")

def imprimir_oportunidad_resumida(op: dict, idx: int, args) -> None:
    rep=op["rep"]; margen=float(op["margen"]); precios=[float(a["price"]) for a in op["apuestas"]]; resultado_pct=calcular_resultado_pct(precios); mercado=_v17_nombre_mercado(op.get("tipo_std"), op); estado="EN VIVO" if any(e.get("es_live") for e in op["cluster"]) else "Prematch"
    print("\n" + "-"*90); print(f"#{idx} | {_texto_resultado_margen(margen, resultado_pct)}"); print(f"{rep.get('deporte','')} | {estado} | {rep.get('nombre','')}"); print(f"Liga: {rep.get('liga','')}")
    margen_txt=f"ventaja {abs(margen):.2f}%" if resultado_pct > 0 else f"pérdida {abs(margen):.2f}%"; print(f"Mercado: {mercado} | Línea: {op.get('etiqueta','')} | {margen_txt}")
    for i,a in enumerate(op["apuestas"],start=1): print(f"  {i}) {a.get('casa','')} | {a.get('label','')} | cuota {_fmt_cuota(a.get('price'), a.get('american'))} | marketId={a.get('marketId','')} outcomeId={a.get('outcomeId','') or a.get('oddId','')}")

def _desc_oportunidad_estable(op: dict) -> str:
    rep=op.get("rep",{}) or {}; mercado=_v17_nombre_mercado(op.get("tipo_std"), op); apuestas=" / ".join(f"{a.get('casa','')}:{a.get('label','')}" for a in op.get("apuestas",[]) or [])
    return f"{rep.get('nombre','')} | {mercado} | {op.get('etiqueta','')} | {apuestas}"



# ═══════════════════════════════════════════════════════════════
# PATCH V18 — CONDICIONES UNIFORMES PARA TODAS LAS CASAS
# Regla central: ninguna casa tiene trato especial para decidir arbitraje.
# Todas pasan por el mismo validador:
#   - mismo partido real, no solo mismo jugador/equipo;
#   - mismo mercado canónico;
#   - misma línea si es Over/Under;
#   - lados estrictamente opuestos;
#   - casas distintas;
#   - selección visible no repetida.
# ═══════════════════════════════════════════════════════════════


def _v18_market_family(tipo: str | None) -> str | None:
    t = str(tipo or "").strip()
    if t == "ganador_2vias":
        return "moneyline"
    if t in ("total",) or t.startswith("ou__"):
        return "ou"
    if t in ("ambos_marcan",) or t.startswith("yn__"):
        return "yn"
    return None


def _v18_market_canonical(tipo: str | None) -> str:
    """Clave canónica de mercado. Todas las casas se comparan con esta clave, no con su nombre visible."""
    t = str(tipo or "").strip().lower()
    if t == "total":
        return "ou__match_total"
    if t == "ambos_marcan":
        return "yn__both_teams_score"
    return t


def _v18_clean_label(x: Any) -> str:
    try:
        return _v6_texto_limpio(x) if "_v6_texto_limpio" in globals() else _norm_txt(x)
    except Exception:
        return _norm_txt(x)


def _v18_prices_ok(a: dict, b: dict) -> tuple[bool, str]:
    try:
        pa, pb = float(a.get("price", 0)), float(b.get("price", 0))
    except Exception:
        return False, "cuota no numérica"
    if pa <= 1 or pb <= 1:
        return False, f"cuotas inválidas: {pa} / {pb}"
    return True, "ok"


def _v18_apuesta_evento(apuesta: dict, rep: dict) -> dict:
    if "_v12_apuesta_evento_dict" in globals():
        return _v12_apuesta_evento_dict(apuesta, rep)
    return {
        "nombre": apuesta.get("evento_nombre") or rep.get("nombre", ""),
        "eq1": apuesta.get("event_eq1") or rep.get("eq1", ""),
        "eq2": apuesta.get("event_eq2") or rep.get("eq2", ""),
        "deporte": apuesta.get("deporte") or rep.get("deporte", ""),
        "liga": apuesta.get("liga") or rep.get("liga", ""),
        "start": apuesta.get("event_start") or rep.get("start") or rep.get("start_ts"),
        "casa": apuesta.get("casa"),
    }


def _v18_mismo_partido_fuente(a: dict, b: dict, rep: dict) -> tuple[bool, str]:
    """Comprueba que las dos apuestas y el representante apunten al mismo partido real."""
    ev_a = _v18_apuesta_evento(a, rep)
    ev_b = _v18_apuesta_evento(b, rep)

    if "_v12_eventos_mismo_partido" in globals():
        ok_ab, rz_ab = _v12_eventos_mismo_partido(ev_a, ev_b)
        ok_ar, rz_ar = _v12_eventos_mismo_partido(ev_a, rep)
        ok_br, rz_br = _v12_eventos_mismo_partido(ev_b, rep)
        if not ok_ab:
            return False, f"apuestas de partidos distintos: {rz_ab}"
        if not ok_ar:
            return False, f"apuesta 1 no coincide con evento base: {rz_ar}"
        if not ok_br:
            return False, f"apuesta 2 no coincide con evento base: {rz_br}"
        return True, "ok"

    if not equipos_compatibles(ev_a, ev_b):
        return False, "participantes no compatibles"
    return True, "ok"


def _v18_market_source_ok(a: dict, b: dict, tipo: str) -> tuple[bool, str]:
    """Evita que una casa aporte una cuota de otro mercado que fue clasificada mal."""
    canon = _v18_market_canonical(tipo)
    for idx, x in enumerate((a, b), start=1):
        xt = _v18_market_canonical(x.get("market_std") or tipo)
        if xt and xt != canon:
            return False, f"apuesta {idx} trae mercado fuente distinto: {xt} != {canon}"

        # Si el mercado fuente tiene nombre textual y el tipo es genérico, se exige coherencia básica.
        mn = norm_text(f"{x.get('marketName','')} {x.get('kambiCriterion','')} {x.get('kambiBetOfferType','')} {x.get('market_display','')}")
        if canon.startswith("ou__corners") and mn and not any(k in mn for k in ["corner", "esquina"]):
            return False, f"mercado de corners no confirmado en apuesta {idx}: {x.get('marketName','')}"
        if canon.startswith("ou__cards") and mn and not any(k in mn for k in ["card", "tarjeta"]):
            return False, f"mercado de tarjetas no confirmado en apuesta {idx}: {x.get('marketName','')}"
        if canon.startswith("ou__shots") and mn and not any(k in mn for k in ["shot", "tiro", "disparo"]):
            return False, f"mercado de tiros no confirmado en apuesta {idx}: {x.get('marketName','')}"
    return True, "ok"


def _v18_moneyline_opuesta_real(a: dict, b: dict, rep: dict) -> tuple[bool, str]:
    ev_a = _v18_apuesta_evento(a, rep)
    ev_b = _v18_apuesta_evento(b, rep)
    ca, sa, ra = _v6_mapear_apuesta_a_rep(a, ev_a) if "_v6_mapear_apuesta_a_rep" in globals() else (a.get("side"), 1, "")
    cb, sb, rb = _v6_mapear_apuesta_a_rep(b, ev_b) if "_v6_mapear_apuesta_a_rep" in globals() else (b.get("side"), 1, "")
    if ca not in ("home", "away") or cb not in ("home", "away"):
        return False, f"no se pudo mapear participante real: {ra}; {rb}"
    if ca == cb:
        return False, f"ambas apuestas apuntan al mismo participante real: {ca}"
    # Exigencia extra para deportes donde se repiten jugadores/equipos varias veces al día.
    strict = False
    try:
        strict = _v12_is_individual_sport(ev_a) or _v12_is_individual_sport(ev_b)
    except Exception:
        strict = False
    min_score = 0.88 if strict else 0.74
    if sa < min_score or sb < min_score:
        return False, f"mapeo de participante débil: {sa:.2f}/{sb:.2f}"
    a["canonical_side"], b["canonical_side"] = ca, cb
    a["canonical_score"], b["canonical_score"] = round(sa, 3), round(sb, 3)
    return True, "ok"


def _op_es_excluyente(op: dict) -> tuple[bool, str]:
    """Override V18: validador único y uniforme para todas las casas."""
    apuestas = op.get("apuestas") or []
    tipo = str(op.get("tipo_std") or "")
    family = _v18_market_family(tipo)
    rep = op.get("rep") or {}

    if len(apuestas) != 2:
        return False, f"requiere exactamente 2 apuestas y tiene {len(apuestas)}"
    a, b = apuestas
    if a.get("casa") == b.get("casa"):
        return False, "ambas cuotas vienen de la misma casa"

    okp, rzp = _v18_prices_ok(a, b)
    if not okp:
        return False, rzp

    la = _v18_clean_label(a.get("label") or a.get("name") or a.get("selection") or "")
    lb = _v18_clean_label(b.get("label") or b.get("name") or b.get("selection") or "")
    if la and lb and la == lb:
        return False, f"misma selección visible: {a.get('label')}"

    ok_match, rz_match = _v18_mismo_partido_fuente(a, b, rep)
    if not ok_match:
        return False, rz_match

    ok_market, rz_market = _v18_market_source_ok(a, b, tipo)
    if not ok_market:
        return False, rz_market

    if family == "ou":
        if {a.get("side"), b.get("side")} != {"over", "under"}:
            return False, f"Over/Under no tiene lados opuestos: {a.get('side')} vs {b.get('side')}"
        la_line, lb_line = a.get("line"), b.get("line")
        if not isinstance(la_line, (int, float)) or not isinstance(lb_line, (int, float)):
            return False, "Over/Under sin línea numérica clara"
        if abs(float(la_line) - float(lb_line)) > 1e-9:
            return False, f"líneas distintas: {la_line} vs {lb_line}"
        return True, "ok"

    if family == "yn":
        if {a.get("yesno"), b.get("yesno")} != {"YES", "NO"}:
            return False, f"Sí/No no tiene lados opuestos: {a.get('yesno')} vs {b.get('yesno')}"
        return True, "ok"

    if family == "moneyline":
        return _v18_moneyline_opuesta_real(a, b, rep)

    return False, f"tipo de mercado no validado como 2 vías: {tipo}"


def _v18_op_debug(op: dict) -> str:
    partes = []
    for x in op.get("apuestas", []) or []:
        partes.append(
            f"{x.get('casa')}:{x.get('label')}@{x.get('price')} "
            f"tipo={x.get('market_std') or op.get('tipo_std')} side={x.get('side')} yesno={x.get('yesno')} line={x.get('line')} "
            f"event={x.get('event_id')} market={x.get('marketId')} outcome={x.get('outcomeId') or x.get('oddId')}"
        )
    return " | ".join(partes)


def _filtrar_oportunidades_excluyentes(oportunidades: list[dict]) -> list[dict]:
    """Override V18: filtra con el mismo validador para todas las casas."""
    buenas = []
    descartadas = 0
    razones = Counter()
    for op in oportunidades:
        ok, razon = _op_es_excluyente(op)
        if ok:
            buenas.append(op)
        else:
            descartadas += 1
            razones[razon.split(":", 1)[0]] += 1
            print(f"  [DESCARTADA V18 NO EXCLUYENTE] {op.get('tipo_std')} — {razon} — {_v18_op_debug(op)}")
    if descartadas:
        resumen = "; ".join(f"{k}={v}" for k, v in razones.most_common(8))
        print(f"  [VALIDACIÓN V18] descartadas={descartadas} | aceptadas={len(buenas)} | {resumen}")
    return buenas


def _v18_market_display(tipo: str, fallback: str | None = None) -> str:
    if fallback:
        return fallback
    return _v17_nombre_mercado(tipo) if "_v17_nombre_mercado" in globals() else NOMBRE_MERCADO.get(tipo, tipo)


def buscar_arbitraje_multicasa(eventos: list[dict]) -> list[dict]:
    """Override V18: búsqueda multicasa con reglas iguales para todos los proveedores."""
    oportunidades = []
    clusters = _clusterizar_eventos(eventos)
    print(f"  [MATCHING V18] clusters estrictos con 2+ casas: {len(clusters)} | condiciones uniformes activas")

    for cl in clusters:
        rep = _representante_cluster(cl)
        casas = sorted({x.get("casa") for x in cl if x.get("casa")})
        mercados_presentes = set()
        for ev in cl:
            mercados_presentes.update((ev.get("mercados") or {}).keys())

        for tipo in mercados_presentes:
            family = _v18_market_family(tipo)
            if family is None:
                continue

            apuestas = []
            market_display = None
            for ev in cl:
                for b in (ev.get("mercados") or {}).get(tipo, []) or []:
                    bb = dict(b)
                    bb.setdefault("market_std", tipo)
                    bb.setdefault("evento_nombre", ev.get("nombre"))
                    bb.setdefault("event_eq1", ev.get("eq1"))
                    bb.setdefault("event_eq2", ev.get("eq2"))
                    bb.setdefault("event_start", ev.get("start") or ev.get("start_ts") or ev.get("startDate"))
                    bb.setdefault("liga", ev.get("liga"))
                    bb.setdefault("deporte", ev.get("deporte"))
                    bb.setdefault("event_id", ev.get("event_id"))
                    if bb.get("market_display"):
                        market_display = bb.get("market_display")
                    apuestas.append(bb)

            if family == "ou":
                by_line = defaultdict(lambda: {"over": [], "under": []})
                for b in apuestas:
                    side, line = b.get("side"), b.get("line")
                    if side in ("over", "under") and isinstance(line, (int, float)):
                        by_line[round(float(line), 6)][side].append(b)
                for line, sides in by_line.items():
                    par = _mejor_par(sides["over"], sides["under"])
                    if not par:
                        continue
                    over, under, margen = par
                    if margen <= MAX_LOSS_PCT:
                        display = _v18_market_display(tipo, market_display)
                        oportunidades.append({
                            "cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo,
                            "market_display": display, "etiqueta": f"{display} {line:g}", "linea": line,
                            "margen": margen, "apuestas": [over, under], "outcomes": ["Más", "Menos"],
                        })

            elif family == "yn":
                yes = [b for b in apuestas if b.get("yesno") == "YES"]
                no = [b for b in apuestas if b.get("yesno") == "NO"]
                par = _mejor_par(yes, no)
                if par:
                    y, n, margen = par
                    if margen <= MAX_LOSS_PCT:
                        display = _v18_market_display(tipo, market_display)
                        oportunidades.append({
                            "cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo,
                            "market_display": display, "etiqueta": display, "linea": None,
                            "margen": margen, "apuestas": [y, n], "outcomes": ["Sí", "No"],
                        })

            elif family == "moneyline":
                por_canon = {"home": [], "away": []}
                for b in apuestas:
                    ev_src = _v18_apuesta_evento(b, rep)
                    try:
                        canon, score, _ = _v6_mapear_apuesta_a_rep(b, ev_src)
                    except Exception:
                        canon, score = b.get("side"), 1.0
                    if canon in ("home", "away"):
                        bb = dict(b)
                        bb["canonical_side"] = canon
                        bb["canonical_score"] = round(float(score or 0), 3)
                        por_canon[canon].append(bb)
                par = _mejor_par(por_canon["home"], por_canon["away"])
                if par:
                    a, b, margen = par
                    if margen <= MAX_LOSS_PCT:
                        oportunidades.append({
                            "cluster": cl, "rep": rep, "casas": casas, "tipo_std": tipo,
                            "market_display": NOMBRE_MERCADO.get("ganador_2vias"), "etiqueta": "Ganador 2 vías",
                            "linea": None, "margen": margen, "apuestas": [a, b],
                            "outcomes": [rep.get("eq1", "Local"), rep.get("eq2", "Visitante")],
                        })

    oportunidades = _filtrar_oportunidades_excluyentes(oportunidades)
    oportunidades.sort(key=lambda x: x.get("margen", 999))
    return oportunidades


def imprimir_oportunidad_resumida(op: dict, idx: int, args) -> None:
    """Override V18: imprime datos suficientes para auditar mercado/evento/cuota."""
    rep = op["rep"]
    margen = float(op["margen"])
    precios = [float(a["price"]) for a in op["apuestas"]]
    resultado_pct = calcular_resultado_pct(precios)
    mercado = _v18_market_display(op.get("tipo_std"), op.get("market_display"))
    estado = "EN VIVO" if any(e.get("es_live") for e in op["cluster"]) else "Prematch"
    print("\n" + "-" * 96)
    print(f"#{idx} | {_texto_resultado_margen(margen, resultado_pct)}")
    print(f"{rep.get('deporte','')} | {estado} | {rep.get('nombre','')}")
    print(f"Liga: {rep.get('liga','')}")
    margen_txt = f"ventaja {abs(margen):.2f}%" if resultado_pct > 0 else f"pérdida {abs(margen):.2f}%"
    print(f"Mercado: {mercado} | Línea: {op.get('etiqueta','')} | {margen_txt}")
    for i, a in enumerate(op["apuestas"], start=1):
        print(
            f"  {i}) {a.get('casa','')} | {a.get('label','')} | cuota {_fmt_cuota(a.get('price'), a.get('american'))} | "
            f"tipo={a.get('market_std') or op.get('tipo_std')} | side={a.get('side','')} yesno={a.get('yesno','')} line={a.get('line','')} | "
            f"event={a.get('event_id','')} market={a.get('marketId','')} outcome={a.get('outcomeId','') or a.get('oddId','')}"
        )


# ═══════════════════════════════════════════════════════════════
# PATCH V19 — TELEGRAM PRIMERO, EXCEL DESPUÉS
# ═══════════════════════════════════════════════════════════════

def una_vuelta(args, enviados: dict[str, dict]) -> None:
    """V19: prioriza Telegram y deja la escritura de Excel al final de la vuelta."""
    t0 = time.time()
    ahora = datetime.now().strftime("%H:%M:%S")
    print(f"\n[{ahora}] Escaneando cuotas | umbral <= {MAX_LOSS_PCT:.2f}% | Telegram: {'sí' if not args.no_telegram else 'no'} | Excel: {'sí' if not args.no_excel else 'no'}")

    providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    todos: list[dict] = []
    conteo: dict[str, int] = {}

    t_scan = time.time()
    for p in providers:
        print(f"\n{'='*22} {p.upper()} {'='*22}")
        try:
            eventos = obtener_eventos_por_provider(p, args)
        except Exception as ex:
            print(f"  [{p.upper()}] ERROR no controlado: {type(ex).__name__}: {ex}")
            eventos = []
        conteo[p] = len(eventos)
        todos.extend(eventos)
        if args.show_samples:
            mostrar_muestra(p.upper(), eventos)
        time.sleep(max(0.03, args.sleep_between_providers))
    print(f"\n[TIMER] Escaneo casas: {time.time() - t_scan:.1f}s")

    imprimir_resumen_casas(conteo, todos)

    t_calc = time.time()
    oportunidades = buscar_arbitraje_multicasa(todos)
    print(f"\nMercados encontrados antes de revalidaciones: {len(oportunidades)}")
    oportunidades = revalidar_oportunidades_playdoit(oportunidades, args)
    oportunidades = revalidar_oportunidades_rushbet(oportunidades, args)
    oportunidades = _filtrar_playdoit_inestable(oportunidades, args)
    print(f"Mercados encontrados dentro del rango seguro: {len(oportunidades)}")
    print(f"[TIMER] Cálculo + revalidaciones: {time.time() - t_calc:.1f}s")

    if oportunidades:
        t_tel = time.time()
        nuevas_enviadas = 0
        repetidas_ignoradas = 0
        mejoradas = 0
        for idx, op in enumerate(oportunidades[:args.max_results], start=1):
            imprimir_oportunidad_resumida(op, idx, args)
            if args.no_telegram:
                continue
            debe, clave, motivo, score_actual, score_anterior = _debe_enviar_por_mejora(op, enviados, args)
            if not debe:
                repetidas_ignoradas += 1
                if getattr(args, "debug", False):
                    print(f"  ⏸️ No se envía: ya estaba registrada mejor o igual. Mejor anterior: {_score_texto(score_anterior or 0)} | ahora: {_score_texto(score_actual)}")
                continue
            if nuevas_enviadas >= args.max_telegram_per_round:
                continue
            msg = _prefijo_mejora(motivo, score_actual, score_anterior) + msg_oportunidad_simple(op, args)
            if enviar_telegram(msg):
                _actualizar_estado_oportunidad(enviados, clave, op, score_actual)
                nuevas_enviadas += 1
                if motivo == "mejora":
                    mejoradas += 1
                    print(f"  🔁 Notificación reenviada porque mejoró: antes {_score_texto(score_anterior or 0)}, ahora {_score_texto(score_actual)}")
                else:
                    print("  ✅ Notificación nueva enviada a Telegram")

        if not args.no_telegram:
            if nuevas_enviadas == 0:
                print(f"\nTelegram: no hubo oportunidades nuevas o mejores para enviar. Repetidas ignoradas: {repetidas_ignoradas}.")
            else:
                print(f"\nTelegram: {nuevas_enviadas} notificación(es) enviada(s). Mejoradas reenviadas: {mejoradas}. Repetidas ignoradas: {repetidas_ignoradas}.")
        print(f"[TIMER] Telegram/CMD: {time.time() - t_tel:.1f}s")
    else:
        print("Sin oportunidades seguras dentro del rango configurado.")

    if not args.no_excel:
        t_excel = time.time()
        excel_path = Path(args.excel)
        if not excel_path.is_absolute():
            excel_path = BASE_DIR / excel_path
        actualizar_excel_integrado(excel_path, oportunidades, args.excel_max_rows)
        print(f"[TIMER] Excel: {time.time() - t_excel:.1f}s")

    print(f"[TIMER] Vuelta completa: {time.time() - t0:.1f}s")
if __name__ == "__main__":
    main()
