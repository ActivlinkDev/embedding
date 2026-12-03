"""Registration-session scoped overview and receipt storage (trusted frontend only)."""
import os
import re
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field, model_validator
from routers.comms import links
from routers.customer.create_customer import customer_ids_for_email
from utils.dependencies import verify_token
from utils.media import RECEIPT_TYPES, decode_upload
from utils.mongo import require_client
from utils.tenant import client_id_for_key

router = APIRouter(tags=['Devices'])
client = require_client()
devices_collection = client['Activlink']['Devices']


class MyRegistrationsRequest(BaseModel):
    # Exactly one identity, each supplied by the trusted frontend from its signed session
    # cookie after an SMS or email code — never from browser JSON.
    phone: Optional[str] = Field(None, pattern=r'^\+?[1-9]\d{6,14}$')
    email: Optional[str] = Field(None, min_length=3, max_length=254)
    # The OTP proves who the customer is, never which storefront they are in, so the
    # tenant is mandatory here. The trusted frontend resolves it from the request
    # host (beko.registermyproduct.io), not from anything the browser can set.
    clientkey: str = Field(min_length=1)
    # Optional deep-link token from a confirmation email; only used to highlight a device
    # the verified customer already owns.
    link: Optional[str] = Field(None, max_length=128)

    @model_validator(mode='after')
    def _one_identity(self):
        if bool(self.phone) == bool(self.email):
            raise ValueError('Send exactly one of phone or email')
        return self


def resolve_client_id(clientkey: str) -> str:
    # Client_ID for a ClientKey, or 400. Never returns a falsy id: an unknown key
    # must fail the request rather than fall through to an unscoped query.
    client_id = client_id_for_key(clientkey)
    if not client_id:
        raise HTTPException(400, 'Invalid clientkey.')
    return client_id


def owner_query(body: 'MyRegistrationsRequest', client_id: str) -> dict:
    if body.email:
        return registration_owner_query_by_email(body.email, client_id)
    return registration_owner_query(body.phone, client_id)


def registration_owner_query_by_email(email: str, client_id: str) -> dict:
    # Email-verified customers own devices through their Customer record only: devices
    # carry no registration email of their own. A device with no `client` stays hidden.
    return {'client': client_id,
            'registrationParameters.customerId': {'$in': customer_ids_for_email(email)}}


def registration_owner_query(phone: str, client_id: str):
    # Trusted frontend supplies the phone exclusively from its signed OTP cookie.
    # Match formatting differences without matching suffixes or other country codes.
    digits = re.sub(r'\D', '', phone)
    pattern = r'^\+?[\s().-]*' + r'[\s().-]*'.join(digits) + r'[\s().-]*$'
    phone_match = {'$regex': pattern}
    db = client['Activlink']
    customers = list(db['Customer'].find(
        {'$or': [{field: phone_match} for field in ('telephone', 'phone', 'mobile')]},
        {'_id': 1}))
    customer_ids = [value for doc in customers for value in (doc['_id'], str(doc['_id']))]
    # `client` is ANDed with the ownership clause: proving the phone is not enough,
    # the device must also belong to the tenant whose storefront asked. Devices with
    # no `client` stay hidden rather than surfacing on every subdomain.
    return {'client': client_id,
            '$or': [{'registrationPhone': phone_match},
                     {'registrationParameters.customerId': {'$in': customer_ids}}]}


@router.post('/my-registrations', summary="List a customer's registered devices by phone number")
def my_registrations(body: MyRegistrationsRequest, _: None = Depends(verify_token)):
    db = client['Activlink']
    client_id = resolve_client_id(body.clientkey)
    owner = owner_query(body, client_id)
    docs = devices_collection.find(owner, {'receipt.data': 0}).sort('registeredAt', -1)
    devices = []
    for doc in docs:
        master_id = doc.get('masterSkuId')
        master = db['MasterSKU'].find_one({'_id': ObjectId(master_id) if ObjectId.is_valid(str(master_id)) else master_id}) if master_id else None
        master = master or {}
        localized = (master.get('locales') or {}).get(doc.get('locale'), {}) or {}
        image = master.get('imageUrl') or (localized.get('assets') or {}).get('primaryImage')
        parameters = doc.get('registrationParameters') or {}
        devices.append({
            'deviceId': str(doc['_id']), 'identifiers': doc.get('identifiers') or {},
            'uniqueParameters': {'serial': (doc.get('uniqueParameters') or {}).get('serial')},
            'registrationParameters': {key: parameters.get(key) for key in ('purchaseDate', 'price', 'currency')},
            'registeredAt': doc.get('registeredAt'),
            'imageUrl': image if isinstance(image, str) else None,
            'description': localized.get('description') if isinstance(localized.get('description'), str) else None,
            'receipt': {key: doc['receipt'].get(key) for key in ('name', 'contentType', 'uploadedAt')} if doc.get('receipt') else None,
        })
    highlight = links.highlight_id(body.link, client_id, 'device', {d['deviceId'] for d in devices})
    return {'devices': devices, 'highlightId': highlight}


class RegistrationReceiptRequest(MyRegistrationsRequest):
    device_id: str


@router.post('/my-registrations/receipt', summary="Download the receipt stored with a registration")
def registration_receipt(body: RegistrationReceiptRequest, _: None = Depends(verify_token)):
    if not ObjectId.is_valid(body.device_id):
        raise HTTPException(404, 'Receipt unavailable')
    owner = owner_query(body, resolve_client_id(body.clientkey))
    doc = devices_collection.find_one(
        {'_id': ObjectId(body.device_id), **owner}, {'receipt': 1})
    receipt = (doc or {}).get('receipt') or {}
    content_type = receipt.get('contentType')
    if not receipt.get('data') or content_type not in ('image/jpeg', 'image/png', 'image/heic', 'image/heif', 'application/pdf'):
        raise HTTPException(404, 'Receipt unavailable')
    from urllib.parse import quote
    return Response(bytes(receipt['data']), media_type=content_type, headers={
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        'Content-Disposition': "inline; filename*=UTF-8''" + quote(receipt.get('name') or 'receipt', safe=''),
    })


class Receipt(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    contentType: str
    data: str = Field(max_length=6990508)


class OverviewRequest(BaseModel):
    device_ids: list[str] = Field(min_length=1, max_length=80)
    phone: str = Field(pattern=r'^\+[1-9]\d{6,14}$')
    device_id: Optional[str] = None
    receipt: Optional[Receipt] = None


def decode_receipt(receipt: Receipt):
    """Validate an uploaded receipt. Shares its checks with the fault-photo upload."""
    return decode_upload(
        receipt.name, receipt.contentType, receipt.data, RECEIPT_TYPES,
        invalid_message='Invalid receipt file',
        too_large_message='Receipt must be 5 MB or smaller.',
        wrong_type_message='Choose a JPEG, PNG, HEIC or PDF receipt.',
    )


@router.post('/registration-overview', summary="Confirm verified registrations and attach a receipt")
def registration_overview(body: OverviewRequest, _: None = Depends(verify_token)):
    # device_ids and phone are supplied by the frontend after checking signed,
    # HTTP-only registration and OTP cookies, never from browser JSON.
    if any(not ObjectId.is_valid(value) for value in body.device_ids):
        raise HTTPException(400, 'Invalid device identifier')
    ids = [ObjectId(value) for value in body.device_ids]
    owner = {'$or': [{'registrationPhone': body.phone}, {'registrationPhone': {'$exists': False}}]}
    if devices_collection.count_documents({'_id': {'$in': ids}, **owner}) != len(set(body.device_ids)):
        raise HTTPException(403, 'Some registrations are unavailable for this verified phone number')
    if body.receipt:
        if body.device_id not in body.device_ids:
            raise HTTPException(403, 'Device unavailable')
        receipt = decode_receipt(body.receipt)
        result = devices_collection.update_one(
            {'_id': ObjectId(body.device_id), **owner},
            {'$set': {'receipt': receipt, 'registrationPhone': body.phone}})
        if not result.matched_count:
            raise HTTPException(403, 'Device unavailable for this verified phone number')
    devices_collection.update_many({'_id': {'$in': ids}, **owner}, {'$set': {'registrationPhone': body.phone}})
    docs = list(devices_collection.find({'_id': {'$in': ids}, 'registrationPhone': body.phone}, {'receipt.data': 0}))
    if len(docs) != len(set(body.device_ids)):
        raise HTTPException(403, 'Some registrations are unavailable for this verified phone number')
    return {'devices': [{'deviceId': str(doc['_id']), 'identifiers': doc.get('identifiers', {}),
                         'uniqueParameters': doc.get('uniqueParameters', {}),
                         'registrationParameters': doc.get('registrationParameters', {}),
                         'registeredAt': doc.get('registeredAt'), 'receipt': doc.get('receipt')} for doc in docs]}
