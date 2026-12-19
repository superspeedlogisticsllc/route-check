import html
import math
import re
from datetime import date, datetime, timedelta, timezone, time as dtime
from urllib.parse import quote

import requests
import streamlit as st

st.set_page_config(page_title="Route Check", page_icon="🚐", layout="centered")

HEADERS = {"User-Agent": "RouteCheckApp/1.0 (personal Streamlit app)"}
TIMEOUT = 20
M_PER_MI = 1609.344

CSS = """
<style>
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:6px 0 14px 0}
.card{border:1px solid rgba(128,128,128,.35);border-radius:14px;padding:12px;
      background:rgba(128,128,128,.08)}
.lbl{font-size:.78rem;opacity:.7;margin-bottom:2px}
.big{font-size:1.45rem;font-weight:700;line-height:1.2}
.sub{font-size:.95rem;opacity:.85}
.badge{border-radius:14px;padding:12px;color:#fff;text-align:center}
.badge .big{color:#fff}
.wp{border:1px solid rgba(128,128,128,.35);border-radius:14px;padding:12px;
    background:rgba(128,128,128,.08);margin-bottom:10px}
.wp .pt{font-weight:700;font-size:1rem}
.wp .eta{font-size:.85rem;opacity:.75;margin-bottom:6px}
.wp .row{font-size:.98rem;margin:2px 0}
.pill{display:inline-block;border-radius:999px;padding:2px 10px;margin:4px 6px 0 0;
      font-size:.8rem;color:#fff}
.opt{border:1px solid rgba(128,128,128,.35);border-radius:12px;padding:10px;
     margin-bottom:8px;background:rgba(128,128,128,.06)}
</style>
"""


class RouteError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def http_get(url, params=None, name="service"):
    problem = "timed out"
    for _ in range(2):  # one retry
        try:
            return requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)
        except requests.Timeout:
            problem = "timed out"
        except requests.RequestException:
            problem = "could not be reached"
    raise RouteError(f"The {name} service {problem}. Please try again in a moment.")


def fmt_dur(secs):
    mins = int(round(secs / 60))
    h, m = divmod(mins, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def fmt_clock(dt):
    return dt.strftime("%a %I:%M %p").replace(" 0", " ")


def haversine(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def clean_zip(z):
    z = (z or "").strip()
    m = re.fullmatch(r"(\d{5})(-\d{4})?", z)
    return m.group(1) if m else None


# ---------------------------------------------------------------- APIs
@st.cache_data(ttl=86400, show_spinner=False)
def zip_lookup(z):
    r = http_get(f"https://api.zippopotam.us/us/{z}", name="ZIP lookup")
    if r.status_code == 404:
        raise RouteError(f"ZIP code {z} was not found. Please check it.")
    if r.status_code != 200:
        raise RouteError("The ZIP lookup service had a problem. Try again shortly.")
    p = r.json()["places"][0]
    return {
        "zip": z,
        "lat": float(p["latitude"]),
        "lon": float(p["longitude"]),
        "name": f'{p["place name"]}, {p["state abbreviation"]}',
    }


@st.cache_data(ttl=600, show_spinner=False)
def get_routes(a_lat, a_lon, b_lat, b_lon):
    url = (
        "https://router.project-osrm.org/route/v1/driving/"
        f"{a_lon},{a_lat};{b_lon},{b_lat}"
    )
    r = http_get(
        url,
        params={"overview": "full", "geometries": "geojson", "alternatives": "true"},
        name="routing",
    )
    if r.status_code != 200:
        raise RouteError("The routing service had a problem. Try again shortly.")
    data = r.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise RouteError("No drivable route was found between those ZIP codes.")
    return [
        {
            "miles": rt["distance"] / M_PER_MI,
            "secs": rt["duration"],
            "coords": rt["geometry"]["coordinates"],
        }
        for rt in data["routes"]
    ]


@st.cache_data(ttl=900, show_spinner=False)
def get_forecast(lat, lon):
    r = http_get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat,
            "longitude": lon,
            "hourly": "temperature_2m,precipitation_probability,precipitation,"
            "snowfall,weather_code,wind_speed_10m,wind_gusts_10m",
            "temperature_unit": "fahrenheit",
            "wind_speed_unit": "mph",
            "precipitation_unit": "inch",
            "timezone": "auto",
            "forecast_days": 16,
        },
        name="weather",
    )
    if r.status_code != 200:
        raise RouteError("The weather service had a problem. Try again shortly.")
    return r.json()


# ---------------------------------------------------------------- weather logic
CODES = {
    0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Freezing fog",
    51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    56: "Freezing drizzle", 57: "Freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Freezing rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Rain showers", 81: "Rain showers", 82: "Violent rain showers",
    85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm w/ hail", 99: "Thunderstorm w/ hail",
}
SNOW = {71, 73, 75, 77, 85, 86}
HEAVY_SNOW = {75, 86}
FZ_RAIN = {56, 57, 66, 67}
HEAVY_RAIN = {65, 82}
TSTORM = {95, 96, 99}
FOG = {45, 48}


def weather_at(lat, lon, eta_utc):
    """Weather for the hour nearest to eta_utc. Never raises."""
    info = {"ok": False, "local": eta_utc, "abbr": "", "flags": [], "level": 0}
    try:
        data = get_forecast(round(lat, 2), round(lon, 2))
    except RouteError as e:
        info["error"] = str(e)
        return info
    off = data.get("utc_offset_seconds", 0)
    local = eta_utc + timedelta(seconds=off)
    info["local"] = local
    info["abbr"] = data.get("timezone_abbreviation", "")
    rounded = (local + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
    key = rounded.strftime("%Y-%m-%dT%H:%M")
    h = data.get("hourly", {})
    times = h.get("time", [])
    if key not in times:
        info["error"] = "No forecast available for that time."
        return info
    i = times.index(key)

    def val(name, default=0):
        v = h.get(name, [None] * len(times))[i]
        return default if v is None else v

    temp = val("temperature_2m", None)
    wind = val("wind_speed_10m")
    gust = val("wind_gusts_10m")
    pop = val("precipitation_probability")
    precip = val("precipitation")
    snowfall = val("snowfall")
    code = int(val("weather_code"))

    flags = []
    if temp is not None and temp <= 34:
        flags.append(("🧊 Freezing", 1))
    if code in HEAVY_SNOW or snowfall >= 0.4:
        flags.append(("❄️ Heavy snow", 2))
    elif code in SNOW or snowfall > 0:
        flags.append(("❄️ Snow", 1))
    if code in FZ_RAIN:
        flags.append(("🧊 Freezing rain / ice", 2))
    if code in HEAVY_RAIN or precip >= 0.15:
        flags.append(("🌧 Heavy rain", 1))
    if code in TSTORM:
        flags.append(("⛈ Thunderstorms", 2))
    if code in FOG:
        flags.append(("🌫 Fog", 1))
    top = max(wind, gust)
    if top >= 40:
        flags.append((f"💨 Dangerous wind {top:.0f} mph", 2))
    elif top >= 25:
        flags.append((f"💨 High wind {top:.0f} mph", 1))

    info.update(
        ok=True, temp=temp, wind=wind, gust=gust, pop=pop, code=code,
        cond=CODES.get(code, "Unknown"), flags=flags,
        level=max([lvl for _, lvl in flags], default=0),
    )
    return info


# ---------------------------------------------------------------- route logic
def sample_points(coords, segments=6):
    """Evenly spaced points along a route line: [(fraction, lat, lon), ...]."""
    cum = [0.0]
    for i in range(1, len(coords)):
        cum.append(
            cum[-1]
            + haversine(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0])
        )
    total = cum[-1]
    if total <= 0 or len(coords) < 2:
        return []
    out, j = [], 1
    for k in range(1, segments):
        f = k / segments
        target = total * f
        while j < len(cum) - 1 and cum[j] < target:
            j += 1
        seg = cum[j] - cum[j - 1]
        t = (target - cum[j - 1]) / seg if seg else 0
        lon = coords[j - 1][0] + t * (coords[j][0] - coords[j - 1][0])
        lat = coords[j - 1][1] + t * (coords[j][1] - coords[j - 1][1])
        out.append((f, lat, lon))
    return out


def run_check(cur_zip, pu_zip, de_zip, sched_naive):
    cur, pu, de = zip_lookup(cur_zip), zip_lookup(pu_zip), zip_lookup(de_zip)

    dead_routes = get_routes(cur["lat"], cur["lon"], pu["lat"], pu["lon"])
    load_routes = get_routes(pu["lat"], pu["lon"], de["lat"], de["lon"])
    dead, load = dead_routes[0], load_routes[0]

    now = datetime.now(timezone.utc)
    if sched_naive is None:
        depart = now
        pickup_utc = depart + timedelta(seconds=dead["secs"])
    else:
        off = get_forecast(round(pu["lat"], 2), round(pu["lon"], 2)).get(
            "utc_offset_seconds", 0
        )
        pickup_utc = (sched_naive - timedelta(seconds=off)).replace(tzinfo=timezone.utc)
        depart = pickup_utc - timedelta(seconds=dead["secs"])
        if pickup_utc < now:
            raise RouteError("That pickup date/time is in the past.")
    delivery_utc = pickup_utc + timedelta(seconds=load["secs"])

    points = [
        {"label": f"Start · {cur['name']}", "lat": cur["lat"], "lon": cur["lon"], "eta": depart},
        {"label": f"Pickup · {pu['name']}", "lat": pu["lat"], "lon": pu["lon"], "eta": pickup_utc},
    ]
    for f, lat, lon in sample_points(load["coords"], 6):
        points.append(
            {
                "label": f"~{int(round(f * load['miles']))} mi into loaded leg",
                "lat": lat, "lon": lon,
                "eta": pickup_utc + timedelta(seconds=f * load["secs"]),
            }
        )
    points.append(
        {"label": f"Delivery · {de['name']}", "lat": de["lat"], "lon": de["lon"], "eta": delivery_utc}
    )
    for p in points:
        p["wx"] = weather_at(p["lat"], p["lon"], p["eta"])

    return {
        "cur": cur, "pu": pu, "de": de,
        "dead_routes": dead_routes, "load_routes": load_routes,
        "dead": dead, "load": load, "points": points,
        "risk": max([p["wx"]["level"] for p in points]),
    }


# ---------------------------------------------------------------- rendering
RISK = {0: ("Clear", "#1a9850", "✅"), 1: ("Caution", "#e08e0b", "⚠️"), 2: ("Severe", "#d73027", "🚨")}
PILL = {1: "#e08e0b", 2: "#d73027"}


def card(label, big, sub=""):
    return (
        f'<div class="card"><div class="lbl">{label}</div>'
        f'<div class="big">{big}</div><div class="sub">{sub}</div></div>'
    )


def render_options(title, routes):
    st.markdown(f"**{title}**")
    best = routes[0]
    parts = []
    for i, rt in enumerate(routes):
        name = "Route 1 · Fastest" if i == 0 else f"Alternate {i + 1}"
        line = f'{rt["miles"]:.0f} mi · {fmt_dur(rt["secs"])}'
        if i > 0:
            dm = rt["miles"] - best["miles"]
            ds = (rt["secs"] - best["secs"]) / 60
            line += f' <span style="opacity:.7">({dm:+.0f} mi, {ds:+.0f} min)</span>'
        parts.append(f'<div class="opt"><b>{name}</b><br>{line}</div>')
    if len(routes) == 1:
        parts.append('<div class="sub" style="opacity:.7">No alternate routes available.</div>')
    st.markdown("".join(parts), unsafe_allow_html=True)


def render_point(p):
    wx = p["wx"]
    eta = f'{fmt_clock(wx["local"])} {html.escape(wx["abbr"])}'
    head = f'<div class="pt">{html.escape(p["label"])}</div><div class="eta">ETA {eta}</div>'
    if not wx["ok"]:
        body = f'<div class="row">⚠️ {html.escape(wx.get("error", "Weather unavailable."))}</div>'
    else:
        temp = "?" if wx["temp"] is None else f'{wx["temp"]:.0f}°F'
        body = (
            f'<div class="row">🌡 <b>{temp}</b> &nbsp; 💨 <b>{wx["wind"]:.0f} mph</b> '
            f'(gusts {wx["gust"]:.0f})</div>'
            f'<div class="row">☁️ {html.escape(wx["cond"])} · precip chance {wx["pop"]:.0f}%</div>'
        )
        body += "".join(
            f'<span class="pill" style="background:{PILL[lvl]}">{html.escape(t)}</span>'
            for t, lvl in wx["flags"]
        )
    st.markdown(f'<div class="wp">{head}{body}</div>', unsafe_allow_html=True)


def maps_url(origin, dest, via=None):
    def ll(p):
        return quote(f'{p["lat"]:.5f},{p["lon"]:.5f}')

    url = f"https://www.google.com/maps/dir/?api=1&origin={ll(origin)}&destination={ll(dest)}&travelmode=driving"
    if via:
        url += f"&waypoints={ll(via)}"
    return url


def render(res):
    dead, load = res["dead"], res["load"]
    tot_mi = dead["miles"] + load["miles"]
    tot_s = dead["secs"] + load["secs"]
    rname, rcolor, ricon = RISK[res["risk"]]

    st.markdown(
        '<div class="grid">'
        + card("Deadhead", f'{dead["miles"]:.0f} mi', fmt_dur(dead["secs"]))
        + card("Loaded", f'{load["miles"]:.0f} mi', fmt_dur(load["secs"]))
        + card("Combined total", f"{tot_mi:.0f} mi", fmt_dur(tot_s))
        + f'<div class="badge" style="background:{rcolor}"><div class="lbl" style="color:#fff">Weather risk</div>'
        f'<div class="big">{ricon} {rname}</div></div>'
        + "</div>",
        unsafe_allow_html=True,
    )

    st.subheader("Route options")
    render_options(f'Deadhead: {res["cur"]["name"]} → {res["pu"]["name"]}', res["dead_routes"])
    render_options(f'Loaded: {res["pu"]["name"]} → {res["de"]["name"]}', res["load_routes"])

    st.subheader("Weather along the way")
    for p in res["points"]:
        render_point(p)

    st.subheader("Open in Google Maps (live traffic)")
    st.link_button(
        "🗺️ Full Trip: Current → Pickup → Delivery",
        maps_url(res["cur"], res["de"], via=res["pu"]),
        use_container_width=True,
    )
    st.link_button(
        "📦 Loaded Leg Only: Pickup → Delivery",
        maps_url(res["pu"], res["de"]),
        use_container_width=True,
    )
    st.caption(
        "Drive times are estimates at normal highway speed (no live traffic, "
        "no stops, not truck-specific). Weather is the hourly forecast nearest each ETA."
    )


# ---------------------------------------------------------------- UI
st.markdown(CSS, unsafe_allow_html=True)
st.title("🚐 Route Check")

cur_in = st.text_input("Current Location ZIP", max_chars=10, placeholder="e.g. 17601")
pu_in = st.text_input("Pickup ZIP", max_chars=10, placeholder="e.g. 19103")
de_in = st.text_input("Delivery ZIP", max_chars=10, placeholder="e.g. 60601")

when = st.radio("Pickup time", ["Right Now", "Schedule"], horizontal=True)
sched = None
if when == "Schedule":
    c1, c2 = st.columns(2)
    d = c1.date_input("Pickup date", value=date.today())
    t = c2.time_input("Pickup time", value=dtime(8, 0), step=900)
    sched = datetime.combine(d, t)
    st.caption("Enter the time in the pickup location's local time.")

if st.button("Check Route", type="primary", use_container_width=True):
    zips = [clean_zip(cur_in), clean_zip(pu_in), clean_zip(de_in)]
    if not all(zips):
        st.session_state.pop("res", None)
        st.error("Please enter all three as valid 5-digit US ZIP codes.")
    else:
        try:
            with st.spinner("Checking route and weather..."):
                st.session_state["res"] = run_check(*zips, sched)
        except RouteError as e:
            st.session_state.pop("res", None)
            st.error(str(e))
        except Exception:
            st.session_state.pop("res", None)
            st.error("Something unexpected went wrong. Please try again.")

if "res" in st.session_state:
    render(st.session_state["res"])
