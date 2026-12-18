import uuid
from datetime import date
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.services.booking_service import BookingService
from app.models.booking import BookingStatus
from app.schemas.booking import (
    ServiceResponse,
    AvailabilityResponse,
    BookingCreate,
    BookingResponse,
)

router = APIRouter(prefix="/bookings", tags=["Bookings & Availability"])


@router.get("/services", response_model=List[ServiceResponse], summary="List Active Services")
def get_services(db: Session = Depends(get_db)):
    """Retrieve all active appointment services available for booking (for the mobile app)."""
    service_mgr = BookingService(db)
    return service_mgr.list_services(active_only=True)


@router.get("/availability", response_model=AvailabilityResponse, summary="Check Available Slots")
def check_availability(
    target_date: date = Query(..., description="Target booking date (YYYY-MM-DD)", examples=["2026-10-30"]),
    service_id: uuid.UUID = Query(..., description="UUID of the service to check duration for"),
    db: Session = Depends(get_db),
):
    """
    Returns a list of free time slots for the given date, accounting for
    business operating hours and existing reservations.
    """
    service_mgr = BookingService(db)
    service = service_mgr.get_service_by_id(service_id)
    if not service:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Service ID {service_id} not found.",
        )

    slots = service_mgr.get_available_slots(target_date, service_id)
    return AvailabilityResponse(
        date=target_date,
        service_id=service.service_id,
        service_name=service.name,
        duration_max=service.duration_max,
        available_slots=slots,
    )


@router.post("", response_model=BookingResponse, status_code=status.HTTP_201_CREATED, summary="Create a Booking")
def create_booking(payload: BookingCreate, db: Session = Depends(get_db)):
    """
    Create a new booking directly from the mobile app, Web Admin, or Chatbot.
    Validates slot availability and records it into Supabase.
    """
    service_mgr = BookingService(db)
    try:
        # Customer-created bookings always require owner approval. Admin
        # confirmation is handled separately through the dashboard workflow.
        booking = service_mgr.create_booking(payload, status=BookingStatus.PENDING)
        return booking
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("", response_model=List[BookingResponse], summary="List Bookings")
def list_bookings(
    target_date: Optional[date] = Query(None, description="Filter by date (YYYY-MM-DD)"),
    phone: Optional[str] = Query(None, description="Filter by customer phone number"),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Retrieve bookings list (useful for the mobile admin view or customer lookup)."""
    service_mgr = BookingService(db)
    return service_mgr.list_bookings(target_date=target_date, phone=phone, limit=limit)


@router.get("/{booking_id}", response_model=BookingResponse, summary="Get Booking Details")
def get_booking(booking_id: str, db: Session = Depends(get_db)):
    """Retrieve full booking details using the exact 6-character booking ID."""
    service_mgr = BookingService(db)
    try:
        booking = service_mgr.get_booking_by_id(booking_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found.")
    return booking


@router.patch("/{booking_id}/cancel", response_model=BookingResponse, summary="Cancel Booking")
def cancel_booking(booking_id: str, db: Session = Depends(get_db)):
    """Cancel a booking by ID."""
    service_mgr = BookingService(db)
    try:
        return service_mgr.cancel_booking(booking_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
