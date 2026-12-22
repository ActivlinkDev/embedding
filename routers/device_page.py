"""Public landing page data for one registered device, addressed by its cloud id.

Called only by the trusted frontend (`/d/<cloudId>`), which resolves the tenant from the request
host. Opening the page needs no phone or email verification, so the response is limited to what
the product is and what was registered: it never carries the customer, their phone or email,
the price paid, or the receipt. A cloud id that does not exist, or belongs to another client, is
an identical 404.
"""
import re
from datetime import datetime, timedelta
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from routers.embedded_quote import EmbeddedQuoteRequest, embedded_quote
from utils.cloud_id import is_cloud_id
from utils.dependencies import verify_token
from utils.warranty import manufacturer_warranty
from utils.mongo import require_client
from utils.tenant import client_id_for_key

router = APIRouter(tags=['Devices'])
client = require_client()
devices_collection = client['Activlink']['Devices']


class DevicePageRequest(BaseModel):
    cloud_id: str = Field(min_length=1, max_length=64)
    # Resolved by the frontend from the request host, never from the browser.
    clientkey: str = Field(min_length=1)


def _text(value):
    # IMEIs and serials can arrive as numbers (the registration models accept any type).
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(int(value)) if float(value).is_integer() else str(value)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _links(assets: dict) -> list[dict]:
    out = []
    for item in assets.get('documents') or []:
        url = item.get('url') if isinstance(item, dict) else None
        if isinstance(url, str) and url.startswith(('https://', 'http://')):
            out.append({'label': _text(item.get('label')) or 'Document', 'url': url,
                        'contentType': item.get('contentType') if isinstance(item.get('contentType'), str) else None})
    return out


def product_section(master: dict, locale: str) -> dict:
    """Generic product information from the MasterSKU: the same for every owner of the model."""
    block = (master.get('locales') or {}).get(locale)
    if not isinstance(block, dict):
        # Locale not enriched yet: fall back to any locale that is, rather than an empty page.
        block = next((v for v in (master.get('locales') or {}).values() if isinstance(v, dict)), {})
    assets = block.get('assets') if isinstance(block.get('assets'), dict) else {}
    identifiers = master.get('identifiers') or {}
    specs = block.get('specifications')
    return {
        'title': _text(block.get('title')),
        'make': _text(identifiers.get('make')),
        'model': _text(identifiers.get('model')),
        'category': _text(block.get('category')) or _text(master.get('category')),
        'description': _text(block.get('description')),
        'features': [f for f in (block.get('features') or []) if isinstance(f, str) and f.strip()][:20],
        'specifications': {str(k): str(v) for k, v in specs.items() if isinstance(v, (str, int, float))}
        if isinstance(specs, dict) else {},
        'imageUrl': assets.get('primaryImage') if isinstance(assets.get('primaryImage'), str) else _text(master.get('imageUrl')),
        'gallery': [u for u in (assets.get('gallery') or []) if isinstance(u, str)][:12],
        'documents': _links(assets),
    }


def _warranty(doc: dict) -> dict:
    """The stored manufacturer warranty; devices registered before it was stored are derived from
    their own identifiers and purchase date (nothing is written back)."""
    stored = doc.get('manufacturerWarranty')
    if isinstance(stored, dict):
        return {k: stored.get(k) for k in ('partsMonths', 'labourMonths', 'partsExpiry', 'labourExpiry')}
    identifiers = doc.get('identifiers') or {}
    return manufacturer_warranty((doc.get('registrationParameters') or {}).get('purchaseDate'),
                                 identifiers.get('gteeParts'), identifiers.get('gteeLabour'))


@router.post('/device-page', summary='Landing page data for a registered device by cloud id')
def device_page(body: DevicePageRequest, _: None = Depends(verify_token)):
    client_id = client_id_for_key(body.clientkey)
    if not client_id:
        raise HTTPException(400, 'Invalid clientkey.')
    if not is_cloud_id(body.cloud_id):
        raise HTTPException(404, 'Device not found')
    # Tenant is part of the filter, so another client's id is indistinguishable from no id.
    doc = devices_collection.find_one({'cloudId': body.cloud_id, 'client': client_id})
    if not doc:
        raise HTTPException(404, 'Device not found')

    master = {}
    master_id = doc.get('masterSkuId')
    if master_id:
        master = client['Activlink']['MasterSKU'].find_one(
            {'_id': ObjectId(master_id) if ObjectId.is_valid(str(master_id)) else master_id}) or {}
    locale = doc.get('locale') or ''
    identifiers = doc.get('identifiers') or {}
    parameters = doc.get('registrationParameters') or {}
    unique = doc.get('uniqueParameters') or {}
    return {
        'cloudId': doc['cloudId'],
        'locale': locale,
        # The container for this one unit: what was registered, nothing about who owns it.
        'device': {
            'make': _text(identifiers.get('make')), 'model': _text(identifiers.get('model')),
            'title': _text(identifiers.get('title')), 'category': _text(identifiers.get('category')),
            'serial': _text(unique.get('serial')), 'imei': _text(unique.get('imei')), 'mac': _text(unique.get('MAC')),
            'purchaseDate': parameters.get('purchaseDate'), 'registeredAt': doc.get('registeredAt'),
        },
        'warranty': _warranty(doc),
        'product': product_section(master, locale) if master else None,
    }


class DeviceCoverRequest(DevicePageRequest):
    # Regional pricing only; the customer types it on the device page when asked.
    postcode: Optional[str] = Field(None, max_length=16)


COVER_QUOTE_REUSE = timedelta(hours=12)


def _postcode_key(value) -> Optional[str]:
    # Case and spacing are not different places.
    return re.sub(r'\s+', '', value).upper() if isinstance(value, str) and value.strip() else None


@router.post('/device-page/cover', summary='Quote cover for a device from its landing page')
async def device_page_cover(body: DeviceCoverRequest, _: None = Depends(verify_token)):
    """Generate (or reuse) a cover quote for the device, so the "Get cover" button can open the
    offer page directly. Pricing comes entirely from the stored device and the client's rules,
    exactly as `/embedded_quote`; nothing the browser sends sets the price.

    Returns ``{quote_id, device_id}`` for ``/offer?quoteId=&deviceId=``. A device with nothing to
    offer is a 404 (``no_cover``); regional pricing without a valid postcode is a 422 whose
    ``detail.code`` is ``postcode_required`` / ``postcode_invalid``.
    """
    client_id = client_id_for_key(body.clientkey)
    if not client_id:
        raise HTTPException(400, 'Invalid clientkey.')
    if not is_cloud_id(body.cloud_id):
        raise HTTPException(404, 'Device not found')
    doc = devices_collection.find_one({'cloudId': body.cloud_id, 'client': client_id})
    if not doc:
        raise HTTPException(404, 'Device not found')
    device_id = str(doc['_id'])

    # One quote per device per window: repeated clicks (or a refresh) reuse it rather than
    # storing a new quote each time.
    # A quote is only reusable by the ClientKey it was stored under (the offer page fetches it
    # by exact ClientKey, and one Client_ID owns several), and a regional quote only for the
    # postcode it was priced for. No postcode in the request means "whatever was priced".
    postcode = _postcode_key(body.postcode)
    existing = doc.get('coverQuote') or {}
    created = existing.get('createdAt')
    if (existing.get('quoteId') and existing.get('clientKey') == body.clientkey
            and isinstance(created, datetime) and datetime.utcnow() - created < COVER_QUOTE_REUSE
            and not (postcode and existing.get('postcode') and postcode != existing['postcode'])):
        return {'quote_id': existing['quoteId'], 'device_id': device_id, 'reused': True}

    try:
        quote = await embedded_quote(
            EmbeddedQuoteRequest(device_id=device_id, clientKey=body.clientkey,
                                 postcode=(body.postcode or '').strip() or None),
            None, scope=body.clientkey)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(404, {'code': 'no_cover', 'message': 'No cover is available for this device.'})
        raise
    # Nothing priced (every term unrated) is the same answer as nothing assigned.
    priced = any(opt.get('status') == 'ok' for line in quote.get('responses') or [] for opt in line.get('options') or [])
    if not priced:
        raise HTTPException(404, {'code': 'no_cover', 'message': 'No cover is available for this device.'})
    devices_collection.update_one(
        {'_id': doc['_id'], 'client': client_id},
        {'$set': {'coverQuote': {'quoteId': quote['quote_id'], 'createdAt': datetime.utcnow(),
                         'clientKey': body.clientkey, 'postcode': postcode}}})
    return {'quote_id': quote['quote_id'], 'device_id': device_id}
