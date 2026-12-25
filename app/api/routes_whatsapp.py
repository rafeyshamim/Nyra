import json
import logging
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_db_session
from app.whatsapp.commands import WhatsAppCommandProcessor
from app.config.settings import settings
from app.security import safe_equals, verify_whatsapp_signature

logger = logging.getLogger("nyra.api.whatsapp")
router = APIRouter(prefix="/webhooks/whatsapp", tags=["WhatsApp Webhook"])
command_processor = WhatsAppCommandProcessor()


@router.get("")
async def verify_whatsapp_webhook(request: Request):
    """Verification endpoint for WhatsApp Cloud API setup."""
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if not settings.whatsapp_verify_token:
        logger.error("Rejected WhatsApp webhook verification: WHATSAPP_VERIFY_TOKEN is not set.")
    elif mode == "subscribe" and safe_equals(token or "", settings.whatsapp_verify_token):
        logger.info("WhatsApp webhook verified successfully!")
        return Response(content=challenge, media_type="text/plain")
    return Response(content="Verification failed", status_code=403)


@router.post("")
async def receive_whatsapp_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db_session),
):
    """Handle incoming WhatsApp messages and owner control commands."""
    raw_body = await request.body()
    if not verify_whatsapp_signature(raw_body, request.headers.get("x-hub-signature-256")):
        raise HTTPException(status_code=401, detail="Invalid or missing webhook signature")

    try:
        data = json.loads(raw_body)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    try:
        entries = data.get("entry", [])
        for entry in entries:
            for change in entry.get("changes", []):
                value = change.get("value", {})
                messages = value.get("messages", [])
                for msg in messages:
                    logger.info(f"Incoming WhatsApp message: id={msg.get('id')}, type={msg.get('type')}")
                    sender = msg.get("from", "")
                    text_body = msg.get("text", {}).get("body", "")

                    if sender and text_body:
                        cmd_res = await command_processor.execute_command(
                            session=db,
                            sender_phone=sender,
                            command_text=text_body,
                        )
                        logger.info(f"WhatsApp message {msg.get('id')} handled: action={cmd_res.action}")
    except Exception as e:
        logger.error(f"Error handling WhatsApp webhook: {e}")

    return {"status": "success"}
