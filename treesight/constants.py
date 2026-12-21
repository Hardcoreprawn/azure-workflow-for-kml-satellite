"""Pipeline-wide constants (Appendix A of SYSTEM_SPEC).

Coordinate convention
---------------------
All coordinate pairs in this project are **[longitude, latitude]** (x, y),
consistent with GeoJSON (RFC 7946), KML, STAC, and GDAL/Fiona.  This is the
opposite of the colloquial "lat/lon" order used by Google Maps and everyday
speech.  Every function, model, test fixture, and data contract must follow
this convention.
"""

import os

API_DELEGATED_PERMISSION = "User.Read"

# --- Size limits ---
MAX_KML_FILE_SIZE_BYTES = 10_485_760  # 10 MiB
MAX_FEATURES_PER_KML = 500
KML_DOCTYPE_REJECTION_CODE = "unsupported_kml_doctype"
PAYLOAD_OFFLOAD_THRESHOLD_BYTES = 49_152  # 48 KiB
DTS_MESSAGE_LIMIT_BYTES = 1_048_576  # 1 MiB Durable Task Scheduler input/output limit
PIPELINE_SUMMARY_DETAIL_FANOUT = 8
PIPELINE_SUMMARY_DETAIL_FIELDS = (
    "metadata_results",
    "download_results",
    "post_process_results",
)
LOCAL_AUDIT_MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
LOCAL_AUDIT_WORKER_CORRELATION_SECONDS = 0.1
LOCAL_AUDIT_MAX_RASTER_VALUES = 4 * 1024 * 1024
LOCAL_AUDIT_BOUNDS_TOLERANCE = 0.000001

# --- KMZ decompression safety ---
MAX_KMZ_DECOMPRESSED_BYTES = 50_000_000  # 50 MiB — reject zip bombs
MAX_KMZ_COMPRESSION_RATIO = 100  # compressed-to-decompressed ratio ceiling
MAX_KMZ_FILE_COUNT = 50  # max entries in a KMZ archive

# --- Imagery defaults ---
DEFAULT_IMAGERY_RESOLUTION_TARGET_M = 0.5
DEFAULT_IMAGERY_MAX_CLOUD_COVER_PCT = 20.0
DEFAULT_AOI_BUFFER_M = 100.0
DEFAULT_AOI_MAX_AREA_HA = 10_000.0
BATCH_FALLBACK_AREA_HA = 50_000.0  # AOIs above this route to Azure Batch Spot VMs
DEFAULT_MAX_OFF_NADIR_DEG = 30.0
MAX_OFF_NADIR_DEG_LIMIT = 45.0
MIN_RESOLUTION_M = 0.01
DEFAULT_PROVIDER = "planetary_computer"
RGB_DISPLAY_MIN_PIXELS = 12
COLLECTION_DISPLAY_GSD_M = {
    "naip": 0.6,  # post-2014 NAIP (0.6 m/px)
    "sentinel-2-l2a": 10.0,
    "landsat-c2-l2": 30.0,
}
NAIP_LEGACY_GSD_M = 1.0  # vintages ≤ 2014 were collected at 1 m/px
NAIP_LEGACY_MAX_YEAR = 2014

# --- Polling / batching ---
DEFAULT_POLL_INTERVAL_SECONDS = 30
DEFAULT_POLL_TIMEOUT_SECONDS = 1_800
E2E_PROGRESS_INTERVAL_SECONDS = 15
E2E_DEFAULT_CONCURRENCY = 3
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_SECONDS = 5
ACTIVITY_RETRY_FIRST_INTERVAL_MS = 5_000  # first back-off for DF activity retries
ACTIVITY_RETRY_MAX_ATTEMPTS = 3
# Long-running activities: fewer retries, longer intervals
LONG_RETRY_FIRST_INTERVAL_MS = 30_000
LONG_RETRY_MAX_ATTEMPTS = 2
MAX_POLL_ITERATIONS = 120  # hard upper bound on poll loop iterations (safety net)
DEFAULT_POLL_BATCH_SIZE = 10
DEFAULT_DOWNLOAD_BATCH_SIZE = 10
DEFAULT_POST_PROCESS_BATCH_SIZE = 10
DEFAULT_ACQUISITION_BATCH_SIZE = 25
BATCH_POLL_INTERVAL_SECONDS = 60
try:
    DEFAULT_ENRICHMENT_CONCURRENCY = int(os.environ.get("ENRICHMENT_CONCURRENCY", "8"))
except (ValueError, TypeError):
    DEFAULT_ENRICHMENT_CONCURRENCY = 8
try:
    DEFAULT_ENRICHMENT_FRAME_CONCURRENCY = int(os.environ.get("ENRICHMENT_FRAME_CONCURRENCY", "8"))
except (ValueError, TypeError):
    DEFAULT_ENRICHMENT_FRAME_CONCURRENCY = 8

# --- API ---
API_CONTRACT_VERSION = "2026-03-15.1"

# --- Storage containers ---
DEFAULT_INPUT_CONTAINER = "kml-input"
DEFAULT_OUTPUT_CONTAINER = "kml-output"

# --- Cosmos DB container names ---
COSMOS_CONTAINER_RUNS = "runs"
COSMOS_CONTAINER_PIPELINE_STATS = "pipeline_stats"
PIPELINE_PAYLOADS_CONTAINER = "pipeline-payloads"

# --- Geodesy ---
METRES_PER_DEGREE_LATITUDE = 111_320.0
EARTH_RADIUS_M = 6_371_000.0
EARTH_RADIUS_KM = EARTH_RADIUS_M / 1_000.0
# Distance threshold for treating a multi-AOI run as "multi-region":
# when any two AOI centroids are farther apart than this, union-level
# mosaic/NDVI/change-detection stats would span continents and are meaningless.
MULTI_REGION_THRESHOLD_KM = 500.0

# --- Metadata schema ---
AOI_METADATA_SCHEMA = "aoi-metadata-v2"
AOI_METADATA_SCHEMA_VERSION = "2.0.0"

# --- Concurrency & cost guards (#759) ---
# MAX_CONCURRENT_JOBS: pipeline runs that may be active at once.
# Default is conservative (2) so dev/demo stays within £30/month.
# Override with MAX_CONCURRENT_JOBS env var.
DEFAULT_MAX_CONCURRENT_JOBS = 2
DEFAULT_MAX_JOB_DURATION_MINUTES = 15
ACTIVE_RUN_STATUSES = frozenset({"submitted", "running", "queued"})

# --- HTTP ---
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
SAS_TOKEN_EXPIRY_MINUTES = 15

# --- AI inference ---
AI_MAX_TOKENS = 1000
AI_AZURE_TIMEOUT_SECONDS = 60.0
AI_OLLAMA_TIMEOUT_SECONDS = 150.0

# --- Rate limiting (requests per window) ---
RATE_LIMIT_FORM_MAX = 5
RATE_LIMIT_FORM_WINDOW = 60
RATE_LIMIT_PIPELINE_MAX = 30
RATE_LIMIT_PIPELINE_WINDOW = 60

# --- EUDR (EU Deforestation Regulation) ---
# Article 2 cutoff date: land must have been forest on 31 Dec 2020.
# Analysis frames start from 2021-01-01 onward.
EUDR_CUTOFF_DATE = "2020-12-31"

# --- Billing ---
DEMO_TIER_RUN_LIMIT = 3
FREE_TIER_RUN_LIMIT = 5
STARTER_TIER_RUN_LIMIT = 15
PRO_TIER_RUN_LIMIT = 50
TEAM_TIER_RUN_LIMIT = 200
ENTERPRISE_TIER_RUN_LIMIT = 10_000
STANDARD_RETENTION_DAYS = 365
SUPPORTED_CURRENCIES = ("GBP", "USD", "EUR")
DEFAULT_CURRENCY = "GBP"
SUBSCRIPTIONS_PREFIX = "subscriptions"

# --- EUDR Billing (org-scoped, per-parcel metered) ---
EUDR_FREE_ASSESSMENTS = 2  # Lifetime free parcel assessments per org
EUDR_INCLUDED_PARCELS = 10  # Parcels included in base subscription per period
EUDR_METERING_SAFE_RETRY_HOURS = 23
EUDR_METERING_PAGE_SIZE = 25
EUDR_METERING_MAX_PAGES_PER_TICK = 2
EUDR_BASE_PRICE_PENCE = 49_00  # £49/month base subscription

# Graduated overage rates (GBP per parcel) by usage threshold.
# At usage <= EUDR_INCLUDED_PARCELS no overage applies.
# Above included quota, the BASE rate applies until the first tier threshold,
# then each subsequent tier discount kicks in.
# Thresholds are expressed in parcels already used in the current period
# before billing the next parcel. With that convention, the BASE rate applies
# to parcels 11–100 inclusive, the 100-threshold tier applies from parcel 101,
# and the 500-threshold tier applies from parcel 501.
EUDR_OVERAGE_BASE_RATE_GBP = 3.0  # £3/parcel for parcels 11–100
# Tiers are (threshold_parcels_used, rate_gbp_per_parcel).
# When period_parcels_used >= threshold, that tier's rate applies to the next
# parcel being billed.
EUDR_OVERAGE_TIERS: tuple[tuple[int, float], ...] = (
    (100, 2.50),  # applies from parcel 101 through 500
    (500, 1.80),  # applies from parcel 501+
)

# --- Rate limiting (demo) ---
# RATE_LIMIT_DEMO_MAX caps API requests per window (HTTP rate-limiter);
# DEMO_TIER_RUN_LIMIT caps total pipeline runs (billing quota).
RATE_LIMIT_DEMO_MAX = 3
RATE_LIMIT_DEMO_WINDOW = 3600  # 1 hour

# --- Resource cost estimation (#666) ---
# Indicative per-unit costs in pence (GBP) for internal cost tracking.
# These are platform costs, not user charges.
RESOURCE_UNIT_COSTS_PENCE: dict[str, float] = {
    "sentinel2_scenes_registered": 0.2,  # Planetary Computer query + tile fetch
    "landsat_scenes_sampled": 0.15,  # Planetary Computer query + tile fetch
    "ndvi_computations": 0.05,  # compute + blob write
    "change_detection_comparisons": 0.08,  # compute
    "mosaic_registrations": 0.10,  # STAC query + registration
    "per_aoi_enrichments": 1.0,  # full per-AOI pipeline
    "api_call": 0.01,  # generic external API call
}
