"""
BGS Geology Map Downloader

Downloads geology map PDFs from the British Geological Survey Maps Portal
based on coordinate input (using bbox centroid).

This is a pure Python implementation that queries the BGS Maps Portal API,
downloads high-resolution map images, and converts them to PDF.
"""

import os
import io
import json
import time
import zipfile
import tempfile
import requests
from pathlib import Path
from typing import Optional, Callable, Tuple, List, Dict, Any
from dataclasses import dataclass, field
from datetime import datetime

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import pyproj
except ImportError:
    pyproj = None


# BGS API endpoints
API_ROOT = "https://webapps.bgs.ac.uk/data/MapsPortal/api"
IIP_SERVER = "https://largeimages.bgs.ac.uk/cgi-bin/iipsrv.fcgi"
IIP_VIEWER = "https://largeimages.bgs.ac.uk/iip/mapsportal.html?id="
USER_AGENT = "bgs-map-exporter-python/1.0"

# Map series definitions
GEOLOGY_SERIES = {
    "E50k": {"collection": "PMAP", "label": "England & Wales 1:50k"},
    "S50k": {"collection": "PMAP", "label": "Scotland 1:50k"},
    "Old1inch": {"collection": "PMAP", "label": "Old Series 1 inch"},
    "25k": {"collection": "PMAP", "label": "1:25k Classical areas"},
    "10k": {"collection": "NGMAP", "label": "National Grid 1:10k"}
}

SERIES_CODES = list(GEOLOGY_SERIES.keys())
SERIES_LABELS = {k: v["label"] for k, v in GEOLOGY_SERIES.items()}

# British National Grid projection - exact string from BGS reference script
# Using this specific string ensures coordinate conversion matches the Node.js implementation
OSGB36_PROJ4 = "+proj=tmerc +lat_0=49 +lon_0=-2 +k=0.9996012717 +x_0=400000 +y_0=-100000 +ellps=airy +towgs84=446.448,-125.157,542.060,0.1502,0.2470,0.8421,-20.4894 +units=m +no_defs"


@dataclass
class GeologyMap:
    """Represents a geology map from BGS"""
    series_code: str = ""
    series_title: str = ""
    sheet: str = ""
    title: str = ""
    edition: str = ""
    year: str = ""
    scale: str = ""
    map_id: str = ""
    file_id: str = ""
    viewer_url: str = ""
    pdf_path: str = ""
    note: str = ""
    extent: List = field(default_factory=list)
    files: List = field(default_factory=list)


def check_dependencies() -> Tuple[bool, str]:
    """Check if required dependencies are available"""
    missing = []

    if pyproj is None:
        missing.append("pyproj")
    if Image is None:
        missing.append("Pillow")

    if missing:
        return False, f"Missing dependencies: {', '.join(missing)}. Install with: pip install {' '.join(missing)}"

    return True, "All dependencies available"


def wgs84_to_bng(lat: float, lon: float) -> Tuple[float, float]:
    """
    Convert WGS84 lat/lon to British National Grid (EPSG:27700) easting/northing

    Uses the exact same proj4 string as the BGS reference script for consistency.

    Args:
        lat: Latitude in WGS84
        lon: Longitude in WGS84

    Returns:
        Tuple of (easting, northing) in BNG
    """
    if pyproj is None:
        raise ImportError("pyproj is required for coordinate conversion. Install with: pip install pyproj")

    # Use exact proj4 string from BGS reference script for consistent results
    # This ensures our BNG coordinates match what the Node.js implementation produces
    transformer = pyproj.Transformer.from_crs(
        "EPSG:4326",  # WGS84
        pyproj.CRS.from_proj4(OSGB36_PROJ4),  # BNG with exact parameters
        always_xy=True
    )

    # Transform coordinates (pyproj uses lon, lat order)
    easting, northing = transformer.transform(lon, lat)
    return easting, northing


def compute_bbox_centroid(bbox: Tuple[float, float, float, float]) -> Tuple[float, float]:
    """
    Compute centroid of bounding box

    Args:
        bbox: Tuple of (min_lon, min_lat, max_lon, max_lat)

    Returns:
        Tuple of (lat, lon) for centroid
    """
    min_lon, min_lat, max_lon, max_lat = bbox
    centroid_lat = (min_lat + max_lat) / 2.0
    centroid_lon = (min_lon + max_lon) / 2.0
    return centroid_lat, centroid_lon


def point_in_polygon(point: Tuple[float, float], polygon: List[Tuple[float, float]]) -> bool:
    """
    Check if a point is inside a polygon using ray casting algorithm

    Args:
        point: Tuple of (x, y)
        polygon: List of (x, y) tuples forming polygon vertices

    Returns:
        True if point is inside polygon
    """
    if not polygon or len(polygon) < 3:
        return False

    px, py = point

    # Quick bounding box check
    xs = [p[0] for p in polygon]
    ys = [p[1] for p in polygon]
    if px < min(xs) or px > max(xs) or py < min(ys) or py > max(ys):
        return False

    # Ray casting algorithm
    inside = False
    n = len(polygon)
    j = n - 1

    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]

        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi) + xi):
            inside = not inside

        j = i

    return inside


def grid_letters(easting: float, northing: float) -> Optional[str]:
    """
    Get the two-letter OS grid reference prefix for a BNG coordinate

    Args:
        easting: BNG easting
        northing: BNG northing

    Returns:
        Two-letter grid reference or None if outside UK
    """
    e100k = int(easting // 100000)
    n100k = int(northing // 100000)

    if e100k < 0 or e100k > 6 or n100k < 0 or n100k > 12:
        return None

    alpha = "ABCDEFGHJKLMNOPQRSTUVWXYZ"  # Note: no 'I'
    l1 = (19 - n100k) - ((19 - n100k) % 5) + (e100k + 10) // 5
    l2 = ((19 - n100k) * 5 % 25) + (e100k % 5)

    if l1 < 0 or l1 >= 25 or l2 < 0 or l2 >= 25:
        return None

    return f"{alpha[l1]}{alpha[l2]}"


def to_10k_sheet_code(easting: float, northing: float) -> Optional[str]:
    """
    Calculate the 1:10k sheet code for a BNG coordinate

    Args:
        easting: BNG easting
        northing: BNG northing

    Returns:
        Sheet code like "SJ38NW" or None if outside UK
    """
    letters = grid_letters(easting, northing)
    if not letters:
        return None

    e10k = int((easting % 100000) // 10000)
    n10k = int((northing % 100000) // 10000)

    e_mod = (easting % 10000 + 10000) % 10000
    n_mod = (northing % 10000 + 10000) % 10000

    quadrant = f"{'N' if n_mod >= 5000 else 'S'}{'E' if e_mod >= 5000 else 'W'}"

    return f"{letters}{e10k}{n10k}{quadrant}"


def slugify(text: str) -> str:
    """
    Create a safe filename from text

    Args:
        text: Input text

    Returns:
        Slugified text safe for filenames
    """
    import re
    text = str(text or "").lower()
    text = re.sub(r'[^a-z0-9]+', '-', text)
    text = re.sub(r'^-+|-+$', '', text)
    return text[:120]


def fetch_json(url: str, timeout: int = 30) -> Dict:
    """Fetch JSON from URL"""
    headers = {"User-Agent": USER_AGENT}
    response = requests.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()


def fetch_text(url: str, timeout: int = 30) -> str:
    """Fetch text from URL"""
    headers = {"User-Agent": USER_AGENT}
    response = requests.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.text


def list_series_maps(
    series_code: str,
    collection: str,
    latest_only: bool = True,
    sheet: str = "",
    status_callback: Optional[Callable] = None,
    debug: bool = False
) -> List[Dict]:
    """
    List all maps in a series from BGS API

    Args:
        series_code: Series identifier (e.g., "E50k")
        collection: Collection name (e.g., "PMAP")
        latest_only: Only return latest editions
        sheet: Optional sheet filter
        status_callback: Optional callback for progress updates
        debug: If True, print detailed debug information
        debug: If True, print debug information

    Returns:
        List of map entries
    """
    from urllib.parse import urlencode

    maps = []
    page = 1
    page_size = 200

    while True:
        params = {
            "id": series_code,
            "collection": collection,
            "page": str(page),
            "pageSize": str(page_size),
            "filter": "",
            "sheet": sheet or "",
            "country": ""
        }

        if latest_only:
            params["getLatest"] = "Y"

        # Use proper URL encoding
        url = f"{API_ROOT}/collections/series/?{urlencode(params)}"

        if debug and status_callback:
            status_callback(f"[DEBUG] API URL: {url}")

        if status_callback:
            status_callback(f"Fetching {series_code} page {page}...")

        try:
            data = fetch_json(url)
        except Exception as e:
            if status_callback:
                status_callback(f"Error fetching {series_code}: {e}")
            break

        feature = data.get("features", [{}])[0] if data.get("features") else {}
        entries = feature.get("maps", {}).get("data", [])
        total = feature.get("maps", {}).get("paging", {}).get("total", len(entries))

        if debug and status_callback:
            status_callback(f"[DEBUG] API returned {len(entries)} entries (total: {total})")
            if entries and len(entries) > 0:
                # Show first few entries for debugging
                for i, entry in enumerate(entries[:3]):
                    status_callback(f"[DEBUG] Entry {i}: id={entry.get('id')}, title={entry.get('title')}, sheet={entry.get('sheet')}, latest={entry.get('latest')}")

        for entry in entries:
            maps.append(entry)

        if len(maps) >= total or not entries:
            break

        page += 1
        time.sleep(0.2)  # Be nice to the server

    if debug and status_callback:
        status_callback(f"[DEBUG] Total maps found in {series_code}: {len(maps)}")

    return maps


def fetch_map_detail(map_id: str, debug: bool = False, status_callback: Optional[Callable] = None) -> Optional[Dict]:
    """
    Fetch detailed information about a specific map

    Args:
        map_id: BGS map identifier
        debug: If True, print debug information
        status_callback: Optional callback for debug output

    Returns:
        Map detail dictionary or None
    """
    from urllib.parse import urlencode

    url = f"{API_ROOT}/collections/map/?{urlencode({'id': map_id})}"

    if debug and status_callback:
        status_callback(f"[DEBUG] Fetching map detail: {url}")

    try:
        data = fetch_json(url)
        features = data.get("features", [])

        if debug and status_callback:
            if features:
                feature = features[0]
                extent = feature.get("extent", [])
                files = feature.get("files", [])
                status_callback(f"[DEBUG] Map detail: title={feature.get('title')}, extent_points={len(extent)}, files={len(files)}")
            else:
                status_callback(f"[DEBUG] No features returned for map_id={map_id}")

        return features[0] if features else None
    except Exception as e:
        if debug and status_callback:
            status_callback(f"[DEBUG] Error fetching map detail for {map_id}: {e}")
        return None


def get_max_image_size(file_id: str) -> Tuple[int, int]:
    """
    Get the maximum available size for an image from IIP server

    Args:
        file_id: BGS file identifier

    Returns:
        Tuple of (width, height)
    """
    import re

    url = f"{IIP_SERVER}?FIF=/imageroot/MapsPortal/Jpeg2000Masters/{file_id}.jp2&obj=IIP,1.0&obj=Max-size"
    text = fetch_text(url)

    match = re.search(r'Max-size:(\d+)\s+(\d+)', text, re.IGNORECASE)
    if not match:
        raise ValueError(f"Could not parse Max-size for {file_id}")

    return int(match.group(1)), int(match.group(2))


def download_jpeg_bytes(file_id: str, width: int, quality: int = 90) -> bytes:
    """
    Download JPEG image from IIP server

    Args:
        file_id: BGS file identifier
        width: Target width in pixels
        quality: JPEG quality (1-100)

    Returns:
        JPEG image bytes
    """
    url = f"{IIP_SERVER}?FIF=/imageroot/MapsPortal/Jpeg2000Masters/{file_id}.jp2&WID={width}&QLT={quality}&CVT=jpeg"
    headers = {"User-Agent": USER_AGENT}

    response = requests.get(url, headers=headers, timeout=120)
    response.raise_for_status()

    content_type = response.headers.get("content-type", "")
    if "image" not in content_type:
        raise ValueError(f"Unexpected content type for {file_id}: {content_type}")

    return response.content


def jpeg_bytes_to_pdf_bytes(jpeg_bytes: bytes) -> bytes:
    """
    Convert JPEG bytes to PDF bytes

    Args:
        jpeg_bytes: JPEG image bytes

    Returns:
        PDF file bytes
    """
    if Image is None:
        raise ImportError("Pillow is required for PDF conversion. Install with: pip install Pillow")

    # Open JPEG image
    img = Image.open(io.BytesIO(jpeg_bytes))

    # Convert to RGB if necessary (for PDF compatibility)
    if img.mode != "RGB":
        img = img.convert("RGB")

    # Save as PDF to bytes buffer
    pdf_buffer = io.BytesIO()
    img.save(pdf_buffer, format="PDF", resolution=100.0)
    pdf_buffer.seek(0)

    return pdf_buffer.read()


def find_matching_maps(
    lat: float,
    lon: float,
    series_codes: Optional[List[str]] = None,
    latest_only: bool = True,
    max_maps: Optional[int] = None,
    status_callback: Optional[Callable] = None,
    debug: bool = False
) -> List[GeologyMap]:
    """
    Find all geology maps that cover a given coordinate

    Args:
        lat: Latitude (WGS84)
        lon: Longitude (WGS84)
        series_codes: List of series to search (default: all)
        latest_only: Only return latest editions
        max_maps: Maximum number of maps to return
        status_callback: Optional callback for progress updates
        debug: If True, print extra debug information

    Returns:
        List of GeologyMap objects
    """
    # Convert to BNG
    easting, northing = wgs84_to_bng(lat, lon)

    if status_callback:
        status_callback(f"[1/4] Converting coordinates to BNG: {easting:.0f}E, {northing:.0f}N")

    if debug and status_callback:
        status_callback(f"[DEBUG] Input: lat={lat}, lon={lon}")
        status_callback(f"[DEBUG] BNG result: easting={easting:.2f}, northing={northing:.2f}")

    # Get 10k sheet code for filtering
    sheet_10k = to_10k_sheet_code(easting, northing)

    if debug and status_callback:
        if sheet_10k:
            status_callback(f"[DEBUG] Computed 10k sheet code: {sheet_10k}")
        else:
            status_callback("[DEBUG] 10k sheet code not available for this location")

    if series_codes is None:
        series_codes = SERIES_CODES

    matched = []
    total_series = len(series_codes)

    for series_idx, series_code in enumerate(series_codes, 1):
        if series_code not in GEOLOGY_SERIES:
            continue

        series_info = GEOLOGY_SERIES[series_code]
        collection = series_info["collection"]
        label = series_info["label"]

        if status_callback:
            status_callback(f"[2/4] Querying series {series_idx}/{total_series}: {series_code} ({label})")

        # For 10k series, we need the sheet code
        if series_code == "10k":
            if not sheet_10k:
                if status_callback:
                    status_callback(f"[2/4] Skipping 10k series: location outside UK grid")
                continue
            sheet_filter = sheet_10k
            series_latest_only = False
        else:
            sheet_filter = ""
            series_latest_only = latest_only

        # Get list of maps in this series
        maps = list_series_maps(
            series_code,
            collection,
            series_latest_only,
            sheet_filter,
            status_callback if debug else None,  # Pass callback in debug mode
            debug=debug
        )

        if status_callback:
            status_callback(f"[3/4] Checking {len(maps)} map extents in {series_code}...")

        # Check each map for point containment
        for map_idx, entry in enumerate(maps, 1):
            if status_callback and len(maps) > 1:
                status_callback(f"[3/4] Checking map {map_idx}/{len(maps)} in {series_code}...")

            map_detail = fetch_map_detail(entry.get("id", ""), debug=debug, status_callback=status_callback)
            if not map_detail:
                if debug and status_callback:
                    status_callback(f"[DEBUG] Could not fetch detail for map ID: {entry.get('id', 'unknown')}")
                continue

            extent = map_detail.get("extent", [])
            map_title = map_detail.get("title", "unknown")

            if debug and status_callback and extent:
                # Show bounding box of this map's extent
                xs = [p[0] for p in extent]
                ys = [p[1] for p in extent]
                status_callback(f"[DEBUG] Map '{map_title}' extent: E[{min(xs):.0f}-{max(xs):.0f}] N[{min(ys):.0f}-{max(ys):.0f}]")
                status_callback(f"[DEBUG] Our point: E={easting:.0f}, N={northing:.0f}")

            if not point_in_polygon((easting, northing), extent):
                if debug and status_callback:
                    status_callback(f"[DEBUG] Point NOT inside '{map_title}'")
                continue

            # Map matches!
            geo_map = GeologyMap(
                series_code=series_code,
                series_title=map_detail.get("series", {}).get("title", label),
                sheet=map_detail.get("sheet", map_detail.get("sheetNo", "unknown")),
                title=map_detail.get("title", ""),
                edition=map_detail.get("edition", ""),
                year=map_detail.get("year", ""),
                scale=map_detail.get("scale", ""),
                map_id=map_detail.get("id", ""),
                extent=extent,
                files=map_detail.get("files", [])
            )

            matched.append(geo_map)

            if status_callback:
                status_callback(f"[3/4] Found match: {geo_map.title} ({series_code})")

            if max_maps and len(matched) >= max_maps:
                break

            time.sleep(0.1)  # Rate limiting

        if max_maps and len(matched) >= max_maps:
            break

    if status_callback:
        status_callback(f"[3/4] Search complete: found {len(matched)} matching map(s)")

    return matched


def download_geology_map_pdf(
    geo_map: GeologyMap,
    output_dir: Path,
    max_width: Optional[int] = None,
    status_callback: Optional[Callable] = None
) -> List[str]:
    """
    Download PDF(s) for a geology map

    Args:
        geo_map: GeologyMap object
        output_dir: Directory to save PDFs
        max_width: Maximum width in pixels (None for full size)
        status_callback: Optional callback for progress updates

    Returns:
        List of saved PDF paths
    """
    if not geo_map.files:
        return []

    pdf_paths = []

    for file_info in geo_map.files:
        file_id = file_info.get("fileId")
        if not file_id:
            continue

        # Create filename
        base_name = slugify(f"{geo_map.title}-{geo_map.edition or geo_map.series_code}-{geo_map.year or ''}-{file_id}") or file_id
        pdf_path = output_dir / f"{base_name}.pdf"

        # Skip if already exists
        if pdf_path.exists():
            if status_callback:
                status_callback(f"Skipping existing: {pdf_path.name}")
            pdf_paths.append(str(pdf_path))
            continue

        try:
            # Get max size
            max_size = get_max_image_size(file_id)
            target_width = min(max_width, max_size[0]) if max_width else max_size[0]

            if status_callback:
                status_callback(f"Downloading {file_id} ({target_width}px)...")

            # Download JPEG
            jpeg_bytes = download_jpeg_bytes(file_id, target_width)

            # Convert to PDF
            pdf_bytes = jpeg_bytes_to_pdf_bytes(jpeg_bytes)

            # Save PDF
            output_dir.mkdir(parents=True, exist_ok=True)
            with open(pdf_path, "wb") as f:
                f.write(pdf_bytes)

            if status_callback:
                status_callback(f"Saved: {pdf_path.name}")

            pdf_paths.append(str(pdf_path))

        except Exception as e:
            if status_callback:
                status_callback(f"Error downloading {file_id}: {e}")
            continue

    return pdf_paths


def export_geology_maps_for_bbox(
    bbox: Tuple[float, float, float, float],
    series_codes: Optional[List[str]] = None,
    latest_only: bool = True,
    max_width: Optional[int] = 4000,
    max_maps: Optional[int] = None,
    output_dir: Optional[Path] = None,
    delay_ms: int = 750,
    status_callback: Optional[Callable] = None
) -> Tuple[List[Dict], List[str], Optional[str]]:
    """
    Export geology map PDFs for the centroid of a bounding box

    Args:
        bbox: Tuple of (min_lon, min_lat, max_lon, max_lat)
        series_codes: List of series to search (default: all main series)
        latest_only: Only return latest editions
        max_width: Maximum image width in pixels
        max_maps: Maximum number of maps to download
        output_dir: Output directory (default: cwd/exports/bgs_geology)
        delay_ms: Delay between downloads in milliseconds
        status_callback: Optional callback for progress updates

    Returns:
        Tuple of (summary_list, pdf_paths, error_message)
    """
    # Check dependencies
    ok, msg = check_dependencies()
    if not ok:
        return None, [], msg

    # Compute centroid
    centroid_lat, centroid_lon = compute_bbox_centroid(bbox)

    if status_callback:
        status_callback(f"Using centroid: {centroid_lat:.6f}, {centroid_lon:.6f}")

    # Default series
    if series_codes is None:
        series_codes = ["E50k", "S50k", "Old1inch", "25k", "10k"]

    # Default output directory
    if output_dir is None:
        output_dir = Path.cwd() / "exports" / "bgs_geology"
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Find matching maps
        matched_maps = find_matching_maps(
            centroid_lat,
            centroid_lon,
            series_codes,
            latest_only,
            max_maps,
            status_callback
        )

        if not matched_maps:
            return [], [], None

        summary = []
        all_pdf_paths = []

        for geo_map in matched_maps:
            # Create output directory for this series/sheet
            map_dir = output_dir / geo_map.series_code / f"sheet-{geo_map.sheet}"

            if not geo_map.files:
                # No scans available
                summary.append({
                    "seriesCode": geo_map.series_code,
                    "seriesTitle": geo_map.series_title,
                    "sheet": geo_map.sheet,
                    "title": geo_map.title,
                    "edition": geo_map.edition,
                    "year": geo_map.year,
                    "scale": geo_map.scale,
                    "mapId": geo_map.map_id,
                    "fileId": "",
                    "viewerUrl": "",
                    "pdfPath": "",
                    "note": "No scans available"
                })
                continue

            # Download PDFs
            pdf_paths = download_geology_map_pdf(
                geo_map,
                map_dir,
                max_width,
                status_callback
            )

            for file_info in geo_map.files:
                file_id = file_info.get("fileId", "")
                viewer_url = f"{IIP_VIEWER}{file_id}" if file_id else ""

                # Find matching PDF path
                matching_pdf = ""
                for p in pdf_paths:
                    if file_id in p:
                        matching_pdf = p
                        break

                summary.append({
                    "seriesCode": geo_map.series_code,
                    "seriesTitle": geo_map.series_title,
                    "sheet": geo_map.sheet,
                    "title": geo_map.title,
                    "edition": geo_map.edition,
                    "year": geo_map.year,
                    "scale": geo_map.scale,
                    "mapId": geo_map.map_id,
                    "fileId": file_id,
                    "viewerUrl": viewer_url,
                    "pdfPath": matching_pdf,
                    "note": ""
                })

            all_pdf_paths.extend(pdf_paths)

            # Delay between maps
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)

        # Save summary
        summary_path = output_dir / "index.json"
        with open(summary_path, "w") as f:
            json.dump(summary, f, indent=2)

        if status_callback:
            status_callback(f"Saved summary to {summary_path}")

        # Deduplicate paths
        unique_paths = list(dict.fromkeys(all_pdf_paths))

        return summary, unique_paths, None

    except Exception as e:
        return None, [], str(e)


def create_geology_maps_zip(
    pdf_paths: List[str],
    zip_name: Optional[str] = None
) -> Tuple[bytes, str]:
    """
    Create a ZIP archive of geology map PDFs in memory

    Args:
        pdf_paths: List of PDF file paths
        zip_name: Optional name for the ZIP file

    Returns:
        Tuple of (zip_bytes, zip_filename)
    """
    if not pdf_paths:
        raise ValueError("No PDF files to zip")

    if zip_name is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        zip_name = f"geology_maps_{timestamp}.zip"

    # Create ZIP in memory
    zip_buffer = io.BytesIO()

    with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for pdf_path in pdf_paths:
            if os.path.exists(pdf_path):
                # Use filename only in the ZIP
                arcname = os.path.basename(pdf_path)
                # Make safe filename
                arcname = arcname.replace("/", "_").replace("\\", "_").replace(":", "_")
                zf.write(pdf_path, arcname=arcname)

    zip_buffer.seek(0)
    return zip_buffer.read(), zip_name


def get_geology_maps_for_bbox(
    bbox: Tuple[float, float, float, float],
    series_codes: Optional[List[str]] = None,
    status_callback: Optional[Callable] = None
) -> Tuple[List[Dict], Optional[str]]:
    """
    Get list of available geology maps for a bounding box (without downloading)

    Args:
        bbox: Tuple of (min_lon, min_lat, max_lon, max_lat)
        series_codes: List of series to search
        status_callback: Optional callback for progress updates

    Returns:
        Tuple of (map_list, error_message)
    """
    # Check dependencies
    ok, msg = check_dependencies()
    if not ok:
        return None, msg

    # Compute centroid
    centroid_lat, centroid_lon = compute_bbox_centroid(bbox)

    if series_codes is None:
        series_codes = ["E50k", "S50k", "Old1inch", "25k", "10k"]

    try:
        matched_maps = find_matching_maps(
            centroid_lat,
            centroid_lon,
            series_codes,
            True,  # latest only for preview
            None,  # no limit
            status_callback
        )

        result = []
        for geo_map in matched_maps:
            result.append({
                "seriesCode": geo_map.series_code,
                "seriesTitle": geo_map.series_title,
                "sheet": geo_map.sheet,
                "title": geo_map.title,
                "edition": geo_map.edition,
                "year": geo_map.year,
                "scale": geo_map.scale,
                "mapId": geo_map.map_id,
                "hasScans": len(geo_map.files) > 0,
                "scanCount": len(geo_map.files)
            })

        return result, None

    except Exception as e:
        return None, str(e)


def collect_geology_maps_to_memory(
    bbox: Tuple[float, float, float, float],
    series_codes: Optional[List[str]] = None,
    latest_only: bool = True,
    max_width: int = 4000,
    max_maps: Optional[int] = None,
    delay_ms: int = 750,
    status_callback: Optional[Callable] = None,
    debug: bool = False
) -> Tuple[List[Tuple[str, bytes]], List[Dict], int, Optional[str]]:
    """
    Find and download geology map PDFs into memory (not to disk).

    This follows the same pattern as borehole PDF collection - all PDFs are
    fetched into memory as (filename, bytes) tuples for in-browser download.

    Args:
        bbox: Tuple of (min_lon, min_lat, max_lon, max_lat)
        series_codes: List of series to search (default: all)
        latest_only: Only return latest editions
        max_width: Maximum image width in pixels
        max_maps: Maximum number of maps to download
        delay_ms: Delay between downloads in milliseconds
        status_callback: Optional callback for progress updates

    Returns:
        Tuple of (named_blobs, summary, failed_count, error_message)
        - named_blobs: List of (filename, pdf_bytes) tuples
        - summary: List of map info dictionaries
        - failed_count: Number of failed downloads
        - error_message: Error string or None
    """
    # Check dependencies
    ok, msg = check_dependencies()
    if not ok:
        return [], [], 0, msg

    # Compute centroid
    centroid_lat, centroid_lon = compute_bbox_centroid(bbox)

    if status_callback:
        status_callback(f"[1/4] Using centroid: {centroid_lat:.6f}, {centroid_lon:.6f}")

    # Default series
    if series_codes is None:
        series_codes = ["E50k", "S50k", "Old1inch", "25k", "10k"]

    try:
        # Find matching maps
        matched_maps = find_matching_maps(
            centroid_lat,
            centroid_lon,
            series_codes,
            latest_only,
            max_maps,
            status_callback,
            debug=debug
        )

        if not matched_maps:
            return [], [], 0, None

        # Count total files to download
        total_files = sum(len(m.files) for m in matched_maps if m.files)
        if total_files == 0:
            # No scans available
            summary = []
            for geo_map in matched_maps:
                summary.append({
                    "seriesCode": geo_map.series_code,
                    "seriesTitle": geo_map.series_title,
                    "sheet": geo_map.sheet,
                    "title": geo_map.title,
                    "edition": geo_map.edition,
                    "year": geo_map.year,
                    "scale": geo_map.scale,
                    "mapId": geo_map.map_id,
                    "fileId": "",
                    "viewerUrl": "",
                    "note": "No scans available"
                })
            return [], summary, 0, None

        if status_callback:
            status_callback(f"[4/4] Downloading {total_files} geology map scan(s)...")

        named_blobs = []
        summary = []
        failed = 0
        current_file = 0

        for geo_map in matched_maps:
            if not geo_map.files:
                summary.append({
                    "seriesCode": geo_map.series_code,
                    "seriesTitle": geo_map.series_title,
                    "sheet": geo_map.sheet,
                    "title": geo_map.title,
                    "edition": geo_map.edition,
                    "year": geo_map.year,
                    "scale": geo_map.scale,
                    "mapId": geo_map.map_id,
                    "fileId": "",
                    "viewerUrl": "",
                    "note": "No scans available"
                })
                continue

            for file_info in geo_map.files:
                file_id = file_info.get("fileId")
                if not file_id:
                    continue

                current_file += 1
                viewer_url = f"{IIP_VIEWER}{file_id}"

                # Create filename
                base_name = slugify(
                    f"{geo_map.series_code}-{geo_map.sheet}-{geo_map.title}-{geo_map.edition or ''}-{geo_map.year or ''}"
                ) or file_id
                filename = f"{base_name}.pdf"

                if status_callback:
                    status_callback(f"[4/4] Downloading {current_file}/{total_files}: {geo_map.title} ({geo_map.series_code})")

                try:
                    # Get max size
                    max_size = get_max_image_size(file_id)
                    target_width = min(max_width, max_size[0]) if max_width else max_size[0]

                    if status_callback:
                        status_callback(f"[4/4] Downloading {current_file}/{total_files}: {target_width}px image...")

                    # Download JPEG
                    jpeg_bytes = download_jpeg_bytes(file_id, target_width)

                    if status_callback:
                        status_callback(f"[4/4] Converting {current_file}/{total_files} to PDF...")

                    # Convert to PDF
                    pdf_bytes = jpeg_bytes_to_pdf_bytes(jpeg_bytes)

                    # Add to collection
                    named_blobs.append((filename, pdf_bytes))

                    summary.append({
                        "seriesCode": geo_map.series_code,
                        "seriesTitle": geo_map.series_title,
                        "sheet": geo_map.sheet,
                        "title": geo_map.title,
                        "edition": geo_map.edition,
                        "year": geo_map.year,
                        "scale": geo_map.scale,
                        "mapId": geo_map.map_id,
                        "fileId": file_id,
                        "viewerUrl": viewer_url,
                        "note": ""
                    })

                    if status_callback:
                        status_callback(f"[4/4] Downloaded {current_file}/{total_files}: {filename}")

                except Exception as e:
                    failed += 1
                    summary.append({
                        "seriesCode": geo_map.series_code,
                        "seriesTitle": geo_map.series_title,
                        "sheet": geo_map.sheet,
                        "title": geo_map.title,
                        "edition": geo_map.edition,
                        "year": geo_map.year,
                        "scale": geo_map.scale,
                        "mapId": geo_map.map_id,
                        "fileId": file_id,
                        "viewerUrl": viewer_url,
                        "note": f"Download failed: {str(e)}"
                    })

                    if status_callback:
                        status_callback(f"[4/4] Failed {current_file}/{total_files}: {str(e)}")

                # Delay between downloads
                if delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)

        if status_callback:
            status_callback(f"[4/4] Complete: {len(named_blobs)} PDFs downloaded, {failed} failed")

        return named_blobs, summary, failed, None

    except Exception as e:
        return [], [], 0, str(e)
