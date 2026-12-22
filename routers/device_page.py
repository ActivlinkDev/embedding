"""Public landing page data for one registered device, addressed by its cloud id.

Called only by the trusted frontend (`/d/<cloudId>`), which resolves the tenant from the request
host. Opening the page needs no phone or email verification, so the response is limited to what
the product is and what was registered: it never carries the customer, their phone or email,
the price paid, or the receipt. A cloud id that does not exist, or belongs to another client, is
an identical 404.
"""
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from utils.cloud_id import is_cloud_id
from utils.dependencies import verify_token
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
        'product': product_section(master, locale) if master else None,
    }
