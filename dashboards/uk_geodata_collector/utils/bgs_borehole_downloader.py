import os
import json
import io
import base64
import zipfile
import tempfile
import pandas as pd
import time
import requests
import atexit
from IPython.display import display, HTML, FileLink
from ipyleaflet import (
    Map,
    WMSLayer,
    basemaps,
    basemap_to_tiles,
    projections,
    DrawControl,
    LayerGroup,
    CircleMarker,
    Popup,
    ScaleControl,
    FullScreenControl,
    LayersControl
)
from ipywidgets import Layout, Button, Output, VBox, HTML as HTMLWidget
from pathlib import Path
import threading
from concurrent.futures import ThreadPoolExecutor
from tornado.ioloop import IOLoop

# Import geology map downloader (pure Python implementation)
from .bgs_geologymap_downloader import (
    export_geology_maps_for_bbox,
    create_geology_maps_zip,
    get_geology_maps_for_bbox,
    collect_geology_maps_to_memory,
    compute_bbox_centroid,
    SERIES_LABELS as GEOLOGY_SERIES_LABELS_NEW,
    SERIES_CODES as GEOLOGY_SERIES_NEW
)

# Global variables
selected_bbox = None
current_df = None
bbox_received = False
bbox_file_path = os.path.join(os.getcwd(), 'bbox_status.json')
map_widget = None
draw_control = None
map_output = None
borehole_layer = None
last_bounds = None
last_zoom = 0
borehole_cache = {}
update_timer = None
DEBUG = False
_ioloop = None
_view_dirty = False
_last_view_change_ts = 0.0
_idle_poll_handle = None
_fetch_inflight = False
_pending_fetch = False
_request_seq = 0
_last_requested_seq = 0
_last_applied_seq = 0
_markers_by_ref = {}
_fetch_executor = None

GEOLOGY_SERIES = ["E50k", "S50k", "Old1inch", "25k", "10k"]
GEOLOGY_SERIES_LABELS = {
    "E50k": "England & Wales 1:50k",
    "S50k": "Scotland 1:50k",
    "Old1inch": "Old Series 1 inch",
    "25k": "1:25k Classical areas",
    "10k": "National Grid 1:10k"
}


def get_downloads_path():
    """Get the user's downloads folder path, accounting for VM environment"""
    # For VM/JupyterHub environment, try multiple common paths
    possible_paths = [
        Path.home() / "Downloads",  # Standard user downloads folder
        Path("/home/jovyan/Downloads"),  # Common JupyterHub path
        Path("/home") / os.environ.get('USER', 'user') / "Downloads",  # Linux user downloads
        Path.cwd() / "downloads",  # Fallback to current directory
        Path.cwd()  # Final fallback
    ]

    for path in possible_paths:
        try:
            if path.exists() or path.parent.exists():
                path.mkdir(exist_ok=True)
                return str(path)
        except:
            continue

    # If all else fails, use current directory
    return str(Path.cwd())


def save_bbox_status(bbox):
    """Save bbox status to a file for persistence between notebook runs"""
    with open(bbox_file_path, 'w') as f:
        json.dump({
            'selected': True,
            'bbox': bbox
        }, f)


def load_bbox_status():
    """Load bbox status from file"""
    global selected_bbox, bbox_received

    if os.path.exists(bbox_file_path):
        try:
            with open(bbox_file_path, 'r') as f:
                data = json.load(f)
                selected_bbox = tuple(data['bbox'])
                bbox_received = data['selected']
                return True
        except Exception as e:
            pass  # Reduced logging

    return False


def bounds_are_similar(bounds1, bounds2, tolerance=0.005):
    """Check if bounds are similar enough to avoid refetching"""
    if not bounds1 or not bounds2:
        return False

    try:
        # Calculate rough distance between bounds
        lat_diff = abs(bounds1[0][0] - bounds2[0][0]) + abs(bounds1[1][0] - bounds2[1][0])
        lng_diff = abs(bounds1[0][1] - bounds2[0][1]) + abs(bounds1[1][1] - bounds2[1][1])

        return lat_diff < tolerance and lng_diff < tolerance
    except:
        return False


def fetch_boreholes_for_current_view(bounds_data, zoom_level):
    """Fetch borehole data for the current map view"""
    global borehole_cache, last_bounds, last_zoom

    try:
        # Don't show boreholes if zoomed out too far
        if zoom_level < 8:
            last_bounds = bounds_data
            last_zoom = zoom_level
            return []

        # bounds_data should be in format [[south, west], [north, east]]
        if not bounds_data or len(bounds_data) != 2 or len(bounds_data[0]) != 2:
            return []

        south, west = bounds_data[0]
        north, east = bounds_data[1]

        # Validate bounds
        if not (-90 <= south <= 90 and -90 <= north <= 90 and -180 <= west <= 180 and -180 <= east <= 180):
            return []

        # Create cache key with quantized bounds for better reuse at each zoom
        if zoom_level >= 15:
            step = 0.005
        elif zoom_level >= 12:
            step = 0.01
        elif zoom_level >= 10:
            step = 0.02
        else:
            step = 0.05

        def quantize(value, step_size):
            return round(value / step_size) * step_size

        cache_key = (
            f"{quantize(south, step):.3f},{quantize(west, step):.3f},"
            f"{quantize(north, step):.3f},{quantize(east, step):.3f}_{zoom_level}"
        )

        # Check cache first
        if cache_key in borehole_cache:
            last_bounds = bounds_data
            last_zoom = zoom_level
            return borehole_cache[cache_key]

        # Add small buffer
        lat_buffer = (north - south) * 0.05
        lng_buffer = (east - west) * 0.05

        bbox = [
            west - lng_buffer,  # min_lng
            south - lat_buffer,  # min_lat
            east + lng_buffer,   # max_lng
            north + lat_buffer   # max_lat
        ]

        # Adjust limit based on zoom level
        limit = 500
        if zoom_level >= 15:
            limit = 1500
        elif zoom_level >= 12:
            limit = 1000

        base_url = "https://ogcapi.bgs.ac.uk"
        endpoint = "/collections/onshoreboreholeindex/items"

        params = {
            'bbox': f'{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}',
            'limit': str(limit),
            'f': 'json',
            'properties': 'reference,name,scan_url'
        }

        headers = {
            'Accept-Encoding': 'gzip',
            'Content-Type': 'application/x-www-form-urlencoded'
        }

        url = f"{base_url}{endpoint}"
        response = requests.get(url, params=params, headers=headers, timeout=10)
        response.raise_for_status()

        content = response.json()
        features = content.get('features', [])

        # Convert to simple list of borehole data
        boreholes = []
        for feature in features:
            props = feature.get('properties', {})
            geom = feature.get('geometry', {})
            coords = geom.get('coordinates', [])

            if len(coords) >= 2:
                # BGS API returns [longitude, latitude] in WGS84
                lng, lat = coords[0], coords[1]

                # Validate coordinates
                if not (-90 <= lat <= 90 and -180 <= lng <= 180):
                    continue

                # Quick viewport check (with tolerance)
                if (south - 0.01) <= lat <= (north + 0.01) and (west - 0.01) <= lng <= (east + 0.01):
                    pdf_available = 'Available' if (
                        props.get('scan_url') and
                        props.get('scan_url') != 'Not Available' and
                        'http://shop.bgs.ac.uk/GeoRecords' not in str(props.get('scan_url', ''))
                    ) else 'Not Available'

                    borehole = {
                        'reference': props.get('reference', 'Unknown'),
                        'name': props.get('name', 'Unknown'),
                        'lat': lat,
                        'lng': lng,
                        'pdf_available': pdf_available
                    }
                    boreholes.append(borehole)

        # Cache the result (limit cache size)
        borehole_cache[cache_key] = boreholes
        if len(borehole_cache) > 10:
            # Remove oldest entries
            old_keys = list(borehole_cache.keys())[:5]
            for key in old_keys:
                del borehole_cache[key]

        # Update tracking variables
        last_bounds = bounds_data
        last_zoom = zoom_level

        return boreholes

    except Exception as e:
        return []


def _debug(message):
    if not DEBUG:
        return
    try:
        if map_output is not None:
            with map_output:
                print(message)
        else:
            print(message)
    except Exception:
        print(message)


def _clear_boreholes():
    global _markers_by_ref

    if map_widget is None or borehole_layer is None:
        return

    with map_widget.hold_sync(), borehole_layer.hold_sync():
        borehole_layer.clear_layers()
        _markers_by_ref.clear()


def _mark_view_dirty(change=None):
    global _view_dirty, _last_view_change_ts
    _view_dirty = True
    _last_view_change_ts = time.monotonic()


def _idle_poll_tick():
    global _idle_poll_handle

    if _ioloop is None:
        return

    now = time.monotonic()
    if _view_dirty and (now - _last_view_change_ts) > 0.30:
        _maybe_schedule_fetch("idle")

    _idle_poll_handle = _ioloop.call_later(0.25, _idle_poll_tick)


def _maybe_schedule_fetch(reason: str, force: bool = False):
    global _view_dirty, _fetch_inflight, _pending_fetch

    if map_widget is None or borehole_layer is None:
        return

    if not force and not _view_dirty:
        return

    zoom = map_widget.zoom
    if zoom < 8:
        _view_dirty = False
        _pending_fetch = False
        _clear_boreholes()
        return

    if _fetch_inflight:
        _pending_fetch = True
        return

    _view_dirty = False
    _start_fetch_for_current_view(reason)


def _start_fetch_for_current_view(reason: str):
    global _ioloop, _fetch_executor, _fetch_inflight, _pending_fetch
    global _request_seq, _last_requested_seq

    if map_widget is None or borehole_layer is None:
        return

    if _ioloop is None:
        _ioloop = IOLoop.current()

    if _fetch_executor is None:
        _fetch_executor = ThreadPoolExecutor(max_workers=1)

    bounds = map_widget.bounds
    zoom = map_widget.zoom

    if zoom < 8:
        _clear_boreholes()
        return

    _request_seq += 1
    seq = _request_seq
    _last_requested_seq = seq
    _fetch_inflight = True
    _pending_fetch = False

    _debug(f"[boreholes] fetch start seq={seq} zoom={zoom} reason={reason}")

    def worker():
        boreholes = fetch_boreholes_for_current_view(bounds, zoom)
        if _ioloop is None:
            return
        _ioloop.add_callback(lambda: _apply_fetch_result(seq, boreholes, zoom, bounds))

    _fetch_executor.submit(worker)


def _apply_fetch_result(seq: int, boreholes, zoom_level: int, bounds):
    global _fetch_inflight, _pending_fetch, _last_applied_seq, _last_requested_seq
    global _markers_by_ref, borehole_layer, map_widget

    if seq < _last_applied_seq or seq != _last_requested_seq:
        _fetch_inflight = False
        if _pending_fetch:
            _pending_fetch = False
            _maybe_schedule_fetch("pending", force=True)
        return

    if map_widget is None or borehole_layer is None:
        _fetch_inflight = False
        if _pending_fetch:
            _pending_fetch = False
            _maybe_schedule_fetch("pending", force=True)
        return

    if boreholes is None:
        boreholes = []

    current_zoom = map_widget.zoom
    if current_zoom < 8 or not boreholes:
        _clear_boreholes()
        _last_applied_seq = seq
        _fetch_inflight = False
        _debug(f"[boreholes] apply seq={seq} zoom={current_zoom} count=0 pending={_pending_fetch}")
        if _pending_fetch:
            _pending_fetch = False
            _maybe_schedule_fetch("pending", force=True)
        return

    if len(boreholes) > 1500:
        boreholes = boreholes[:1500]

    new_refs = set()
    for borehole in boreholes:
        ref = str(borehole.get("reference", "Unknown"))
        new_refs.add(ref)

    with map_widget.hold_sync(), borehole_layer.hold_sync():
        # Remove markers no longer needed
        for ref in list(_markers_by_ref.keys()):
            if ref not in new_refs:
                try:
                    borehole_layer.remove_layer(_markers_by_ref[ref])
                except Exception:
                    pass
                _markers_by_ref.pop(ref, None)

        # Add or update markers for each borehole
        for borehole in boreholes:
            ref = str(borehole.get("reference", "Unknown"))
            lat, lng = borehole.get("lat"), borehole.get("lng")
            if lat is None or lng is None:
                continue

            pdf_available = borehole.get("pdf_available", "Not Available")
            fill_color = "#1f78b4" if pdf_available == "Available" else "#cccccc"

            marker = _markers_by_ref.get(ref)
            if marker is None:
                marker = CircleMarker(
                    location=(lat, lng),
                    radius=3,
                    color="#000",
                    weight=1,
                    fill_color=fill_color,
                    fill_opacity=0.8,
                    opacity=1
                )
                _markers_by_ref[ref] = marker
                borehole_layer.add_layer(marker)
            else:
                marker.location = (lat, lng)
                marker.fill_color = fill_color

            if current_zoom >= 12:
                popup_content = f"""
                <div style="width: 200px;">
                    <strong>Reference:</strong> {ref}<br>
                    <strong>Name:</strong> {borehole.get('name', 'Unknown')}<br>
                    <strong>PDF:</strong> {pdf_available}
                </div>
                """
                if getattr(marker, "popup", None) is None:
                    marker.popup = Popup(
                        location=(lat, lng),
                        child=HTMLWidget(popup_content),
                        close_button=True,
                        auto_close=True,
                        close_on_escape_key=True
                    )
                else:
                    try:
                        marker.popup.child.value = popup_content
                        marker.popup.location = (lat, lng)
                    except Exception:
                        pass
            else:
                if getattr(marker, "popup", None) is not None:
                    marker.popup = None

    _last_applied_seq = seq
    _fetch_inflight = False
    _debug(f"[boreholes] apply seq={seq} zoom={current_zoom} count={len(boreholes)} pending={_pending_fetch}")
    if _pending_fetch:
        _pending_fetch = False
        _maybe_schedule_fetch("pending", force=True)


def update_boreholes_on_map():
    """Update boreholes displayed on the map based on current view"""
    global map_widget, borehole_layer

    if map_widget is None or borehole_layer is None:
        return

    _mark_view_dirty()
    _maybe_schedule_fetch("manual", force=True)


def debounced_update():
    """Debounced update function (idle-based scheduling)"""
    _mark_view_dirty()


def create_map_widget():
    """Create an interactive map widget for the notebook"""
    global map_widget, draw_control, map_output, borehole_layer
    global _ioloop, _markers_by_ref, _idle_poll_handle, _view_dirty, _last_view_change_ts
    global _fetch_inflight, _pending_fetch, _request_seq, _last_requested_seq, _last_applied_seq

    # Output widget to display the map
    map_output = Output(layout=Layout(width='100%', height='500px', overflow='hidden'))

    with map_output:
        # Base map
        map_widget = Map(
            center=(54.5, -3.5),
            zoom=6,
            scroll_wheel_zoom=True,
            crs=projections.EPSG4326,
            basemap=basemap_to_tiles(basemaps.NASAGIBS.ModisTerraTrueColorCR),
            layout=Layout(width='100%', height='500px')
        )

        # Stop any previous idle polling from earlier vector-based sessions
        if _idle_poll_handle is not None and _ioloop is not None:
            try:
                _ioloop.remove_timeout(_idle_poll_handle)
            except Exception:
                pass
            _idle_poll_handle = None

        _ioloop = None
        _markers_by_ref = {}
        _view_dirty = False
        _last_view_change_ts = 0.0
        _fetch_inflight = False
        _pending_fetch = False
        _request_seq = 0
        _last_requested_seq = 0
        _last_applied_seq = 0

        # Initialize the draw control for rectangles
        draw_control = DrawControl(
            rectangle={"shapeOptions": {"color": "#3388ff", "weight": 2, "fillOpacity": 0.1}},
            polygon={},
            circlemarker={},
            circle={},
            marker={},
            polyline={},
            edit=True
        )

        # Base map via WMS to avoid cloudy satellite imagery in EPSG:4326
        osm_wms_url = "https://ows.terrestris.de/osm/service?"
        base_layer = WMSLayer(
            url=osm_wms_url,
            layers="OSM-WMS",
            format="image/png",
            transparent=False,
            attribution="© OpenStreetMap contributors",
            name="OpenStreetMap (WMS)"
        )
        map_widget.add_layer(base_layer)

        # --- Use BGS WMS Layer for smooth rendering ---
        # Use the dedicated GeoIndex onshore boreholes service to mirror the portal view
        bgs_wms_url = (
            "https://map.bgs.ac.uk/arcgis/services/GeoIndex_Onshore/boreholes/MapServer/WmsServer"
        )

        borehole_layer = WMSLayer(
            url=bgs_wms_url,
            layers="Borehole.records",
            format="image/png",
            transparent=True,
            attribution="British Geological Survey",
            name="BGS Boreholes (Zoom in to view)"
        )

        map_widget.add_layer(borehole_layer)
        # ------------------------------------------------

        map_widget.add_control(draw_control)
        map_widget.add_control(ScaleControl(position='bottomleft'))
        map_widget.add_control(FullScreenControl())
        map_widget.add_control(LayersControl(position='topright'))

        display(map_widget)

    return map_output


def on_draw(event, draw_control, info_output):
    """Handle drawing events on the map"""
    global selected_bbox, bbox_received, current_df

    last_draw = draw_control.last_draw

    if last_draw['geometry']['type'] == 'Polygon':
        # Extract the rectangle coordinates
        coords = last_draw['geometry']['coordinates'][0]

        # Calculate the bounding box from polygon corners
        lngs = [coord[0] for coord in coords]
        lats = [coord[1] for coord in coords]

        min_lng = min(lngs)
        min_lat = min(lats)
        max_lng = max(lngs)
        max_lat = max(lats)

        # Set the global bbox variables
        selected_bbox = (min_lng, min_lat, max_lng, max_lat)
        bbox_received = True

        # Clear any existing data when new bbox is selected
        current_df = None

        # Save bbox status to file for persistence
        save_bbox_status(selected_bbox)

        # Update the info output
        info_output.clear_output()
        with info_output:
            display(HTMLWidget(f"""
            <div style="background-color: #f0f0f0; padding: 10px; border-radius: 5px;">
                <strong>Selected Area:</strong><br>
                Min Longitude: {min_lng:.6f}<br>
                Min Latitude: {min_lat:.6f}<br>
                Max Longitude: {max_lng:.6f}<br>
                Max Latitude: {max_lat:.6f}
            </div>
            """))


def launch_map():
    """Create and display a map widget in the notebook

    Returns:
        tuple: (success, message, widgets)
    """
    global map_widget, draw_control, selected_bbox, bbox_received, current_df

    # Reset all state
    selected_bbox = None
    bbox_received = False
    current_df = None

    # Remove any existing bbox file
    if os.path.exists(bbox_file_path):
        os.remove(bbox_file_path)

    try:
        # Create the map widget
        map_output = create_map_widget()

        # Output for displaying selection information
        info_output = Output(layout=Layout(width='100%'))

        # Create the confirm button
        confirm_button = Button(
            description='Confirm Selection',
            button_style='success',
            disabled=False,
            layout=Layout(width='150px')
        )

        # Define what happens when a shape is drawn
        def handle_draw(self, action, geo_json):
            on_draw(None, draw_control, info_output)
            confirm_button.disabled = False

        # Connect the draw event
        draw_control.on_draw(handle_draw)

        # Define what happens when the confirm button is clicked
        def on_confirm_clicked(b):
            if selected_bbox is None:
                with info_output:
                    info_output.clear_output()
                    display(HTMLWidget("<div style='color: red;'>Please draw a rectangle on the map first!</div>"))
                return

            with info_output:
                info_output.clear_output()
                display(HTMLWidget(f"""
                <div style="background-color: #e6f0e6; padding: 10px; border-radius: 5px;">
                    <strong>Selection Confirmed!</strong><br>
                    Bounding Box: {selected_bbox[0]:.4f}, {selected_bbox[1]:.4f}, {selected_bbox[2]:.4f}, {selected_bbox[3]:.4f}<br>
                    <em>You can now click 'View Data' to download borehole information.</em>
                </div>
                """))

            # Set the flag to indicate bbox has been received
            global bbox_received
            bbox_received = True

            # Save bbox status to file for persistence
            save_bbox_status(selected_bbox)

            # Trigger a notification that bbox is now available
            # This will be picked up by the notebook to enable buttons
            print(f"BBOX_CONFIRMED: {selected_bbox}")

        # Connect the confirm button click event
        confirm_button.on_click(on_confirm_clicked)

        # Put all components together
        map_container = VBox([
            HTMLWidget("<h3>Navigate the map to see borehole locations, then draw a rectangle to select your area</h3>"),
            HTMLWidget("<p><strong>Layer:</strong> Boreholes are rendered via the BGS WMS service for smooth performance.</p>"),
            HTMLWidget("<p><em>Use the rectangle tool to select your area. Use the edit tool to modify selection.</em></p>"),
            map_output,
            info_output,
            confirm_button
        ])

        return True, "Map created. Navigate to see boreholes, then select an area by drawing a rectangle.", map_container

    except Exception as e:
        return False, f"Error creating map: {e}", None


def is_bbox_selected():
    """Check if a bounding box has been selected"""
    global bbox_received, selected_bbox

    # First check our in-memory flag
    if bbox_received and selected_bbox is not None:
        return True

    # If not set in memory, check if we have a saved status
    if load_bbox_status():
        return True

    return False


def reset_bbox_status():
    """Reset the bbox received flag"""
    global bbox_received, selected_bbox, current_df
    bbox_received = False
    selected_bbox = None
    current_df = None

    if os.path.exists(bbox_file_path):
        os.remove(bbox_file_path)


def get_selected_bbox():
    """Get the currently selected bounding box"""
    global selected_bbox, bbox_received

    # If we don't have a bbox in memory, try to load from file
    if not bbox_received or selected_bbox is None:
        load_bbox_status()

    return selected_bbox


def get_bbox_confirmation_status():
    """Get the current bbox confirmation status for UI updates"""
    global bbox_received, selected_bbox
    return bbox_received and selected_bbox is not None


def enable_ui_buttons():
    """Function to be called from notebook to enable buttons after bbox confirmation"""
    return get_bbox_confirmation_status()


def direct_requests_call(bbox=None, limit=100, status_callback=None):
    """
    Downloads all borehole data within a bounding box using pagination,
    processes the JSON, and returns DataFrame.

    Args:
        bbox: Tuple of (minLon, minLat, maxLon, maxLat) or None to use the selected_bbox
        limit: Maximum number of records per request
        status_callback: Optional callback function for status updates

    Returns:
        tuple: (DataFrame, error_message or None)
    """
    global current_df

    # If bbox is not specified, use the selected bbox
    if bbox is None:
        bbox = get_selected_bbox()

    if bbox is None:
        return None, "No bounding box selected. Please launch the map and select an area first."

    base_url = "https://ogcapi.bgs.ac.uk"
    endpoint = "/collections/onshoreboreholeindex/items"
    all_data = []  # Store all data across pages
    offset = 0

    headers = {
        'Accept-Encoding': 'gzip',
        'Content-Type': 'application/x-www-form-urlencoded'
    }

    try:
        if status_callback:
            status_callback("Downloading borehole data...")

        while True:
            params = {
                'bbox': f'{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}',
                'limit': str(limit),
                'f': 'json',
                'properties': 'reference,name,grid_ref,easting,northing,length,scan_url,ags_log_url',
                'offset': str(offset)
            }

            url = f"{base_url}{endpoint}"
            response = requests.get(url, params=params, headers=headers)
            response.raise_for_status()

            if status_callback:
                status_callback(f"Downloading data... (Offset: {offset})")

            content = response.json()

            features = content.get('features', [])
            if not features:
                break  # Exit the loop if there are no more features

            all_data.extend([feature['properties'] for feature in features])

            offset += limit  # Increment the offset for the next request
            # Be nice to the server
            time.sleep(0.5)

        if all_data:
            df = pd.DataFrame(all_data)

            # Add PDF availability column to make it clear which boreholes have PDFs
            df['pdf_available'] = df['scan_url'].apply(lambda x:
                "Available" if pd.notna(x) and x != "Not Available" and
                                "http://shop.bgs.ac.uk/GeoRecords" not in str(x) else "Not Available")

            # Count available PDFs
            available_pdfs = df[df['pdf_available'] == "Available"].shape[0]

            if status_callback:
                status_callback(f"Download complete. {len(df)} records retrieved ({available_pdfs} with PDFs)")

            # Store the current dataframe for later use
            current_df = df

            # Return the dataframe for further use
            return df, None
        else:
            if status_callback:
                status_callback("No borehole records found in the selected area.")
            return None, "No borehole records found in the selected area."

    except requests.exceptions.RequestException as e:
        error_msg = f"Download error: {e}"
        if status_callback:
            status_callback(error_msg)
        return None, error_msg


def download_pdf(url, output_path=None):
    """Downloads a PDF from the given URL.

    Args:
        url: The URL of the PDF to download
        output_path: Optional path to save the PDF

    Returns:
        tuple: (success, message, data) where data contains the binary PDF if successful
    """
    try:
        if url is None or pd.isna(url) or "Not Available" in str(url) or "http://shop.bgs.ac.uk/GeoRecords" in str(url):
            return False, "This borehole scan is not available for download.", None

        response = requests.get(url, stream=True)
        response.raise_for_status()  # Raise HTTPError for bad responses (4xx or 5xx)

        content = response.content

        # If output path is provided, save there
        if output_path:
            with open(output_path, 'wb') as f:
                f.write(content)
            return True, f"PDF saved to {output_path}", content

        # Otherwise just return the content
        return True, "PDF retrieved successfully", content

    except requests.exceptions.RequestException as e:
        return False, f"Failed to download PDF: {e}", None
    except Exception as e:
        return False, f"An error occurred: {e}", None


def _html_download_button(bytes_data: bytes, filename: str, mime: str, button_text: str) -> HTMLWidget:
    """Return an HTML widget with a download button driven by a base64 data URL."""
    b64 = base64.b64encode(bytes_data).decode()
    html = f"""
    <a download="{filename}" href="data:{mime};base64,{b64}">
      <button class="p-Widget jupyter-widgets jupyter-button widget-button mod-warning">{button_text}</button>
    </a>
    """
    return HTMLWidget(html)


def dataframe_download_button(df: pd.DataFrame, filename: str = "borehole_data.csv", button_text: str = "Download CSV") -> HTMLWidget:
    """Create an HTML download button for a DataFrame as CSV in memory."""
    buf = io.BytesIO()
    df.to_csv(buf, index=False)
    buf.seek(0)
    return _html_download_button(buf.read(), filename, "text/csv", button_text)


def build_zip_in_memory(named_blobs: list[tuple[str, bytes]]) -> bytes:
    """Create an in-memory ZIP archive from (filename, bytes) pairs."""
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in named_blobs:
            safe = str(name).replace("/", "_").replace("\\", "_").replace(":", "_")
            zf.writestr(safe, data)
    mem.seek(0)
    return mem.read()


def maybe_dataurl_or_filelink(zip_bytes: bytes, filename: str, size_threshold_mb: int = 50):
    """Return (widget, used_data_url) - data URL for small files else FileLink."""
    mb = len(zip_bytes) / (1024 * 1024)
    if mb <= size_threshold_mb:
        return _html_download_button(zip_bytes, filename, "application/zip", f"Download {filename}"), True

    tmp_dir = Path(tempfile.gettempdir())
    tmp_path = tmp_dir / filename
    with open(tmp_path, "wb") as fh:
        fh.write(zip_bytes)

    link_html = FileLink(tmp_path).repr_html_()
    widget = HTMLWidget(
        f'<div>ZIP is large (~{mb:.1f} MB). Saved to {tmp_path}. Use link: {link_html}</div>'
    )
    widget.temp_path = str(tmp_path)
    return widget, False


def file_download_widget(file_path: str, button_text: str, mime: str = "application/pdf", size_threshold_mb: int = 50):
    """Return (widget, used_data_url) for a single file download."""
    path = Path(file_path)
    if not path.exists():
        widget = HTMLWidget(f"<div>File not found: {path}</div>")
        return widget, False

    size_mb = path.stat().st_size / (1024 * 1024)
    if size_mb <= size_threshold_mb:
        return _html_download_button(path.read_bytes(), path.name, mime, button_text), True

    link_html = FileLink(path).repr_html_()
    widget = HTMLWidget(
        f'<div>File is large (~{size_mb:.1f} MB). Use link: {link_html}</div>'
    )
    widget.temp_path = str(path)
    return widget, False


def zip_download_widget_from_files(file_paths, zip_name: str, size_threshold_mb: int = 50):
    """Return (widget, used_data_url) for a ZIP of file paths."""
    total_size = 0
    existing_paths = []
    for path in file_paths:
        if os.path.exists(path):
            existing_paths.append(path)
            total_size += os.path.getsize(path)

    if not existing_paths:
        widget = HTMLWidget("<div>No files available to zip.</div>")
        return widget, False

    total_mb = total_size / (1024 * 1024)
    if total_mb <= size_threshold_mb:
        named_blobs = [(Path(p).name, Path(p).read_bytes()) for p in existing_paths]
        zip_bytes = build_zip_in_memory(named_blobs)
        return maybe_dataurl_or_filelink(zip_bytes, zip_name, size_threshold_mb=size_threshold_mb)

    tmp_dir = Path(tempfile.gettempdir())
    tmp_path = tmp_dir / zip_name
    with zipfile.ZipFile(tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in existing_paths:
            safe = Path(path).name.replace("/", "_").replace("\\", "_").replace(":", "_")
            zf.write(path, arcname=safe)

    link_html = FileLink(tmp_path).repr_html_()
    widget = HTMLWidget(
        f'<div>ZIP is large (~{total_mb:.1f} MB). Saved to {tmp_path}. Use link: {link_html}</div>'
    )
    widget.temp_path = str(tmp_path)
    return widget, False


def export_geology_maps(
    bbox=None,
    status_callback=None,
    series=None,
    include_all_editions=False,
    max_width=4000,
    max_maps=None,
    delay_ms=750,
    out_dir=None
):
    """
    Export geology map PDFs for the centroid of a bbox.

    This uses the pure Python implementation to query the BGS Maps Portal API,
    download high-resolution map images, and convert them to PDF.

    Args:
        bbox: Tuple of (min_lng, min_lat, max_lng, max_lat) or None to use selected bbox
        status_callback: Optional callback for progress updates
        series: List of series codes to search (default: all)
        include_all_editions: Include all editions, not just latest
        max_width: Maximum image width in pixels (default: 4000)
        max_maps: Maximum number of maps to download
        delay_ms: Delay between downloads in milliseconds
        out_dir: Output directory

    Returns:
        Tuple of (DataFrame, pdf_paths, error_message)
    """
    if bbox is None:
        bbox = get_selected_bbox()
    if bbox is None:
        return None, [], "No bounding box selected. Please draw a rectangle and confirm."

    # Use default series if not specified
    if series is None:
        series = GEOLOGY_SERIES_NEW

    # Set output directory
    if out_dir is None:
        out_dir = Path.cwd() / "exports" / "bgs_geology"
    out_dir = Path(out_dir)

    # Use the Python implementation
    summary, pdf_paths, error = export_geology_maps_for_bbox(
        bbox=bbox,
        series_codes=series,
        latest_only=not include_all_editions,
        max_width=max_width,
        max_maps=max_maps,
        output_dir=out_dir,
        delay_ms=delay_ms,
        status_callback=status_callback
    )

    if error:
        return None, [], error

    if not summary:
        return pd.DataFrame(), [], "No geology maps matched this location."

    # Convert summary to DataFrame
    df = pd.DataFrame(summary)

    # Add series labels if needed
    if not df.empty and "seriesCode" in df.columns:
        if "seriesTitle" not in df.columns:
            df["seriesTitle"] = df["seriesCode"].map(GEOLOGY_SERIES_LABELS).fillna("")
        else:
            df["seriesTitle"] = df["seriesTitle"].fillna("")
            df["seriesTitle"] = df["seriesTitle"].mask(
                df["seriesTitle"] == "",
                df["seriesCode"].map(GEOLOGY_SERIES_LABELS).fillna("")
            )

    return df, pdf_paths, None


def create_geology_zip(pdf_paths, zip_name=None):
    """
    Create a ZIP archive of geology map PDFs.

    Args:
        pdf_paths: List of PDF file paths
        zip_name: Optional name for the ZIP file

    Returns:
        Tuple of (zip_bytes, zip_filename)
    """
    return create_geology_maps_zip(pdf_paths, zip_name)


def collect_geology_pdfs_to_memory(
    bbox=None,
    series=None,
    include_all_editions=False,
    max_width=4000,
    max_maps=None,
    delay_ms=750,
    status_callback=None,
    debug=False
):
    """
    Collect geology map PDFs into memory for browser download.

    This follows the same pattern as borehole PDF collection - PDFs are
    fetched into memory as (filename, bytes) tuples.

    Args:
        bbox: Tuple of (min_lng, min_lat, max_lng, max_lat) or None to use selected bbox
        series: List of series codes to search
        include_all_editions: Include all editions, not just latest
        max_width: Maximum image width in pixels
        max_maps: Maximum number of maps to download
        delay_ms: Delay between downloads in milliseconds
        status_callback: Optional callback for progress updates
        debug: If True, print detailed debug information about coordinate conversion and map matching

    Returns:
        Tuple of (named_blobs, summary_df, failed_count, error_message)
        - named_blobs: List of (filename, pdf_bytes) tuples
        - summary_df: DataFrame with map info
        - failed_count: Number of failed downloads
        - error_message: Error string or None
    """
    if bbox is None:
        bbox = get_selected_bbox()
    if bbox is None:
        return [], None, 0, "No bounding box selected. Please draw a rectangle and confirm."

    if series is None:
        series = GEOLOGY_SERIES_NEW

    named_blobs, summary, failed, error = collect_geology_maps_to_memory(
        bbox=bbox,
        series_codes=series,
        latest_only=not include_all_editions,
        max_width=max_width,
        max_maps=max_maps,
        delay_ms=delay_ms,
        status_callback=status_callback,
        debug=debug
    )

    if error:
        return [], None, 0, error

    # Convert summary to DataFrame
    summary_df = pd.DataFrame(summary) if summary else pd.DataFrame()

    # Add series labels if needed
    if not summary_df.empty and "seriesCode" in summary_df.columns:
        if "seriesTitle" not in summary_df.columns:
            summary_df["seriesTitle"] = summary_df["seriesCode"].map(GEOLOGY_SERIES_LABELS).fillna("")

    return named_blobs, summary_df, failed, None


def preview_geology_maps(bbox=None, series=None, status_callback=None):
    """
    Preview available geology maps for a bounding box (without downloading).

    Args:
        bbox: Tuple of (min_lng, min_lat, max_lng, max_lat) or None to use selected bbox
        series: List of series codes to search
        status_callback: Optional callback for progress updates

    Returns:
        Tuple of (map_list, error_message)
    """
    if bbox is None:
        bbox = get_selected_bbox()
    if bbox is None:
        return None, "No bounding box selected. Please draw a rectangle and confirm."

    if series is None:
        series = GEOLOGY_SERIES_NEW

    return get_geology_maps_for_bbox(bbox, series, status_callback)


def collect_available_pdfs_to_memory(status_callback=None, limit=None):
    """Fetch available PDFs into memory, returning ([(filename, bytes)], failed_count)."""
    df = get_current_data()
    if df is None or len(df) == 0:
        return [], 0

    pdf_df = df[df['pdf_available'] == "Available"]
    if limit is not None:
        pdf_df = pdf_df.head(limit)

    named_blobs = []
    failed = 0
    total = len(pdf_df)

    for _, row in pdf_df.iterrows():
        ref = str(row.get('reference', 'borehole'))
        url = row.get('scan_url')
        if status_callback:
            status_callback(f"Fetching {ref} ({len(named_blobs) + 1}/{total})")

        ok, _, data = download_pdf(url)
        if ok and data:
            filename = f"{ref}.pdf"
            named_blobs.append((filename, data))
        else:
            failed += 1

        time.sleep(0.1)

    return named_blobs, failed


def save_dataframe_to_csv(df, filepath):
    """Save a DataFrame to CSV file

    Args:
        df: DataFrame to save
        filepath: Path to save the CSV file

    Returns:
        tuple: (success, message)
    """
    try:
        df.to_csv(filepath, index=False)
        return True, f"Data saved to {filepath}"
    except Exception as e:
        return False, f"Error saving CSV: {e}"


def get_current_data():
    """Return the current dataframe"""
    global current_df
    return current_df


def bulk_download_pdfs(status_callback=None):
    """
    Download all available PDFs to the user's downloads folder

    Args:
        status_callback: Callback for status updates

    Returns:
        tuple: (success_count, failed_count, message, download_path)
    """
    global current_df

    if current_df is None or len(current_df) == 0:
        return 0, 0, "No borehole data available", ""

    # Filter to PDFs that are available
    pdf_df = current_df[current_df['pdf_available'] == "Available"]

    if len(pdf_df) == 0:
        return 0, 0, "No PDFs available for download", ""

    # Get downloads folder path
    downloads_path = get_downloads_path()

    # Create a timestamped subfolder for this download batch
    from datetime import datetime
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    download_folder = os.path.join(downloads_path, f"borehole_pdfs_{timestamp}")

    try:
        os.makedirs(download_folder, exist_ok=True)
    except Exception as e:
        return 0, 0, f"Could not create download folder: {e}", ""

    # Download each PDF
    successful = 0
    failed = 0

    for idx, row in pdf_df.iterrows():
        if status_callback:
            status_callback(f"Downloading {row['reference']} ({idx + 1}/{len(pdf_df)})")

        # Create safe filename
        filename = str(row['reference']).replace("/", "_").replace("\\", "_").replace(":", "_") + ".pdf"
        output_path = os.path.join(download_folder, filename)

        # Download the PDF
        success, _, _ = download_pdf(row['scan_url'], output_path)

        if success:
            successful += 1
        else:
            failed += 1

    return successful, failed, f"Downloaded {successful} PDFs. {failed} failed.", download_folder


def cleanup():
    """Clean up resources when closing"""
    global update_timer
    if update_timer:
        update_timer.cancel()


# Register cleanup to run when Python exits
atexit.register(cleanup)
