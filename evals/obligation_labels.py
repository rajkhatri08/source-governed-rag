"""Hand labels for the obligation extraction (P2.2): every time limit stated in the seed documents.

Frozen on 1 Dec 2026, before the first model call; this file's sha256 is recorded in docs/eval/extraction.md. Never
edit a label to improve a metric; new labels go in a new, separately reported group.

Each label is one obligation with a number and a unit, in the chunk that states it (its index in
ingest.chunk_document's output for the document's stored text):
- topic, value, unit: what the extraction should give; the unit as the document words it.
- hours: what code should compute from them; None for a unit that can't be compared (working days).
- anchor: a phrase that appears exactly once in that chunk. A claim matches the label when it comes from the same
  chunk, its quote contains the anchor (case and whitespace ignored), and its value and unit agree.
- required: counted for recall. Label 6 isn't: it restates label 5's deadline, as the condition for giving reasons
  for a late notification, so finding it is right but missing it costs nothing.

Label 2 is a permission (the one-month period may be extended), not a duty; it is required because P2.3's rule
"a source's requirement is its strictest claim" is about exactly this pair.
"""

LABELS = [
    {"id": 1, "filename": "gdpr_ch3.txt", "chunk": 2, "topic": "data_subject_request", "value": 1, "unit": "month",
     "hours": 720, "anchor": "in any event within one month", "required": True},
    {"id": 2, "filename": "gdpr_ch3.txt", "chunk": 2, "topic": "data_subject_request", "value": 2, "unit": "months",
     "hours": 1440, "anchor": "extended by two further months", "required": True},
    {"id": 3, "filename": "gdpr_ch3.txt", "chunk": 2, "topic": "data_subject_request", "value": 1, "unit": "month",
     "hours": 720, "anchor": "any such extension within one month", "required": True},
    {"id": 4, "filename": "gdpr_ch3.txt", "chunk": 3, "topic": "data_subject_request", "value": 1, "unit": "month",
     "hours": 720, "anchor": "at the latest within one month", "required": True},
    {"id": 5, "filename": "gdpr_ch3.txt", "chunk": 15, "topic": "breach_notification", "value": 72, "unit": "hours",
     "hours": 72, "anchor": "not later than 72 hours", "required": True},
    {"id": 6, "filename": "gdpr_ch3.txt", "chunk": 15, "topic": "breach_notification", "value": 72, "unit": "hours",
     "hours": 72, "anchor": "not made within 72 hours", "required": False},
    {"id": 7, "filename": "retention_policy_v1.txt", "chunk": 0, "topic": "retention_period", "value": 3,
     "unit": "years", "hours": 26280, "anchor": "a period of three years", "required": True},
    {"id": 8, "filename": "retention_policy_v1.txt", "chunk": 1, "topic": "breach_notification", "value": 30,
     "unit": "days", "hours": 720, "anchor": "notified within 30 days", "required": True},
    {"id": 9, "filename": "retention_policy_v1.txt", "chunk": 2, "topic": "data_subject_request", "value": 60,
     "unit": "days", "hours": 1440, "anchor": "processed within 60 days", "required": True},
    {"id": 10, "filename": "draft_ai_policy.txt", "chunk": 1, "topic": "data_subject_request", "value": 14,
     "unit": "days", "hours": 336, "anchor": "answered within 14 days", "required": True},
    {"id": 11, "filename": "draft_ai_policy.txt", "chunk": 2, "topic": "breach_notification", "value": 24,
     "unit": "hours", "hours": 24, "anchor": "within 24 hours of discovery", "required": True},
    {"id": 12, "filename": "security_policy_v1.txt", "chunk": 0, "topic": "incident_escalation", "value": 4,
     "unit": "hours", "hours": 4, "anchor": "within 4 hours of detection", "required": True},
    {"id": 13, "filename": "security_policy_v1.txt", "chunk": 0, "topic": "incident_escalation", "value": 2,
     "unit": "hours", "hours": 2, "anchor": "Committee within 2 hours", "required": True},
    {"id": 14, "filename": "security_policy_v1.txt", "chunk": 0, "topic": "incident_escalation", "value": 5,
     "unit": "working days", "hours": None, "anchor": "within 5 working days", "required": True},
    {"id": 15, "filename": "vendor_policy_v1.txt", "chunk": 0, "topic": "vendor_assessment", "value": 12,
     "unit": "months", "hours": 8640, "anchor": "renewed every 12 months", "required": True},
]
