import os
from utils.dseo_auth import postback_url as dseo_postback_url, redact as dseo_redact
import base64
import logging
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from bson import ObjectId
from dotenv import load_dotenv

from utils.api_docs import error, json_response, secured
from utils.dependencies import verify_token
from utils.mongo import require_client

load_dotenv()

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/dseo", tags=["Enrichment"])

DATAFORSEO_LOGIN = os.getenv("DATAFORSEO_LOGIN")
DATAFORSEO_PASSWORD = os.getenv("DATAFORSEO_PASSWORD")
DATAFORSEO_PRODUCT_INFO_URL = "https://api.dataforseo.com/v3/merchant/google/product_info/task_post"
DSEO_WEBHOOK_BASE_URL = os.getenv("DSEO_WEBHOOK_BASE_URL", "").rstrip("/")

mongo_client = require_client()
db = mongo_client["Activlink"]
locale_collection = db["Locale_Params"]
mastersku_collection = db["MasterSKU"]


def _auth_header() -> str:
    if not DATAFORSEO_LOGIN or not DATAFORSEO_PASSWORD:
        raise ValueError("Missing DATAFORSEO_LOGIN or DATAFORSEO_PASSWORD")
    token = base64.b64encode(f"{DATAFORSEO_LOGIN}:{DATAFORSEO_PASSWORD}".encode()).decode()
    return f"Basic {token}"


async def submit_dseo_product_info_task(masterSKUid: str, locale: str) -> dict:
    """
    Submit a DataforSEO merchant/google/product_info task for the given MasterSKU locale.
    Requires productId to already be present in the locale market data (populated by the
    shopping task webhook). Raises ValueError for config/validation errors.
    """
    if not DSEO_WEBHOOK_BASE_URL:
        raise ValueError("DSEO_WEBHOOK_BASE_URL is not configured")

    try:
        ms_id = ObjectId(masterSKUid)
    except Exception:
        raise ValueError(f"Invalid masterSKUid format: {masterSKUid!r}")

    ms_doc = mastersku_collection.find_one({"_id": ms_id})
    if not ms_doc:
        raise ValueError(f"MasterSKU '{masterSKUid}' not found")

    product_id = (
        ((ms_doc.get("locales") or {}).get(locale) or {}).get("market") or {}
    ).get("productId")

    if not product_id:
        raise ValueError(
            f"No Product_ID found for MasterSKU '{masterSKUid}' locale '{locale}' — "
            "run the shopping task first"
        )

    locale_doc = locale_collection.find_one({"locale": locale})
    if not locale_doc:
        raise ValueError(f"Locale '{locale}' not found in Locale_Params")

    google_domain = locale_doc.get("google_domain") or "google.co.uk"
    location_code = locale_doc.get("location_code") or 2826
    language_code = locale_doc.get("hl") or "en"

    postback_url = dseo_postback_url(DSEO_WEBHOOK_BASE_URL)

    payload = [
        {
            "language_code": language_code,
            "location_code": location_code,
            "product_id": product_id,
            "priority": 2,
            "se_domain": google_domain,
            "postback_url": postback_url,
            "postback_data": "advanced",
            "tag": masterSKUid,
        }
    ]

    logger.info(
        "[dseo_product_info] Posting task product_id=%s locale=%s tag=%s",
        product_id, locale, masterSKUid,
    )

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(
            DATAFORSEO_PRODUCT_INFO_URL,
            json=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": _auth_header(),
            },
        )
        response.raise_for_status()

    # DataforSEO echoes postback_url, secret included, back in the task data.
    result = dseo_redact(response.json())
    logger.info("[dseo_product_info] Task submitted successfully tag=%s", masterSKUid)
    return result


@router.post(
    "/product_info",
    dependencies=[Depends(verify_token)],
    summary="Start a detailed product lookup for a priced MasterSKU",
    response_description="DataforSEO's task acknowledgement, passed through unchanged.",
    responses=secured({
        200: json_response(
            "The task was **accepted**, not completed. Details arrive later via the webhook.",
            {
                "status_code": 20000,
                "status_message": "Ok.",
                "tasks": [
                    {
                        "id": "08061234-1234-0066-0000-b2c3d4e5f6a7",
                        "status_code": 20100,
                        "status_message": "Task Created.",
                        "data": {"product_id": "1234567890123456789", "tag": "681aa2f1c4b21d0f8c9e0044"},
                    }
                ],
            },
        ),
        400: error(
            "`masterSKUid` is malformed, or no `Product_ID` is stored for this locale — run "
            "`POST /dseo/shopping` first.",
            "No Product_ID for locale en_GB",
        ),
        404: error("No MasterSKU with this id.", "MasterSKU not found"),
        502: error("DataforSEO could not be reached or rejected the request.", "DataforSEO error: 502"),
    }),
)
async def create_dseo_product_info_task(
    masterSKUid: str = Query(..., description="**Mandatory.** The MasterSKU to enrich.", examples=["681aa2f1c4b21d0f8c9e0044"]),
    locale: str = Query(
        "en_GB",
        description="Locale to enrich. A `Product_ID` must already be stored for it, otherwise `400`.",
        examples=["en_GB"],
    ),
):
    """
    Start a detailed Google product lookup for a MasterSKU — specifications, images and seller
    detail beyond the headline price.

    **Requires `POST /dseo/shopping` to have run first** for this locale: the Google
    `Product_ID` it stored is what this task looks up. Without one the request is rejected with
    `400`. You rarely need to call this by hand — the webhook chains it automatically when a
    shopping task returns a `Product_ID`.

    **This is asynchronous.** A `200` means DataforSEO accepted the task; results arrive later at
    `POST /dseo/webhook`. The response body is DataforSEO's own JSON, forwarded unchanged.
    """
    try:
        result = await submit_dseo_product_info_task(masterSKUid, locale)
    except ValueError as e:
        msg = str(e)
        if "not found" in msg:
            raise HTTPException(status_code=404, detail=msg)
        if "Invalid masterSKUid" in msg or "No Product_ID" in msg:
            raise HTTPException(status_code=400, detail=msg)
        raise HTTPException(status_code=500, detail=msg)
    except httpx.HTTPStatusError as e:
        logger.error("[dseo_product_info] DataforSEO HTTP error: %s", e)
        raise HTTPException(status_code=502, detail=f"DataforSEO error: {e.response.status_code}")
    except httpx.RequestError as e:
        logger.error("[dseo_product_info] DataforSEO request error: %s", e)
        raise HTTPException(status_code=502, detail=f"DataforSEO request failed: {e}")

    return JSONResponse(content=result)
