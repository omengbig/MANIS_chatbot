import uuid
from datetime import date, time, datetime
from decimal import Decimal
from typing import Optional, List, Any, Dict
from pydantic import BaseModel, Field, ConfigDict
from app.models.booking import (
    AIVerdict,
    AppointmentStatus,
    BookingStatus,
    BookingChannel,
    DepositStatus,
    PaymentMethod,
)


# ---------------------------------------------------------------------------
# Service Schemas
# ---------------------------------------------------------------------------

class ServiceBase(BaseModel):
    name: str = Field(..., example="Gel Manicure")
    service_type: str = Field(..., example="nail")
    price_rm: Decimal = Field(..., gt=0, example=80.0)
    duration_max: int = Field(..., gt=0, example=60)
    is_active: bool = True


class ServiceCreate(ServiceBase):
    pass


class ServiceResponse(ServiceBase):
    service_id: uuid.UUID
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Booking / Appointment Schemas
# ---------------------------------------------------------------------------

class BookingCreate(BaseModel):
    """Create a new appointment. Inline customer fields are accepted; the
    service layer will upsert into the Customer table automatically."""
    service_id: uuid.UUID
    customer_name: Optional[str] = Field(None, min_length=2, max_length=120, example="Jane Doe")
    customer_phone: Optional[str] = Field(None, min_length=7, max_length=30, example="+60123456789")
    booking_date: date = Field(..., example="2026-10-30")
    start_time: time = Field(..., example="14:00:00")


# Alias
AppointmentCreate = BookingCreate


class BookingResponse(BaseModel):
    appointment_id: uuid.UUID
    customer_id: Optional[uuid.UUID] = None
    booked_for: Optional[str] = None
    service_id: uuid.UUID
    start_at: datetime
    end_at: datetime
    status: AppointmentStatus
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


# Alias
AppointmentResponse = BookingResponse


# ---------------------------------------------------------------------------
# Availability Schemas
# ---------------------------------------------------------------------------

class AvailabilityResponse(BaseModel):
    date: date
    service_id: uuid.UUID
    service_name: str
    duration_max: int
    available_slots: List[str] = Field(..., example=["09:00", "09:30", "14:00"])


# ---------------------------------------------------------------------------
# AI Chat Schemas (for Flutter app & universal client)
# ---------------------------------------------------------------------------

class ChatMessageRequest(BaseModel):
    session_id: str = Field(..., example="flutter_user_123_or_phone")
    message: str = Field(..., example="Can I book a consultation tomorrow at 2 PM?")
    channel: str = Field(default="FLUTTER_APP")


class ChatMessageResponse(BaseModel):
    session_id: str
    reply: str
    action_taken: Optional[str] = None
    suggested_slots: Optional[List[str]] = None


# ---------------------------------------------------------------------------
# Customer Schemas
# ---------------------------------------------------------------------------

class CustomerBase(BaseModel):
    whatsapp_phone: str = Field(..., example="+60123456789")
    name: Optional[str] = Field(None, example="Jane Doe")


class CustomerCreate(CustomerBase):
    pass


class CustomerResponse(CustomerBase):
    customer_id: uuid.UUID
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# CustomerProfile Schemas
# ---------------------------------------------------------------------------

class CustomerProfileBase(BaseModel):
    preferred_nail_shape: Optional[str] = Field(None, example="Almond")
    allergy_alert: Optional[str] = Field(None, example="Sensitive to acrylics")
    treatment_notes: Optional[str] = Field(None, example="Prefers gel finish")


class CustomerProfileCreate(CustomerProfileBase):
    customer_id: uuid.UUID


class CustomerProfileResponse(CustomerProfileBase):
    profile_id: uuid.UUID
    customer_id: uuid.UUID
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Design Schemas
# ---------------------------------------------------------------------------

class DesignBase(BaseModel):
    service_id: uuid.UUID
    gel_polish_used: str = Field(..., example="OPI Bubble Bath")
    colour_code: str = Field(..., example="ISL S86")
    add_on: Optional[str] = Field(None, example="Pearl charms")
    image_url: str = Field(..., example="https://res.cloudinary.com/demo/image/upload/sample.jpg")
    cloudinary_public_id: str = Field(..., example="designs/sample")
    is_public: bool = False


class DesignCreate(DesignBase):
    pass


class DesignResponse(DesignBase):
    design_id: uuid.UUID
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# InventoryItem Schemas
# ---------------------------------------------------------------------------

class InventoryItemBase(BaseModel):
    name: str = Field(..., example="UV Gel Top Coat")
    unit: str = Field(..., example="bottles")
    quantity: int = Field(0, ge=0, example=25)
    reorder_level: int = Field(0, ge=0, example=5)


class InventoryItemCreate(InventoryItemBase):
    pass


class InventoryItemResponse(InventoryItemBase):
    item_id: uuid.UUID
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# ServiceItemUsage Schemas
# ---------------------------------------------------------------------------

class ServiceItemUsageBase(BaseModel):
    service_id: uuid.UUID
    item_id: uuid.UUID
    quantity_used: int = Field(..., gt=0, example=1)


class ServiceItemUsageCreate(ServiceItemUsageBase):
    pass


class ServiceItemUsageResponse(ServiceItemUsageBase):
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Sale Schemas
# ---------------------------------------------------------------------------

class SaleBase(BaseModel):
    appointment_id: uuid.UUID
    service_type: uuid.UUID
    amount_rm: Decimal = Field(..., ge=0, example=120.0)
    payment_method: PaymentMethod
    paid_at: Optional[datetime] = None


class SaleCreate(SaleBase):
    pass


class SaleResponse(SaleBase):
    sale_id: uuid.UUID
    paid_at: datetime
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# Notification Schemas
# ---------------------------------------------------------------------------

class NotificationBase(BaseModel):
    customer_id: Optional[uuid.UUID] = None
    appointment_id: Optional[uuid.UUID] = None
    type: str = Field(..., example="reminder")
    channel: str = Field(..., example="WhatsApp")
    scheduled_at: datetime
    sent_at: Optional[datetime] = None


class NotificationCreate(NotificationBase):
    pass


class NotificationResponse(NotificationBase):
    notification_id: uuid.UUID
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# FaqEntry Schemas
# ---------------------------------------------------------------------------

class FaqEntryBase(BaseModel):
    question: str
    answer: str


class FaqEntryCreate(FaqEntryBase):
    pass


class FaqEntryResponse(FaqEntryBase):
    faq_id: uuid.UUID
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------------------
# BotConfiguration Schemas
# ---------------------------------------------------------------------------

class BotConfigurationResponse(BaseModel):
    id: int
    model_name: Optional[str] = None
    temperature: Optional[float] = None
    default_timezone: Optional[str] = None
    bot_trigger_prefix: Optional[str] = None
    whatsapp_bot_enabled: bool = True
    receive_receipts: bool = True
    system_prompt: Optional[str] = None
    faq_context: Optional[str] = None
    custom_commands: Optional[List[Dict[str, Any]]] = None
    config_data: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)


class BotConfigurationUpdate(BaseModel):
    model_name: Optional[str] = None
    temperature: Optional[float] = None
    default_timezone: Optional[str] = None
    bot_trigger_prefix: Optional[str] = None
    whatsapp_bot_enabled: Optional[bool] = None
    receive_receipts: Optional[bool] = None
    system_prompt: Optional[str] = None
    faq_context: Optional[str] = None
    custom_commands: Optional[List[Dict[str, Any]]] = None
    config_data: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------------------
# DepositProof Schemas (kept for backward compat)
# ---------------------------------------------------------------------------

class DepositProofResponse(BaseModel):
    id: str
    booking_id: uuid.UUID
    file_name: str
    stored_path: str
    content_type: str
    status: str
    uploaded_at: datetime
    reviewed_at: Optional[datetime] = None
    ocr_date: Optional[str] = None
    ocr_reference_id: Optional[str] = None
    ocr_amount: Optional[str] = None
    recipient_name: Optional[str] = None
    ocr_text: Optional[str] = None
    model_config = ConfigDict(from_attributes=True)
