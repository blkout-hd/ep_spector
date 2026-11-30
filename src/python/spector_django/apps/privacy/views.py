"""
GDPR Art. 17 / CCPA data subject erasure endpoint.

POST /api/privacy/erase/ { "identifier": "<name or email>" }

Deletes matching Entity rows and marks affected Documents' metadata with an
"erased_identifiers" entry. External stores (Qdrant, Neo4j, Redis, LangGraph
checkpoints) are not yet purged.
"""
from __future__ import annotations

import hashlib
import logging
from typing import Tuple

from django.db import transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from spector_django.apps.documents.models import Document
from spector_django.apps.entities.models import Entity

logger = logging.getLogger(__name__)

MIN_IDENTIFIER_LENGTH = 4


def _erase_entities_and_documents(identifier: str) -> Tuple[int, int]:
    """Best-effort local erasure; returns (entities_deleted, documents_marked)."""
    normalized = identifier.strip()

    with transaction.atomic():
        entity_qs = Entity.objects.filter(
            Q(normalized__iexact=normalized) | Q(text__icontains=normalized)
        )
        entities_deleted = entity_qs.count()
        entity_qs.delete()

        docs_marked = 0
        for doc in Document.objects.filter(raw_text__icontains=normalized):
            meta = dict(doc.metadata or {})
            erased = set(meta.get("erased_identifiers", []))
            if normalized not in erased:
                erased.add(normalized)
                meta["erased_identifiers"] = sorted(erased)
                doc.metadata = meta
                doc.save(update_fields=["metadata"])
                docs_marked += 1

    return entities_deleted, docs_marked


class EraseRequestView(APIView):
    """Data subject erasure request (GDPR Art. 17 / CCPA right to delete)."""

    permission_classes = [AllowAny]

    def post(self, request):
        """Handle an erasure request."""
        identifier = (request.data.get("identifier") or "").strip()
        if not identifier:
            return Response(
                {"error": "identifier required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(identifier) < MIN_IDENTIFIER_LENGTH:
            return Response(
                {"error": f"identifier must be at least {MIN_IDENTIFIER_LENGTH} characters"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        identifier_hash = hashlib.sha256(identifier.lower().encode("utf-8")).hexdigest()
        logger.info(
            "GDPR erasure request received",
            extra={
                "identifier_sha256": identifier_hash,
                "ip": request.META.get("REMOTE_ADDR", ""),
            },
        )

        entities_deleted, docs_marked = _erase_entities_and_documents(identifier)

        logger.info(
            "Erasure complete: id=%s entities_deleted=%d docs_marked=%d (external stores not wired)",
            identifier_hash[:12],
            entities_deleted,
            docs_marked,
        )

        return Response(
            {
                "status": "queued",
                "summary": {
                    "entities_deleted": entities_deleted,
                    "documents_marked": docs_marked,
                    "external_stores": "not_yet_implemented",
                },
                "message": (
                    "Your erasure request has been recorded. Local entity records "
                    "have been deleted and relevant documents marked for exclusion. "
                    "External vector/graph stores require operator-side wiring."
                ),
            },
            status=status.HTTP_202_ACCEPTED,
        )
