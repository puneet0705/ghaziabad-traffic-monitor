import datetime
import json
import os
import sqlite3
import urllib.request as ur
import folium

API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "YOUR_API_KEY")
URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
DB_FILE = "ghaziabad_traffic.db"
MAP_FILE = "ghaziabad_traffic_map.html"
REFERENCE_SPEED_KMPH = 30.0
GHAZIABAD_CENTER = [28.6654, 77.4392]

CORRIDORS = [
    # Major Arterial & Radial Corridors
    {"name": "NH-9 / NH-24 Corridor (Indirapuram to Lal Kuan)", "orig_lat": 28.6415, "orig_lng": 77.3714, "dest_lat": 28.6368, "dest_lng": 77.4659},
    {"name": "GT Road Corridor (Mohan Nagar to Ghaziabad Junction)", "orig_lat": 28.6728, "orig_lng": 77.3863, "dest_lat": 28.6506, "dest_lng": 77.4317},
    {"name": "Meerut Road / NH-58 (Ghaziabad Junction to Raj Nagar Extension)", "orig_lat": 28.6506, "orig_lng": 77.4317, "dest_lat": 28.7034, "dest_lng": 77.4272},
    {"name": "Mohan Nagar to Raj Nagar Extension", "orig_lat": 28.6728, "orig_lng": 77.3863, "dest_lat": 28.7034, "dest_lng": 77.4272},
    {"name": "Indirapuram to Mohan Nagar (Link Axis)", "orig_lat": 28.6415, "orig_lng": 77.3714, "dest_lat": 28.6728, "dest_lng": 77.3863},
    {"name": "Ghaziabad Junction to Lal Kuan (Hapur Road Axis)", "orig_lat": 28.6506, "orig_lng": 77.4317, "dest_lat": 28.6368, "dest_lng": 77.4659},
    {"name": "Old Ghaziabad to Raj Nagar Extension", "orig_lat": 28.6654, "orig_lng": 77.4392, "dest_lat": 28.7034, "dest_lng": 77.4272},
    {"name": "Indirapuram to Ghaziabad Junction", "orig_lat": 28.6415, "orig_lng": 77.3714, "dest_lat": 28.6506, "dest_lng": 77.4317},

    # Two East-to-West Corridors via Central Ghaziabad
    {"name": "East-West via Central (Pratap Vihar / East Edge to Mohan Nagar)", "orig_lat": 28.6520, "orig_lng": 77.4720, "dest_lat": 28.6728, "dest_lng": 77.3863},
    {"name": "East-West Cross-Town (Lal Kuan to Indirapuram)", "orig_lat": 28.6368, "orig_lng": 77.4659, "dest_lat": 28.6415, "dest_lng": 77.3714},

    # Additional Central Ghaziabad Corridor
    {"name": "Central Core (Old Ghaziabad to Ghaziabad Junction)", "orig_lat": 28.6654, "orig_lng": 77.4392, "dest_lat": 28.6506, "dest_lng": 77.4317},
]


def get_tli_style(tli):
    if tli > 2.0:
        return "#DC2626", "Severe (> 2.0)"
    elif tli > 1.5:
        return "#F97316", "Heavy (1.5 - 2.0)"
    elif tli >= 1.0:
        return "#4ADE80", "Moderate (1.0 - 1.5)"
    else:
        return "#15803D", "Free Flow (< 1.0)"


def decode_polyline(encoded):
    """Decodes a Google encoded polyline string into a list of (lat, lng) tuples."""
    coords = []
    index, lat, lng = 0, 0, 0
    while index < len(encoded):
        for is_lng in (False, True):
            shift, result = 0, 0
            while True:
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lng:
                lng += delta
            else:
                lat += delta
        coords.append((lat / 1e5, lng / 1e5))
    return coords


def calculate_traffic_load_index(distance_meters, duration_seconds, speed_kmph=REFERENCE_SPEED_KMPH):
    if distance_meters <= 0 or duration_seconds <= 0:
        return None
    speed_mps = (speed_kmph * 1000.0) / 3600.0
    reference_time_seconds = distance_meters / speed_mps
    return round(duration_seconds / reference_time_seconds, 4)


def init_db(conn):
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS traffic_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_timestamp TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            log_date TEXT NOT NULL,
            log_time TEXT NOT NULL,
            log_hour INTEGER NOT NULL,
            corridor_name TEXT NOT NULL,
            distance_meters INTEGER NOT NULL,
            duration_seconds INTEGER NOT NULL,
            traffic_load_index REAL NOT NULL,
            encoded_polyline TEXT
        )
    """)

    cursor.execute("PRAGMA table_info(traffic_logs)")
    columns = {row[1] for row in cursor.fetchall()}

    if "batch_timestamp" not in columns:
        cursor.execute("ALTER TABLE traffic_logs ADD COLUMN batch_timestamp TEXT")
        cursor.execute("UPDATE traffic_logs SET batch_timestamp = COALESCE(recorded_at, log_date || ' ' || log_time)")
    if "recorded_at" not in columns:
        cursor.execute("ALTER TABLE traffic_logs ADD COLUMN recorded_at TEXT")
        cursor.execute("UPDATE traffic_logs SET recorded_at = COALESCE(batch_timestamp, log_date || ' ' || log_time)")
    if "traffic_load_index" not in columns:
        cursor.execute("ALTER TABLE traffic_logs ADD COLUMN traffic_load_index REAL")
    if "encoded_polyline" not in columns:
        cursor.execute("ALTER TABLE traffic_logs ADD COLUMN encoded_polyline TEXT")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS city_traffic_index (
            batch_timestamp TEXT PRIMARY KEY,
            log_date TEXT NOT NULL,
            log_time TEXT NOT NULL,
            log_hour INTEGER NOT NULL,
            city_traffic_load_index REAL NOT NULL,
            total_distance_meters INTEGER NOT NULL,
            corridors_included INTEGER NOT NULL
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_logs_batch_date_hour
        ON traffic_logs (batch_timestamp, log_date, log_hour, corridor_name)
    """)
    conn.commit()


def fetch_route_data(orig_lat, orig_lng, dest_lat, dest_lng):
    payload = {
        "origin": {"location": {"latLng": {"latitude": orig_lat, "longitude": orig_lng}}},
        "destination": {"location": {"latLng": {"latitude": dest_lat, "longitude": dest_lng}}},
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE"
    }

    data = json.dumps(payload).encode("utf-8")
    req = ur.Request(URL, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Goog-Api-Key", API_KEY)
    req.add_header("X-Goog-FieldMask", "routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline")

    try:
        with ur.urlopen(req) as response:
            result = json.loads(response.read().decode())
            if "routes" in result and len(result["routes"]) > 0:
                route = result["routes"][0]
                distance_meters = int(route.get("distanceMeters", 0))
                duration_str = route.get("duration", "0s")
                duration_seconds = int(duration_str.replace("s", ""))
                encoded_poly = route.get("polyline", {}).get("encodedPolyline", "")
                return distance_meters, duration_seconds, encoded_poly
    except ur.HTTPError as e:
        print(f"HTTP Error {e.code}: {e.read().decode()}")
    except Exception as e:
        print(f"Error fetching route: {e}")

    return None, None, None


def build_snapshot_payload(conn):
    cursor = conn.cursor()
    cursor.execute("""
        SELECT batch_timestamp, city_traffic_load_index
        FROM city_traffic_index
        ORDER BY batch_timestamp DESC
    """)
    snapshots = cursor.fetchall()

    corridor_lookup = {c["name"]: c for c in CORRIDORS}
    ordered_names_base = [c["name"] for c in CORRIDORS]
    payload = []

    for batch_ts, city_tli in snapshots:
        cursor.execute("""
            SELECT corridor_name, distance_meters, duration_seconds, traffic_load_index, encoded_polyline
            FROM traffic_logs
            WHERE batch_timestamp = ?
        """, (batch_ts,))
        db_rows = {r[0]: r for r in cursor.fetchall()}
        if not db_rows:
            continue

        ordered_names = [n for n in ordered_names_base if n in db_rows] + [
            n for n in db_rows if n not in set(ordered_names_base)
        ]

        corridors_data = []
        for idx, name in enumerate(ordered_names, start=1):
            corridor_name, dist_m, dur_s, tli, encoded_poly = db_rows[name]
            color, status_label = get_tli_style(tli)

            if encoded_poly:
                points = decode_polyline(encoded_poly)
            elif name in corridor_lookup:
                c = corridor_lookup[name]
                points = [[c["orig_lat"], c["orig_lng"]], [c["dest_lat"], c["dest_lng"]]]
            else:
                continue

            coords_list = [[round(lat, 6), round(lng, 6)] for lat, lng in points]
            corridors_data.append({
                "index": idx,
                "name": corridor_name,
                "tli": tli,
                "color": color,
                "status": status_label,
                "distance_km": round(dist_m / 1000.0, 2),
                "duration_min": round(dur_s / 60.0, 1),
                "coords": coords_list,
                "start": coords_list[0],
                "end": coords_list[-1],
                "mid": coords_list[len(coords_list) // 2],
            })

        payload.append({
            "timestamp": batch_ts,
            "city_tli": city_tli,
            "corridors": corridors_data,
        })

    return payload


def render_ghaziabad_map(batch_timestamp=None, output_html=MAP_FILE):
    conn = sqlite3.connect(DB_FILE)
    snapshots_data = build_snapshot_payload(conn)
    conn.close()

    if not snapshots_data:
        print("No snapshot data found to plot.")
        return

    default_idx = 0
    if batch_timestamp:
        for i, snap in enumerate(snapshots_data):
            if snap["timestamp"] == batch_timestamp:
                default_idx = i
                break

    initial_snap = snapshots_data[default_idx]
    ghaziabad_map = folium.Map(location=GHAZIABAD_CENTER, zoom_start=12, tiles=None)
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
        attr="Esri",
        name="Esri World Street Map"
    ).add_to(ghaziabad_map)

    map_var = ghaziabad_map.get_name()
    payload_json = json.dumps(snapshots_data)

    switcher_and_legend_html = f"""
    <div id="tli-control-panel" style="
        position: fixed; top: 16px; right: 16px; z-index: 9999; width: 290px; max-width: calc(100vw - 32px);
        max-height: 78vh; overflow-y: auto; background: rgba(255, 255, 255, 0.96);
        padding: 12px 14px; border-radius: 10px; box-shadow: 0 4px 14px rgba(0,0,0,0.22);
        font-family: Arial, sans-serif; font-size: 12px; color: #111827;">
        <div style="font-weight: 700; font-size: 14px; margin-bottom: 8px;">
            Ghaziabad Traffic Load Index
        </div>
        <label for="snapshot-select" style="display:block; font-weight:600; margin-bottom:4px; color:#374151;">
            Select Date &amp; Time:
        </label>
        <select id="snapshot-select" onchange="renderSnapshot(this.value)" style="
            width: 100%; padding: 6px 8px; border-radius: 6px; border: 1px solid #CBD5E1;
            background: #F8FAFC; font-size: 12px; margin-bottom: 8px;">
        </select>
        <div id="city-tli-summary" style="
            background: #F1F5F9; padding: 7px 9px; border-radius: 6px; margin-bottom: 8px; font-size: 12px;">
        </div>
        <div style="margin-bottom: 8px; line-height: 1.5;">
            <div><span style="display:inline-block;width:14px;height:4px;background:#15803D;margin-right:6px;vertical-align:middle;"></span>Dark Green: TLI &lt; 1.0</div>
            <div><span style="display:inline-block;width:14px;height:4px;background:#4ADE80;margin-right:6px;vertical-align:middle;"></span>Light Green: 1.0 – 1.5</div>
            <div><span style="display:inline-block;width:14px;height:4px;background:#F97316;margin-right:6px;vertical-align:middle;"></span>Orange: 1.5 – 2.0</div>
            <div><span style="display:inline-block;width:14px;height:4px;background:#DC2626;margin-right:6px;vertical-align:middle;"></span>Red: TLI &gt; 2.0</div>
            <div><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#000000;margin-right:9px;vertical-align:middle;"></span>Start / End Point</div>
        </div>
        <div style="font-weight: 700; border-top: 1px solid #E2E8F0; padding-top: 6px; margin-bottom: 4px;">
            Corridors (1–{len(initial_snap["corridors"])})
        </div>
        <div id="corridor-list"></div>
    </div>

    <script>
      const SNAPSHOTS = {payload_json};
      const ACTIVE_LAYERS = [];

      function createNumberDivIcon(num, bgColor) {{
        return L.divIcon({{
          className: "",
          iconSize: [24, 24],
          iconAnchor: [12, 12],
          html: `<div style="width:24px;height:24px;line-height:24px;text-align:center;border-radius:50%;background:${{bgColor}};color:#FFFFFF;border:2px solid #111827;font-family:Arial,sans-serif;font-size:11px;font-weight:700;box-shadow:0 1px 4px rgba(0,0,0,0.35);">${{num}}</div>`
        }});
      }}

      function clearCorridorLayers() {{
        while (ACTIVE_LAYERS.length > 0) {{
          const layer = ACTIVE_LAYERS.pop();
          {map_var}.removeLayer(layer);
        }}
      }}

      function renderSnapshot(ts) {{
        const snap = SNAPSHOTS.find(s => s.timestamp === ts) || SNAPSHOTS[0];
        if (!snap) return;

        clearCorridorLayers();
        document.getElementById("city-tli-summary").innerHTML =
          `Snapshot: <b>${{snap.timestamp}}</b><br>Overall City TLI: <b>${{snap.city_tli}}</b>`;

        let listHtml = "";
        snap.corridors.forEach(c => {{
          const popupHtml = `<b>#${{c.index}}: ${{c.name}}</b><br>TLI: <b>${{c.tli}}</b> (${{c.status}})<br>Distance: ${{c.distance_km}} km<br>Duration: ${{c.duration_min}} min`;

          const line = L.polyline(c.coords, {{
            color: c.color,
            weight: 6,
            opacity: 0.88
          }}).bindTooltip(`#${{c.index}} ${{c.name}} | TLI: ${{c.tli}}`).bindPopup(popupHtml);
          line.addTo({map_var});
          ACTIVE_LAYERS.push(line);

          [c.start, c.end].forEach(pt => {{
            const dot = L.circleMarker(pt, {{
              radius: 5,
              color: "#000000",
              weight: 1,
              fill: true,
              fillColor: "#000000",
              fillOpacity: 1.0
            }});
            dot.addTo({map_var});
            ACTIVE_LAYERS.push(dot);
          }});

          const badge = L.marker(c.mid, {{
            icon: createNumberDivIcon(c.index, c.color)
          }}).bindTooltip(`Corridor #${{c.index}}: ${{c.name}} (TLI: ${{c.tli}})`).bindPopup(popupHtml);
          badge.addTo({map_var});
          ACTIVE_LAYERS.push(badge);

          listHtml += `<div style="margin-top:3px;line-height:1.35;"><span style="display:inline-block;width:14px;height:14px;line-height:14px;text-align:center;border-radius:50%;background:${{c.color}};color:#fff;font-size:10px;font-weight:700;margin-right:5px;">${{c.index}}</span>${{c.name}} <b>(${{c.tli}})</b></div>`;
        }});

        document.getElementById("corridor-list").innerHTML = listHtml;
      }}

      (function initSelector() {{
        const select = document.getElementById("snapshot-select");
        SNAPSHOTS.forEach(s => {{
          const opt = document.createElement("option");
          opt.value = s.timestamp;
          opt.textContent = `${{s.timestamp}}  (TLI: ${{s.city_tli}})`;
          select.appendChild(opt);
        }});
        const initialTs = "{initial_snap["timestamp"]}";
        select.value = initialTs;
        renderSnapshot(initialTs);
      }})();
    </script>
    """
    ghaziabad_map.get_root().html.add_child(folium.Element(switcher_and_legend_html))
    ghaziabad_map.save(output_html)
    print(f"Map saved to {output_html} with {len(snapshots_data)} snapshot(s)")


def log_traffic_snapshot():
    now = datetime.datetime.now()
    batch_timestamp = now.strftime("%Y-%m-%d %H:%M:%S")
    log_date = now.strftime("%Y-%m-%d")
    log_time = now.strftime("%H:%M:%S")
    log_hour = now.hour

    conn = sqlite3.connect(DB_FILE)
    init_db(conn)
    cursor = conn.cursor()

    weighted_sum = 0.0
    total_distance = 0
    corridors_included = 0

    for corridor in CORRIDORS:
        dist, duration, encoded_poly = fetch_route_data(
            corridor["orig_lat"], corridor["orig_lng"],
            corridor["dest_lat"], corridor["dest_lng"]
        )
        tli = calculate_traffic_load_index(dist, duration) if (dist and duration) else None

        if tli is not None:
            cursor.execute("""
                INSERT INTO traffic_logs (
                    batch_timestamp, recorded_at, log_date, log_time, log_hour,
                    corridor_name, distance_meters, duration_seconds, traffic_load_index, encoded_polyline
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                batch_timestamp, batch_timestamp, log_date, log_time, log_hour,
                corridor["name"], dist, duration, tli, encoded_poly
            ))

            weighted_sum += tli * dist
            total_distance += dist
            corridors_included += 1
            print(f"[{batch_timestamp}] {corridor['name']}: TLI = {tli} ({dist}m, {duration}s)")
        else:
            print(f"[{batch_timestamp}] Skipped: {corridor['name']}")

    if total_distance > 0 and corridors_included > 0:
        city_tli = round(weighted_sum / total_distance, 4)
        cursor.execute("""
            INSERT OR REPLACE INTO city_traffic_index (
                batch_timestamp, log_date, log_time, log_hour,
                city_traffic_load_index, total_distance_meters, corridors_included
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (batch_timestamp, log_date, log_time, log_hour, city_tli, total_distance, corridors_included))
        print(f"==> Overall City Traffic Load Index @ {batch_timestamp}: {city_tli}")
    else:
        print(f"==> No valid corridor data collected for {batch_timestamp}")

    conn.commit()
    conn.close()

    if corridors_included > 0:
        render_ghaziabad_map(batch_timestamp=batch_timestamp)


if __name__ == "__main__":
    log_traffic_snapshot()