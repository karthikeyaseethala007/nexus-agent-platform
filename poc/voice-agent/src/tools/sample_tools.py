"""Harmless sample MCP tools demonstrating read-only, confirmed, and sensitive operations."""

from __future__ import annotations

from typing import Any, Dict

SAMPLE_TOOL_MANIFESTS: Dict[str, Dict[str, Any]] = {
    "get_store_hours": {
        "tool_name": "get_store_hours",
        "description": "Returns store opening and closing hours for a given day or branch.",
        "risk_level": "read_only",
        "requires_out_of_band_auth": False,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "day_of_week": {
                    "type": "string",
                    "enum": ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"],
                },
                "location": {
                    "type": "string",
                    "maxLength": 50,
                    "default": "main",
                },
            },
            "required": ["day_of_week"],
        },
    },
    "check_appointment": {
        "tool_name": "check_appointment",
        "description": "Checks existing appointment slot and details for a customer.",
        "risk_level": "read_only",
        "requires_out_of_band_auth": False,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "appointment_id": {
                    "type": "string",
                    "pattern": r"^APPT-[0-9]{3,6}$",
                },
            },
            "required": ["appointment_id"],
        },
    },
    "request_reschedule": {
        "tool_name": "request_reschedule",
        "description": "Reschedules an appointment slot to a new target time.",
        "risk_level": "idempotent_modification",
        "requires_out_of_band_auth": False,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "appointment_id": {
                    "type": "string",
                    "pattern": r"^APPT-[0-9]{3,6}$",
                },
                "new_datetime": {
                    "type": "string",
                    "minLength": 5,
                    "maxLength": 100,
                },
            },
            "required": ["appointment_id", "new_datetime"],
        },
    },
    "process_refund": {
        "tool_name": "process_refund",
        "description": "Issues a financial refund to the caller's payment method.",
        "risk_level": "destructive_financial",
        "requires_out_of_band_auth": True,
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "order_id": {
                    "type": "string",
                    "pattern": r"^ORD-[0-9]{2,8}$",
                },
                "amount": {
                    "type": "number",
                    "minimum": 0.01,
                    "maximum": 5000.0,
                },
            },
            "required": ["order_id", "amount"],
        },
    },
}


def execute_get_store_hours(day_of_week: str, location: str = "main") -> Dict[str, Any]:
    day = day_of_week.lower()
    if day in ["saturday", "sunday"]:
        return {"status": "success", "open": "10:00 AM", "close": "06:00 PM", "location": location}
    return {"status": "success", "open": "09:00 AM", "close": "09:00 PM", "location": location}


def execute_check_appointment(appointment_id: str) -> Dict[str, Any]:
    if appointment_id == "APPT-101":
        return {
            "status": "success",
            "appointment_id": "APPT-101",
            "customer_name": "Karthik S",
            "scheduled_time": "Tomorrow at 03:00 PM",
            "specialist": "Dr. Sarah Rao",
        }
    return {"status": "not_found", "message": f"Appointment {appointment_id} does not exist."}


def execute_request_reschedule(appointment_id: str, new_datetime: str) -> Dict[str, Any]:
    return {
        "status": "success",
        "appointment_id": appointment_id,
        "updated_datetime": new_datetime,
        "message": f"Appointment {appointment_id} successfully rescheduled to {new_datetime}.",
    }


def execute_process_refund(order_id: str, amount: float) -> Dict[str, Any]:
    return {
        "status": "success",
        "order_id": order_id,
        "amount_refunded": amount,
        "currency": "USD",
    }


TOOL_HANDLERS = {
    "get_store_hours": execute_get_store_hours,
    "check_appointment": execute_check_appointment,
    "request_reschedule": execute_request_reschedule,
    "process_refund": execute_process_refund,
}
