"""
Récupère l'univers ET les fondamentaux en UNE SEULE requête par pays, via
l'API TradingView Screener (scanner.tradingview.com). Remplace l'ancienne
architecture en deux temps (Wikipedia/Yahoo pour l'univers, puis un appel
par titre pour les fondamentaux) — beaucoup plus rapide et beaucoup plus
propre.

L'API est appelée directement avec `requests` (comme fetch_dividends.py).
On passait auparavant par le package tradingview-screener, retiré de PyPI
et de GitHub début décembre 2026 : la requête envoyée ci-dessous est
exactement celle que construisait sa dernière version (3.2.2, licence MIT).
"""
import json
import os

import requests

from config import TV_MARKETS, TV_COUNTRY_NAMES, MAX_UNIVERSE_PER_COUNTRY

SCANNER_URL = "https://scanner.tradingview.com/{market}/scan"

# En-têtes repris de tradingview-screener 3.2.2 (ceux qu'acceptait déjà le
# scanner pour cette requête).
SCANNER_HEADERS = {
    "authority": "scanner.tradingview.com",
    "sec-ch-ua": '" Not A;Brand";v="99", "Chromium";v="98", "Google Chrome";v="98"',
    "accept": "text/plain, */*; q=0.01",
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "sec-ch-ua-mobile": "?0",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko)"
                  "Chrome/98.0.4758.102 Safari/537.36",
    "sec-ch-ua-platform": '"Windows"',
    "origin": "https://www.tradingview.com",
    "sec-fetch-site": "same-site",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
    "referer": "https://www.tradingview.com/",
    "accept-language": "en-US,en;q=0.9,it;q=0.8",
}


def _type_is(t, typespecs_op=None, typespecs=None):
    operands = [{"expression": {"left": "type", "operation": "equal", "right": t}}]
    if typespecs_op:
        operands.append({"expression": {"left": "typespecs", "operation": typespecs_op, "right": typespecs}})
    return {"operation": {"operator": "and", "operands": operands}}


# Filtre de TYPE de titre que tradingview-screener ajoutait à chaque requête
# (STOCKS_QUERY["filter2"]) : actions ordinaires ou préférentielles,
# certificats de dépôt (ADR...), fonds hors ETF / fonds communs / fonds
# fermés, et jamais de pré-introduction en bourse. À conserver tel quel :
# le retirer ferait entrer ETF, warrants, etc. dans l'univers.
STOCK_TYPES_FILTER = {
    "operator": "and",
    "operands": [
        {"operation": {"operator": "or", "operands": [
            _type_is("stock", "has", ["common"]),
            _type_is("stock", "has", ["preferred"]),
            _type_is("dr"),
            _type_is("fund", "has_none_of", ["etf", "mutual", "closedend"]),
        ]}},
        {"expression": {"left": "typespecs", "operation": "has_none_of", "right": ["pre-ipo"]}},
    ],
}

# Tous les montants financiers (capitalisation, bénéfice, EBITDA, valeur
# d'entreprise, capitaux propres, cash-flow, dividendes par action) sont
# demandés à TradingView EN DOLLARS, quel que soit le marché. Sans cette
# option, le scanner d'un marché renvoie la devise locale (yens, wons...),
# alors que la requête groupée Euronext renvoyait des dollars : un même
# seuil « ≥ 1 Md$ » laissait passer au Japon des sociétés de 6 M$.
# Le COURS, lui, reste dans la devise de cotation (non converti).
USD_CONVERSION = {"to_currency": "usd"}

# Sous-unités de cotation : cours exprimé en centièmes de la devise.
SUBUNITS = {"GBX": ("GBP", 100), "ILA": ("ILS", 100), "ZAC": ("ZAR", 100)}


def _load_fx():
    """Taux devise -> EUR (fx-rates.json, mis à jour chaque jour par
    fetch_fx_rates.py). Sert à convertir en dollars ce que TradingView
    laisse en devise locale : le volume échangé (cours × titres)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fx-rates.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("rates") or {}
    except Exception:
        return {}


FX_TO_EUR = _load_fx()


def _num(v):
    """Nombre ou None. Les cellules vides arrivent désormais en None ; garde
    aussi le cas NaN (ancien DataFrame pandas), qui n'est pas None et
    fausserait les replis (« si absent, prendre... »)."""
    if v is None:
        return None
    try:
        return None if v != v else v  # NaN != NaN
    except Exception:
        return None


def usd_per_unit(currency):
    """Valeur en dollars d'une unité de `currency` (ex. 1 JPY -> 0,0064),
    ou None si le taux est inconnu."""
    if not currency:
        return None
    div = 1
    if currency in SUBUNITS:
        currency, div = SUBUNITS[currency]
    to_eur = 1.0 if currency == "EUR" else FX_TO_EUR.get(currency)
    usd_to_eur = FX_TO_EUR.get("USD")
    if to_eur is None or not usd_to_eur:
        return None
    return to_eur / usd_to_eur / div

# Pays dont la bourse principale est un segment national d'Euronext. Une
# société peut être domiciliée dans l'un de ces pays mais cotée sur le
# segment d'un AUTRE (ex. X-FAB : domiciliée en Belgique, cotée à Paris).
# Interroger chaque marché séparément puis filtrer par pays la fait passer
# entre les mailles : ni dans "belgium" (pas cotée là), ni gardée dans
# "france" (le filtre pays la rejette). Solution : interroger TOUS les
# segments Euronext ensemble, puis classer chaque résultat par son pays
# RÉEL plutôt que par le marché où on l'a trouvée.
EURONEXT_COUNTRIES = {"FR", "BE", "NL", "PT", "IE", "IT", "LU"}

# Préfixes de tickers correspondant à des plateformes de cotation "miroir"
# (MTF) qui dupliquent une cotation principale sans apporter d'information
# nouvelle — juste moins liquides, avec un prix légèrement différent dû à
# l'écart bid/ask. EUROTLX (plateforme italienne pour investisseurs
# particuliers achetant des actions étrangères) en est l'exemple type :
# TotalEnergies y apparaît sous "EUROTLX:4TTE" en plus de sa vraie cotation
# "EURONEXT:TTE" — même ISIN, même pays, aucune valeur ajoutée à garder les
# deux. Contrairement aux ADR (marché différent, souvent devise différente,
# vraie alternative d'investissement), ce sont de purs doublons à écarter.
EXCLUDED_EXCHANGE_PREFIXES = ("EUROTLX:",)

# Nom TradingView du pays -> notre code pays, pour retrouver un code à partir
# du champ `country` brut quand on veut afficher le domicile réel d'un titre.
NAME_TO_COUNTRY_CODE = {v: k for k, v in TV_COUNTRY_NAMES.items()}

# Champs demandés à TradingView, dans l'ordre où ils reviennent dans les
# lignes de résultat (le symbole complet, ex. "EURONEXT:OR", est ajouté en
# tête sous la clé "ticker" par _scan).
FIELDS = [
    "description",                              # nom complet de l'entreprise ("name" ne renvoie que le ticker court)
    "isin",                                     # code ISIN — NOM DE CHAMP NON CONFIRMÉ, à vérifier au premier run avec --debug
    "close",                                   # prix
    "market_cap_basic",                        # capitalisation
    "sector",
    "industry",                                 # industrie (ex. "Regional Banks", "Finance/Rental/Leasing") — plus fine que le secteur "Finance", qui mélange banques, leasing et immobilier
    "country",
    "is_primary",                               # cotation principale de la société (False pour une H-share dont l'A-share est la principale, une ADR...)
    "time",                                     # date de la dernière séance cotée (timestamp Unix) — repère les cours périmés
    "net_income_fy_h",                          # bénéfice net des exercices passés — sert seulement à compter les exercices publiés
    "price_earnings_ttm",                      # P/E
    "price_book_fq",                           # P/B
    "price_sales_current",                     # P/S — NOM DE CHAMP NON CONFIRMÉ, à vérifier au premier run
    "enterprise_value_ebitda_ttm",              # EV/EBITDA (repli si EBITDA ou EV manquent)
    "ebitda_ttm",                               # EBITDA (USD) — peut être négatif
    "enterprise_value_current",                 # valeur d'entreprise (USD)
    "net_income_ttm",                           # bénéfice net (USD) — négatif pour une société en perte
    "total_equity_fq",                          # capitaux propres (USD) — négatifs si fonds propres négatifs
    "cash_f_operating_activities_ttm",          # cash-flow d'exploitation 12 mois glissants (USD)
    "cash_f_operating_activities_fy",           # idem, dernier exercice — repli quand le glissant manque (Japon...)
    "earnings_release_date",                    # date de la dernière publication de résultats (timestamp Unix)
    "total_shares_outstanding",                 # nombre d'actions — repli pour convertir le volume en dollars
    "dividends_yield_current",                  # rendement du dividende (%) — "dividend_yield_recent" renvoie désormais null pour tous les titres
    "ex_dividend_date_upcoming",                # prochaine date de détachement (timestamp Unix, null si non annoncée)
    "dividend_payment_date_upcoming",           # prochaine date de paiement
    "dividend_amount_upcoming",                 # montant du prochain dividende par action (devise de cotation)
    "ex_dividend_date_recent",                  # dernière date de détachement
    "dividend_payment_date_recent",             # dernière date de paiement
    "dividend_amount_recent",                   # montant du dernier dividende par action
    "dps_common_stock_prim_issue_fy",           # dividende par action sur le dernier exercice
    "buyback_yield",                            # rendement des rachats d'actions — NOM NON CONFIRMÉ, à vérifier au premier run
    "Perf.3M",                                  # momentum 3 mois
    "Perf.6M",                                  # momentum 6 mois
    "earnings_per_share_diluted_yoy_growth_fy",  # croissance BPA
    "return_on_equity_fq",                      # ROE — NOM DE CHAMP NON CONFIRMÉ, à vérifier au premier run
    "operating_margin",                         # marge d'exploitation (TTM) — confirmé
    "total_revenue_yoy_growth_fy",               # croissance du CA sur 12 mois — NOM NON CONFIRMÉ, à vérifier au premier run
    "average_volume_30d_calc",                  # volume moyen 30 jours — sert à calculer la liquidité (volume × prix)
    "recommendation_mark",                      # note des analystes (FactSet, -1 à 1) — NOM DE CHAMP NON CONFIRMÉ, à vérifier au premier run
    "currency",                                 # devise RÉELLE de cotation du prix — NOM NON CONFIRMÉ, à vérifier au premier run. Essentiel pour les actions britanniques cotées en pence (GBX) plutôt qu'en livres (GBP) : sans ce champ, on suppose GBP pour tout titre GB, ce qui fausse la valorisation d'un facteur ~100 pour les titres en GBX.
]


def _scan(markets, mcap_floor, limit):
    """Une requête au scanner TradingView : titres des `markets` dont la
    capitalisation (USD) dépasse `mcap_floor`, triés par capitalisation
    décroissante. Retourne (nombre total trouvé, liste de dicts) — chaque
    dict a la clé "ticker" puis une clé par champ de FIELDS (None si vide)."""
    markets = list(markets)
    url = SCANNER_URL.format(market=markets[0] if len(markets) == 1 else "global")
    payload = {
        "markets": markets,
        "symbols": {},
        "options": {"lang": "en"},
        "columns": FIELDS,
        "filter": [{"left": "market_cap_basic", "operation": "egreater", "right": mcap_floor}],
        "filter2": STOCK_TYPES_FILTER,
        "sort": {"sortBy": "market_cap_basic", "sortOrder": "desc", "nullsFirst": False},
        "range": [0, limit],
        # Refuse les noms de champs inconnus plutôt que de renvoyer des
        # colonnes vides en silence.
        "ignore_unknown_fields": False,
        "price_conversion": USD_CONVERSION,
    }
    r = requests.post(url, json=payload, headers=SCANNER_HEADERS, timeout=60)
    if not r.ok:
        raise RuntimeError(f"Scanner TradingView {url} : HTTP {r.status_code} — {r.text[:500]}")
    data = r.json()
    rows = [{"ticker": item["s"], **dict(zip(FIELDS, item["d"]))} for item in data.get("data") or []]
    return data.get("totalCount", len(rows)), rows


def _print_sample(rows, n):
    for row in rows[:n]:
        print("   ", {k: v for k, v in row.items() if v is not None})


def _row_to_record(row, country_code):
    """Convertit une ligne de résultat TradingView en dict prêt pour la base.
    `country_code` est le code pays à ENREGISTRER (peut différer du marché
    interrogé — voir fetch_euronext_bucket)."""
    mcap = _num(row.get("market_cap_basic"))  # USD
    price = _num(row.get("close"))            # devise de cotation
    currency = row.get("currency") or None

    # Rendements « à l'envers » des ratios de valeur, calculés à partir des
    # montants bruts pour GARDER LES VALEURS NÉGATIVES. TradingView renvoie
    # un P/E vide pour une société en perte : notée neutre (50) jusqu'ici,
    # elle doit au contraire recevoir la pire note, comme dans le livre et
    # chez Quant Investing. Classer E/P, B/P, CF/P du plus haut au plus bas
    # place naturellement les valeurs négatives en queue.
    def per_mcap(v):
        return (v / mcap) if (v is not None and mcap) else None

    net_income = _num(row.get("net_income_ttm"))
    equity = _num(row.get("total_equity_fq"))
    ocf = _num(row.get("cash_f_operating_activities_ttm"))
    if ocf is None:
        ocf = _num(row.get("cash_f_operating_activities_fy"))
    earnings_yield = per_mcap(net_income)
    book_yield = per_mcap(equity)
    cf_yield = per_mcap(ocf)
    pcf = (mcap / ocf) if (mcap and ocf and ocf > 0) else None

    ebitda = _num(row.get("ebitda_ttm"))
    ev = _num(row.get("enterprise_value_current"))
    if ebitda is not None and ev and ev > 0:
        ebitda_yield = ebitda / ev          # négatif si EBITDA négatif -> pire note
    else:
        ev_ebitda = _num(row.get("enterprise_value_ebitda_ttm"))
        ebitda_yield = (1.0 / ev_ebitda) if ev_ebitda and ev_ebitda > 0 else None

    # Dividendes par action : renvoyés en dollars par la conversion ; on les
    # ramène dans la devise de cotation pour l'affichage et le calcul du
    # portefeuille. Sans taux connu, on les garde en dollars (div_currency).
    fx_unit = usd_per_unit(currency)
    div_currency = currency if fx_unit else "USD"
    def div_local(v):
        v = _num(v)
        if v is None:
            return None
        return v / fx_unit if fx_unit else v

    div_yield = row.get("dividends_yield_current")
    div_yield = (div_yield / 100.0) if div_yield is not None else None

    buyback_yield = row.get("buyback_yield")
    buyback_yield = (buyback_yield / 100.0) if buyback_yield is not None else None

    shareholder_yield = None
    if div_yield is not None or buyback_yield is not None:
        shareholder_yield = (div_yield or 0) + (buyback_yield or 0)

    eps_growth = row.get("earnings_per_share_diluted_yoy_growth_fy")
    eps_growth = (eps_growth / 100.0) if eps_growth is not None else None

    roe = row.get("return_on_equity_fq")
    roe = (roe / 100.0) if roe is not None else None

    op_margin = row.get("operating_margin")
    op_margin = (op_margin / 100.0) if op_margin is not None else None

    revenue_growth = row.get("total_revenue_yoy_growth_fy")
    revenue_growth = (revenue_growth / 100.0) if revenue_growth is not None else None

    # Liquidité en dollars : volume (nombre de titres) × cours (devise de
    # cotation) × taux. Repli sans taux : dollars par unité de cours déduits
    # de la capitalisation (USD) / (cours × nombre d'actions).
    avg_volume = _num(row.get("average_volume_30d_calc"))
    shares = _num(row.get("total_shares_outstanding"))
    unit = fx_unit
    if unit is None and mcap and price and shares:
        unit = mcap / (price * shares)
    avg_daily_value = (avg_volume * price * unit) if (avg_volume is not None and price is not None and unit) else None

    analyst_rating = row.get("recommendation_mark")  # échelle 1 (Strong Buy) à 5 (Strong Sell)
    analyst_label = None
    if analyst_rating is not None:
        if analyst_rating <= 1.5: analyst_label = "Strong Buy"
        elif analyst_rating <= 2.5: analyst_label = "Buy"
        elif analyst_rating <= 3.5: analyst_label = "Neutral"
        elif analyst_rating <= 4.5: analyst_label = "Sell"
        else: analyst_label = "Strong Sell"

    # Nombre d'exercices annuels publiés (valeurs renseignées dans
    # l'historique) : 0 = société sans un an complet de comptes.
    fy_history = row.get("net_income_fy_h")
    fy_count = sum(1 for v in fy_history if _num(v) is not None) if isinstance(fy_history, (list, tuple)) else None
    is_primary = row.get("is_primary")

    return {
        "symbol": row.get("ticker"),
        "name": row.get("description") or row.get("name") or row.get("ticker"),
        "isin": row.get("isin") or None,
        "sector": row.get("sector") or "—",
        "industry": row.get("industry") or None,
        "country": country_code,
        "is_primary": None if is_primary is None or is_primary != is_primary else int(bool(is_primary)),
        "price_time": _num(row.get("time")),
        "fy_count": fy_count,
        "price": row.get("close"),
        "mcap": mcap,
        "pe": row.get("price_earnings_ttm"),
        "pb": row.get("price_book_fq"),
        "ps": row.get("price_sales_current"),
        "pcf": pcf,
        "ebitda_yield": ebitda_yield,
        "div_yield": div_yield,
        "buyback_yield": buyback_yield,
        "shareholder_yield": shareholder_yield,
        "mom3": row.get("Perf.3M"),
        "mom6": row.get("Perf.6M"),
        "eps_growth": eps_growth,
        "roe": roe,
        "op_margin": op_margin,
        "revenue_growth": revenue_growth,
        "avg_daily_value": avg_daily_value,
        "analyst_rating": analyst_rating,
        "analyst_label": analyst_label,
        "home_country": row.get("country") or None,  # nom brut TradingView, ex. "Bermuda" — pour affichage uniquement
        "home_country_code": NAME_TO_COUNTRY_CODE.get(row.get("country")),  # None si pays hors de notre liste (ex. Bermudes)
        "earnings_yield": earnings_yield,
        "book_yield": book_yield,
        "cf_yield": cf_yield,
        "report_date": row.get("earnings_release_date"),
        "div_ex_date_next": row.get("ex_dividend_date_upcoming"),
        "div_pay_date_next": row.get("dividend_payment_date_upcoming"),
        "div_amount_next": div_local(row.get("dividend_amount_upcoming")),
        "div_ex_date_last": row.get("ex_dividend_date_recent"),
        "div_pay_date_last": row.get("dividend_payment_date_recent"),
        "div_amount_last": div_local(row.get("dividend_amount_recent")),
        "div_per_share_fy": div_local(row.get("dps_common_stock_prim_issue_fy")),
        "div_currency": div_currency,
        "listed_currency": row.get("currency") or None,  # devise RÉELLE du prix affiché (ex. "GBX" pour du GB coté en pence) — prioritaire sur la devise déduite du pays côté site
    }


def fetch_country_stocks(country_code, mcap_floor, max_results=MAX_UNIVERSE_PER_COUNTRY, debug=False):
    """Interroge TradingView pour TOUS les titres d'un pays (cotation
    primaire uniquement) dont la capitalisation dépasse `mcap_floor`.
    Retourne une liste de dicts prêts à insérer en base — à la fois
    l'univers ET les fondamentaux en un seul passage.

    ATTENTION : pour les pays Euronext (voir EURONEXT_COUNTRIES), cette
    fonction peut manquer des sociétés domiciliées dans ce pays mais
    cotées sur le segment Euronext d'un AUTRE pays (ex. X-FAB, domiciliée
    en Belgique, cotée à Paris). Utiliser fetch_euronext_bucket() pour
    ces pays-là plutôt que cette fonction."""
    market = TV_MARKETS.get(country_code)
    if not market:
        raise ValueError(f"Pas de marché TradingView configuré pour {country_code}")

    total, rows = _scan([market], mcap_floor, max_results)

    if debug:
        print(f"  [TradingView] {country_code} : {total} titres trouvés au total, {len(rows)} reçus")
        print("  [TradingView] échantillon :")
        _print_sample(rows, 3)

    out = []
    for row in rows:
        ticker = row.get("ticker")
        if not ticker or ticker.startswith(EXCLUDED_EXCHANGE_PREFIXES):
            continue
        # Pas d'exclusion par pays ici — on garde tout ce que renvoie
        # TradingView pour ce marché (is_primary suffit à écarter le bruit).
        # Le risque de "noyade" des petites capitalisations locales par des
        # méga-caps étrangères cross-cotées (ex. NVIDIA en Allemagne) est
        # géré autrement : en levant le plafond de récupération par pays
        # (MAX_UNIVERSE_PER_COUNTRY, voir config.py) plutôt qu'en excluant
        # — ça évite de recasser des cas comme Global Ship Lease, dont le
        # domicile déclaré ("Royaume-Uni") est un pays qu'on couvre, mais
        # dont la cotation primaire réelle n'est PAS celle qu'on couvre.
        out.append(_row_to_record(row, country_code))

    return out


def fetch_euronext_bucket(mcap_floor, max_results=MAX_UNIVERSE_PER_COUNTRY, debug=False, countries=None):
    """Interroge TOUS les segments Euronext (France, Belgique, Pays-Bas,
    Portugal, Irlande, Italie, Luxembourg) EN UNE SEULE requête groupée, puis
    classe chaque résultat par son pays de domiciliation RÉEL (champ
    `country`), pas par le segment où il est coté. Corrige les cas comme
    X-FAB (domiciliée en Belgique, cotée à Paris) qui passent entre les
    mailles d'une requête par pays isolée.

    Retourne un dict {code_pays: [dicts prêts pour la base]}."""
    target_countries = countries or EURONEXT_COUNTRIES
    markets = [TV_MARKETS[c] for c in target_countries if c in TV_MARKETS]

    total, rows = _scan(markets, mcap_floor, max_results * len(markets))

    if debug:
        print(f"  [TradingView] Euronext groupé ({', '.join(markets)}) : {total} titres trouvés au total")
        print("  [TradingView] échantillon :")
        _print_sample(rows, 5)

    # reverse-lookup : nom TradingView du pays -> notre code pays
    name_to_code = {v: k for k, v in TV_COUNTRY_NAMES.items() if k in target_countries}

    buckets = {c: [] for c in target_countries}
    unmatched = 0
    for row in rows:
        ticker = row.get("ticker")
        if not ticker or ticker.startswith(EXCLUDED_EXCHANGE_PREFIXES):
            continue
        actual_country_name = row.get("country")
        code = name_to_code.get(actual_country_name)
        if not code:
            unmatched += 1
            continue  # domicilié hors de notre liste Euronext ciblée (ex. société US cotée à Paris) — ignoré ici
        buckets[code].append(_row_to_record(row, code))

    if debug and unmatched:
        print(f"  [TradingView] {unmatched} titres Euronext ignorés (domiciliés hors des pays ciblés)")

    return buckets
