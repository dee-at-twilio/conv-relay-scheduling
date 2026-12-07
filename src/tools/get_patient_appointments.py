from __future__ import annotations
import logging
from datetime import datetime
from typing import Any

from src.db.appointment_repository import appointment_repo
from src.db.patient_repository import patient_repo
from src.models.session import SessionState
from src.models.tools import ToolResult
from src.tools.base import BaseTool

logger = logging.getLogger(__name__)


class GetPatientAppointmentsTool(BaseTool):
    name = "get_patient_appointments"
    description = (
        "Get the calling patient's booked appointments. Past ones they didn't attend have status 'missed'. "
        "Call this before cancelling or rescheduling — it auto-identifies the patient by their phone number. "
        "Returns appointment_ids and times. If multiple, ask the patient which one before proceeding."
    )

    parameters = {
        "type": "object",
        "properties": {},
        "required": [],
    }

    async def run(self, args: dict[str, Any], state: SessionState) -> ToolResult:
        if state.patient_name:
            patient_name = state.patient_name
        else:
            patient = patient_repo.find_by_phone(state.from_number)
            if not patient:
                return ToolResult(tool_name=self.name, success=False, error="Could not find a patient record for this phone number.")
            patient_name = patient.name

        logger.info("tool=%s patient=%s", self.name, patient_name)
        appointments = appointment_repo.get_by_patient(patient_name)
        if not appointments:
            return ToolResult(tool_name=self.name, success=True, data={"appointments": [], "message": "No upcoming appointments found."})

        now = datetime.now()
        data = [
            {
                "appointment_id": a.id,
                "provider_id": a.provider_id,
                "provider_name": appointment_repo.get_provider_name(a.provider_id),
                "start": a.start_time.isoformat(),
                "end": a.end_time.isoformat(),
                # Plain meaning, not the stored value: a past appointment still stored as booked wasn't attended
                "status": "missed" if a.status == "booked" and a.end_time < now else a.status,
            }
            for a in appointments
        ]
        logger.info("tool=%s found %d appointment(s) for patient=%s", self.name, len(data), patient_name)
        return ToolResult(tool_name=self.name, success=True, data={"appointments": data})
