"""User-local confirmed profile workspace, ATS text export and preparation history.

This layer reuses M1's PDF extraction, field validators and local data protection,
but does not write answers.dat or require unrelated M1 contact fields to match jobs.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import textwrap
import threading
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile
import io

from experimental.mvp import m1_profile_compat


MAX_PDF_BYTES = 500 * 1024
MAX_WORKSPACE_BYTES = 8 * 1024 * 1024
MAX_REVISIONS = 40

PROFILE_FIELDS = (
    ("full_name", "Nome completo", "text"),
    ("email_primary", "E-mail", "text"),
    ("phone_formatted", "Telefone", "text"),
    ("linkedin_url", "LinkedIn", "text"),
    ("github_url", "GitHub / portfólio", "text"),
    ("city", "Cidade", "text"), ("state", "Estado (UF)", "text"),
    ("country", "País", "text"), ("work_model_preference", "Modalidade desejada", "text"),
    ("bio_summary_pt", "Resumo profissional (PT)", "long"),
    ("bio_summary_en", "Professional summary (EN)", "long"),
    ("skill_ratings", "Tecnologias e nível (1 a 10)", "skills"),
    ("experience_company", "Empresa da experiência", "text"),
    ("experience_role", "Cargo da experiência", "text"),
    ("experience_period", "Período da experiência", "text"),
    ("experience_description", "Descrição da experiência", "long"),
    ("education_degree", "Formação / curso", "text"),
    ("education_institution", "Instituição", "text"),
    ("education_status", "Situação da formação", "text"),
    ("education_start_date", "Início da formação", "text"),
    ("education_end_date", "Conclusão da formação", "text"),
)
EDITABLE = {key: kind for key, _label, kind in PROFILE_FIELDS}
PROFESSIONAL = frozenset({"bio_summary_pt", "bio_summary_en", "skill_ratings", "experience_company",
                          "experience_role", "experience_period", "experience_description",
                          "education_degree", "education_institution", "education_status",
                          "education_start_date", "education_end_date"})


def default_workspace_path() -> Path:
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "Edgebot" / "ProfileWorkspace"
    root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return root / "edgebot" / "profile-workspace"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProfileWorkspace:
    """DPAPI-protected owner profile snapshots and application-preparation drafts."""

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root else default_workspace_path()
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            self.root.chmod(0o700)
        self.path = self.root / "profile-workspace.dat"
        self._lock = threading.RLock()

    def _read(self) -> dict:
        if not self.path.exists():
            return {"schema": 1, "owner_id": str(uuid.uuid4()), "active_revision": None,
                    "revisions": [], "resume_files": {}, "preparations": [], "exports": [],
                    "generated_documents": {}}
        raw = self.path.read_bytes()
        if len(raw) > MAX_WORKSPACE_BYTES:
            raise ValueError("workspace exceeds its size limit")
        value = json.loads(m1_profile_compat.unprotect_local_data(raw))
        if type(value) is not dict or value.get("schema") != 1 or type(value.get("revisions")) is not list:
            raise ValueError("profile workspace is malformed")
        value.setdefault("generated_documents", {})
        return value

    def _write(self, value: dict) -> None:
        encoded = m1_profile_compat.protect_local_data(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                                                 separators=(",", ":")).encode("utf-8"))
        if len(encoded) > MAX_WORKSPACE_BYTES:
            raise ValueError("profile workspace exceeds its size limit")
        fd, temporary = tempfile.mkstemp(prefix=".profile-workspace-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def import_resume(self, filename: str, pdf_bytes: bytes) -> dict:
        if (type(filename) is not str or len(filename) > 255 or type(pdf_bytes) is not bytes
                or not 1 <= len(pdf_bytes) <= MAX_PDF_BYTES or not pdf_bytes.startswith(b"%PDF-")):
            raise ValueError("upload a readable PDF no larger than 500 KB")
        with tempfile.TemporaryDirectory(prefix="edgebot-import-", dir=self.root) as folder:
            pdf_path = Path(folder) / "resume.pdf"
            pdf_path.write_bytes(pdf_bytes)
            data, ambiguities = m1_profile_compat.extract_resume_pdf(str(pdf_path), "verified-resume.pdf")
        values = {key: data[key] for key in EDITABLE if key in data}
        # Conflicting or malformed extraction is presented as unknown, never prefilled.
        issues = {key: value for key, value in ambiguities.items() if key in EDITABLE}
        for field in list(issues):
            if field in values:
                values.pop(field, None)
        for field, value in list(values.items()):
            try:
                if field == "skill_ratings" and not value:
                    values.pop(field)
                    continue
                values[field] = self._validate_field(field, value)
            except (TypeError, ValueError):
                values.pop(field, None)
                issues[field] = "invalid_value_requires_correction"
        states = {key: "imported_unconfirmed" for key in values}
        safe_filename = filename.replace("\\", "/").rsplit("/", 1)[-1][:120]
        with self._lock:
            book = self._read()
            digest = hashlib.sha256(pdf_bytes).hexdigest()
            book["resume_files"][digest] = base64.b64encode(pdf_bytes).decode("ascii")
            prior = book["revisions"][-1] if book["revisions"] else None
            snapshot = self._make_snapshot(values, states, digest, safe_filename, issues,
                                           revision_number=(prior["revision_number"] + 1 if prior else 1))
            book["revisions"].append(snapshot)
            book["revisions"] = book["revisions"][-MAX_REVISIONS:]
            used_files = {item.get("resume_sha256") for item in book["revisions"]}
            book["resume_files"] = {key: value for key, value in book["resume_files"].items() if key in used_files}
            book["active_revision"] = snapshot["revision_id"]
            self._write(book)
        return self.public_profile()

    def update_profile(self, values: dict, confirmed_fields: list[str], unknown_fields: list[str] | None = None) -> dict:
        if type(values) is not dict or type(confirmed_fields) is not list or type(unknown_fields or []) is not list:
            raise ValueError("invalid profile update")
        if set(values) - set(EDITABLE) or set(confirmed_fields) - set(EDITABLE) or set(unknown_fields or []) - set(EDITABLE):
            raise ValueError("profile update contains an unsupported field")
        if set(confirmed_fields) & set(unknown_fields or []):
            raise ValueError("field cannot be both confirmed and unknown")
        with self._lock:
            book = self._read()
            current = self._active(book)
            fields, states = dict(current["fields"]), dict(current["field_states"])
            for key, raw in values.items():
                if key in confirmed_fields:
                    fields[key] = self._validate_field(key, raw)
                    states[key] = "confirmed"
                elif key in unknown_fields or (type(raw) is str and not raw.strip()):
                    fields.pop(key, None)
                    states[key] = "unknown"
                else:
                    # Editing an existing confirmed field requires checking its confirmation.
                    fields[key] = self._validate_field(key, raw)
                    states[key] = "imported_unconfirmed"
            for key in unknown_fields or []:
                fields.pop(key, None)
                states[key] = "unknown"
            snapshot = self._make_snapshot(fields, states, current["resume_sha256"],
                                           current["source_filename"], dict(current.get("ambiguities", {})),
                                           revision_number=current["revision_number"] + 1)
            book["revisions"].append(snapshot)
            book["revisions"] = book["revisions"][-MAX_REVISIONS:]
            book["active_revision"] = snapshot["revision_id"]
            self._write(book)
        return self.public_profile()

    @staticmethod
    def _validate_field(key: str, raw: Any) -> Any:
        kind = EDITABLE[key]
        if kind == "skills":
            if type(raw) is not dict:
                raise ValueError("skills must be a map of technology to rating")
            if not raw:
                raise ValueError("confirm at least one technology or leave this field unknown")
            try:
                return m1_profile_compat.validate_skill_ratings(raw)
            except (TypeError, ValueError):
                raise ValueError("each skill rating must be an integer from 1 to 10") from None
        if type(raw) is not str or len(raw) > (5_000 if kind == "long" else 500):
            raise ValueError("profile text exceeds its field limit")
        value = raw.strip()
        if not value:
            raise ValueError("confirmed profile fields cannot be empty")
        if key in m1_profile_compat.REQUIRED_FIELDS or key == "education_start_date":
            try:
                return m1_profile_compat.validate_required_field(key, value)
            except ValueError as exc:
                raise ValueError(str(exc)) from None
        if not m1_profile_compat.has_readable_text(value):
            raise ValueError("profile text must contain readable text")
        return value

    @staticmethod
    def _make_snapshot(fields: dict, states: dict, resume_sha256: str | None,
                       source_filename: str, ambiguities: dict, *, revision_number: int) -> dict:
        payload = json.dumps({"fields": fields, "states": states, "resume": resume_sha256,
                              "revision_number": revision_number},
                             ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        revision = hashlib.sha256(payload).hexdigest()[:24]
        return {"revision_id": revision, "revision_number": revision_number, "created_at": _now(),
                "fields": fields, "field_states": states, "resume_sha256": resume_sha256,
                "source_filename": source_filename, "ambiguities": ambiguities}

    @staticmethod
    def _active(book: dict) -> dict:
        revision = book.get("active_revision")
        for snapshot in reversed(book.get("revisions", [])):
            if snapshot.get("revision_id") == revision:
                return snapshot
        raise ValueError("no profile has been imported")

    def public_profile(self) -> dict:
        with self._lock:
            book = self._read()
            if not book["revisions"]:
                return {"state": "empty", "fields": {}, "field_states": {}, "missing_fields": list(PROFESSIONAL),
                        "revision_id": None, "history": []}
            active = self._active(book)
            confirmed = set(active["field_states"]) & {k for k, v in active["field_states"].items() if v == "confirmed"}
            missing = sorted(key for key in PROFESSIONAL if key not in confirmed or not active["fields"].get(key))
            ready = bool(confirmed & PROFESSIONAL)
            history = [{"revision_id": item["revision_id"], "revision_number": item["revision_number"],
                        "created_at": item["created_at"], "changed_fields": sorted(item["fields"])}
                       for item in book["revisions"]]
            return {"state": "ready" if ready else "incomplete", "fields": active["fields"],
                    "field_states": active["field_states"], "ambiguities": active.get("ambiguities", {}),
                    "missing_fields": missing, "revision_id": active["revision_id"],
                    "revision_number": active["revision_number"], "updated_at": active["created_at"],
                    "source_filename": active["source_filename"], "history": history}

    def profile_for_matching(self, revision_id: str | None = None) -> SimpleNamespace:
        with self._lock:
            book = self._read()
            current = self._active(book) if revision_id is None else next(
                (item for item in book["revisions"] if item["revision_id"] == revision_id), None)
            if current is None:
                raise ValueError("profile revision not found")
            values = {key: value for key, value in current["fields"].items()
                      if current["field_states"].get(key) == "confirmed"}
            values["skill_ratings"] = values.get("skill_ratings", {})
            values["revision_id"] = current["revision_id"]
            values["field_states"] = current["field_states"]
            return SimpleNamespace(**values)

    def resume_pdf(self, revision_id: str | None = None) -> bytes:
        with self._lock:
            book = self._read()
            item = self._active(book) if revision_id is None else next(
                (snap for snap in book["revisions"] if snap["revision_id"] == revision_id), None)
            if item is None or not item.get("resume_sha256"):
                raise ValueError("resume source is unavailable for this profile revision")
            return base64.b64decode(book["resume_files"][item["resume_sha256"]], validate=True)

    def save_preparation(self, preparation: dict) -> dict:
        with self._lock:
            book = self._read()
            identity_fields = ("stable_key", "profile_revision", "job_digest")
            if preparation.get("ats_document_digest"):
                identity_fields += ("ats_document_digest",)
            identity = tuple(preparation.get(field) for field in identity_fields)
            if all(type(value) is str and value for value in identity):
                existing = next((item for item in reversed(book["preparations"])
                                 if tuple(item.get(field) for field in identity_fields) == identity), None)
                if existing is not None:
                    return dict(existing)
            event = {**preparation, "created_at": _now(), "preparation_id": uuid.uuid4().hex}
            book["preparations"].append(event)
            book["preparations"] = book["preparations"][-200:]
            self._write(book)
            return event

    def preparations(self, stable_key: str | None = None) -> list[dict]:
        with self._lock:
            items = self._read().get("preparations", [])
            return [dict(item) for item in items if stable_key is None or item.get("stable_key") == stable_key]

    def record_export(self, *, revision_id: str, kind: str, file_format: str,
                      stable_key: str | None = None) -> None:
        with self._lock:
            book = self._read()
            book["exports"].append({"revision_id": revision_id, "kind": kind,
                                    "format": file_format, "stable_key": stable_key,
                                    "created_at": _now()})
            book["exports"] = book["exports"][-200:]
            self._write(book)

    def exports(self) -> list[dict]:
        with self._lock:
            return list(self._read().get("exports", []))

    def save_generated_document(self, digest: str, file_format: str, content: bytes) -> None:
        """Keep prepared personal documents inside the DPAPI-protected workspace."""
        if (type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or file_format not in {"pdf", "docx"} or type(content) is not bytes
                or not 1 <= len(content) <= 2_000_000):
            raise ValueError("generated document identity or size is invalid")
        with self._lock:
            book = self._read()
            documents = book.setdefault("generated_documents", {})
            documents[f"{digest}.{file_format}"] = base64.b64encode(content).decode("ascii")
            if len(documents) > 80:
                for key in list(documents)[:-80]:
                    documents.pop(key, None)
            self._write(book)

    def generated_document(self, digest: str, file_format: str) -> bytes:
        if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest) or file_format not in {"pdf", "docx"}:
            raise ValueError("generated document identity is invalid")
        with self._lock:
            value = self._read().get("generated_documents", {}).get(f"{digest}.{file_format}")
        if not value:
            raise ValueError("generated document is unavailable")
        return base64.b64decode(value, validate=True)


def resume_sections(profile: object, *, selected_fields: list[str] | None = None,
                    job: object | None = None) -> list[tuple[str, str]]:
    """Generate a one-column, ATS-readable document only from confirmed facts."""
    available = {key: getattr(profile, key) for key in EDITABLE
                 if getattr(profile, "field_states", {}).get(key) == "confirmed"
                 and getattr(profile, key, None) not in (None, "", {})}
    selected = set(selected_fields) if selected_fields is not None else set(available)
    if selected - set(EDITABLE):
        raise ValueError("unsupported resume section")
    lines: list[tuple[str, str]] = []
    name = available.get("full_name")
    if name:
        lines.append(("title", str(name)))
    contact = [available[k] for k in ("city", "state", "country", "email_primary", "phone_formatted") if available.get(k)]
    links = [available[k] for k in ("linkedin_url", "github_url") if available.get(k)]
    if contact:
        lines.append(("body", " | ".join(map(str, contact))))
    if links:
        lines.append(("body", " | ".join(map(str, links))))
    if job is not None:
        lines.append(("heading", "Perfil direcionado — " + str(getattr(job, "title", "Oportunidade"))))
    blocks = (("summary", "RESUMO PROFISSIONAL", ("bio_summary_pt", "bio_summary_en")),
              ("experience", "EXPERIÊNCIA PROFISSIONAL", ("experience_company", "experience_role", "experience_period", "experience_description")),
              ("skills", "COMPETÊNCIAS TÉCNICAS", ("skill_ratings",)),
              ("education", "FORMAÇÃO ACADÊMICA", ("education_degree", "education_institution", "education_status", "education_start_date", "education_end_date")))
    for group, heading, keys in blocks:
        items = [(key, available[key]) for key in keys if key in selected and key in available]
        if not items:
            continue
        lines.append(("heading", heading))
        for key, value in items:
            if key == "skill_ratings":
                text = "; ".join(f"{skill} — nível {rating}/10" for skill, rating in sorted(value.items()))
            else:
                text = str(value)
            lines.append(("body", text))
    if not lines:
        raise ValueError("nenhuma informação confirmada para exportar")
    return lines


def render_pdf(lines: list[tuple[str, str]]) -> bytes:
    """Create a compact text-only PDF using built-in Helvetica/WinAnsi fonts."""
    _validate_document_lines(lines)
    rendered: list[tuple[int, str]] = []
    for kind, text in lines:
        max_chars = 88 if kind == "body" else 72
        for paragraph in text.splitlines() or [""]:
            chunks = textwrap.wrap(paragraph, width=max_chars, break_long_words=True,
                                   break_on_hyphens=False) or [""]
            rendered.extend((16 if kind == "title" else 13 if kind == "heading" else 11, chunk) for chunk in chunks)
    pages = [rendered[i:i + 43] for i in range(0, len(rendered), 43)]
    objects: list[bytes] = []
    page_ids = [4 + 2 * i for i in range(len(pages))]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for idx, page in enumerate(pages):
        commands = [b"BT", b"/F1 11 Tf", b"50 790 Td"]
        for size, text in page:
            commands.append(f"/F1 {size} Tf".encode())
            try:
                encoded = text.encode("cp1252")
            except UnicodeEncodeError as exc:
                raise ValueError("PDF export supports Latin-1/WinAnsi characters; remove or replace unsupported symbols") from exc
            escaped = bytearray()
            for byte in encoded:
                if byte in (40, 41, 92):
                    escaped.append(92)
                if byte < 32 or byte >= 127:
                    escaped.extend(f"\\{byte:03o}".encode())
                else:
                    escaped.append(byte)
            commands.append(b"(" + bytes(escaped) + b") Tj")
            commands.append(b"0 -16 Td")
        commands.append(b"ET")
        stream = b"\n".join(commands)
        content_id = 5 + 2 * idx
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode())
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    output.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(output)


def render_docx(lines: list[tuple[str, str]]) -> bytes:
    """Create a minimal single-column DOCX with semantic paragraphs/headings."""
    _validate_document_lines(lines)
    paragraphs = []
    for kind, text in lines:
        style = "Title" if kind == "title" else "Heading1" if kind == "heading" else "Normal"
        paragraphs.append(f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr><w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>')
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body>' + "".join(paragraphs) +
                '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/><w:pgMar w:top="1080" w:right="1080" w:bottom="1080" w:left="1080"/></w:sectPr>'
                '</w:body></w:document>')
    output = io.BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>')
        archive.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        archive.writestr("word/_rels/document.xml.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        archive.writestr("word/document.xml", document)
        archive.writestr("word/styles.xml", '<?xml version="1.0" encoding="UTF-8"?><w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:style w:type="paragraph" w:styleId="Normal"><w:name w:val="Normal"/></w:style><w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/></w:style><w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/></w:pPr></w:style></w:styles>')
    return output.getvalue()


def _validate_document_lines(lines: list[tuple[str, str]]) -> None:
    if type(lines) is not list or not lines:
        raise ValueError("document has no content")
    total = 0
    for item in lines:
        if (type(item) is not tuple or len(item) != 2 or item[0] not in {"title", "heading", "body"}
                or type(item[1]) is not str):
            raise ValueError("document contains an invalid paragraph")
        total += len(item[1])
    if not total or total > 100_000:
        raise ValueError("document content is empty or exceeds its export limit")
